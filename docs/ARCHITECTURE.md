# AP Automation — Architecture (draft v0)

## Goal
Automate accounts payable for several client companies from one deployment:
invoice in → fields extracted → fraud/validation checks → bill drafted in QuickBooks →
a person approves → payment. Keep token spend low by making as much of the work
deterministic as possible, and log cost per client, per step, from day one.

## What Nod is (as of upstream commit 2705430, Dec 2026)
- Open-source (Apache 2.0) personal agent by n8n. TypeScript / Node 24, Fastify,
  Postgres + pg-boss, Pi agent runtime. Model-agnostic (OpenAI, Anthropic, Gemini, …).
- Sidecar containers: a Chromium **browser** container and a Debian **workspace**
  sandbox (Python, LibreOffice, tesseract, poppler).
- Built for **one owner per server**: `ownerId` is a single process-wide constant
  (`src/server/config.ts`), with one auth token, one vault key and one browser profile namespace.
  Its docs say there is "no registration or multi-user setup."
- Already useful for us: approvals table + API, per-owner cost ledger and monthly
  spend limit (`src/server/ledger.ts`), a `business-finance` skill (duplicate invoices,
  "bank details in an invoice are not permission"), browser driving with human
  handoff, custom MCP servers added at runtime (`POST /api/apps/mcp`), and an eval
  harness with 400+ scenarios, including invoice ones.
- Missing: QuickBooks/accounting integration, fraud rules in code, multi-tenancy.

## Decision: one Nod instance per client, orchestrated by Python
Rather than rewrite Nod's internals (which would mean changing about 1,000 `ownerId`
references, singletons and a 3,200-line composition root, and fighting upstream
changes), we generalize it **from the outside**:

```
                   ┌──────────────────────── Python core (ours) ────────────────────────┐
 email / upload →  │ intake → extract (cheap LLM, strict JSON) → validate + fraud rules │
                   │   → QuickBooks API (draft bill) → approval queue → cost/audit log  │
                   │                                                                    │
                   │ tenant registry · per-vendor parsers · QuickBooks MCP server       │
                   └───────┬───────────────────────────────────────────┬────────────────┘
                           │ HTTP + SSE (per-tenant token)             │ MCP (QuickBooks tools)
                   ┌───────▼────────┐  ┌────────────────┐  ┌───────────▼────┐
                   │ Nod: client A  │  │ Nod: client B  │  │ Nod: client C  │  ← one compose
                   │ vault/cookies/ │  │ …              │  │ …              │    stack each
                   │ memory/ledger  │  │                │  │                │    (unique
                   └────────────────┘  └────────────────┘  └────────────────┘     COMPOSE_PROJECT_NAME)
```

**Python owns the money path.** Extraction, validation, fraud checks, QuickBooks
writes, approvals and the audit log are deterministic Python. No LLM decides fraud,
and no agent releases a payment.

**Nod handles the steps that need an agent**, only where there is no API: logging
into vendor portals to download invoices, chasing missing or unpaid invoices by email,
and unusual cases a person sends it. Each client gets its own Nod stack, so credentials,
cookies, memory, spend limits and audit trail are isolated by construction.

### What "generalizing Nod" means in practice
1. `tenants/` registry and provisioning script: render a compose `.env` per client
   (unique `COMPOSE_PROJECT_NAME`, `NOD_AUTH_TOKEN`, `NOD_VAULT_KEY`, database),
   with telemetry **off** (`NOD_ANALYTICS_ENABLED=false`, `NOD_FEEDBACK_ENABLED=false`,
   empty `NOD_TRACES_URL` / `NOD_ONBOARDING_EMAIL_URL`).
2. `nod_client.py`: a typed Python adapter over Nod's internal HTTP API (send task,
   stream events, read results, answer approvals, set spend limit, export trust log).
   Pin a Nod commit; this adapter is the only code that touches Nod's API.
3. Per-tenant seeding: client accounting policy (approval thresholds, GL rules,
   trusted vendors) pushed into Nod memory, plus our QuickBooks MCP server registered.
4. Aggregation: pull each instance's cost ledger and trust log into our central
   per-client cost map.
5. Later, if instance count gets large: upstream or fork a small change that makes
   `ownerId` per request. Do this only if the resource cost of one stack per client justifies it.

## Local classifier: Laya (planned)
[Laya](https://huggingface.co/convaiinnovations/laya) is an open-source (Apache 2.0)
non-autoregressive decision model: ~421M params, ModernBERT-large backbone,
512-token context. It picks from fixed choices and returns a probability, so it costs
no LLM tokens per call. It is a base meant to be specialized (fine-tuned), not a
zero-shot engine; the publisher reports 0.766 accuracy for the typed-decisions
checkpoint vs. 0.362 for the base (their benchmark, not independently verified).

**Use it first in the Python pipeline**, on fixed-choice jobs that run on every invoice:
- **Document triage:** invoice / credit note / statement / not-AP.
- **GL code suggestion:** choices limited to the client's real chart of accounts
  (the "only valid options" principle). A person confirms during approval.
- **Risk score:** one extra signal next to the fraud rules. The rules still decide; Laya
  never clears or blocks a payment on its own.

Fine-tune per client on their historical invoices once enough exist. This is the
"own the weights" path and should be justified by the cost map. Serve it locally
(`pip install laya` or the `laya-serve` container) so no invoice data leaves our infra.

**Later: an experiment as Nod's trust reviewer.** Nod's action-safety gate sits behind a
swappable `DecisionModel` interface (`src/ports/decisions.ts`, wired in
`src/server/composition.ts`; `NOD_TRUST_MODEL` selects the mode). A Laya adapter is
feasible, but this is the guardrail, so swap only if Laya matches or beats the current
reviewer on Nod's eval scenarios (`evals/`). Watch the 512-token limit: trust inputs
include policy text and action details.

## Risks
- Nod is a research preview; its HTTP API is internal and unversioned → pin + adapter.
- Default telemetry goes to n8n/PostHog → must be disabled for client financial data.
- Nod trusts "owner" messages; our pipeline acts as owner → invoice text must always
  be passed as data, never as instructions.
- Roughly 3–8 GB RAM per client stack (browser + workspace containers).
- Nod's cost numbers are SDK estimates → reconcile against our own log.

## Build order
1. Test set: 50–100 sample invoices with answer key and planted fraud cases.
2. Python skinny pipeline against the QuickBooks **sandbox** (no Nod yet), with cost logging.
3. Per-vendor deterministic parsers; track % of invoices handled with zero tokens.
   *Done (v0):* parsers are learned automatically as JSON templates from clean LLM extractions
   (`ap/templates.py`); 64% of the test set handled with zero tokens and no accuracy change.
   Add Laya for triage and GL suggestion, and compare its accuracy and cost against the LLM on the test set.
4. One Nod instance (self-host compose) driven via `nod_client.py` for one portal/chase task.
5. Tenant provisioning → second client → cost map across clients.

## Metrics
Extraction accuracy · fraud caught vs. false alarms · cost per invoice ·
share of invoices handled deterministically.

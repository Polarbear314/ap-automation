"""Per-tenant, per-document, per-step cost log (JSONL). This is the raw data for the cost map."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

# USD per million tokens, (input, output). Local models cost $0 in API spend.
# Add hosted models here with prices from the provider's current pricing page before using them.
PRICES: dict[tuple[str, str], tuple[float, float]] = {
    ("ollama", "*"): (0.0, 0.0),
}


def price(provider: str, model: str, tin: int, tout: int) -> float | None:
    p = PRICES.get((provider, model)) or PRICES.get((provider, "*"))
    if p is None:
        return None  # unknown price: report as missing rather than guess
    return (tin * p[0] + tout * p[1]) / 1_000_000


class CostLog:
    def __init__(self, path: Path):
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)

    def log(self, tenant_id: str, doc_id: str, step: str, method: str, *, provider: str = "",
            model: str = "", tokens_in: int = 0, tokens_out: int = 0, ms: int = 0):
        rec = {"ts": datetime.now(timezone.utc).isoformat(timespec="seconds"), "tenant_id": tenant_id,
               "doc_id": doc_id, "step": step, "method": method, "provider": provider, "model": model,
               "tokens_in": tokens_in, "tokens_out": tokens_out, "ms": ms,
               "usd": price(provider, model, tokens_in, tokens_out) if provider else 0.0}
        with self.path.open("a") as f:
            f.write(json.dumps(rec) + "\n")

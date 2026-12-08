"""QuickBooks Online boundary.

`FakeQuickBooks` records what would be sent, so the pipeline runs end to end with no
credentials. `RealQuickBooks` (ap/qbo_client.py, OAuth2 in ap/qbo_auth.py, Intuit sandbox by default)
implements the same two methods. Nothing in this module pays anyone: bills are drafts that wait for
a person's approval.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Protocol

from .models import Extracted


class QuickBooks(Protocol):
    def create_bill(self, tenant_id: str, vendor_id: str, ex: Extracted, attachment: Path) -> str: ...

    def create_vendor_credit(self, tenant_id: str, vendor_id: str, ex: Extracted, attachment: Path) -> str: ...


class FakeQuickBooks:
    def __init__(self, out: Path):
        self.out = out
        out.parent.mkdir(parents=True, exist_ok=True)
        self.n = 0

    def _write(self, kind: str, tenant_id: str, vendor_id: str, ex: Extracted, attachment: Path) -> str:
        self.n += 1
        ref = f"FAKE-{kind.upper()}-{self.n:04d}"
        rec = {"ref": ref, "kind": kind, "tenant_id": tenant_id, "vendor_id": vendor_id,
               "status": "draft_pending_approval", "attachment": str(attachment), **ex.to_json()}
        with self.out.open("a") as f:
            f.write(json.dumps(rec) + "\n")
        return ref

    def create_bill(self, tenant_id, vendor_id, ex, attachment):
        return self._write("bill", tenant_id, vendor_id, ex, attachment)

    def create_vendor_credit(self, tenant_id, vendor_id, ex, attachment):
        return self._write("vendor_credit", tenant_id, vendor_id, ex, attachment)

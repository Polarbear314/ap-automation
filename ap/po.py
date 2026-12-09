"""Purchase-order lines and the checks that use them.

A PO dict may carry structured `lines` ([{description, qty, unit_price, until}]), as QuickBooks POs do
(ap/qbo_client.py). Without them, lines are read from the PO's description, which is where small
companies (and the CSV test sets) write the terms:
    "Fall vaccines: Influenza vaccine PFS 10-pk qty 30 @ 148.00; Tdap vaccine PFS 10-pk qty 8 @ 195.00"
    "Contract unit prices: Nitrile exam gloves 62.00; Gauze sponge 4x4 sterile 48.75"
    "all-purpose flour 50-lb (AP-50) at contract price $38.50/bag fixed through 2026-12-31"
"""

from __future__ import annotations

import re
from datetime import date
from decimal import Decimal

_NUM = r"[\d,]+(?:\.\d+)?"
_PRICE = r"\$?(?P<price>[\d,]+\.\d{2,4})"
_QTY_AT = re.compile(rf"(?P<item>[^;]+?)\s+(?:qty|quantity)\s*:?\s*(?P<qty>{_NUM})\s*(?:@|at|x)\s*{_PRICE}", re.I)
_AT_PRICE = re.compile(
    rf"(?P<item>[^;,.]*?)\s+at\s+(?:a\s+)?(?:contract(?:ed)?\s+price\s+(?:of\s+)?)?{_PRICE}"
    r"\s*/\s*(?P<unit>[a-z]+)(?:[^;]*?\bthrough\s+(?P<until>\d{4}-\d{2}-\d{2}))?", re.I)
_PRICE_LIST = re.compile(r"\b(?:contract\s+)?(?:unit\s+)?prices?\s*:\s*(?P<list>.+)$", re.I)
_LIST_ITEM = re.compile(rf"^(?P<item>.*?[A-Za-z].*?)\s+{_PRICE}$")


def _clean(item: str) -> str:
    item = re.sub(r"\([^)]*\)", " ", item)  # "(AP-50)" style codes
    item = item.split(": ")[-1]  # "Fall vaccine order: Influenza ..." -> the item
    item = re.split(r"\s[-–]\s", item)[-1]  # "Blanket PO Q4 - forklift" -> "forklift"
    return " ".join(item.split()).strip(" ;,.")


def _dec(s: str) -> Decimal:
    return Decimal(s.replace(",", ""))


def po_lines(po: dict) -> list[dict]:
    if po.get("lines"):
        return [dict(description=l.get("description", ""), qty=_maybe(l.get("qty")),
                     unit_price=_maybe(l.get("unit_price")), until=l.get("until")) for l in po["lines"]]
    desc = po.get("description") or ""
    out = []
    for m in _QTY_AT.finditer(desc):
        out.append(dict(description=_clean(m.group("item")), qty=_dec(m.group("qty")),
                        unit_price=_dec(m.group("price")), until=None))
    if not out:
        for m in _AT_PRICE.finditer(desc):
            until = date.fromisoformat(m.group("until")) if m.group("until") else None
            out.append(dict(description=_clean(m.group("item")), qty=None, unit_price=_dec(m.group("price")),
                            until=until))
    if not out:
        m = _PRICE_LIST.search(desc)
        if m:
            seen = set()
            for part in m.group("list").split(";"):
                lm = _LIST_ITEM.match(part.strip())
                if lm and lm.group("item").casefold() not in seen:
                    seen.add(lm.group("item").casefold())
                    out.append(dict(description=_clean(lm.group("item")), qty=None,
                                    unit_price=_dec(lm.group("price")), until=None))
    return [l for l in out if l["description"]]


def _maybe(v) -> Decimal | None:
    return None if v in (None, "") else Decimal(str(v))

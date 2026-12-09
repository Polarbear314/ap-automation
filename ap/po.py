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
_PRICE_LIST = re.compile(r"\b(?:contract\s+)?(?:unit\s+)?(?:prices?|pricing)\b(?P<terms>[^:;]{0,60}):\s*(?P<list>.+)$",
                         re.I)
# "3000 PSI mix 168.00/cu yd", "pump truck 185.00/hr", "short-load fee 65.00 per load under 4 cu yd", "Gauze 48.75"
_LIST_ITEM = re.compile(rf"^(?P<item>.*?[A-Za-z].*?)\s+{_PRICE}(?:\s*$|\s*(?:/|per\b)\s*[a-z])", re.I)
_THROUGH = re.compile(r"\b(?:through|thru|until|to)\s+(\d{4}-\d{2}-\d{2}|\d{1,2}/\d{1,2}/\d{4})", re.I)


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
            t = _THROUGH.search(m.group("terms"))  # "Contract pricing firm through 12/31/2026: ..."
            until = _iso(t.group(1)) if t else None
            for part in m.group("list").split(";"):
                lm = _LIST_ITEM.match(part.strip())
                if lm and lm.group("item").casefold() not in seen:
                    seen.add(lm.group("item").casefold())
                    out.append(dict(description=_clean(lm.group("item")), qty=None,
                                    unit_price=_dec(lm.group("price")), until=until))
    return [l for l in out if l["description"]]


def _iso(s: str) -> date | None:
    try:
        if "/" in s:
            m, d, y = (int(x) for x in s.split("/"))
            return date(y, m, d)
        return date.fromisoformat(s)
    except ValueError:
        return None


_NO_SURCHARGE = re.compile(r"\bno\s+(?P<what>[a-z][a-z ,/&-]*?)\s+(?:surcharges?|fees?)\b", re.I)
_SURCHARGE_CAP = re.compile(r"(?P<what>[a-z][a-z /&-]*?)\s+(?:surcharge|fee)s?\s+(?:capped|not\s+to\s+exceed|max(?:imum)?)"
                            r"\s+(?:at\s+)?\$?(?P<cap>[\d,]+(?:\.\d+)?)\s*(?P<pct>%)?", re.I)


def surcharge_terms(po: dict) -> dict:
    """Surcharges a PO excludes or caps, read from its description:
    "No fuel, energy or environmental surcharges." -> {"excluded": {"fuel", "energy", "environmental"}}
    "Fuel surcharge capped at 2%" -> {"caps": [("fuel", Decimal("2"), True)]}"""
    desc = po.get("description") or ""
    excluded = set()
    for m in _NO_SURCHARGE.finditer(desc):
        excluded |= {w for w in re.split(r"[\s,/&]+|\bor\b|\band\b", m.group("what").casefold()) if len(w) > 2}
    caps = [(m.group("what").strip().casefold(), _dec(m.group("cap")), bool(m.group("pct")))
            for m in _SURCHARGE_CAP.finditer(desc)]
    return {"excluded": excluded - {"the", "any", "other"}, "caps": caps}


def _maybe(v) -> Decimal | None:
    return None if v in (None, "") else Decimal(str(v))

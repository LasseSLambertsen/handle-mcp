"""Lidl receipts: the digital receipts in Lidl Plus (docs/adr/0028).

Phase 2, read only. `orders` lists tickets (GET api/v2/DK/tickets), `order`
reads one (GET api/v3/DK/tickets/{id}). The Danish receipt shape is not yet
verified live, so parsing accepts the shapes community clients document:
a JSON envelope with `itemsLine` lines, or an HTML printed receipt whose
spans carry data-art-* attributes. Amounts arrive as locale strings
("39,99") or numbers; both become Decimal kroner. Nothing here writes:
coupons are never activated and no shopping list is touched.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from html.parser import HTMLParser
from typing import Any
from zoneinfo import ZoneInfo

from handle_mcp.models import CartLine, Order
from handle_mcp.stores import StoreError

TZ = ZoneInfo("Europe/Copenhagen")


def _money(value: Any) -> Decimal:
    if isinstance(value, bool) or value is None:
        return Decimal(0)
    if isinstance(value, (int, float)):
        return Decimal(str(value)).quantize(Decimal("0.01"))
    text = str(value).strip().replace("\xa0", " ")
    match = re.search(r"-?[\d.]+(?:,\d+)?", text)
    if not match:
        return Decimal(0)
    raw = match.group(0)
    if "," in raw:
        raw = raw.replace(".", "").replace(",", ".")
    try:
        return Decimal(raw).quantize(Decimal("0.01"))
    except InvalidOperation:
        return Decimal(0)


def _when(value: Any) -> datetime | None:
    if isinstance(value, (int, float)) and value > 0:
        seconds = value / 1000 if value > 10**11 else value
        return datetime.fromtimestamp(seconds, UTC).astimezone(TZ)
    if isinstance(value, str) and value:
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError:
            return None
        return parsed.astimezone(TZ) if parsed.tzinfo else parsed.replace(tzinfo=TZ)
    return None


def _tickets(data: Any) -> list[dict]:
    if isinstance(data, list):
        return [t for t in data if isinstance(t, dict)]
    if isinstance(data, dict):
        for key in ("tickets", "items", "data", "receipts"):
            value = data.get(key)
            if isinstance(value, list):
                return [t for t in value if isinstance(t, dict)]
    return []


def _order(ticket: dict, lines: list[CartLine] | None = None) -> Order:
    store = str(ticket.get("storeName") or ticket.get("store") or ticket.get("storeCode") or "Lidl")
    total = _money(ticket.get("totalAmount", ticket.get("total", ticket.get("salesTotal"))))
    if lines and total == 0:
        total = sum((line.line_total for line in lines), Decimal(0))
    return Order(
        store="lidl",
        id=str(ticket.get("id") or ticket.get("ticketId") or ""),
        status=store,
        total=total,
        placed_at=_when(
            ticket.get("date") or ticket.get("ticketDate") or ticket.get("postingDate")
        ),
        lines=lines or [],
    )


def _quantity(value: Any) -> int:
    try:
        amount = float(str(value).replace(",", "."))
    except (TypeError, ValueError):
        return 1
    # Weighed goods carry a fractional quantity: that is one pack, never 0.
    return max(1, int(amount + 0.5)) if amount > 0 else 1


def _json_lines(ticket: dict) -> list[CartLine]:
    raw = ticket.get("itemsLine") or ticket.get("items") or ticket.get("lineItems") or []
    lines = []
    for item in raw if isinstance(raw, list) else []:
        if not isinstance(item, dict):
            continue
        name = str(
            item.get("description") or item.get("name") or item.get("articleDescription") or ""
        )
        if not name:
            continue
        amount = _money(
            item.get("amount", item.get("totalAmount", item.get("salesPrice", item.get("price"))))
        )
        for discount in item.get("discounts") or []:
            if isinstance(discount, dict):
                amount -= abs(_money(discount.get("amount")))
        lines.append(
            CartLine(
                product_id=str(
                    item.get("articleNumber") or item.get("artId") or item.get("id") or ""
                ),
                name=name,
                quantity=_quantity(item.get("quantity", item.get("qty", 1))),
                line_total=amount,
            )
        )
    return lines


class _ReceiptHtml(HTMLParser):
    """Article spans from the HTML printed receipt, grouped by span id."""

    def __init__(self) -> None:
        super().__init__()
        self.articles: dict[str, dict[str, str]] = {}

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        data = {k: v or "" for k, v in attrs}
        if "article" not in data.get("class", "").split():
            return
        key = data.get("id") or str(len(self.articles))
        self.articles.setdefault(key, {}).update(
            {k: v for k, v in data.items() if k.startswith("data-")}
        )


def _html_lines(ticket: dict) -> list[CartLine]:
    html_text = ticket.get("htmlPrintedReceipt") or ticket.get("html") or ""
    if not isinstance(html_text, str) or not html_text:
        return []
    parser = _ReceiptHtml()
    parser.feed(html_text)
    lines = []
    for data in parser.articles.values():
        name = data.get("data-art-description", "")
        if not name:
            continue
        quantity = _quantity(data.get("data-art-quantity", "1"))
        unit_price = _money(data.get("data-unit-price"))
        lines.append(
            CartLine(
                product_id=data.get("data-art-id", ""),
                name=name,
                quantity=quantity,
                line_total=(unit_price * quantity).quantize(Decimal("0.01")),
            )
        )
    return lines


class LidlReceiptsMixin:
    """orders and order from Lidl Plus tickets. Needs `_tickets()` from auth.py."""

    name: str

    async def orders(self, limit: int = 10) -> list[Order]:
        data = await self._tickets(  # type: ignore[attr-defined]
            "api/v2/DK/tickets", params={"pageNumber": 1, "onlyFavorite": "false"}
        )
        tickets = [t for t in _tickets(data) if t.get("id") or t.get("ticketId")]
        known_shape = isinstance(data, list) or (
            isinstance(data, dict)
            and any(isinstance(data.get(k), list) for k in ("tickets", "items", "data", "receipts"))
        )
        if not tickets and not known_shape:
            raise StoreError("Lidl-kvitteringer har ændret format. handle-mcp skal opdateres.")
        orders = [_order(t) for t in tickets]
        orders.sort(key=lambda o: o.placed_at or datetime.min.replace(tzinfo=TZ), reverse=True)
        return orders[:limit]

    async def order(self, order_id: str) -> Order:
        data = await self._tickets(f"api/v3/DK/tickets/{order_id}")  # type: ignore[attr-defined]
        ticket = data if isinstance(data, dict) else {}
        if not ticket:
            raise StoreError(f"Fandt ikke kvitteringen {order_id} hos Lidl.")
        lines = _json_lines(ticket) or _html_lines(ticket)
        result = _order(ticket, lines)
        result.id = result.id or order_id
        return result

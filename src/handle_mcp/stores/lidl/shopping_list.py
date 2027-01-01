"""Lidl: the cart is the Lidl Plus shopping list (phase 3, ADR 0028).

Reverse-engineered from the Lidl Plus app (com.lidl.eci.lidlplus) and
verified live 2027-01-01 against the human's own account: the list lives
on shopping-list.lidlplus.com. GET api/v4/lists?country=DK lists the
lists, POST creates one, GET api/v4/lists/{id}/items reads the lines and
PATCH api/v4/lists/{id} upserts lines (headers Country and Store-Id are
required for the PATCH; a line is {id, title, isChecked, quantity,
type: 1 = FreeText, lastUpdate} and an update without a fresh lastUpdate
is silently ignored — it is the sync clock). DELETE api/v4/lists/{id}
deletes the whole list and is never used here.

Lines are free text: Lidl's published assortment has product ids, but the
list line carries no product id we could verify, so a line written here is
the product's name as title. get_cart prices a line by searching that
title; a line with no priced match is counted in a warning, never summed
as free. set_quantities resolves a product id through the products this
store instance has already seen in search/offers (search first, then set,
as the tools already flow), matches the line by title, and writes absolute
quantities. Quantity 0 ticks the line off — the API has no verified
single-line delete, and a ticked line is what the app shows as bought.
The first Standard list is the cart; if the human has none, one named
"handle-mcp" is created on the first write. Calls are few and sequential.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from handle_mcp.models import Cart, CartLine, Product, QuantityResult
from handle_mcp.stores import StoreError
from handle_mcp.stores._http import request

LISTS = "https://shopping-list.lidlplus.com/api/v4/lists"
STORE_ID = "DK0506"  # Aabybro area store from the human's receipts
LIST_NAME = "handle-mcp"
IS_LIST = (
    "Kurven er din indkøbsliste i Lidl Plus-appen. Du handler selv i Lidl "
    "(Aabybro, Vestergade 2) og betaler selv. Linjerne er tekst; priserne er "
    "lidl.dk's nationale priser og kan afvige i butikken."
)


class LidlListMixin:
    """get_cart and set_quantities on the list. Needs auth.py and search()."""

    name: str
    _client: Any
    _known: dict[str, Product]
    _write_lock: asyncio.Lock

    async def _list_call(
        self, method: str, url: str, body: dict | None = None, params: dict | None = None
    ) -> Any:
        await self._ensure()  # type: ignore[attr-defined]
        for fresh in (False, True):
            used = (self._session or {}).get("access_token")  # type: ignore[attr-defined]
            headers = {
                **self._ticket_headers(),  # type: ignore[attr-defined]
                "Country": "DK",
                "Store-Id": STORE_ID,
            }
            if body is not None:
                headers["Content-Type"] = "application/json"
            resp = await request(
                self._client, method, url, "Lidl", params=params, headers=headers, json=body
            )
            if resp.status_code == 401 and not fresh:
                await self._refresh(used)  # type: ignore[attr-defined]
                continue
            if resp.status_code not in (200, 201):
                raise StoreError(f"Lidl-listen svarer {resp.status_code}. Prøv igen senere.")
            try:
                return resp.json()
            except ValueError as exc:
                raise StoreError(
                    "Lidl-listen svarer ikke med data. API'et kan have ændret sig."
                ) from exc
        raise StoreError("Lidl-login er udløbet. Kør: handle-mcp login lidl --app")

    async def _lists(self) -> list[dict]:
        data = await self._list_call("GET", LISTS, params={"country": "DK"})
        lists = data.get("lists") if isinstance(data, dict) else None
        return [entry for entry in lists or [] if isinstance(entry, dict) and entry.get("id")]

    async def _list_id(self, create: bool = False) -> str | None:
        lists = await self._lists()
        for entry in lists:
            if entry.get("type") == "Standard":
                return str(entry["id"])
        if lists:
            return str(lists[0]["id"])
        if not create:
            return None
        data = await self._list_call(
            "POST", LISTS, body={"name": LIST_NAME}, params={"country": "DK"}
        )
        if not isinstance(data, dict) or not data.get("id"):
            raise StoreError("Lidl oprettede ikke listen. Prøv igen senere.")
        return str(data["id"])

    async def _items(self, list_id: str) -> list[dict]:
        data = await self._list_call(
            "GET", f"{LISTS}/{list_id}/items", params={"country": "DK"}
        )
        items = data.get("items") if isinstance(data, dict) else None
        return [item for item in items or [] if isinstance(item, dict) and item.get("id")]

    async def get_cart(self) -> Cart:
        list_id = await self._list_id()
        cart = Cart(
            self.name, [], Decimal(0), {}, Decimal(0),
            delivery_mode="pickup", pickup_store="Lidl Aabybro (Vestergade 2)",
        )
        cart.warnings.append(IS_LIST)
        if list_id is None:
            cart.warnings.append("Du har ingen indkøbsliste i Lidl Plus endnu.")
            return cart
        unpriced = 0
        for item in await self._items(list_id):
            if item.get("isChecked") is True:  # ticked off in the app: bought
                continue
            title = str(item.get("title") or "")
            try:
                quantity = max(1, int(item.get("quantity") or 1))
            except (TypeError, ValueError):
                quantity = 1
            line = CartLine(str(item["id"]), title, quantity, Decimal(0))
            matches = await self.search(title, limit=5)  # type: ignore[attr-defined]
            priced = next((p for p in matches if p.name == title), None) or (
                matches[0] if matches else None
            )
            if priced is not None:
                line.line_total = priced.price * quantity
            else:  # 0.00 must not pass as free
                unpriced += 1
            cart.lines.append(line)
        cart.products_total = sum((line.line_total for line in cart.lines), Decimal(0))
        cart.total = cart.products_total
        if unpriced:
            cart.warnings.append(
                f"{unpriced} linje(r) på listen har ingen pris hos Lidl og er ikke med i summen."
            )
        return cart

    async def set_quantities(self, items: dict[str, int]) -> list[QuantityResult]:
        """Absolute amounts on the list; 0 ticks the line off. Read back and
        compared. Never orders or pays."""
        failed: dict[str, str] = {}
        async with self._write_lock:
            applied = await self._apply(items, failed)
        out = []
        for pid, n in items.items():
            if pid in failed:
                out.append(QuantityResult(pid, n, applied.get(pid), False, failed[pid]))
                continue
            got = applied.get(pid, 0)
            ok = got == n
            out.append(
                QuantityResult(
                    pid, n, got, ok, None if ok else f"Listen har {got} i stedet for {n}."
                )
            )
        return out

    async def _apply(self, want: dict[str, int], failed: dict[str, str]) -> dict[str, int]:
        list_id = await self._list_id(create=True)
        assert list_id is not None
        existing = {str(item.get("title") or ""): item for item in await self._items(list_id)}
        writes: list[dict] = []
        titles: dict[str, str] = {}
        for pid, n in want.items():
            product = self._known.get(pid)
            if product is None:
                failed[pid] = f"Lidl kender ikke varen {pid} her. Søg den frem først."
                continue
            titles[pid] = product.name
            item = existing.get(product.name)
            if item is None and n == 0:
                continue
            writes.append(
                {
                    "id": str(item["id"]) if item else str(uuid.uuid4()),
                    "title": product.name,
                    "isChecked": n == 0,
                    "quantity": max(1, n),
                    "type": 1,  # FreeText
                    "lastUpdate": datetime.now(UTC).isoformat(),
                }
            )
        if writes:
            await self._list_call(
                "PATCH",
                f"{LISTS}/{list_id}",
                body={"list": {"name": LIST_NAME}, "items": writes},
            )
        applied: dict[str, int] = {}
        by_title = {str(item.get("title") or ""): item for item in await self._items(list_id)}
        for pid, title in titles.items():
            item = by_title.get(title)
            if item is None or item.get("isChecked") is True:
                applied[pid] = 0
            else:
                try:
                    applied[pid] = int(item.get("quantity") or 0)
                except (TypeError, ValueError):
                    applied[pid] = 0
        return applied

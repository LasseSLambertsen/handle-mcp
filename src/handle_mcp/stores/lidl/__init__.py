"""Lidl: search and offers from lidl.dk's public pages, receipts from Lidl Plus.

Phase 1 (docs/adr/0028): lidl.dk has no grocery webshop and no documented
search API (the shop's own /q/api/search answers 401 to an honest
User-Agent, and handle-mcp does not dress up as the app, ADR 0021). The
public search page is server-rendered, though: every product tile carries
its product JSON in a data-grid-data attribute, with price, unit price,
packaging, Lidl Plus price and offer dates. That page is what search and
offers read — one request, no login, no polling.

The limits are honest ones: only the first rendered page (up to 48 tiles),
only the assortment lidl.dk publishes (weekly offers and selected permanent
lines, not the whole shelf), and national prices. The human's store is
Aabybro (Vestergade 2), a small store that does not carry every line, so a
product here is not a promise it is on that shelf. The cart is the Lidl
Plus shopping list (phase 3, shopping_list.py). Receipts are phase 2
(auth.py, receipts.py).
"""

from __future__ import annotations

import asyncio
import html
import json
import re
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

import httpx

from handle_mcp.models import (
    DeliveryInfo,
    DeliverySlot,
    Product,
    ProductNutrition,
    Recipe,
    RecipeDetails,
    StoreTerms,
    picture,
)
from handle_mcp.stores import StoreError
from handle_mcp.stores._http import request
from handle_mcp.stores.lidl.auth import LidlAuthMixin
from handle_mcp.stores.lidl.receipts import LidlReceiptsMixin
from handle_mcp.stores.lidl.shopping_list import LidlListMixin

SEARCH_PAGE = "https://www.lidl.dk/q/search"
STORE_NAME = "Lidl Aabybro (Vestergade 2)"
NOTE = (
    "Lidl har ingen hjemlevering: kurven er din indkøbsliste i Lidl Plus-appen, "
    "og du handler og betaler selv i "
    "butikken (Aabybro, Vestergade 2). Priserne er lidl.dk's nationale priser for "
    "ugens tilbud og udvalgte faste varer, ikke hele sortimentet, og Aabybro er en "
    "lille butik, som ikke fører alle varer."
)
TZ = ZoneInfo("Europe/Copenhagen")

# list_offers categories mapped to words in Lidl's own category path.
CATEGORY_WORDS: dict[str, tuple[str, ...]] = {
    "frugt og grønt": ("frugt", "grøntsag", "grønt"),
    "kød og fisk": ("kød", "fisk", "fjerkræ"),
    "mejeri og æg": ("mejeri", "ost", "mælk", "æg", "yoghurt"),
    "pålæg": ("pålæg",),
    "brød og kager": ("bageri", "brød", "kage"),
    "kolonial": ("müsli", "pasta", "ris", "konserves", "madlavning", "smørbare"),
    "frost": ("frost", "is og desserter"),
    "drikkevarer": ("drikke", "kaffe", "te ", "juice", "øl", "vin"),
    "slik og snacks": ("slik", "snack", "chokolade"),
    "husholdning": ("husholdning", "rengøring", "papir"),
    "pleje": ("pleje", "kosmetik", "hygiejne"),
    "baby": ("baby", "babymad"),
}


def _kr(value: Any) -> Decimal | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
        return None
    return Decimal(str(value)).quantize(Decimal("0.01"))


def _unit_price(price: dict) -> tuple[Decimal | None, str | None]:
    """(unit price, unit) from Lidl's own text: "Pr. kg 50,00", "Pr. l 10,00"."""
    text = str((price.get("basePrice") or {}).get("text") or "")
    match = re.search(r"Pr\.\s*(kg|l|stk\.?)\s*([\d.]+,\d{2})", text)
    if not match:
        return None, None
    try:
        amount = Decimal(match.group(2).replace(".", "").replace(",", "."))
    except InvalidOperation:
        return None, None
    return amount, match.group(1).rstrip(".")


def _offer_until(data: dict, price: dict) -> date | None:
    end = price.get("endDate") or price.get("endDateExclusive")
    if isinstance(end, str) and end:
        try:
            return datetime.fromisoformat(end).astimezone(TZ).date()
        except ValueError:
            pass
    stamp = data.get("storeEndDate")
    if isinstance(stamp, (int, float)) and stamp > 0:
        return datetime.fromtimestamp(stamp, UTC).astimezone(TZ).date()
    return None


def _price_block(data: dict) -> tuple[dict, bool]:
    """The price to show, and whether it is a Lidl Plus price. The human has
    Lidl Plus, so a Plus price wins; its old price is the before price."""
    plus = data.get("lidlPlus")
    if isinstance(plus, list) and plus and isinstance(plus[0], dict):
        block = plus[0].get("price")
        if isinstance(block, dict) and _kr(block.get("price")) is not None:
            regions = data.get("regionsPrices") or {}
            for region in regions.values() if isinstance(regions, dict) else []:
                current = (region or {}).get("currentLidlPlusPrice") or {}
                detailed = current.get("price") if isinstance(current, dict) else None
                if isinstance(detailed, dict) and detailed.get("oldPrice"):
                    return detailed, True
            return block, True
    price = data.get("price")
    return (price if isinstance(price, dict) else {}), False


def product(data: dict) -> Product | None:
    """One product from a lidl.dk tile. None when it has no price."""
    if not isinstance(data, dict) or not data.get("productId"):
        return None
    price, is_plus = _price_block(data)
    amount = _kr(price.get("price"))
    if amount is None:
        return None
    before = _kr(price.get("oldPrice"))
    if before is not None and before <= amount:
        before = None
    discount = price.get("discount") or {}
    on_offer = bool(is_plus or before is not None or discount.get("showDiscount"))
    unit_price, unit = _unit_price(price)
    keyfacts = data.get("keyfacts") or {}
    category = str(keyfacts.get("wonCategoryPrimary") or "").strip() or None
    if category and "/" in category:  # drop Lidl's internal top levels
        category = " > ".join(category.split("/")[2:]) or category
    brand = (data.get("brand") or {}).get("name")
    return Product(
        store="lidl",
        id=str(data["productId"]),
        name=str(data.get("fullTitle") or data.get("title") or ""),
        price=amount,
        brand=str(brand).strip() if brand else None,
        size=str((price.get("packaging") or {}).get("text") or "").strip() or None,
        unit_price=unit_price,
        unit=unit,
        on_offer=on_offer,
        offer_text="Med Lidl Plus" if is_plus else None,
        before_price=before,
        offer_until=_offer_until(data, price) if on_offer else None,
        available=data.get("preventSelling") is not True,
        category=category,
        campaign="Lidl Plus" if is_plus else None,
        image=picture(data.get("image")),
    )


def parse_page(page: str) -> list[Product]:
    """Products from the server-rendered search page's tile JSON."""
    products = []
    seen: set[str] = set()
    for raw in re.findall(r'data-grid-data="([^"]*)"', page):
        try:
            data = json.loads(html.unescape(raw))
        except ValueError:
            continue
        item = product(data)
        if item and item.id not in seen:
            seen.add(item.id)
            products.append(item)
    return products


class LidlStore(LidlAuthMixin, LidlReceiptsMixin, LidlListMixin):
    name = "lidl"
    cart_page = "https://www.lidl.dk/"  # the list lives in the app; the store page is the link

    def __init__(self, client: httpx.AsyncClient | None = None) -> None:
        self._client = client or httpx.AsyncClient(timeout=20)
        self._session: dict[str, str] | None = None
        self._email = ""
        self._auth_lock = asyncio.Lock()
        self._write_lock = asyncio.Lock()
        self._known: dict[str, Product] = {}

    async def _page(self, query: str) -> list[Product]:
        url = f"{SEARCH_PAGE}?{urlencode({'q': query})}"
        resp = await request(self._client, "GET", url, "Lidl")
        if resp.status_code != 200:
            raise StoreError(f"Lidl-søgning fejlede ({resp.status_code}). Prøv igen senere.")
        products = parse_page(resp.text)
        if not products and "data-grid-data" in resp.text:
            raise StoreError("Lidl-søgning har ændret format. handle-mcp skal opdateres.")
        return products

    async def search(self, query: str, limit: int = 10) -> list[Product]:
        found = (await self._page(query))[:limit]
        self._known.update({p.id: p for p in found})
        return found

    async def offers(
        self, limit: int = 25, category: str | None = None, offset: int = 0
    ) -> list[Product]:
        # One rendered page of the published assortment, offers only. This is
        # a first look, not the whole leaflet; docs/tools.md says so.
        offers = [p for p in await self._page("") if p.on_offer]
        if category:
            words = CATEGORY_WORDS.get(category, ())
            offers = [
                p for p in offers if p.category and any(w in p.category.lower() for w in words)
            ]
        page = offers[offset : offset + limit]
        self._known.update({p.id: p for p in page})
        return page

    async def terms(self) -> StoreTerms:
        return StoreTerms(
            store=self.name,
            home_delivery=False,
            delivery_fee=None,
            delivery_mode="pickup",
            pickup_store=STORE_NAME,
        )

    async def delivery_info(self) -> DeliveryInfo:
        return DeliveryInfo(
            store=self.name, note=NOTE, delivery_mode="pickup", pickup_store=STORE_NAME
        )

    async def delivery_slots(self, days: int = 7) -> list[DeliverySlot]:
        raise NotImplementedError

    async def recipes(self, query: str, limit: int = 5) -> list[Recipe]:
        raise NotImplementedError

    async def recipe(self, recipe_id: str, persons: int | None = None) -> RecipeDetails:
        raise NotImplementedError

    async def featured_recipes(self, limit: int = 20) -> list[Recipe]:
        raise NotImplementedError

    async def recipes_by_tag(
        self, tags: list[str], category: str | None = None, limit: int = 20, offset: int = 0
    ) -> list[Recipe]:
        raise NotImplementedError

    async def recipe_ingredients(self, recipe_id: str) -> list[str]:
        raise NotImplementedError

    async def nutrition(self, product_ids: list[str]) -> list[ProductNutrition]:
        raise NotImplementedError

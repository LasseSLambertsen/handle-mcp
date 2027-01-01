"""Lidl phase 1 (search/offers from lidl.dk) and phase 2 prep (PKCE + receipts).

No network: the search page is a trimmed real capture, the tickets API is
mocked. No login is performed and no password exists anywhere here.
"""

from __future__ import annotations

import asyncio
import json
from decimal import Decimal
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import httpx
import pytest

from handle_mcp import cli
from handle_mcp.stores import STORES, StoreError
from handle_mcp.stores.lidl import LidlStore, parse_page
from handle_mcp.stores.lidl.auth import (
    _handler_source,
    code_from_callback,
    login_url,
    register_scheme_handler,
    wait_for_callback,
)

FIXTURE = Path(__file__).parent / "fixtures" / "lidl" / "search-maelk.html"


def run(coro):
    return asyncio.run(coro)


def test_lidl_is_registered():
    assert STORES["lidl"] is LidlStore


def test_parse_real_search_page():
    products = parse_page(FIXTURE.read_text(encoding="utf-8"))
    assert len(products) == 3
    milk = products[0]
    assert milk.store == "lidl"
    assert milk.id == "11006571"
    assert milk.name == "MILBONA Langtidsholdbar mælk"
    assert milk.brand == "MILBONA"
    assert milk.price == Decimal("10.00")  # the Lidl Plus price
    assert milk.before_price == Decimal("11.95")
    assert milk.on_offer is True
    assert milk.offer_text == "Med Lidl Plus"
    assert milk.size == "1 l"
    assert milk.unit_price == Decimal("10.00")
    assert milk.unit == "l"
    assert milk.offer_until is not None and milk.offer_until.isoformat() == "2027-01-09"
    assert milk.category and "Mælk og fløde" in milk.category
    oat = products[2]
    assert oat.price == Decimal("10.00")
    assert oat.on_offer is False
    assert oat.before_price is None


def test_search_and_offers_use_one_public_page():
    page = FIXTURE.read_text(encoding="utf-8")
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        assert "handle-mcp" in request.headers["user-agent"]  # honest name, ADR 0021
        return httpx.Response(200, text=page)

    store = LidlStore(httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    assert len(run(store.search("mælk", limit=2))) == 2
    offers = run(store.offers(limit=25))
    assert [p.id for p in offers] == ["11006571", "11006572"]  # Plus offers only
    assert run(store.offers(limit=25, category="mejeri og æg")) == offers
    assert run(store.offers(limit=25, category="baby")) == []
    assert seen[0].startswith("https://www.lidl.dk/q/search?q=")
    assert len(seen) == 4  # one request per call, no polling


def test_terms_and_delivery_info_name_aabybro():
    store = LidlStore(
        httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200)))
    )
    terms = run(store.terms())
    assert terms.home_delivery is False
    assert terms.pickup_store and "Aabybro" in terms.pickup_store
    info = run(store.delivery_info())
    assert info.note and "Vestergade 2" in info.note
    with pytest.raises(NotImplementedError):
        run(store.delivery_slots())


def test_login_url_is_pkce_for_denmark():
    url = login_url("verifier", "state", "nonce")
    query = parse_qs(urlparse(url).query)
    assert url.startswith("https://accounts.lidl.com/connect/authorize?")
    assert query["client_id"] == ["LidlPlusNativeClient"]
    assert query["redirect_uri"] == ["com.lidlplus.app://callback"]
    assert query["code_challenge_method"] == ["S256"]
    assert query["Country"] == ["DK"]
    assert query["language"] == ["da"]
    assert "scope=openid%20profile" in url
    assert "offline_access" in query["scope"][0]
    assert "verifier" not in url  # only the challenge leaves this machine


def test_code_from_callback():
    assert code_from_callback("com.lidlplus.app://callback?code=abc&state=x") == "abc"
    assert code_from_callback("code=abc") == "abc"
    assert code_from_callback("abc") == "abc"
    with pytest.raises(StoreError):
        code_from_callback("https://www.lidl.dk/")


def test_cli_refuses_password_login_for_lidl(capsys):
    assert cli.run(["login", "lidl", "--from-env"]) == 2
    assert "login lidl --app" in capsys.readouterr().err


def _tickets_store(handler) -> LidlStore:
    store = LidlStore(httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    store._email = "Lidl Plus"
    store._session = {"access_token": "a", "refresh_token": "r", "country": "DK"}
    return store


def test_receipts_list_and_detail():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["authorization"] == "Bearer a"
        assert request.headers["app"] == "com.lidl.eci.lidl.plus"
        if request.url.path == "/api/v2/DK/tickets":
            return httpx.Response(
                200,
                json={
                    "tickets": [
                        {
                            "id": "t1",
                            "date": "2026-12-30T10:15:00+01:00",
                            "totalAmount": "39,99",
                            "storeName": "Lidl Aabybro",
                        }
                    ]
                },
            )
        assert request.url.path == "/api/v3/DK/tickets/t1"
        return httpx.Response(
            200,
            json={
                "id": "t1",
                "date": "2026-12-30T10:15:00+01:00",
                "totalAmount": "39,99",
                "itemsLine": [
                    {
                        "articleNumber": "0080000",
                        "description": "Bananer",
                        "quantity": "0,792",
                        "amount": "1,10",
                    },
                    {
                        "articleNumber": "11006571",
                        "description": "Langtidsholdbar mælk",
                        "quantity": 2,
                        "amount": "23,90",
                        "discounts": [{"amount": "-3,90"}],
                    },
                ],
            },
        )

    store = _tickets_store(handler)
    orders = run(store.orders(limit=10))
    assert len(orders) == 1
    assert orders[0].total == Decimal("39.99")
    assert orders[0].status == "Lidl Aabybro"
    order = run(store.order("t1"))
    assert [line.name for line in order.lines] == ["Bananer", "Langtidsholdbar mælk"]
    assert order.lines[0].quantity == 1  # weighed: one pack, never 0
    assert order.lines[1].line_total == Decimal("20.00")  # discount taken off


def test_receipts_html_shape():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "id": "t2",
                "totalAmount": "2,78",
                "htmlPrintedReceipt": (
                    '<span id="purchase_list_line_2" class="article" data-art-id="0080000" '
                    'data-art-quantity="2" data-unit-price="1,39" '
                    'data-art-description="Bananen">Bananen 2,78</span>'
                ),
            },
        )

    order = run(_tickets_store(handler).order("t2"))
    assert order.lines[0].name == "Bananen"
    assert order.lines[0].quantity == 2
    assert order.lines[0].line_total == Decimal("2.78")


def test_refresh_rotates_and_saves(monkeypatch):
    saved = {}
    monkeypatch.setattr(
        "handle_mcp.stores.lidl.auth.save_session",
        lambda store, email, session, env=True: saved.update(session),
    )
    monkeypatch.setattr(
        "handle_mcp.stores.lidl.auth.load_login",
        lambda store, env=True: (_ for _ in ()).throw(StoreError("none")),
    )
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        if request.url.path == "/connect/token":
            body = parse_qs(request.content.decode())
            assert body["grant_type"] == ["refresh_token"]
            assert body["refresh_token"] == ["r"]
            return httpx.Response(
                200, json={"access_token": "a2", "refresh_token": "r2", "id_token": "i2"}
            )
        if request.headers["authorization"] == "Bearer a":
            return httpx.Response(401, json={})
        return httpx.Response(200, json={"tickets": []})

    store = _tickets_store(handler)
    assert run(store.orders(limit=1)) == []
    assert store.session()["refresh_token"] == "r2"
    assert saved["refresh_token"] == "r2"  # rotated token saved at once
    assert calls.count("/connect/token") == 1  # never retried


def test_no_password_anywhere_in_lidl_store():
    folder = Path(__file__).parent.parent / "src" / "handle_mcp" / "stores" / "lidl"
    for path in folder.glob("*.py"):
        text = path.read_text(encoding="utf-8").lower()
        assert "getpass" not in text
        assert "handle_lidl_password" not in text
    assert json.dumps({"ok": True})


def test_scheme_handler_drops_callback_locally(tmp_path):
    callback = tmp_path / "callback.txt"
    handler = tmp_path / "handler.py"
    handler.write_text(_handler_source(callback), encoding="utf-8")
    import subprocess
    import sys
    subprocess.run([sys.executable, str(handler),
                    "com.lidlplus.app://callback?code=abc&state=xyz"], check=True)
    assert callback.read_text(encoding="utf-8").endswith("code=abc&state=xyz")
    assert wait_for_callback("xyz", home=tmp_path, timeout=5).endswith("state=xyz")
    assert not callback.exists()  # consumed and deleted


def test_wait_for_callback_ignores_wrong_state(tmp_path):
    (tmp_path / "callback.txt").write_text(
        "com.lidlplus.app://callback?code=evil&state=other", encoding="utf-8")
    with pytest.raises(StoreError):
        wait_for_callback("mine", home=tmp_path, timeout=1)


def test_handler_can_be_disabled(monkeypatch, tmp_path):
    monkeypatch.setenv("HANDLE_MCP_LIDL_NO_HANDLER", "1")
    assert register_scheme_handler(home=tmp_path) is None


def test_cart_is_the_lidl_plus_list():
    import json as _json

    items = [
        {"id": "i1", "title": "MILBONA Langtidsholdbar mælk", "quantity": 2, "isChecked": False},
        {"id": "i2", "title": "Købt vare", "quantity": 1, "isChecked": True},
    ]
    written = {}

    def handler(request):
        url = str(request.url)
        if url.endswith("/api/v4/lists?country=DK") or "/api/v4/lists?" in url:
            return httpx.Response(200, json={"lists": [{"id": "L1", "type": "Standard"}]})
        if url.endswith("/items?country=DK"):
            return httpx.Response(200, json={"items": items})
        if request.method == "PATCH":
            written.update(_json.loads(request.content))
            items[0]["quantity"] = written["items"][0]["quantity"]
            return httpx.Response(200, json={"items": items})
        if "lidl.dk/q/search" in url:
            return httpx.Response(200, text=FIXTURE.read_text(encoding="utf-8"))
        return httpx.Response(404)

    store = LidlStore(httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    store._session = {"access_token": "x"}
    cart = run(store.get_cart())
    assert [line.name for line in cart.lines] == ["MILBONA Langtidsholdbar mælk"]
    assert cart.lines[0].quantity == 2
    product = run(store.search("mælk"))[0]
    result = run(store.set_quantities({product.id: 3}))[0]
    assert result.ok and result.applied == 3
    assert written["items"][0]["type"] == 1 and written["items"][0]["lastUpdate"]

"""`handle-mcp keepalive`: app logins renew before they end, not only on use."""

import asyncio
import time

from handle_mcp import cli
from handle_mcp import stores as registry
from handle_mcp.stores.lidl import LidlStore
from handle_mcp.stores.netto import NettoStore


def _due_store(cls, access_exp):
    store = cls()
    store._session = {"access_token": "a", "refresh_token": "r", "access_exp": str(access_exp)}
    calls = []

    async def refresh(used=None):
        calls.append(used)

    store._refresh = refresh
    return store, calls


def test_netto_and_lidl_keepalive_only_when_due():
    for cls in (NettoStore, LidlStore):
        fresh, calls = _due_store(cls, int(time.time()) + 3600)
        assert asyncio.run(fresh.keepalive()) is False
        assert calls == []  # not due: no call, no burned refresh token
        due, calls = _due_store(cls, int(time.time()) + 60)
        assert asyncio.run(due.keepalive()) is True
        assert calls == [None]
        unknown, calls = _due_store(cls, 0)  # no expiry saved: renew once, learn it
        assert asyncio.run(unknown.keepalive()) is True
        assert calls == [None]


def test_keepalive_cli_skips_missing_and_reports(monkeypatch, capsys):
    results = {"rema1000": True, "netto": False, "lidl": None}

    def fake(name):
        class Fake:
            async def keepalive(self):
                return results[name]

        return Fake

    monkeypatch.setattr(registry, "STORES", {name: fake(name) for name in results})
    assert cli.run(["keepalive"]) == 0  # missing login is fine for a timer
    err = capsys.readouterr().err
    assert "rema1000: login fornyet" in err
    assert "netto: login er stadig frisk" in err
    assert "lidl: intet gemt login" in err
    assert cli.run(["keepalive", "lidl"]) == 1  # named store: missing is an error
    assert cli.run(["keepalive", "nemlig"]) == 2

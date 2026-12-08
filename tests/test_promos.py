"""The promo lane: limited-time free models published in the live catalog,
listed and routed only while their window is open (minus a safety margin),
gone everywhere at once when it closes."""

from __future__ import annotations

import json
import time

import pytest
from fastapi.testclient import TestClient

from freeride.core import remote_catalog as rc
from freeride.core.model_router import PRESET_PROMO, preset_from_model_id, promo_only
from freeride.core.smart_routing import PROMO_BONUS, score_model
from tests.test_failover_candidates import _Stub

HOUR = 3600
DAY = 24 * HOUR


def _iso(ts: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))


def _doc(**providers):
    return {"schema": 1, "generated_at": _iso(time.time()), "generated_by": "test", "providers": providers}


@pytest.fixture
def catalog_file(tmp_path, monkeypatch):
    path = tmp_path / "remote_catalog.json"
    monkeypatch.setattr(rc, "LOCAL_PATH", path)
    monkeypatch.delenv("FREERIDE_REMOTE_CATALOG", raising=False)

    def write(doc):
        path.write_text(json.dumps({"catalog": doc, "fetched_at": time.time()}))

    return write


class TestActivePromos:
    def test_open_window_is_listed_with_margin_applied(self):
        now = 1_800_000_000
        doc = _doc(groq={"promos": [
            {"model": "new-70b", "free_until": _iso(now + 3 * DAY), "note": "launch"},
            {"model": "closing-soon", "free_until": _iso(now + 6 * HOUR)},   # inside the 12 h margin
            {"model": "expired", "free_until": _iso(now - HOUR)},
        ]})
        out = rc.active_promos(doc, now=now)
        assert [r["model"] for r in out["groq"]] == ["new-70b"]
        assert out["groq"][0]["note"] == "launch" and out["groq"][0]["tools"] is True

    def test_malformed_rows_are_ignored_not_fatal(self):
        doc = _doc(groq={"promos": [{"model": "x"}, {"free_until": "2099-01-01T00:00:00Z"}, "junk", None]})
        assert rc.active_promos(doc, now=0) == {}

    def test_margin_constant_is_twelve_hours(self):
        assert rc.PROMO_SAFETY_MARGIN_SEC == 12 * HOUR


class TestPromosFile:
    def test_round_trip_and_expired_rows_dropped_at_build(self, tmp_path):
        now = 1_800_000_000
        p = tmp_path / "promos.json"
        p.write_text(json.dumps({"groq": [
            {"model": "new-70b", "free_until": _iso(now + 2 * DAY), "note": "n", "source": "https://x", "context_length": 65536},
            {"model": "old", "free_until": _iso(now - DAY)},
        ]}))
        promos = rc.load_promos_file(p)
        art = rc.build_artifact({}, {}, generated_by="t", promos=promos, now=now)
        rows = art["providers"]["groq"]["promos"]
        assert [r["model"] for r in rows] == ["new-70b"]
        assert rows[0] == {"model": "new-70b", "free_until": _iso(now + 2 * DAY), "note": "n", "source": "https://x", "tools": True, "context_length": 65536}
        assert "free_until_ts" not in rows[0]

    def test_bad_row_refuses_to_load(self, tmp_path):
        p = tmp_path / "promos.json"
        p.write_text(json.dumps({"groq": [{"model": "x", "free_until": "next tuesday"}]}))
        with pytest.raises(ValueError):
            rc.load_promos_file(p)

    def test_empty_file_builds_no_promos(self, tmp_path):
        p = tmp_path / "promos.json"
        p.write_text("{}")
        art = rc.build_artifact({}, {}, generated_by="t", promos=rc.load_promos_file(p))
        assert art["providers"] == {}


class TestPreset:
    def test_promo_is_a_known_preset(self):
        assert preset_from_model_id("freeride/promo") == PRESET_PROMO

    def test_filter_puts_promos_first_but_keeps_fallbacks(self, monkeypatch):
        from freeride.core.auto_model import resolve_auto_candidates

        monkeypatch.setattr("freeride.core.auto_model._provider_keys", lambda n: ["k"])
        monkeypatch.setattr("freeride.core.auto_model.KeyCooldown.shared", lambda *a, **k: type("C", (), {"available_keys": lambda self, p, keys: list(keys)})())
        groq, nim = _Stub("groq"), _Stub("nvidia_nim")
        catalog = [
            {"id": "groq-best", "available_providers": ["groq"], "provider_ids": {"groq": "groq-best"}},
            {"id": "nim-best", "available_providers": ["nvidia_nim"], "provider_ids": {"nvidia_nim": "nim-best"}},
            {"id": "promo-x", "available_providers": ["groq"], "provider_ids": {"groq": "promo-x"}, "promo": {"free_until": "2099-01-01T00:00:00Z"}},
        ]
        cands = resolve_auto_candidates([groq, nim], catalog, leaderboard={}, health_cache={}, entry_filter=promo_only)
        assert cands[0] == ("promo-x", "groq")
        assert ("nim-best", "nvidia_nim") in cands and ("groq-best", "groq") in cands

    def test_filtered_rows_outrank_a_far_more_popular_model(self, monkeypatch):
        # Popularity can dwarf the promo bonus; the filter must still win.
        from freeride.core.auto_model import resolve_auto_candidates

        monkeypatch.setattr("freeride.core.auto_model._provider_keys", lambda n: ["k"])
        monkeypatch.setattr("freeride.core.auto_model.KeyCooldown.shared", lambda *a, **k: type("C", (), {"available_keys": lambda self, p, keys: list(keys)})())
        groq, nim = _Stub("groq"), _Stub("nvidia_nim")
        catalog = [
            {"id": "famous", "available_providers": ["groq", "nvidia_nim"], "provider_ids": {"groq": "famous", "nvidia_nim": "famous"}},
            {"id": "promo-x", "available_providers": ["nvidia_nim"], "provider_ids": {"nvidia_nim": "promo-x"}, "promo": {"free_until": "2099-01-01T00:00:00Z"}},
        ]
        cands = resolve_auto_candidates([groq, nim], catalog, leaderboard={"famous": 10**9}, health_cache={}, entry_filter=promo_only)
        assert cands[0] == ("promo-x", "nvidia_nim")
        assert ("famous", "groq") in cands

    def test_filter_and_score_bonus(self):
        plain = {"id": "a", "available_providers": ["groq"]}
        promo = {"id": "b", "available_providers": ["groq"], "promo": {"free_until": "2099-01-01T00:00:00Z"}}
        assert promo_only(promo) and not promo_only(plain)
        assert score_model(promo, ["groq"], {}) - score_model(plain, ["groq"], {}) == PROMO_BONUS


class TestRoute:
    def _client(self, monkeypatch, providers):
        from freeride.core.health import ProviderHealth
        from freeride.server.app import create_app

        monkeypatch.setenv("FREERIDE_EVENTS", "0")
        monkeypatch.setattr("freeride.core.provider_env.all_keys_for", lambda name: ["k"])
        monkeypatch.setattr("freeride.core.failover.all_keys_for", lambda name: ["k"])
        monkeypatch.setattr("freeride.server.routes.models.all_keys_for", lambda name: ["k"])
        monkeypatch.setattr("freeride.core.auto_model._provider_keys", lambda name: ["k"])
        monkeypatch.setattr("freeride.core.cooldown.KeyCooldown.available_keys", lambda self, n, keys: list(keys))
        monkeypatch.setattr("freeride.core.auto_model.fetch_leaderboard", lambda: {})
        monkeypatch.setattr("freeride.core.model_health.load_cache", lambda: {})
        ProviderHealth.reset()
        from freeride.server.routes.models import invalidate_catalog

        invalidate_catalog()
        return TestClient(create_app(providers=providers))

    def test_promo_model_appears_in_models_and_routes_for_the_preset(self, monkeypatch, catalog_file):
        catalog_file(_doc(groq={"promos": [{"model": "launch-week-70b", "free_until": _iso(time.time() + 3 * DAY), "note": "free this week"}]}))
        groq = _Stub("groq")
        client = self._client(monkeypatch, [groq])
        listed = {m["id"]: m for m in client.get("/v1/models").json()["data"]}
        assert "launch-week-70b" in listed
        assert listed["launch-week-70b"]["promo"]["note"] == "free this week"
        assert "promo" not in listed[next(i for i in listed if i != "launch-week-70b")]
        r = client.post("/v1/chat/completions", json={"model": "freeride/promo", "messages": [{"role": "user", "content": "hi"}]})
        assert r.status_code == 200, r.text
        assert r.json()["model"] == "launch-week-70b"
        assert groq.seen == ["launch-week-70b"]

    def test_promo_on_a_later_provider_still_goes_first(self, monkeypatch, catalog_file):
        # The promo sits on the second provider in health order; the chat
        # route must not re-sort it behind the first provider's models.
        catalog_file(_doc(nvidia_nim={"promos": [{"model": "nim-launch", "free_until": _iso(time.time() + 3 * DAY)}]}))
        openrouter, nim = _Stub("openrouter"), _Stub("nvidia_nim")
        client = self._client(monkeypatch, [openrouter, nim])
        r = client.post("/v1/chat/completions", json={"model": "freeride/promo", "messages": [{"role": "user", "content": "hi"}]})
        assert r.status_code == 200, r.text
        assert r.json()["_freeride_provider"] == "nvidia_nim" and r.json()["model"] == "nim-launch"
        assert openrouter.seen == []

    def test_expired_promo_is_absent_and_preset_falls_back(self, monkeypatch, catalog_file):
        catalog_file(_doc(groq={"promos": [{"model": "gone", "free_until": _iso(time.time() + 6 * HOUR)}]}))
        groq = _Stub("groq")
        client = self._client(monkeypatch, [groq])
        ids = [m["id"] for m in client.get("/v1/models").json()["data"]]
        assert "gone" not in ids
        r = client.post("/v1/chat/completions", json={"model": "freeride/promo", "messages": [{"role": "user", "content": "hi"}]})
        assert r.status_code == 200, r.text  # nothing promo today → normal ranking, never a 503
        assert groq.seen and groq.seen[0] != "gone"

    def test_auto_prefers_a_promo_over_an_otherwise_equal_model(self, monkeypatch, catalog_file):
        catalog_file(_doc(groq={"promos": [{"model": "promo-model", "free_until": _iso(time.time() + 3 * DAY)}]}))
        groq = _Stub("groq")
        client = self._client(monkeypatch, [groq])
        r = client.post("/v1/chat/completions", json={"model": "auto", "messages": [{"role": "user", "content": "hi"}]})
        assert r.status_code == 200, r.text
        assert r.json()["model"] == "promo-model"


class TestCatalogStatus:
    def test_status_lists_open_promos(self, monkeypatch, catalog_file, capsys):
        from types import SimpleNamespace

        from freeride.cli.cmd_catalog import cmd_catalog

        catalog_file(_doc(groq={"promos": [{"model": "new-70b", "free_until": _iso(time.time() + 3 * DAY), "note": "launch"}]}))
        assert cmd_catalog(SimpleNamespace(action="status")) == 0
        out = capsys.readouterr().out
        assert "promos" in out and "groq/new-70b" in out and "launch" in out

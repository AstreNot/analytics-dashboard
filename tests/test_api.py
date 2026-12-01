"""Capabilities 14-16 and the API surface: meta, refresh, cache, issues, reconciliation, page."""
import json
import re

import pytest
from fastapi.testclient import TestClient

import app as appmod
import model
import queries as q
from conftest import read_csv

client = TestClient(appmod.app)
ENDPOINTS = ["/api/meta", "/api/overview", "/api/channels", "/api/customers", "/api/areas", "/api/coverage",
             "/api/products", "/api/products/by-customer?customer=Retailer A", "/api/program/stores", "/api/program/daily",
             "/api/stores?q=north", "/api/stores/counts", "/api/sources", "/api/issues", "/api/status"]


def no_nan(text):
    json.loads(text, parse_constant=lambda c: pytest.fail(f"non-finite number {c}"))


@pytest.mark.parametrize("url", ENDPOINTS)
def test_every_endpoint_returns_clean_json(url):
    r = client.get(url)
    assert r.status_code == 200
    no_nan(r.text)


def test_meta_lists_filter_options():
    m = client.get("/api/meta").json()
    assert len(m["channels"]) == 4 and len(m["brands"]) == 3 and len(m["areas"]) == 4 and m["periods"] == ["ytd", "month", "mtd"]


def test_switches_change_results_through_the_api():
    base = client.get("/api/channels").json()
    no_direct = client.get("/api/channels?include_direct=false").json()
    assert len(no_direct) == len(base) - 1
    assert client.get("/api/channels?brand=Alpha").json() != base
    assert client.get("/api/channels?brand=Nope").status_code == 422
    assert client.get("/api/channels?period=week").status_code == 422


@pytest.mark.parametrize("channel", ["Modern Trade", "E-commerce", "Pharmacy", "Direct to Consumer"])
def test_each_channel_reconciles_with_reference_totals(channel):
    ref = float({r["channel"]: r["sell_out"] for r in read_csv("reference_totals.csv")}[channel])
    got = {r["key"]: r["sell_out"] for r in client.get("/api/channels").json()}[channel]
    assert abs(got - ref) / ref <= 0.001


def test_reconciliation_guard_passes_and_fails():
    rows = client.get("/api/channels").json()
    ref = appmod.load_reference()
    model.reconcile(rows, ref)
    with pytest.raises(ValueError):
        model.reconcile([dict(r, sell_out=r["sell_out"] * 1.05) for r in rows], ref)
    assert client.get("/api/status").json()["reconciled"] is True


def test_cache_never_shares_entries_between_parameter_sets():
    appmod._cache.clear()
    a = client.get("/api/channels").json()
    b = client.get("/api/channels?include_aggregator=false").json()
    c = client.get("/api/channels?include_aggregator=false&area=East").json()
    keys = [k for k in appmod._cache if k[0] == "channels"]
    assert len(keys) == 3 and a != b != c
    assert client.get("/api/channels").json() == a  # a repeat hits the entry made for exactly those parameters
    assert len(q.Params().key()) == len(q.Params.__dataclass_fields__)  # every field is part of the key
    assert q.Params(brand="Alpha").key() != q.Params(brand="Beta").key() != q.Params(period="mtd").key()


def test_cache_entries_expire(monkeypatch):
    appmod._cache.clear()
    client.get("/api/sources")
    first = appmod._cache[("sources",)][0]
    monkeypatch.setattr(appmod, "TTL_SECONDS", -1)
    client.get("/api/sources")
    assert appmod._cache[("sources",)][0] >= first


def test_refresh_rebuilds_clears_cache_and_returns_row_counts():
    client.get("/api/channels")
    assert appmod._cache
    r = client.post("/api/refresh").json()
    assert r["refreshed"] is True and set(r["rows"]) == set(model.COUNTED) and all(n > 0 for n in r["rows"].values())
    assert appmod._cache == {}
    assert client.get("/api/channels").status_code == 200


def test_known_issues_endpoint_matches_readme():
    issues = client.get("/api/issues").json()
    assert len(issues) >= 5
    readme = (appmod.HERE / "README.md").read_text()
    for i in issues:
        assert i["issue"] in readme, i["id"]
    assert "assumes two period types" not in readme  # the old known issue is retired


def test_page_is_self_contained_and_accessible():
    html = client.get("/").text
    for tab in ("Overview", "Channels", "Customers", "Areas", "Products", "Promotion program", "Stores", "Data sources", "Known issues"):
        assert tab in html
    assert not re.search(r"(src|href)=[\"']https?:", html) and "@import" not in html and "url(http" not in html
    assert "prefers-color-scheme: dark" in html and "viewport" in html and 'role="tablist"' in html
    assert "<th" in html or "th(" in html or "<th>" in html

"""FastAPI routes over model.py and queries.py, with a small TTL cache.  Run: uvicorn app:app --port 8000"""
import csv
import threading
import time
from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException, Query
from fastapi.responses import FileResponse

import model
import queries as q

HERE = Path(__file__).parent
TTL_SECONDS = 300
app = FastAPI(title="Analytics dashboard demo")
_lock = threading.Lock()
_state = {"con": None, "meta": None}
_cache = {}


def con():
    """A cursor on the current model, built on first use.  Cursors are safe across request threads."""
    with _lock:
        if _state["con"] is None:
            _state["con"] = model.build()
            _state["meta"] = q.meta(_state["con"].cursor())
        return _state["con"].cursor()


def cached(name, key, fn):
    """Cache by endpoint and every parameter that changes a result (Params.key() plus extras)."""
    full = (name, *key)
    hit = _cache.get(full)
    if hit and time.monotonic() - hit[0] < TTL_SECONDS:
        return hit[1]
    value = fn(con())
    _cache[full] = (time.monotonic(), value)
    return value


def load_reference():
    with open(model.DATA / "reference_totals.csv", newline="") as f:
        return {r["channel"]: float(r["sell_out"]) for r in csv.DictReader(f)}


def params(period: str = "ytd", include_direct: bool = True, include_aggregator: bool = True,
           brand: str | None = None, area: str | None = None):
    con()  # makes sure the filter options are loaded
    m, brand, area = _state["meta"], brand or None, area or None
    for name, value, allowed in (("period", period, m["periods"]), ("brand", brand, m["brands"] + [None]),
                                 ("area", area, m["areas"] + [None])):
        if value not in allowed:
            raise HTTPException(422, f"unknown {name}: {value}")
    return q.Params(period, include_direct, include_aggregator, brand, area)


@app.get("/api/meta")
def api_meta():
    con()
    return _state["meta"]


@app.get("/api/overview")
def api_overview(p: q.Params = Depends(params)):
    return cached("overview", p.key(), lambda c: q.overview(c, p))


@app.get("/api/channels")
def api_channels(p: q.Params = Depends(params)):
    return cached("channels", p.key(), lambda c: q.breakdown(c, p, "channel"))


@app.get("/api/customers")
def api_customers(p: q.Params = Depends(params)):
    return cached("customers", p.key(), lambda c: {"rows": q.customers(c, p), "transfers": q.transfers(c)})


@app.get("/api/areas")
def api_areas(p: q.Params = Depends(params)):
    return cached("areas", p.key(), lambda c: q.breakdown(c, p, "area"))


@app.get("/api/coverage")
def api_coverage(p: q.Params = Depends(params)):
    return cached("coverage", p.key(), lambda c: q.coverage(c, p))


@app.get("/api/products")
def api_products(category: str | None = None, p: q.Params = Depends(params)):
    return cached("products", (*p.key(), category), lambda c: q.products(c, p, category))


@app.get("/api/products/by-customer")
def api_products_by_customer(customer: str | None = None, category: str | None = None, p: q.Params = Depends(params)):
    return cached("products_by_customer", (*p.key(), category, customer),
                  lambda c: q.products_by_customer(c, p, category, customer))


@app.get("/api/program/stores")
def api_program_stores():
    return cached("program_stores", (), q.program_stores)


@app.get("/api/program/daily")
def api_program_daily(store_id: str | None = None):
    return cached("program_daily", (store_id,), lambda c: q.program_daily(c, store_id))


@app.get("/api/stores")
def api_stores(text: str = Query("", alias="q"), limit: int = 25):
    return cached("stores", (text, limit), lambda c: q.search_stores(c, text, limit))


@app.get("/api/stores/counts")
def api_store_counts():
    return cached("store_counts", (), q.store_counts)


@app.get("/api/sources")
def api_sources():
    return cached("sources", (), q.sources)


@app.get("/api/issues")
def api_issues():
    return q.KNOWN_ISSUES


@app.get("/api/status")
def api_status():
    model.reconcile(q.breakdown(con(), q.Params(), "channel"), load_reference())
    return {"reconciled": True, "channels": len(load_reference())}


@app.post("/api/refresh")
def api_refresh():
    """Read the CSVs again, rebuild the model, clear the cache, and report row counts."""
    fresh = model.build()
    with _lock:
        _state["con"], _state["meta"] = fresh, q.meta(fresh.cursor())
        _cache.clear()
    return {"refreshed": True, "rows": model.row_counts(fresh.cursor())}


@app.get("/")
def index():
    return FileResponse(HERE / "index.html")

"""Capabilities 4-13: transfers, direct channel, aggregator rule, products, coverage, target, program, stores, lineage."""
import shutil
from dataclasses import replace

import pytest

import model
import queries as q
from conftest import read_csv

P = q.Params()


def total(con, p, dim="channel", col="sell_out"):
    return sum(r[col] for r in q.breakdown(con, p, dim))


def sent_by_sender():
    out = {}
    for r in read_csv("transfers.csv"):
        out[r["from_customer"]] = out.get(r["from_customer"], 0) + int(r["value"])
    return out


def test_transfers_are_netted_from_the_sender_only(con):
    gross = dict(con.execute("SELECT customer, SUM(value) FROM so_cm WHERE month <= '2025-11-01' GROUP BY 1").fetchall())
    net = dict(con.execute("SELECT customer, SUM(sell_out) FROM fact GROUP BY 1").fetchall())
    for c, v in sent_by_sender().items():
        assert gross[c] - net[c] == v
    assert gross["Retailer A"] == net["Retailer A"] and gross["Retailer D"] == net["Retailer D"]  # receivers untouched


def test_transfer_split_follows_sender_area_share(con):
    where = "customer = 'Retailer C' AND month = '2025-05-01' AND brand = 'Beta'"
    rows = con.execute(f"SELECT area, value FROM tr_alloc WHERE {where}").fetchall()
    t = con.execute("SELECT SUM(value) FROM raw_transfers WHERE from_customer = 'Retailer C' "
                    "AND month = '2025-05-01' AND brand = 'Beta'").fetchone()[0]
    so = dict(con.execute(f"SELECT area, value FROM so_cm WHERE {where}").fetchall())
    assert sum(v for _, v in rows) == t and len(rows) == len(so) == 2
    for a, v in rows:
        assert abs(v - t * so[a] / sum(so.values())) < 2  # proportional up to the integer remainder


def test_sell_in_is_untouched_by_transfers(con):
    raw = con.execute("SELECT SUM(value) FROM sellin_n WHERE customer = 'Retailer C' AND month <= '2025-11-01'").fetchone()[0]
    assert con.execute("SELECT SUM(sell_in) FROM fact WHERE customer = 'Retailer C'").fetchone()[0] == raw


def test_transfer_guard_passes_on_good_data_and_raises_when_flagged(tmp_path):
    model.check_transfers(int(r["upstream_value"]) for r in read_csv("transfers.csv"))
    with pytest.raises(ValueError, match="netted twice"):
        model.check_transfers([0, 0, 1])
    for f in model.DATA.glob("*.csv"):
        shutil.copy(f, tmp_path / f.name)
    lines = (tmp_path / "transfers.csv").read_text().splitlines()
    lines[1] = lines[1][:-1] + "1"  # set the flag on one row
    (tmp_path / "transfers.csv").write_text("\n".join(lines) + "\n")
    with pytest.raises(ValueError, match="netted twice"):
        model.build(tmp_path)


def test_direct_channel_sell_out_equals_sell_in(con):
    row = next(r for r in q.breakdown(con, P, "channel") if r["key"] == model.DIRECT)
    assert row["sell_out"] == row["sell_in"] and row["coverage"] == 1.0 and row["sell_through"] == 1.0


def test_include_direct_false_removes_it_everywhere_including_target(con):
    p = replace(P, include_direct=False)
    for dim in ("channel", "customer"):
        assert all(r["key"] not in (model.DIRECT, "Web Shop") for r in q.breakdown(con, p, dim))
    direct = next(r for r in q.breakdown(con, P, "channel") if r["key"] == model.DIRECT)
    assert total(con, p) == total(con, P) - direct["sell_out"]
    assert total(con, p, col="target") == total(con, P, col="target") - direct["target"]
    assert total(con, p, dim="area", col="target") == total(con, p, col="target")
    assert all(c["channel"] != model.DIRECT for c in q.coverage(con, p)["customers"])


def test_aggregator_rows_never_count_the_same_sales_twice(con, truth):
    x = con.execute("SELECT SUM(sell_out) FROM fact WHERE customer = 'Marketplace X'").fetchone()[0]
    assert x == sum(v for (c, _), (done, v) in truth.items() if c == "Marketplace X" and done)
    assert con.execute("SELECT DISTINCT src FROM fact WHERE customer = 'Marketplace X'").fetchone() == ("direct",)
    assert con.execute("SELECT DISTINCT src FROM fact WHERE customer = 'Marketplace Y'").fetchone() == ("aggregator",)


def test_include_aggregator_false_excludes_that_source_entirely(con):
    p = replace(P, include_aggregator=False)
    y = next(r for r in q.breakdown(con, P, "customer") if r["key"] == "Marketplace Y")
    rows = {r["key"]: r for r in q.breakdown(con, p, "customer")}
    assert rows["Marketplace Y"]["sell_out"] == 0 and rows["Marketplace Y"]["sellin_covered"] == 0
    assert total(con, P) - total(con, p) == y["sell_out"]
    assert rows["Marketplace X"]["sell_out"] > 0


def test_product_cube_equals_fact_for_complete_months(con):
    fact = {r["key"]: (r["sellin_covered"], r["sell_out"]) for r in q.breakdown(con, P, "channel")}
    cube = {c: (a, b) for c, a, b in
            con.execute("SELECT channel, SUM(sellin_covered), SUM(sellout) FROM product_cube GROUP BY 1").fetchall()}
    assert cube == fact
    last = con.execute("SELECT MAX(month) FROM product_cube WHERE customer = 'Pharmacy Chain P'").fetchone()[0]
    assert last.month == 11  # the partial December is excluded


def test_product_ranking_filters_and_mtd(con):
    rows = q.products(con, P)["rows"]
    assert [r["rank"] for r in rows] == list(range(1, 16)) and rows == sorted(rows, key=lambda r: -r["sellout"])
    alpha = q.products(con, replace(P, brand="Alpha"), category="Beverage")["rows"]
    assert alpha and all(r["brand"] == "Alpha" and r["category"] == "Beverage" for r in alpha)
    east = q.products(con, replace(P, area="East"))["rows"]
    assert sum(r["sellout"] for r in east) < sum(r["sellout"] for r in rows)
    assert q.products(con, replace(P, period="mtd"))["rows"] == []


def test_products_by_customer_is_limited_to_top_customers(con):
    top = q.products_by_customer(con, P)["top_customers"]
    assert len(top) == q.TOP_CUSTOMERS
    empty = q.products_by_customer(con, P, customer="Pharmacy Chain R")
    assert empty["rows"] == [] and "top 5" in empty["message"]
    ok = q.products_by_customer(con, P, customer=top[0])
    assert ok["message"] is None and len(ok["rows"]) == 15


def test_coverage_in_sellout_and_percentages(con):
    cov = q.coverage(con, P)
    by = {c["customer"]: c for c in cov["customers"]}
    assert by["Pharmacy Chain R"]["in_sellout"] is False and by["Pharmacy Chain R"]["ytd_sellin_covered"] == 0
    assert by["Pharmacy Chain R"]["ytd_sell_in"] > 0 and by["Retailer A"]["in_sellout"] is True
    ch = {r["key"]: r for r in cov["by_channel"]}
    assert ch["Pharmacy"]["coverage"] < 1 and ch[model.DIRECT]["coverage"] == 1.0 and ch["Modern Trade"]["coverage"] == 1.0


def test_month_to_date_window_runs_from_first_to_as_of(con):
    d = con.execute("SELECT MIN(period_start), MAX(period_end) FROM so_chosen "
                    "WHERE customer = 'Retailer D' AND month = '2025-12-01'").fetchone()
    assert (d[0].day, d[1].day) == (1, 14)  # weekly buckets 1-7 and 8-14
    mtd = {r["key"]: r["sell_out"] for r in q.breakdown(con, replace(P, period="mtd"), "customer")}
    assert mtd["Retailer D"] > 0 and mtd["Pharmacy Chain P"] > 0
    assert "Retailer A" not in mtd  # A has not reported December


def test_target_pace_and_vs_last_month(con):
    cust = q.breakdown(con, P, "customer")
    assert all(r["target"] is None and r["attainment"] is None for r in cust)  # no customer split
    ch = q.breakdown(con, P, "channel")
    assert all(0.5 < r["attainment"] < 1.5 for r in ch)
    r = q.breakdown(con, replace(P, period="mtd"), "channel")[0]
    assert r["landing"] == round(r["sell_out"] * 31 / 15)
    assert r["landing_attainment"] == round(r["landing"] / r["target"], 4)
    assert all(abs(r["vs_last_month"] - (r["last_month"] / r["prev_month"] - 1)) < 1e-3 for r in ch)


def test_program_stores_and_daily_series(con):
    stores, daily = q.program_stores(con), q.program_daily(con)
    assert len(stores) == 24 and len(daily) == 90 and daily[-1]["date"] == "2025-12-15"
    assert all(s["window_start"] <= s["window_end"] and s["target"] > 0 for s in stores)
    s = stores[0]
    inside = con.execute("SELECT SUM(value) FROM raw_program_daily WHERE store_id = ? AND date BETWEEN ? AND ?",
                         [s["store_id"], s["window_start"], s["window_end"]]).fetchone()[0]
    assert s["sell_out"] == inside
    assert sum(r["sell_out"] for r in q.program_daily(con, s["store_id"])) >= s["sell_out"]


def test_store_counts_are_per_month_and_not_additive(con):
    a = [r["stores"] for r in q.store_counts(con) if r["customer"] == "Retailer A"]
    distinct = con.execute("SELECT COUNT(DISTINCT store_id) FROM raw_store_month WHERE customer = 'Retailer A'").fetchone()[0]
    assert sum(a) > distinct >= max(a)
    assert a[0] < a[-1]  # stores open during the year


def test_store_search(con):
    assert {r["customer"] for r in q.search_stores(con, "RETAILER b", 100)} == {"Retailer B"}
    assert len(q.search_stores(con, "", 5)) == 5 and q.search_stores(con, "no such store") == []
    assert q.search_stores(con, "%") == []  # wildcards are literal text


def test_lineage_rows_and_usage(con):
    src = q.sources(con)
    assert sum(r["row_count"] for r in src) == con.execute("SELECT COUNT(*) FROM raw_sellout").fetchone()[0]
    used = {(r["customer"], r["source"], r["period_type"]): r["used"] for r in src}
    assert used["Retailer C", "direct", "monthly"] is False and used["Retailer C", "direct", "daily"] is True
    assert used["Marketplace X", "aggregator", "daily"] is False and used["Marketplace Y", "aggregator", "daily"] is True
    assert used["Retailer D", "direct", "monthly"] is False  # the tie-break picked daily

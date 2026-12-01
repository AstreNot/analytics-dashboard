"""Capabilities 1-3, 7: dimensions, period types, as-of cut, name hygiene."""
import datetime as dt

import pytest

import model
from conftest import read_csv


def test_dimensions_and_fact_grain(con):
    n = lambda sql: con.execute(sql).fetchone()[0]
    assert n("SELECT COUNT(DISTINCT channel) FROM fact") == 4
    assert n("SELECT COUNT(*) FROM raw_customers") == 10
    assert n("SELECT COUNT(DISTINCT area) FROM fact") == 4
    assert n("SELECT COUNT(DISTINCT brand) FROM fact") == 3
    assert n("SELECT COUNT(*) FROM raw_products") == 15
    dup = n("SELECT COUNT(*) FROM (SELECT 1 FROM fact GROUP BY month, channel, customer, area, brand HAVING COUNT(*) > 1)")
    assert dup == 0


def test_feed_rules_reproduce_ground_truth_exactly(con, truth):
    done = {(c, m): v for (c, m), (complete, v) in truth.items() if complete and c != "Web Shop"}
    got = con.execute("SELECT customer, month(month), SUM(sell_out) FROM fact WHERE channel <> ? AND sell_out <> 0 "
                      "GROUP BY ALL", [model.DIRECT]).fetchall()
    assert {(c, m): v for c, m, v in got} == done
    part = {(c, m): v for (c, m), (complete, v) in truth.items() if not complete}
    mtd = con.execute("SELECT customer, month(month), SUM(sell_out) FROM mtd GROUP BY ALL").fetchall()
    assert {(c, m): v for c, m, v in mtd} == part


def test_naive_sum_across_period_types_double_counts(con, truth):
    naive = con.execute("SELECT SUM(value) FROM sellout_n").fetchone()[0]
    assert naive > sum(v for _, v in truth.values())


def test_feed_type_is_period_type_with_most_value(con):
    feed = dict(con.execute("SELECT customer, feed_type FROM feed").fetchall())
    assert feed == {"Retailer A": "monthly", "Retailer B": "monthly", "Retailer C": "daily", "Retailer D": "weekly",
                    "Marketplace X": "daily", "Marketplace Y": "daily", "Pharmacy Chain P": "monthly",
                    "Pharmacy Chain Q": "daily"}


def test_gap_months_are_read_from_another_type(con):
    got = dict(con.execute("SELECT month(month), period_type FROM month_type WHERE customer = 'Retailer B'").fetchall())
    assert {m: t for m, t in got.items() if m <= 9} == {m: "monthly" for m in range(1, 10)}
    assert {got[10], got[11], got[12]} == {"daily"}


def test_weekly_buckets_are_week_of_month_and_exact(con, truth):
    days = {d.day for (d,) in con.execute("SELECT DISTINCT period_start FROM sellout_n WHERE period_type = 'weekly'").fetchall()}
    assert days == {1, 8, 15, 22}
    got = con.execute("SELECT month(month), SUM(sell_out) FROM fact WHERE customer = 'Retailer D' GROUP BY 1").fetchall()
    assert len(got) == 11 and all(truth["Retailer D", m] == (1, v) for m, v in got)


def test_gap_month_tie_break_is_finest_granularity_first(con, truth):
    # month 7 of Retailer D has no weekly rows; monthly (a slightly different figure) and daily both match
    types = con.execute("SELECT DISTINCT period_type FROM sellout_n WHERE customer = 'Retailer D' AND month = '2025-07-01'").fetchall()
    assert {t for (t,) in types} == {"monthly", "daily"}
    assert con.execute("SELECT period_type FROM month_type WHERE customer = 'Retailer D' AND month = '2025-07-01'").fetchone() == ("daily",)
    got = con.execute("SELECT SUM(sell_out) FROM fact WHERE customer = 'Retailer D' AND month = '2025-07-01'").fetchone()[0]
    monthly = con.execute("SELECT SUM(value) FROM sellout_n WHERE customer = 'Retailer D' AND month = '2025-07-01' "
                          "AND period_type = 'monthly'").fetchone()[0]
    assert got == truth["Retailer D", 7][1] and got != monthly


def test_as_of_dates_match_truth_and_cut_sell_in(con):
    expect = {r["customer"]: dt.date.fromisoformat(r["as_of_date"]) for r in read_csv("truth_asof.csv")}
    got = dict(con.execute("SELECT customer, as_of_date FROM cust WHERE as_of_date IS NOT NULL AND NOT is_direct").fetchall())
    assert got == expect
    last = dict(con.execute("SELECT customer, MAX(month(month)) FROM fact GROUP BY 1").fetchall())
    assert last["Retailer A"] == 11 and last["Retailer D"] == 11 and last["Web Shop"] == 11


def test_tail_case_month_to_date_is_not_empty(con):
    assert con.execute("SELECT feed_type FROM feed WHERE customer = 'Pharmacy Chain P'").fetchone() == ("monthly",)
    assert con.execute("SELECT MAX(month) FROM fact WHERE customer = 'Pharmacy Chain P'").fetchone()[0] == dt.date(2025, 11, 1)
    assert con.execute("SELECT SUM(sell_out) FROM mtd WHERE customer = 'Pharmacy Chain P'").fetchone()[0] > 0


def test_names_do_not_split_across_spellings(con, truth):
    spellings = con.execute("SELECT COUNT(DISTINCT customer) FROM raw_sellout").fetchone()[0]
    assert spellings > con.execute("SELECT COUNT(DISTINCT customer) FROM sellout_n").fetchone()[0]
    per = dict(con.execute("SELECT customer, SUM(sell_out) FROM fact WHERE NOT channel = 'Direct to Consumer' GROUP BY 1").fetchall())
    want = {}
    for (c, _), (complete, v) in truth.items():
        want[c] = want.get(c, 0) + (v if complete else 0)
    assert all(per[c] == want.get(c, 0) for c in per) and len(per) == 9


def test_unmapped_name_fails_the_build(tmp_path):
    import shutil
    for f in model.DATA.glob("*.csv"):
        shutil.copy(f, tmp_path / f.name)
    text = (tmp_path / "sellin.csv").read_text().replace("Retailer A", "Retailer AA", 1)
    (tmp_path / "sellin.csv").write_text(text)
    with pytest.raises(ValueError, match="aliases"):
        model.build(tmp_path)

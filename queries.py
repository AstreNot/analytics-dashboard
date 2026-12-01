"""Read-side SQL over the model.  Every figure goes through `scope`, so the switches apply everywhere."""
from dataclasses import astuple, dataclass, replace

from model import DIRECT

PERIODS = ("ytd", "month", "mtd")
LAST = "(SELECT last_complete FROM meta_dates)"
REPORT_MONTH = "(SELECT date_trunc('month', report_date)::DATE FROM meta_dates)"
TARGET_MONTHS = {"ytd": f"month <= {LAST}", "month": f"month = {LAST}", "mtd": f"month = {REPORT_MONTH}"}
TOP_CUSTOMERS = 5
METRICS = """SUM(sell_in) AS sell_in, SUM(sellin_covered) AS sellin_covered, SUM(sell_out) AS sell_out,
    ROUND(SUM(sellin_covered) * 1.0 / NULLIF(SUM(sell_in), 0), 4)::DOUBLE AS coverage,
    ROUND(SUM(sell_out) * 1.0 / NULLIF(SUM(sellin_covered), 0), 4)::DOUBLE AS sell_through"""


def lit(s):
    return "'" + str(s).replace("'", "''") + "'"


@dataclass(frozen=True)
class Params:
    """Everything that changes a result.  `key()` is the cache key, so a new field is automatically part of it."""
    period: str = "ytd"
    include_direct: bool = True
    include_aggregator: bool = True
    brand: str | None = None
    area: str | None = None

    def key(self):
        return astuple(self)

    def keep(self):
        return "TRUE" if self.include_aggregator else "COALESCE(src, '') <> 'aggregator'"

    def where(self, extra=()):
        conds = list(extra)
        if not self.include_direct:
            conds.append(f"channel <> {lit(DIRECT)}")
        conds += [f"{c} = {lit(v)}" for c, v in (("brand", self.brand), ("area", self.area)) if v]
        return " AND ".join(conds) or "TRUE"


def run(con, sql, args=()):
    cur = con.execute(sql, list(args))
    cols = [c[0] for c in cur.description]
    return [dict(zip(cols, r)) for r in cur.fetchall()]


def scope(p):
    """Rows for the chosen period, after the direct, aggregator, brand and area switches."""
    table = "mtd" if p.period == "mtd" else "fact"
    month = f"month = {LAST}" if p.period == "month" else "TRUE"
    return f"""SELECT month, channel, customer, area, brand, sell_in, 'all' AS total,
        IF({p.keep()}, sellin_covered, 0) AS sellin_covered, IF({p.keep()}, sell_out, 0) AS sell_out
        FROM {table} WHERE {p.where([month])}"""


def breakdown(con, p, dim=None):
    """Metrics by one dimension.  Target exists by channel, area, brand and month only, never by customer."""
    col = dim or "total"
    tkey = {"customer": "NULL::VARCHAR", None: "'all'"}.get(dim, dim)
    sql = f"""WITH s AS ({scope(p)}),
        t AS (SELECT {tkey} AS k, SUM(value) AS target FROM target WHERE {p.where([TARGET_MONTHS[p.period]])} GROUP BY 1)
        SELECT {col}::VARCHAR AS key, {METRICS}, ANY_VALUE(t.target) AS target,
               ROUND(SUM(sell_out) * 1.0 / NULLIF(ANY_VALUE(t.target), 0), 4)::DOUBLE AS attainment
        FROM s LEFT JOIN t ON t.k = s.{col} GROUP BY 1 ORDER BY SUM(sell_out) DESC, 1"""
    if dim == "month":
        sql = sql.replace("ORDER BY SUM(sell_out) DESC, 1", "ORDER BY 1")
    rows = run(con, sql)
    return add_pace(con, add_vs_last_month(con, rows, p, col), p)


def add_vs_last_month(con, rows, p, col):
    """Latest complete month against the one before it, whatever period is shown."""
    q = replace(p, period="ytd")
    cmp = {r["key"]: r for r in run(con, f"""WITH s AS ({scope(q)}) SELECT {col}::VARCHAR AS key,
        SUM(CASE WHEN month = {LAST} THEN sell_out END) AS last_month,
        SUM(CASE WHEN month = {LAST} - INTERVAL 1 MONTH THEN sell_out END) AS prev_month FROM s GROUP BY 1""")}
    for r in rows:
        c = cmp.get(r["key"], {})
        r["last_month"], r["prev_month"] = c.get("last_month"), c.get("prev_month")
        r["vs_last_month"] = round(r["last_month"] / r["prev_month"] - 1, 4) if r["prev_month"] and r["last_month"] else None
    return rows


def add_pace(con, rows, p):
    """Month-to-date pace: sell-out so far scaled to the full month.  A simple linear landing estimate."""
    if p.period != "mtd":
        return rows
    d = run(con, "SELECT day(report_date) AS elapsed, day(last_day(report_date)) AS days FROM meta_dates")[0]
    for r in rows:
        r["landing"] = round(r["sell_out"] * d["days"] / d["elapsed"])
        r["landing_attainment"] = round(r["landing"] / r["target"], 4) if r["target"] else None
    return rows


def meta(con):
    one = lambda sql: [r[0] for r in con.execute(sql).fetchall()]
    d = run(con, "SELECT report_date::VARCHAR AS report_date, last_complete::VARCHAR AS last_complete FROM meta_dates")[0]
    return {**d, "periods": list(PERIODS), "channels": one("SELECT DISTINCT channel FROM raw_customers ORDER BY 1"),
            "customers": one("SELECT customer FROM raw_customers ORDER BY 1"),
            "areas": one("SELECT DISTINCT area FROM fact ORDER BY 1"),
            "brands": one("SELECT DISTINCT brand FROM raw_products ORDER BY 1"),
            "categories": one("SELECT DISTINCT category FROM raw_products ORDER BY 1"), "direct_channel": DIRECT}


def overview(con, p):
    trend = breakdown(con, replace(p, period="ytd"), "month")
    return {"total": breakdown(con, p)[0], "trend": trend, "channels": breakdown(con, p, "channel")}


def coverage(con, p):
    """Per customer: does it report sell-out, covered vs not covered sell-in, year-to-date and month-to-date."""
    ytd = {r["key"]: r for r in breakdown(con, replace(p, period="ytd"), "customer")}
    mtd = {r["key"]: r for r in breakdown(con, replace(p, period="mtd"), "customer")}
    out = []
    for c in run(con, """SELECT customer, channel, in_sellout, feed_type, src AS source, as_of_date::VARCHAR AS as_of_date
                         FROM cust ORDER BY channel, customer"""):
        if c["channel"] == DIRECT and not p.include_direct:
            continue
        y, m = ytd.get(c["customer"], {}), mtd.get(c["customer"], {})
        out.append({**c, "ytd_sell_in": y.get("sell_in"), "ytd_sellin_covered": y.get("sellin_covered"),
                    "ytd_sell_out": y.get("sell_out"), "mtd_sell_out": m.get("sell_out", 0),
                    "target": None})
    return {"customers": out, "by_channel": breakdown(con, replace(p, period="ytd"), "channel")}


def customers(con, p):
    return breakdown(con, p, "customer")


def transfers(con):
    return run(con, """SELECT from_customer, to_customer, SUM(value) AS value, COUNT(DISTINCT month) AS months
                       FROM raw_transfers GROUP BY ALL ORDER BY 1, 2""")


def _cube(p, category=None, customer=None):
    month = {"ytd": "TRUE", "month": f"month = {LAST}"}[p.period]
    extra = [month] + ([f"category = {lit(category)}"] if category else []) + ([f"customer = {lit(customer)}"] if customer else [])
    return f"""SELECT *, IF({p.keep()}, sellin_covered, 0) AS sic, IF({p.keep()}, sellout, 0) AS so
               FROM product_cube WHERE {p.where(extra)}"""


def products(con, p, category=None):
    """Product ranking over complete months only (a customer's last partial month is never in the cube)."""
    if p.period == "mtd":
        return {"rows": [], "message": "Products use complete months only; month-to-date is not available."}
    rows = run(con, f"""WITH c AS ({_cube(p, category)})
        SELECT ROW_NUMBER() OVER (ORDER BY SUM(so) DESC, product_code) AS rank, product_code, name, brand, category, format,
               SUM(sic) AS sellin_covered, SUM(so) AS sellout,
               ROUND(SUM(so) * 1.0 / NULLIF(SUM(SUM(so)) OVER (), 0), 4)::DOUBLE AS share,
               ROUND(SUM(so) * 1.0 / NULLIF(SUM(sic), 0), 4)::DOUBLE AS sell_through
        FROM c GROUP BY product_code, name, brand, category, format ORDER BY rank""")
    return {"rows": rows, "message": None}


def products_by_customer(con, p, category=None, customer=None):
    """Product by customer is shown for the top customers only; anything else gets an empty state."""
    top = [r["customer"] for r in run(con, f"""WITH c AS ({_cube(p, category)}) SELECT customer FROM c GROUP BY 1
                                               ORDER BY SUM(so) DESC, 1 LIMIT {TOP_CUSTOMERS}""")] if p.period != "mtd" else []
    if customer not in top:
        return {"rows": [], "top_customers": top,
                "message": f"Choose one of the top {TOP_CUSTOMERS} customers by sell-out to see products by customer."}
    rows = run(con, f"""WITH c AS ({_cube(p, category, customer)})
        SELECT product_code, name, brand, SUM(sic) AS sellin_covered, SUM(so) AS sellout FROM c
        GROUP BY ALL ORDER BY sellout DESC, 1""")
    return {"rows": rows, "top_customers": top, "message": None}


def store_counts(con):
    return run(con, "SELECT month::VARCHAR AS month, channel, customer, stores FROM store_counts ORDER BY 1, 2, 3")


def search_stores(con, q="", limit=25):
    limit = max(1, min(int(limit), 100))
    return run(con, """SELECT store_id, name, customer, channel, area, city FROM raw_stores
                       WHERE contains(lower(name), lower(?)) OR contains(lower(store_id), lower(?)) OR contains(lower(city), lower(?))
                       ORDER BY store_id LIMIT ?""", [q, q, q, limit])


def program_stores(con):
    return run(con, """SELECT p.store_id, s.name, s.customer, s.area, p.window_start::VARCHAR AS window_start,
        p.window_end::VARCHAR AS window_end, p.target, COALESCE(SUM(d.value), 0) AS sell_out,
        ROUND(COALESCE(SUM(d.value), 0) * 1.0 / p.target, 4)::DOUBLE AS attainment
        FROM raw_program_stores p JOIN raw_stores s USING (store_id)
        LEFT JOIN raw_program_daily d ON d.store_id = p.store_id AND d.date BETWEEN p.window_start AND p.window_end
        GROUP BY p.store_id, s.name, s.customer, s.area, p.window_start, p.window_end, p.target ORDER BY p.store_id""")


def program_daily(con, store_id=None):
    where, args = ("WHERE store_id = ?", [store_id]) if store_id else ("", [])
    return run(con, f"SELECT date::VARCHAR AS date, SUM(value) AS sell_out FROM raw_program_daily {where} GROUP BY 1 ORDER BY 1", args)


def sources(con):
    return run(con, """SELECT channel, customer, source, period_type, row_count, total_value, first_day, last_day,
                       rows_used, used FROM lineage ORDER BY channel, customer, source, period_type""")


KNOWN_ISSUES = [
    {"id": "linear-landing", "issue": "Landing estimate is linear",
     "detail": "Month-to-date sell-out is scaled by calendar days only; weekday mix is ignored."},
    {"id": "report-day", "issue": "One report date for pace",
     "detail": "Pace divides by the report date's day of month for every customer, so a customer reporting earlier looks slower."},
    {"id": "aggregator-switch", "issue": "Aggregator switch keeps sell-in",
     "detail": "Excluding the aggregator removes its sell-out and marks that customer's sell-in as not covered; it does not re-cut the as-of date."},
    {"id": "store-feed", "issue": "Store feed is a separate sample",
     "detail": "Store counts and the promotion program come from their own files and do not reconcile to the fact values."},
    {"id": "weekly-buckets", "issue": "Weekly buckets are week-of-month",
     "detail": "Weekly rows cover days 1-7, 8-14, 15-21 and 22-end, so sums stay exact; calendar weeks are not modelled."},
    {"id": "target-basis", "issue": "Target is a sell-out target",
     "detail": "Attainment compares sell-out with the target; target has no customer split, so customer views show none."},
    {"id": "transfer-scope", "issue": "Transfers net the sender only",
     "detail": "The receiver already reports its own sales; transfers are netted from the sender's sell-out by area share."},
]

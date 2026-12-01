"""DuckDB model: raw CSVs -> clean names -> source rule -> feed type -> gap months -> as-of cut -> transfers -> fact.

Rules in one place:
  names      every customer spelling is mapped through aliases.csv (unknown spellings fail the build)
  source     a customer with a direct feed ignores aggregator rows; aggregator rows are kept only when there is no direct feed
  feed type  per customer, the period type holding the most value (tie: finest first)
  gap months a month the feed type does not cover is read from another type; if two types match, finest first
  as-of      a customer's as-of date is the end of its latest chosen row; months ending after it are partial
  fact       complete months only, sell-in cut at the same month; the partial month goes to the `mtd` table
  transfers  netted from the sender's sell-out by area share; sell-in is untouched
  direct     the direct-to-consumer channel has sell-out = sell-in by definition
"""
from pathlib import Path

import duckdb

HERE = Path(__file__).parent
DATA = HERE / "data"
ALIASES = HERE / "aliases.csv"
DIRECT = "Direct to Consumer"
CSVS = ["sellout", "sellin", "target", "transfers", "customers", "products", "product_month", "stores",
        "store_month", "program_stores", "program_daily"]
COUNTED = ["sellout_n", "sellin_n", "fact", "mtd", "product_cube", "raw_stores", "raw_program_stores"]


def check_transfers(upstream_values):
    """Transfers are netted here only.  A value already adjusted upstream would be netted twice, so fail."""
    if any(v for v in upstream_values):
        raise ValueError("transfer rows carry an upstream value: they would be netted twice")


def check_names(con, table):
    bad = con.execute(f"""SELECT DISTINCT customer FROM raw_{table} r
                          WHERE NOT EXISTS (SELECT 1 FROM aliases a WHERE a.alias = lower(trim(r.customer)))""").fetchall()
    if bad:
        raise ValueError(f"customer names missing from aliases.csv ({table}): {sorted(b[0] for b in bad)}")


def reconcile(rows, reference, threshold=0.001):
    """Fail loudly when a channel's sell-out drifts from an independent reference total."""
    for r in rows:
        ref = reference[r["key"]]
        if abs(r["sell_out"] - ref) / ref > threshold:
            raise ValueError(f"{r['key']}: sell-out {r['sell_out']} vs reference {ref}")


MACROS = """
CREATE MACRO gran(t) AS CASE t WHEN 'daily' THEN 1 WHEN 'weekly' THEN 2 ELSE 3 END;
CREATE MACRO cut_month(d) AS (CASE WHEN d = last_day(d) THEN date_trunc('month', d) ELSE date_trunc('month', d) - INTERVAL 1 MONTH END)::DATE;
"""

NAMES = """
CREATE TABLE sellout_n AS
SELECT s.period_type, s.period_start::DATE AS period_start, s.source, s.channel, a.customer, s.area, s.brand, s.value::BIGINT AS value,
       date_trunc('month', s.period_start)::DATE AS month,
       CASE s.period_type WHEN 'daily' THEN s.period_start::DATE
            WHEN 'weekly' THEN LEAST(s.period_start::DATE + 6, last_day(s.period_start::DATE))
            ELSE last_day(s.period_start::DATE) END AS period_end
FROM raw_sellout s JOIN aliases a ON a.alias = lower(trim(s.customer));
CREATE TABLE sellin_n AS
SELECT s.month::DATE AS month, s.channel, a.customer, s.area, s.brand, s.value::BIGINT AS value
FROM raw_sellin s JOIN aliases a ON a.alias = lower(trim(s.customer));
"""

FEED_RULES = """
CREATE TABLE so_direct AS SELECT DISTINCT customer FROM sellout_n WHERE source = 'direct';
CREATE TABLE so_kept AS
SELECT * FROM sellout_n WHERE source = 'direct' OR customer NOT IN (SELECT customer FROM so_direct);
CREATE TABLE feed AS
SELECT customer, period_type AS feed_type FROM so_kept GROUP BY customer, period_type
QUALIFY ROW_NUMBER() OVER (PARTITION BY customer ORDER BY SUM(value) DESC, gran(period_type)) = 1;
CREATE TABLE month_type AS
SELECT customer, month, period_type
FROM (SELECT DISTINCT k.customer, k.month, k.period_type, f.feed_type FROM so_kept k JOIN feed f USING (customer))
QUALIFY ROW_NUMBER() OVER (PARTITION BY customer, month
                           ORDER BY (period_type = feed_type) DESC, gran(period_type)) = 1;
CREATE TABLE so_chosen AS SELECT k.* FROM so_kept k JOIN month_type USING (customer, month, period_type);
CREATE TABLE src_rows AS
SELECT r.*, ((r.source = 'direct' OR r.customer NOT IN (SELECT customer FROM so_direct)) AND m.period_type IS NOT NULL) AS used
FROM sellout_n r LEFT JOIN month_type m ON m.customer = r.customer AND m.month = r.month AND m.period_type = r.period_type;
CREATE TABLE as_of AS SELECT customer, MAX(period_end) AS as_of_date, MIN(source) AS src FROM so_chosen GROUP BY customer;
CREATE TABLE meta_dates AS
SELECT MAX(as_of_date) AS report_date, cut_month(MAX(as_of_date)) AS last_complete FROM as_of;
CREATE TABLE cust AS
SELECT c.customer, c.channel, c.channel = 'Direct to Consumer' AS is_direct,
       (a.customer IS NOT NULL OR c.channel = 'Direct to Consumer') AS in_sellout,
       CASE WHEN c.channel = 'Direct to Consumer' THEN last_day(m.last_complete) ELSE a.as_of_date END AS as_of_date,
       f.feed_type, a.src, COALESCE(cut_month(a.as_of_date), m.last_complete) AS last_complete
FROM raw_customers c CROSS JOIN meta_dates m
LEFT JOIN as_of a ON a.customer = c.customer LEFT JOIN feed f ON f.customer = c.customer;
CREATE TABLE so_cm AS SELECT customer, month, area, brand, SUM(value) AS value FROM so_chosen GROUP BY ALL;
"""

TRANSFERS = """
CREATE TABLE tr AS SELECT from_customer AS customer, month::DATE AS month, brand, SUM(value) AS value FROM raw_transfers GROUP BY ALL;
CREATE TABLE tr_alloc AS
WITH s AS (
  SELECT o.customer, o.month, o.brand, o.area, o.value AS so, t.value AS tv,
         (t.value * o.value) // SUM(o.value) OVER w AS base
  FROM so_cm o JOIN tr t USING (customer, month, brand)
  WINDOW w AS (PARTITION BY o.customer, o.month, o.brand))
SELECT customer, month, brand, area,
       base + CASE WHEN ROW_NUMBER() OVER w2 = 1 THEN tv - SUM(base) OVER (PARTITION BY customer, month, brand) ELSE 0 END AS value
FROM s WINDOW w2 AS (PARTITION BY customer, month, brand ORDER BY so DESC, area);
"""

FACTS = """
CREATE TABLE fact AS
WITH j AS (
  SELECT month, customer, area, brand, COALESCE(i.value, 0) AS sell_in, COALESCE(o.value, 0) - COALESCE(t.value, 0) AS so
  FROM sellin_n i FULL JOIN so_cm o USING (customer, month, area, brand)
  LEFT JOIN tr_alloc t USING (customer, month, area, brand))
SELECT j.month, c.channel, j.customer, j.area, j.brand, j.sell_in,
       IF(c.in_sellout, j.sell_in, 0) AS sellin_covered,
       IF(c.is_direct, j.sell_in, j.so) AS sell_out, c.src
FROM j JOIN cust c ON c.customer = j.customer WHERE j.month <= c.last_complete;
CREATE TABLE mtd AS
SELECT o.month, c.channel, o.customer, o.area, o.brand, 0::BIGINT AS sell_in, 0::BIGINT AS sellin_covered,
       SUM(o.value) AS sell_out, c.src
FROM so_cm o JOIN cust c ON c.customer = o.customer WHERE o.month > c.last_complete GROUP BY ALL;
CREATE TABLE target AS SELECT month::DATE AS month, channel, area, brand, value FROM raw_target;
CREATE TABLE product_cube AS
SELECT p.month::DATE AS month, c.channel, p.customer, p.area, p.product_code, r.name, r.brand, r.category, r.format,
       IF(c.in_sellout, p.sell_in, 0) AS sellin_covered, p.sell_out AS sellout, c.src
FROM raw_product_month p JOIN cust c ON c.customer = p.customer JOIN raw_products r ON r.product_code = p.product_code
WHERE p.month::DATE <= c.last_complete;
CREATE TABLE store_counts AS
SELECT month::DATE AS month, channel, customer, COUNT(DISTINCT store_id) AS stores
FROM raw_store_month WHERE value > 0 GROUP BY ALL;
CREATE TABLE lineage AS
SELECT channel, customer, source, period_type, COUNT(*) AS row_count, SUM(value) AS total_value,
       MIN(period_start)::VARCHAR AS first_day, MAX(period_end)::VARCHAR AS last_day,
       SUM(used::INT) AS rows_used, BOOL_OR(used) AS used
FROM src_rows GROUP BY ALL;
"""


def build(data_dir=DATA, aliases=ALIASES):
    """Read every CSV again and return a fresh connection holding the model."""
    con = duckdb.connect()
    for n in CSVS:
        path = (Path(data_dir) / f"{n}.csv").as_posix()
        con.execute(f"CREATE TABLE raw_{n} AS SELECT * FROM read_csv_auto('{path}', header=true)")
    con.execute(f"CREATE TABLE aliases AS SELECT lower(trim(alias)) AS alias, customer "
                f"FROM read_csv_auto('{Path(aliases).as_posix()}', header=true)")
    check_transfers(v for (v,) in con.execute("SELECT upstream_value FROM raw_transfers").fetchall())
    check_names(con, "sellout")
    check_names(con, "sellin")
    for sql in (MACROS, NAMES, FEED_RULES, TRANSFERS, FACTS):
        con.execute(sql)
    return con


def row_counts(con):
    return {t: con.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in COUNTED}

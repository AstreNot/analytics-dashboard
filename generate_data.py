"""Synthetic data for a fictional food and household manufacturer. Everything is seeded and generated here.

Ten customers, each a different reporting situation (see PLAN).  Sales are generated once as daily values per
customer x area x brand; every feed (daily, weekly, monthly) is a re-aggregation of those days, so all period
types add up exactly and the ground truth is known.  Run: python generate_data.py
"""
import calendar
import csv
import datetime as dt
from collections import namedtuple
from pathlib import Path

import numpy as np

HERE = Path(__file__).parent
OUT = HERE / "data"
YEAR = 2025
REPORT = dt.date(2025, 12, 15)          # the demo's "today": the latest day any customer reports
DIRECT = "Direct to Consumer"
AREAS = ["North", "South", "East", "West"]
BRANDS = ["Alpha", "Beta", "Gamma"]
SHARES = [35, 25, 20, 12, 8]            # product mix inside a brand, percent
CATEGORIES = {"Alpha": ["Beverage"] * 3 + ["Snack"] * 2, "Beta": ["Snack"] * 3 + ["Home care"] * 2,
              "Gamma": ["Home care"] * 3 + ["Beverage"] * 2}
FORMATS = ["330 ml can", "1 l bottle", "50 g pack", "200 g pack", "1 kg box"]
CITIES = ["Northgate", "Riverton", "Eastbay", "Westfield", "Southport", "Lakeside", "Hillcrest", "Oakdale"]

CUSTOMERS = {
    "Retailer A": ("Modern Trade", ["North", "East"]),
    "Retailer B": ("Modern Trade", ["North", "South", "West"]),
    "Retailer C": ("Modern Trade", ["East", "South"]),
    "Retailer D": ("Modern Trade", ["West", "South", "East"]),
    "Marketplace X": ("E-commerce", AREAS),
    "Marketplace Y": ("E-commerce", ["North", "South"]),
    "Pharmacy Chain P": ("Pharmacy", ["North", "West"]),
    "Pharmacy Chain Q": ("Pharmacy", ["South", "East", "West"]),
    "Pharmacy Chain R": ("Pharmacy", ["North", "East"]),
    "Web Shop": (DIRECT, AREAS),
}

Feed = namedtuple("Feed", "kind source months last scale", defaults=(REPORT, 1.0))
M11, M12 = list(range(1, 12)), list(range(1, 13))
# What each customer reports.  Retailer R reports no sell-out; the web shop has none by definition.
PLAN = {
    "Retailer A": [Feed("monthly", "direct", M11)],                                   # reports lag one month
    "Retailer B": [Feed("monthly", "direct", range(1, 10)), Feed("daily", "direct", [10, 11, 12])],   # gap months
    "Retailer C": [Feed("monthly", "direct", M11), Feed("daily", "direct", M12)],       # same sales twice
    "Retailer D": [Feed("weekly", "direct", [m for m in M12 if m != 7]),               # month 7 is a gap month that
                   Feed("monthly", "direct", [7], scale=0.97), Feed("daily", "direct", [7])],        # two types fill
    "Marketplace X": [Feed("daily", "direct", M12), Feed("daily", "aggregator", M12)],  # aggregator repeats it
    "Marketplace Y": [Feed("daily", "aggregator", M12, dt.date(2025, 12, 13))],         # aggregator only
    "Pharmacy Chain P": [Feed("monthly", "direct", M11), Feed("daily", "direct", [12])],     # monthly + daily tail
    "Pharmacy Chain Q": [Feed("daily", "direct", M12)],
}
TRANSFERS = [("Retailer C", "Retailer A"), ("Retailer B", "Retailer D")]  # sender, receiver
ALIAS_SPELLINGS = {}                    # customer -> alias spelling, read from aliases.csv
PRODUCTS = [(f"SKU-{i * 5 + j + 1:03d}", f"{b} {['Classic', 'Light', 'Max', 'Mini', 'Family'][j]}", b,
             CATEGORIES[b][j], FORMATS[j]) for i, b in enumerate(BRANDS) for j in range(5)]


def day_values(total, month):
    """Split a month total over its days (weekends heavier); the remainder lands on day 1 so the sum is exact."""
    days = [dt.date(YEAR, month, d) for d in range(1, calendar.monthrange(YEAR, month)[1] + 1)]
    w = [13 if d.weekday() >= 5 else 10 for d in days]
    vals = [total * x // sum(w) for x in w]
    vals[0] += total - sum(vals)
    return list(zip(days, vals))


def rows_for(kind, month, dv, scale):
    """(start, end, value) rows of one period type.  Weekly buckets are days 1-7, 8-14, 15-21, 22-end."""
    if kind == "daily":
        return [(d, d, v) for d, v in dv]
    if kind == "monthly":
        return [(dv[0][0], dv[-1][0], int(sum(v for _, v in dv) * scale))]
    out = []
    for b in range(4):
        part = [(d, v) for d, v in dv if min((d.day - 1) // 7, 3) == b]
        out.append((part[0][0], part[-1][0], sum(v for _, v in part)))
    return out


def write(name, header, rows):
    with open(OUT / name, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(header)
        w.writerows(rows)


def read_aliases():
    with open(HERE / "aliases.csv", newline="") as f:
        for r in csv.DictReader(f):
            if r["alias"] != r["customer"].lower():
                ALIAS_SPELLINGS[r["customer"]] = r["alias"]


def messy(name, rng):
    """Same customer, different spelling: case, padding, or an alias."""
    pick = int(rng.integers(0, 4))
    return [name, name.upper(), f"  {name} ", ALIAS_SPELLINGS.get(name, name.lower())][pick]


def base_values(rng):
    """Underlying monthly sales per customer x month x area x brand, and sell-in as a noisy multiple."""
    sales, sellin = {}, {}
    for cu, (_, areas) in CUSTOMERS.items():
        for m in M12:
            for a in areas:
                for b in BRANDS:
                    v = int(rng.integers(3_000, 9_000) * (1 + 0.03 * m))
                    sales[cu, m, a, b] = v
                    sellin[cu, m, a, b] = int(v * rng.uniform(0.9, 1.3))
    return sales, sellin


def build_feeds(sales):
    """Emit source rows per PLAN; return them plus ground truth gross sell-out and each customer's as-of date."""
    rows, gross, as_of = [], {}, {}
    for cu, feeds in PLAN.items():
        ch, _ = CUSTOMERS[cu]
        has_direct = any(f.source == "direct" for f in feeds)
        kept_ends = []
        for f in feeds:
            for (c, m, a, b), v in sales.items():
                if c != cu or m not in f.months:
                    continue
                for s, e, val in rows_for(f.kind, m, day_values(v, m), f.scale):
                    if e <= f.last:
                        rows.append((f.kind, s, f.source, ch, cu, a, b, val))
                        if f.source == "direct" or not has_direct:
                            kept_ends.append(e)
        as_of[cu] = max(kept_ends)
    for (cu, m, a, b), v in sales.items():
        if cu in as_of:
            gross[cu, m, a, b] = sum(x for d, x in day_values(v, m) if d <= as_of[cu])
    return rows, {k: x for k, x in gross.items() if x > 0}, as_of


def transfer_rows(gross):
    """Sell-out passed from a sender to a receiver, 6% of the sender's brand sell-out, complete months only."""
    out = []
    for sender, receiver in TRANSFERS:
        for m in range(3, 12):
            for b in BRANDS:
                tot = sum(v for (c, mm, _, bb), v in gross.items() if (c, mm, bb) == (sender, m, b))
                out.append((f"{YEAR}-{m:02d}-01", sender, receiver, b, int(tot * 0.06), 0))
    return out


def net_of_transfers(gross, transfers):
    """Net the sender's sell-out, split across its areas in proportion to sell-out (remainder to the largest)."""
    net = dict(gross)
    for month, sender, _, b, t, _ in transfers:
        m = int(month[5:7])
        rows = sorted(((a, v) for (c, mm, a, bb), v in gross.items() if (c, mm, bb) == (sender, m, b)),
                      key=lambda r: (-r[1], r[0]))
        tot = sum(v for _, v in rows)
        part = [t * v // tot for _, v in rows]
        part[0] += t - sum(part)
        for (a, _), x in zip(rows, part):
            net[sender, m, a, b] -= x
    return net


def split_products(v):
    parts = [v * s // 100 for s in SHARES]
    parts[0] += v - sum(parts)
    return parts


def last_complete_month():
    end = calendar.monthrange(YEAR, REPORT.month)[1]
    return REPORT.month - (0 if REPORT.day == end else 1)


def stores_and_program(rng):
    store_customers = ["Retailer A", "Retailer B", "Retailer C", "Retailer D", "Pharmacy Chain P", "Pharmacy Chain Q"]
    stores, store_month = [], []
    for cu in store_customers:
        ch, areas = CUSTOMERS[cu]
        for i in range(20):
            sid = f"S{len(stores) + 1:04d}"
            opened = int(rng.integers(1, 7))
            stores.append((sid, f"{cu} {CITIES[i % 8]} {i // 8 + 1}", cu, ch, areas[i % len(areas)],
                           CITIES[i % 8], opened))
            store_month += [(f"{YEAR}-{m:02d}-01", sid, ch, cu, int(rng.integers(500, 4_000)))
                            for m in range(opened, 12) if rng.random() > 0.08]
    chosen = rng.choice(len(stores), 24, replace=False)
    program, daily = [], []
    for i in sorted(chosen):
        sid = stores[i][0]
        start = REPORT - dt.timedelta(days=int(rng.integers(30, 80)))
        end = start + dt.timedelta(days=int(rng.integers(14, 35)))
        program.append((sid, start, end, int(rng.integers(8_000, 20_000))))
        daily += [(REPORT - dt.timedelta(days=k), sid, int(rng.integers(150, 900))) for k in range(89, -1, -1)]
    return stores, store_month, program, daily


def main():
    OUT.mkdir(exist_ok=True)
    read_aliases()
    rng = np.random.default_rng(21)
    sales, sellin = base_values(rng)
    rows, gross, as_of = build_feeds(sales)
    transfers = transfer_rows(gross)
    net = net_of_transfers(gross, transfers)
    names = np.random.default_rng(22)
    write("customers.csv", ["customer", "channel"], [(c, ch) for c, (ch, _) in CUSTOMERS.items()])
    write("products.csv", ["product_code", "name", "brand", "category", "format"], PRODUCTS)
    write("sellout.csv", ["period_type", "period_start", "source", "channel", "customer", "area", "brand", "value"],
          [(k, s, so, ch, messy(cu, names), a, b, v) for k, s, so, ch, cu, a, b, v in rows])
    write("sellin.csv", ["month", "channel", "customer", "area", "brand", "value"],
          [(f"{YEAR}-{m:02d}-01", CUSTOMERS[cu][0], messy(cu, names), a, b, v) for (cu, m, a, b), v in sellin.items()])
    write("transfers.csv", ["month", "from_customer", "to_customer", "brand", "value", "upstream_value"], transfers)
    lc = last_complete_month()
    write_truth(net, sellin, as_of, lc)
    write_products(sellin, net, lc)
    write_target(sales)
    s, sm, p, d = stores_and_program(np.random.default_rng(23))
    write("stores.csv", ["store_id", "name", "customer", "channel", "area", "city", "opened_month"], s)
    write("store_month.csv", ["month", "store_id", "channel", "customer", "value"], sm)
    write("program_stores.csv", ["store_id", "window_start", "window_end", "target"], p)
    write("program_daily.csv", ["date", "store_id", "value"], d)
    print("wrote", OUT)


def write_truth(net, sellin, as_of, lc):
    rows = []
    for cu in CUSTOMERS:
        ch = CUSTOMERS[cu][0]
        for m in M12:
            if ch == DIRECT:
                if m <= lc:
                    rows.append((cu, m, 1, sum(v for (c, mm, _, _), v in sellin.items() if (c, mm) == (cu, m))))
                continue
            g = sum(v for (c, mm, _, _), v in net.items() if (c, mm) == (cu, m))
            if g:
                end = dt.date(YEAR, m, calendar.monthrange(YEAR, m)[1])
                rows.append((cu, m, int(end <= as_of[cu]), g))
    write("truth.csv", ["customer", "month", "complete", "sell_out"], rows)
    write("truth_asof.csv", ["customer", "as_of_date"], [(c, d) for c, d in as_of.items()])
    ref = {}
    for cu, m, complete, v in rows:
        if complete:
            ref[CUSTOMERS[cu][0]] = ref.get(CUSTOMERS[cu][0], 0) + v
    write("reference_totals.csv", ["channel", "sell_out"], sorted(ref.items()))


def write_products(sellin, net, lc):
    rows = []
    for (cu, m, a, b), si in sellin.items():
        ch = CUSTOMERS[cu][0]
        so = si if ch == DIRECT else net.get((cu, m, a, b), 0)
        if m > lc:
            so = 0
        for (code, *_), x, y in zip([p for p in PRODUCTS if p[2] == b], split_products(si), split_products(so)):
            rows.append((f"{YEAR}-{m:02d}-01", cu, a, code, x, y))
    write("product_month.csv", ["month", "customer", "area", "product_code", "sell_in", "sell_out"], rows)


def write_target(sales):
    rng = np.random.default_rng(24)
    keys = sorted({(CUSTOMERS[c][0], a, b, m) for (c, m, a, b) in sales})
    tot = {}
    for (c, m, a, b), v in sales.items():
        tot[CUSTOMERS[c][0], a, b, m] = tot.get((CUSTOMERS[c][0], a, b, m), 0) + v
    write("target.csv", ["month", "channel", "area", "brand", "value"],
          [(f"{YEAR}-{m:02d}-01", ch, a, b, int(tot[ch, a, b, m] * rng.uniform(0.95, 1.15))) for ch, a, b, m in keys])


if __name__ == "__main__":
    main()

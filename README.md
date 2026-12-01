# Commercial analytics dashboard: sell-in vs sell-out (synthetic exercise)

A small end-to-end build of the kind of dashboard a manufacturer uses to compare what it ships to customers (sell-in) with what customers sell on (sell-out), against a target. **This is a synthetic exercise.** The company, customers, products and stores are fictional, every number is generated in code with fixed seeds, and nothing here describes a real business, real users or a deployment. The point is the data model and the rules that keep the numbers honest.

Stack: DuckDB for the model, FastAPI for JSON, one self-contained HTML page (no CDN, no build step, no framework).

## Status
Implemented, with tests (56 tests, all deterministic, about 10 seconds including data generation):
- Dimensions: 4 channels, 10 customers, 4 areas, 3 brands, 15 products. Fact grain is month x channel x customer x area x brand.
- Three sell-out period types (daily, weekly, monthly), feed type per customer, gap months with a documented tie-break.
- As-of cut per customer, including a monthly feed with a daily tail so month-to-date is not empty.
- Stock transfers netted from the sender, with a double-adjustment guard.
- Direct-to-consumer channel (sell-out equals sell-in) and an aggregator source rule, each with a request switch.
- Name hygiene through `aliases.csv`; a customer name with no alias fails the build.
- Product page (cube, ranking with brand, category and area filters, top-customer-only product-by-customer view).
- Customer coverage, year-to-date and month-to-date windows, target, pace, landing estimate, vs last month.
- Promotion program (24 stores, date windows, targets, daily series), store counts, store search, data-source lineage.
- Meta, refresh and known-issues endpoints; a TTL cache keyed on every parameter.
- One HTML page with nine tabs, light and dark mode, phone width, keyboard navigation, inline SVG charts.

Not implemented (deliberately):
- Real data, scheduled refresh (refresh is a manual call), persistence beyond CSV files, multi-year history.
- Calendar-week buckets (weekly rows are week-of-month, see rules), a customer-level target, store-level values that reconcile to the fact table.
- Browser-driven page tests: the page is checked for structure and every endpoint it calls is tested, but no test clicks through it.
- Performance work. The data is about 17 thousand sell-out rows; nothing was measured beyond that.

## Data model
Files are written to `data/` by `generate_data.py` (not committed; they are reproducible). `aliases.csv` is hand-maintained and committed.

| Object | Grain | Role |
|---|---|---|
| `sellout.csv` | day, week-of-month bucket or month x source x channel x customer (messy spelling) x area x brand | sell-out as reported, with `period_type` and `source` (direct or aggregator) |
| `sellin.csv` | month x channel x customer (messy spelling) x area x brand | shipments |
| `target.csv` | month x channel x area x brand | sell-out target, no customer split |
| `transfers.csv` | month x sender x receiver x brand | sell-out passed between customers; `upstream_value` must be 0 |
| `customers.csv`, `products.csv` | customer; product code | dimensions (channel; brand, category, format) |
| `product_month.csv` | month x customer x area x product | product-level sell-in and sell-out |
| `stores.csv`, `store_month.csv` | store; month x store | store list and a separate monthly store sample |
| `program_stores.csv`, `program_daily.csv` | store with window and target; day x store | promotion program, last 90 days |
| `aliases.csv` | spelling | maps every accepted spelling to a customer |
| `reference_totals.csv` | channel | independent reference sell-out, written from ground truth |
| `truth.csv`, `truth_asof.csv` | customer x month; customer | ground truth used by the tests only |

Model tables built in DuckDB (`model.py`): `fact` (complete months), `mtd` (the partial month), `product_cube`, `store_counts`, `lineage`, plus the intermediate `feed`, `month_type`, `cust`, `meta_dates`.

```mermaid
flowchart LR
    SO[(sellout.csv)] --> N[names via aliases.csv] --> SRC[source rule]
    SRC --> FT[feed type per customer] --> GAP[gap months, finest type first]
    GAP --> ASOF[as-of date per customer]
    SI[(sellin.csv)] --> FACT
    ASOF --> FACT[fact: complete months] --> API[FastAPI + cache] --> UI[HTML page]
    ASOF --> MTD[mtd: partial month] --> API
    TR[(transfers.csv)] --> GUARD{guard: no upstream value} --> FACT
    PM[(product_month.csv)] --> CUBE[product cube] --> API
    FACT --> REC{reconcile vs reference_totals.csv}
```

```mermaid
erDiagram
    CHANNEL ||--o{ CUSTOMER : has
    CUSTOMER ||--o{ FACT : "month x area x brand"
    CUSTOMER ||--o{ TRANSFER : sends
    CUSTOMER ||--o{ STORE : operates
    STORE ||--o{ PROGRAM_STORE : "may join"
    BRAND ||--o{ PRODUCT : groups
    PRODUCT ||--o{ PRODUCT_CUBE : "month x customer x area"
    CHANNEL ||--o{ TARGET : "month x area x brand"
```

## Reporting situations
Ten customers, each a different case on purpose:

| Customer | Channel | Situation | Rule that handles it |
|---|---|---|---|
| Retailer A | Modern Trade | monthly feed, last report is November | as-of cut; December is not reported yet |
| Retailer B | Modern Trade | monthly months 1-9, then daily rows | gap months read from the daily type |
| Retailer C | Modern Trade | same sales reported monthly and daily | one feed type, never summed |
| Retailer D | Modern Trade | weekly feed; July missing, present monthly (different figure) and daily | tie-break: daily wins |
| Marketplace X | E-commerce | direct daily feed, plus aggregator rows repeating it | aggregator rows ignored |
| Marketplace Y | E-commerce | aggregator rows only | aggregator rows kept |
| Pharmacy Chain P | Pharmacy | monthly feed to November, plus daily rows for December 1-15 | tail: month-to-date from the daily rows |
| Pharmacy Chain Q | Pharmacy | daily feed | feed type daily |
| Pharmacy Chain R | Pharmacy | sell-in only | `in_sellout` is false; sell-in not covered |
| Web Shop | Direct to Consumer | no feed | sell-out equals sell-in by definition |

The demo's reference date is 2025-12-15 (the latest day any customer reports). Retailer C sends stock to Retailer A and Retailer B to Retailer D (6% of the sender's brand sell-out, March to November).

## Business rules
- **Names:** each spelling is lower-cased, trimmed and looked up in `aliases.csv`. An unknown spelling raises an error, so totals cannot silently split.
- **Source rule:** a customer with any direct-feed row ignores aggregator rows; aggregator rows are kept only for customers with no direct feed. `include_aggregator=false` removes aggregator-sourced sell-out entirely and marks that customer's sell-in as not covered.
- **Feed type:** per customer, the period type holding the most value (tie: finest first).
- **Gap months:** a month the feed type does not cover is read from another type. With three types a gap month can match two non-feed types. **Tie-break: finest granularity first** (daily, then weekly, then monthly). A covered month is never filled.
- **Weekly buckets (stated simplification):** week-of-month, days 1-7, 8-14, 15-21 and 22-end, so sums stay exact. Calendar weeks are not modelled.
- **Never sum across period types:** the same sales can exist at more than one granularity.
- **As-of cut:** a customer's as-of date is the end of its latest chosen row. Months ending on or before it are complete; sell-in and sell-out are compared on complete months only. The partial month goes to the `mtd` table. A customer with no sell-out is cut at the latest complete month of the reporting customers.
- **Transfers:** netted from the sender's sell-out, split across the sender's areas in proportion to sell-out (integer split, remainder to the largest area). Sell-in is untouched, the receiver is untouched. The build fails if any transfer row carries an `upstream_value`, which would mean the adjustment was already made.
- **Direct channel:** sell-out equals sell-in, coverage 100%. `include_direct=false` removes it from every figure, including the target.
- **Coverage and windows:** sell-in covered is sell-in of customers that report sell-out. Year to date is January to the latest complete month. Month to date runs from the 1st to the customer's as-of date, in the month of the reference date; a customer that has not reported that month shows none.
- **Target and pace:** target is by month x channel x area x brand (a sell-out target), so customer views show none. Attainment is sell-out over target for the same months. Landing estimate is month-to-date sell-out scaled linearly to the full month. "vs last month" compares the latest complete month with the one before.
- **Reconciliation:** each channel's sell-out must match `reference_totals.csv` within 0.1%; `GET /api/status` fails loudly otherwise.
- **Cache:** results are cached for 5 minutes under a key made of the endpoint and every request parameter. `POST /api/refresh` rebuilds the model from the CSVs and clears the cache.

## API
`/api/meta`, `/api/overview`, `/api/channels`, `/api/customers`, `/api/areas`, `/api/coverage`, `/api/products`, `/api/products/by-customer`, `/api/program/stores`, `/api/program/daily`, `/api/stores?q=`, `/api/stores/counts`, `/api/sources`, `/api/issues`, `/api/status`, `POST /api/refresh`. Most take `period` (`ytd`, `month`, `mtd`), `include_direct`, `include_aggregator`, `brand` and `area`.

## Tests
| File | Covers |
|---|---|
| `tests/test_rules.py` (11) | dimensions and grain, feed rules against ground truth for every customer-month, naive-sum double count, feed types, gap months, weekly buckets, tie-break, as-of dates, tail case, alias hygiene, unmapped name fails |
| `tests/test_features.py` (18) | transfers (sender only, area split, sell-in untouched, guard passes and raises), direct switch incl. target, aggregator never counted twice and its switch, product cube parity, ranking filters, top-customer limit, coverage, windows, target and pace, program, store counts and search, lineage |
| `tests/test_api.py` (27) | every endpoint returns finite JSON, meta, switches through the API, reconciliation per channel, guard, cache isolation and expiry, refresh, known issues match this README, page is self-contained |

## Known issues and next steps
| Issue | Detail |
|---|---|
| Landing estimate is linear | Month-to-date sell-out is scaled by calendar days only; weekday mix is ignored. |
| One report date for pace | Pace divides by the report date's day of month for every customer, so a customer reporting earlier looks slower. |
| Aggregator switch keeps sell-in | Excluding the aggregator removes its sell-out and marks that customer's sell-in as not covered; it does not re-cut the as-of date. |
| Store feed is a separate sample | Store counts and the promotion program come from their own files and do not reconcile to the fact values. |
| Weekly buckets are week-of-month | Weekly rows cover days 1-7, 8-14, 15-21 and 22-end, so sums stay exact; calendar weeks are not modelled. |
| Target is a sell-out target | Attainment compares sell-out with the target; target has no customer split, so customer views show none. |
| Transfers net the sender only | The receiver already reports its own sales; transfers are netted from the sender's sell-out by area share. |

Next: browser-level page tests, calendar-week buckets, a customer-level target, scheduled refresh.

## How to run
```
pip install -r requirements.txt
python generate_data.py
python -m pytest -q
python -m uvicorn app:app --port 8000     # open http://localhost:8000
```

---
Part of the portfolio at https://astrenot.github.io/Arkananta-Website/. Synthetic data only.

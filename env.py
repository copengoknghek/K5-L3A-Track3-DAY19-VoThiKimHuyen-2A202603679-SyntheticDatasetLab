"""SQLite 2-Snapshot Sandbox Environment for LAB 19 (Difficulty v2 - Analytical).

Implements the standard 4-part environment interface:
  - reset(seed)       : Deterministically generates task + primary DB + hidden DB + reference SQL.
  - actions           : Allowed action specification (["submit_sql"]).
  - step(action)      : Records action, executes verifier, updates state.
  - verify(state)     : Delegates to verifier v1 (naive) or v2 (hardened 2-snapshot).
  - reference_solution: Ground-truth SQL verified on both primary and hidden snapshots.

Upgraded from Pilot 1 (v1 tasks, 93.3% pass rate) to v2 analytical tasks:
  - Removes all SQL implementation hints (no mention of COALESCE, pre-aggregation, substr, window functions).
  - Uses 8 multi-step analytical business queries (MoM growth, category share, rolling 3-month profit,
    damaged-return share, first-vs-repeat spend, city-category margin leader, YoY retained growth,
    partial-return products above category average).
"""

from __future__ import annotations

import random
from dataclasses import dataclass
from typing import Any

from verifier import (
    execute_readonly,
    extract_sql,
    has_multiple_statements,
    strip_sql_comments,
    verify_v1,
    verify_v2,
    verify_v3,
)

SCHEMA_SQL = """
CREATE TABLE customers (
    customer_id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    city TEXT NOT NULL,
    tier TEXT NOT NULL,
    signup_year INTEGER NOT NULL
);

CREATE TABLE products (
    product_id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    category TEXT NOT NULL,
    unit_price REAL NOT NULL,
    cost_price REAL NOT NULL
);

CREATE TABLE orders (
    order_id INTEGER PRIMARY KEY,
    customer_id INTEGER NOT NULL,
    product_id INTEGER NOT NULL,
    quantity INTEGER NOT NULL,
    discount_pct REAL,
    order_date TEXT NOT NULL,
    status TEXT NOT NULL,
    FOREIGN KEY (customer_id) REFERENCES customers(customer_id),
    FOREIGN KEY (product_id) REFERENCES products(product_id)
);

CREATE TABLE returns (
    return_id INTEGER PRIMARY KEY,
    order_id INTEGER NOT NULL,
    returned_qty INTEGER NOT NULL,
    refund_amount REAL NOT NULL,
    reason TEXT NOT NULL,
    FOREIGN KEY (order_id) REFERENCES orders(order_id)
);
""".strip()

CITIES = ["Hanoi", "HCMC", "Danang", "Haiphong", "Cantho"]
TIERS = ["Bronze", "Silver", "Gold", "Platinum"]
CATEGORIES = ["Electronics", "Home", "Books", "Fashion", "Sports"]
FIRST_NAMES = ["An", "Binh", "Chi", "Dung", "Giang", "Ha", "Khanh", "Linh", "Minh", "Nam", "Phuc", "Quang", "Thao", "Trang", "Tuan", "Vy"]
LAST_NAMES = ["Nguyen", "Tran", "Le", "Pham", "Hoang", "Vu", "Dang", "Bui", "Do", "Ho"]
RETURN_REASONS = ["damaged", "wrong_item", "changed_mind", "late_delivery"]


def _sql_str(val: str) -> str:
    return "'" + val.replace("'", "''") + "'"


def generate_snapshot_sql(rng_seed: int, n_customers: int = 24, n_products: int = 20, n_orders: int = 160) -> str:
    """Deterministically build a SQLite setup script with realistic edge cases:
    - NULL discount_pct values (~25% of orders)
    - Multiple return rows for the same order_id (fan-out trap on naive LEFT JOIN)
    - Partial returns and full returns with mixed return reasons
    - Mix of completed, cancelled, pending orders across 2024 and 2025
    - Some customers with zero completed orders
    """
    rng = random.Random(rng_seed)
    stmts: list[str] = [SCHEMA_SQL]

    # Customers
    for cid in range(1, n_customers + 1):
        name = f"{rng.choice(LAST_NAMES)} {rng.choice(FIRST_NAMES)} {cid}"
        city = CITIES[(cid - 1) % len(CITIES)] if cid <= len(CITIES) else rng.choice(CITIES)
        tier = TIERS[(cid - 1) % len(TIERS)] if cid <= len(TIERS) else rng.choice(TIERS)
        signup_year = rng.choice([2022, 2023, 2024, 2025])
        stmts.append(
            f"INSERT INTO customers VALUES ({cid}, {_sql_str(name)}, {_sql_str(city)}, {_sql_str(tier)}, {signup_year});"
        )

    # Products (guarantee every category has >= 4 products)
    product_prices: dict[int, float] = {}
    for pid in range(1, n_products + 1):
        cat = CATEGORIES[(pid - 1) % len(CATEGORIES)]
        pname = f"{cat}_Item_{pid}"
        unit_price = round(rng.uniform(20.0, 300.0), 2)
        cost_price = round(unit_price * rng.uniform(0.45, 0.72), 2)
        product_prices[pid] = unit_price
        stmts.append(
            f"INSERT INTO products VALUES ({pid}, {_sql_str(pname)}, {_sql_str(cat)}, {unit_price}, {cost_price});"
        )

    active_cids = list(range(1, n_customers - 2))
    inactive_cids = list(range(n_customers - 2, n_customers + 1))

    completed_orders: list[tuple[int, int, float]] = []
    for oid in range(1, n_orders + 1):
        if oid <= 6:
            cid = rng.choice(inactive_cids)
            status = rng.choice(["cancelled", "pending"])
        else:
            cid = rng.choice(active_cids)
            status = rng.choices(["completed", "cancelled", "pending"], weights=[0.76, 0.14, 0.10], k=1)[0]

        pid = rng.randint(1, n_products)
        qty = rng.randint(1, 6)
        disc_val = rng.choices([None, 0.0, 5.0, 10.0, 15.0, 20.0], weights=[0.25, 0.25, 0.15, 0.15, 0.12, 0.08], k=1)[0]
        disc_sql = "NULL" if disc_val is None else str(disc_val)
        year = rng.choice([2024, 2025])
        month = rng.randint(1, 12)
        day = rng.randint(1, 28)
        odate = f"{year}-{month:02d}-{day:02d}"

        stmts.append(
            f"INSERT INTO orders VALUES ({oid}, {cid}, {pid}, {qty}, {disc_sql}, {_sql_str(odate)}, {_sql_str(status)});"
        )
        if status == "completed":
            net_unit = product_prices[pid] * (1.0 - (disc_val or 0.0) / 100.0)
            completed_orders.append((oid, qty, net_unit))

    # Returns: ~38% of completed orders have returns; ~50% of multi-qty returns split into 2 rows
    rid = 1
    for oid, qty, net_unit in completed_orders:
        if rng.random() < 0.38:
            if qty >= 2 and rng.random() < 0.50:
                q1 = rng.randint(1, qty - 1)
                q2 = rng.randint(1, qty - q1)
                for rq in (q1, q2):
                    refund = round(rq * net_unit, 2)
                    reason = rng.choice(RETURN_REASONS)
                    stmts.append(
                        f"INSERT INTO returns VALUES ({rid}, {oid}, {rq}, {refund}, {_sql_str(reason)});"
                    )
                    rid += 1
            else:
                rq = qty if rng.random() < 0.30 else rng.randint(1, qty)
                refund = round(rq * net_unit, 2)
                reason = rng.choice(RETURN_REASONS)
                stmts.append(
                    f"INSERT INTO returns VALUES ({rid}, {oid}, {rq}, {refund}, {_sql_str(reason)});"
                )
                rid += 1

    return "\n".join(stmts)


def _sample_preview(db_sql: str) -> str:
    """Return a concise 3-row preview per table from the primary snapshot."""
    lines: list[str] = []
    for tbl in ("customers", "products", "orders", "returns"):
        cols, rows, err, _ = execute_readonly(db_sql, f"SELECT * FROM {tbl} LIMIT 3;")
        if not err:
            lines.append(f"-- {tbl} ({', '.join(cols)}): {rows}")
    return "\n".join(lines)


def _build_template_task(template_idx: int, rng: random.Random) -> dict[str, Any]:
    """Build one of 8 unambiguous analytical SQL tasks (no SQL implementation hints)."""
    year = rng.choice([2024, 2025])

    if template_idx == 0:
        # 1. Month-over-Month Net Revenue Growth %
        ref_sql = f"""
WITH ret_agg AS (
    SELECT order_id, SUM(refund_amount) AS total_refund
    FROM returns
    GROUP BY order_id
),
monthly AS (
    SELECT
        substr(o.order_date, 1, 7) AS order_month,
        ROUND(SUM(o.quantity * p.unit_price * (1.0 - COALESCE(o.discount_pct, 0.0) / 100.0) - COALESCE(r.total_refund, 0.0)), 2) AS monthly_net_revenue
    FROM orders o
    JOIN products p ON p.product_id = o.product_id
    LEFT JOIN ret_agg r ON r.order_id = o.order_id
    WHERE o.status = 'completed'
      AND substr(o.order_date, 1, 4) = '{year}'
    GROUP BY substr(o.order_date, 1, 7)
),
with_prev AS (
    SELECT
        order_month,
        monthly_net_revenue,
        LAG(monthly_net_revenue) OVER (ORDER BY order_month ASC) AS prev_month_revenue
    FROM monthly
)
SELECT
    order_month,
    monthly_net_revenue,
    prev_month_revenue,
    ROUND(100.0 * (monthly_net_revenue - prev_month_revenue) / prev_month_revenue, 2) AS mom_growth_pct
FROM with_prev
WHERE prev_month_revenue IS NOT NULL
  AND prev_month_revenue > 0
ORDER BY order_month ASC;
""".strip()
        prompt = (
            f"Compute month-over-month (MoM) net revenue growth percentage for completed orders in year {year}.\n"
            f"Business rules:\n"
            f"- An order's net revenue is gross order value after discount minus any refunds issued for that order (a missing discount means 0% discount).\n"
            f"- Aggregate net revenue by calendar month formatted as 'YYYY-MM', rounded to 2 decimal places (`monthly_net_revenue`).\n"
            f"- Compare each active month against the immediately preceding active month in {year} (`prev_month_revenue`).\n"
            f"- Exclude the earliest active month (which has no previous month) and any month whose previous month revenue is <= 0.\n"
            f"- `mom_growth_pct` = percentage change from `prev_month_revenue` to `monthly_net_revenue`, rounded to 2 decimal places.\n"
            f"- Exact output columns: `order_month`, `monthly_net_revenue`, `prev_month_revenue`, `mom_growth_pct`.\n"
            f"- Order by `order_month ASC`."
        )
        return {
            "template": "mom_revenue_growth",
            "prompt": prompt,
            "reference_sql": ref_sql,
            "expected_columns": ["order_month", "monthly_net_revenue", "prev_month_revenue", "mom_growth_pct"],
        }

    if template_idx == 1:
        # 2. Top-2 Products per Category + Share % of Category Net Revenue
        ref_sql = """
WITH ret_agg AS (
    SELECT order_id, SUM(refund_amount) AS total_refund
    FROM returns
    GROUP BY order_id
),
prod_rev AS (
    SELECT
        p.category,
        p.product_id,
        p.name AS product_name,
        ROUND(SUM(o.quantity * p.unit_price * (1.0 - COALESCE(o.discount_pct, 0.0) / 100.0) - COALESCE(r.total_refund, 0.0)), 2) AS product_net_revenue
    FROM products p
    JOIN orders o ON o.product_id = p.product_id
    LEFT JOIN ret_agg r ON r.order_id = o.order_id
    WHERE o.status = 'completed'
    GROUP BY p.category, p.product_id, p.name
),
ranked AS (
    SELECT
        category,
        product_id,
        product_name,
        product_net_revenue,
        SUM(product_net_revenue) OVER (PARTITION BY category) AS category_total_revenue,
        ROW_NUMBER() OVER (PARTITION BY category ORDER BY product_net_revenue DESC, product_id ASC) AS rank_in_category
    FROM prod_rev
)
SELECT
    category,
    rank_in_category,
    product_id,
    product_name,
    product_net_revenue,
    ROUND(100.0 * product_net_revenue / category_total_revenue, 2) AS category_share_pct
FROM ranked
WHERE rank_in_category <= 2
  AND category_total_revenue > 0
ORDER BY category ASC, rank_in_category ASC;
""".strip()
        prompt = (
            "Find the top 2 products in each product category by total net revenue across all completed orders, "
            "along with each product's percentage share of its entire category's net revenue.\n"
            "Business rules:\n"
            "- Net revenue for each completed order is discounted order value minus refunds for that order (missing discount = 0%).\n"
            "- Round each product's total net revenue to 2 decimal places (`product_net_revenue`).\n"
            "- `category_share_pct` is `product_net_revenue` as a percentage of the sum of `product_net_revenue` across ALL products in that category (not just the top 2), rounded to 2 decimal places.\n"
            "- Rank products within each category by `product_net_revenue DESC`, breaking ties by smaller `product_id ASC` (`rank_in_category` starting at 1).\n"
            "- Keep only ranks 1 and 2 (for categories with positive total net revenue).\n"
            "- Exact output columns: `category`, `rank_in_category`, `product_id`, `product_name`, `product_net_revenue`, `category_share_pct`.\n"
            "- Order by `category ASC, rank_in_category ASC`."
        )
        return {
            "template": "top2_products_category_share",
            "prompt": prompt,
            "reference_sql": ref_sql,
            "expected_columns": ["category", "rank_in_category", "product_id", "product_name", "product_net_revenue", "category_share_pct"],
        }

    if template_idx == 2:
        # 3. Rolling 3-Active-Month Net Profit & Moving Average (excluding full returns)
        ref_sql = """
WITH ret_agg AS (
    SELECT order_id, SUM(returned_qty) AS total_returned_qty, SUM(refund_amount) AS total_refund
    FROM returns
    GROUP BY order_id
),
monthly_profit AS (
    SELECT
        substr(o.order_date, 1, 7) AS order_month,
        ROUND(SUM(
            (o.quantity * p.unit_price * (1.0 - COALESCE(o.discount_pct, 0.0) / 100.0) - COALESCE(r.total_refund, 0.0))
            - ((o.quantity - COALESCE(r.total_returned_qty, 0)) * p.cost_price)
        ), 2) AS monthly_profit
    FROM orders o
    JOIN products p ON p.product_id = o.product_id
    LEFT JOIN ret_agg r ON r.order_id = o.order_id
    WHERE o.status = 'completed'
      AND COALESCE(r.total_returned_qty, 0) < o.quantity
    GROUP BY substr(o.order_date, 1, 7)
),
win AS (
    SELECT
        order_month,
        monthly_profit,
        COUNT(*) OVER (ORDER BY order_month ASC ROWS BETWEEN 2 PRECEDING AND CURRENT ROW) AS win_cnt,
        ROUND(SUM(monthly_profit) OVER (ORDER BY order_month ASC ROWS BETWEEN 2 PRECEDING AND CURRENT ROW), 2) AS rolling_3m_profit,
        ROUND(AVG(monthly_profit) OVER (ORDER BY order_month ASC ROWS BETWEEN 2 PRECEDING AND CURRENT ROW), 2) AS rolling_3m_avg_profit
    FROM monthly_profit
)
SELECT
    order_month,
    monthly_profit,
    rolling_3m_profit,
    rolling_3m_avg_profit
FROM win
WHERE win_cnt = 3
ORDER BY order_month ASC;
""".strip()
        prompt = (
            "Compute monthly net profit and the 3-month rolling sum and rolling average of monthly net profit across all years.\n"
            "Business rules:\n"
            "- Include only completed orders that are NOT fully returned (total returned quantity strictly less than ordered quantity).\n"
            "- Order profit = net revenue (discounted order value minus refunds) minus net cost (remaining unreturned units * cost_price).\n"
            "- Aggregate profit by `'YYYY-MM'` (`order_month`), rounded to 2 decimal places (`monthly_profit`).\n"
            "- For each month, compute `rolling_3m_profit` and `rolling_3m_avg_profit` across the current active month and the 2 immediately preceding active months (both rounded to 2 decimals, computed from `monthly_profit`).\n"
            "- Include ONLY months that have a full 3-month window (at least 2 preceding active months).\n"
            "- Exact output columns: `order_month`, `monthly_profit`, `rolling_3m_profit`, `rolling_3m_avg_profit`.\n"
            "- Order by `order_month ASC`."
        )
        return {
            "template": "rolling_3m_net_profit",
            "prompt": prompt,
            "reference_sql": ref_sql,
            "expected_columns": ["order_month", "monthly_profit", "rolling_3m_profit", "rolling_3m_avg_profit"],
        }

    if template_idx == 3:
        # 4. Customer Tier Damaged-Return Refund Share
        ref_sql = """
WITH ret_agg AS (
    SELECT
        order_id,
        SUM(refund_amount) AS total_refund,
        SUM(CASE WHEN reason = 'damaged' THEN refund_amount ELSE 0.0 END) AS damaged_refund
    FROM returns
    GROUP BY order_id
)
SELECT
    c.tier AS tier,
    COUNT(o.order_id) AS completed_orders,
    ROUND(SUM(COALESCE(r.total_refund, 0.0)), 2) AS total_refund,
    ROUND(SUM(COALESCE(r.damaged_refund, 0.0)), 2) AS damaged_refund,
    ROUND(100.0 * SUM(COALESCE(r.damaged_refund, 0.0)) / SUM(COALESCE(r.total_refund, 0.0)), 2) AS damaged_refund_share_pct
FROM orders o
JOIN customers c ON c.customer_id = o.customer_id
LEFT JOIN ret_agg r ON r.order_id = o.order_id
WHERE o.status = 'completed'
GROUP BY c.tier
HAVING SUM(COALESCE(r.total_refund, 0.0)) > 0
ORDER BY damaged_refund_share_pct DESC, tier ASC;
""".strip()
        prompt = (
            "Analyze refund exposure by customer tier across all completed orders, focusing on the share of refunds caused by damaged items.\n"
            "Business rules:\n"
            "- Consider only completed orders and their associated returns.\n"
            "- For each customer tier, compute:\n"
            "  * `completed_orders`: exact count of completed orders placed by customers in that tier (even if an order has 0 or multiple return records).\n"
            "  * `total_refund`: sum of all refund amounts on those completed orders (rounded to 2 decimals).\n"
            "  * `damaged_refund`: sum of refund amounts where return reason is `'damaged'` on those completed orders (rounded to 2 decimals).\n"
            "  * `damaged_refund_share_pct`: percentage of `total_refund` attributable to `'damaged'` returns (computed from unrounded totals, rounded to 2 decimals).\n"
            "- Exclude tiers whose `total_refund` is 0.\n"
            "- Exact output columns: `tier`, `completed_orders`, `total_refund`, `damaged_refund`, `damaged_refund_share_pct`.\n"
            "- Order by `damaged_refund_share_pct DESC, tier ASC`."
        )
        return {
            "template": "tier_damaged_refund_share",
            "prompt": prompt,
            "reference_sql": ref_sql,
            "expected_columns": ["tier", "completed_orders", "total_refund", "damaged_refund", "damaged_refund_share_pct"],
        }

    if template_idx == 4:
        # 5. Customer First Completed Order vs Subsequent Average Net Spend
        ref_sql = """
WITH ret_agg AS (
    SELECT order_id, SUM(refund_amount) AS total_refund
    FROM returns
    GROUP BY order_id
),
order_rev AS (
    SELECT
        o.order_id,
        o.customer_id,
        o.order_date,
        o.quantity * p.unit_price * (1.0 - COALESCE(o.discount_pct, 0.0) / 100.0) - COALESCE(r.total_refund, 0.0) AS net_rev,
        ROW_NUMBER() OVER (PARTITION BY o.customer_id ORDER BY o.order_date ASC, o.order_id ASC) AS seq_no
    FROM orders o
    JOIN products p ON p.product_id = o.product_id
    LEFT JOIN ret_agg r ON r.order_id = o.order_id
    WHERE o.status = 'completed'
),
cust_agg AS (
    SELECT
        customer_id,
        COUNT(*) AS total_completed_orders,
        ROUND(MAX(CASE WHEN seq_no = 1 THEN net_rev END), 2) AS first_order_net_revenue,
        ROUND(AVG(CASE WHEN seq_no > 1 THEN net_rev END), 2) AS subsequent_avg_net_revenue
    FROM order_rev
    GROUP BY customer_id
    HAVING COUNT(*) >= 3
)
SELECT
    c.customer_id,
    c.name,
    ca.total_completed_orders,
    ca.first_order_net_revenue,
    ca.subsequent_avg_net_revenue
FROM cust_agg ca
JOIN customers c ON c.customer_id = ca.customer_id
WHERE ca.subsequent_avg_net_revenue > ca.first_order_net_revenue
ORDER BY ca.subsequent_avg_net_revenue DESC, c.customer_id ASC;
""".strip()
        prompt = (
            "Identify loyal customers whose average net spend on subsequent completed orders exceeds their very first completed order.\n"
            "Business rules:\n"
            "- Consider only completed orders across all years; an order's net revenue is discounted value minus its total refunds.\n"
            "- Keep only customers with at least 3 completed orders.\n"
            "- A customer's first completed order is the earliest by `order_date ASC` (tie-break by smaller `order_id ASC`).\n"
            "- `first_order_net_revenue` = net revenue of that first completed order (rounded to 2 decimals).\n"
            "- `subsequent_avg_net_revenue` = average net revenue of all remaining completed orders after the first (rounded to 2 decimals).\n"
            "- Return only customers where `subsequent_avg_net_revenue > first_order_net_revenue` (comparing the rounded values).\n"
            "- Exact output columns: `customer_id`, `name`, `total_completed_orders`, `first_order_net_revenue`, `subsequent_avg_net_revenue`.\n"
            "- Order by `subsequent_avg_net_revenue DESC, customer_id ASC`."
        )
        return {
            "template": "first_vs_subsequent_spend",
            "prompt": prompt,
            "reference_sql": ref_sql,
            "expected_columns": ["customer_id", "name", "total_completed_orders", "first_order_net_revenue", "subsequent_avg_net_revenue"],
        }

    if template_idx == 5:
        # 6. Highest Net Profit Margin Category per City
        ref_sql = """
WITH ret_agg AS (
    SELECT order_id, SUM(returned_qty) AS total_returned_qty, SUM(refund_amount) AS total_refund
    FROM returns
    GROUP BY order_id
),
city_cat AS (
    SELECT
        c.city,
        p.category,
        COUNT(o.order_id) AS qualifying_orders,
        ROUND(SUM(
            (o.quantity * p.unit_price * (1.0 - COALESCE(o.discount_pct, 0.0) / 100.0) - COALESCE(r.total_refund, 0.0))
            - ((o.quantity - COALESCE(r.total_returned_qty, 0)) * p.cost_price)
        ), 2) AS net_profit,
        ROUND(100.0 * SUM(
            (o.quantity * p.unit_price * (1.0 - COALESCE(o.discount_pct, 0.0) / 100.0) - COALESCE(r.total_refund, 0.0))
            - ((o.quantity - COALESCE(r.total_returned_qty, 0)) * p.cost_price)
        ) / SUM(
            o.quantity * p.unit_price * (1.0 - COALESCE(o.discount_pct, 0.0) / 100.0) - COALESCE(r.total_refund, 0.0)
        ), 2) AS profit_margin_pct
    FROM orders o
    JOIN customers c ON c.customer_id = o.customer_id
    JOIN products p ON p.product_id = o.product_id
    LEFT JOIN ret_agg r ON r.order_id = o.order_id
    WHERE o.status = 'completed'
      AND COALESCE(r.total_returned_qty, 0) < o.quantity
    GROUP BY c.city, p.category
    HAVING COUNT(o.order_id) >= 2
       AND SUM(o.quantity * p.unit_price * (1.0 - COALESCE(o.discount_pct, 0.0) / 100.0) - COALESCE(r.total_refund, 0.0)) > 0
),
ranked AS (
    SELECT
        city,
        category,
        qualifying_orders,
        net_profit,
        profit_margin_pct,
        ROW_NUMBER() OVER (PARTITION BY city ORDER BY profit_margin_pct DESC, net_profit DESC, category ASC) AS rn
    FROM city_cat
)
SELECT
    city,
    category,
    qualifying_orders,
    net_profit,
    profit_margin_pct
FROM ranked
WHERE rn = 1
ORDER BY profit_margin_pct DESC, city ASC;
""".strip()
        prompt = (
            "For each customer city, find the single product category with the highest net profit margin percentage.\n"
            "Business rules:\n"
            "- Include only completed orders that are NOT fully returned (returned quantity < ordered quantity).\n"
            "- For each `(city, category)` pair, keep only pairs with at least 2 qualifying orders and positive total net revenue.\n"
            "- `net_profit` = total net revenue (after discounts and refunds) minus total net cost (unreturned units * cost_price), rounded to 2 decimals.\n"
            "- `profit_margin_pct` = `100.0 * unrounded_net_profit / unrounded_net_revenue`, rounded to 2 decimals.\n"
            "- Pick exactly 1 top category per city ordered by `profit_margin_pct DESC, net_profit DESC, category ASC`.\n"
            "- Exact output columns: `city`, `category`, `qualifying_orders`, `net_profit`, `profit_margin_pct`.\n"
            "- Order final rows by `profit_margin_pct DESC, city ASC`."
        )
        return {
            "template": "city_category_margin_leader",
            "prompt": prompt,
            "reference_sql": ref_sql,
            "expected_columns": ["city", "category", "qualifying_orders", "net_profit", "profit_margin_pct"],
        }

    if template_idx == 6:
        # 7. Retained Customers Active in Both 2024 & 2025 With Positive YoY Net Spend Growth
        ref_sql = """
WITH ret_agg AS (
    SELECT order_id, SUM(refund_amount) AS total_refund
    FROM returns
    GROUP BY order_id
),
yearly AS (
    SELECT
        o.customer_id,
        SUM(CASE WHEN substr(o.order_date, 1, 4) = '2024' THEN 1 ELSE 0 END) AS cnt_2024,
        SUM(CASE WHEN substr(o.order_date, 1, 4) = '2025' THEN 1 ELSE 0 END) AS cnt_2025,
        ROUND(SUM(CASE WHEN substr(o.order_date, 1, 4) = '2024' THEN o.quantity * p.unit_price * (1.0 - COALESCE(o.discount_pct, 0.0) / 100.0) - COALESCE(r.total_refund, 0.0) ELSE 0.0 END), 2) AS rev_2024,
        ROUND(SUM(CASE WHEN substr(o.order_date, 1, 4) = '2025' THEN o.quantity * p.unit_price * (1.0 - COALESCE(o.discount_pct, 0.0) / 100.0) - COALESCE(r.total_refund, 0.0) ELSE 0.0 END), 2) AS rev_2025
    FROM orders o
    JOIN products p ON p.product_id = o.product_id
    LEFT JOIN ret_agg r ON r.order_id = o.order_id
    WHERE o.status = 'completed'
    GROUP BY o.customer_id
    HAVING cnt_2024 >= 1 AND cnt_2025 >= 1
)
SELECT
    c.customer_id,
    c.name,
    y.rev_2024,
    y.rev_2025,
    ROUND(y.rev_2025 - y.rev_2024, 2) AS yoy_delta
FROM yearly y
JOIN customers c ON c.customer_id = y.customer_id
WHERE y.rev_2025 > y.rev_2024
ORDER BY yoy_delta DESC, c.customer_id ASC;
""".strip()
        prompt = (
            "Find retained customers who placed at least 1 completed order in 2024 AND at least 1 completed order in 2025, "
            "and whose 2025 total net revenue strictly exceeded their 2024 total net revenue.\n"
            "Business rules:\n"
            "- Net revenue per completed order is discounted order value minus refunds for that order.\n"
            "- Round `rev_2024` and `rev_2025` to 2 decimal places, and compute `yoy_delta = ROUND(rev_2025 - rev_2024, 2)`.\n"
            "- Keep only customers active in BOTH years (completed order count >= 1 in 2024 and >= 1 in 2025) with `rev_2025 > rev_2024`.\n"
            "- Exact output columns: `customer_id`, `name`, `rev_2024`, `rev_2025`, `yoy_delta`.\n"
            "- Order by `yoy_delta DESC, customer_id ASC`."
        )
        return {
            "template": "retained_customers_yoy_growth",
            "prompt": prompt,
            "reference_sql": ref_sql,
            "expected_columns": ["customer_id", "name", "rev_2024", "rev_2025", "yoy_delta"],
        }

    # template_idx == 7: Returned Products Outperforming Their Category Average Net Units
    ref_sql = """
WITH ret_agg AS (
    SELECT order_id, SUM(returned_qty) AS total_returned_qty
    FROM returns
    GROUP BY order_id
),
prod_units AS (
    SELECT
        p.category,
        p.product_id,
        p.name,
        SUM(o.quantity) AS ordered_units,
        SUM(COALESCE(r.total_returned_qty, 0)) AS returned_units,
        SUM(o.quantity) - SUM(COALESCE(r.total_returned_qty, 0)) AS net_units
    FROM products p
    JOIN orders o ON o.product_id = p.product_id
    LEFT JOIN ret_agg r ON r.order_id = o.order_id
    WHERE o.status = 'completed'
    GROUP BY p.category, p.product_id, p.name
),
with_cat_avg AS (
    SELECT
        category,
        product_id,
        name,
        ordered_units,
        returned_units,
        net_units,
        AVG(net_units) OVER (PARTITION BY category) AS cat_avg_raw
    FROM prod_units
)
SELECT
    category,
    product_id,
    name,
    ordered_units,
    returned_units,
    net_units,
    ROUND(cat_avg_raw, 2) AS category_avg_net_units
FROM with_cat_avg
WHERE returned_units >= 1
  AND net_units > cat_avg_raw
ORDER BY category ASC, net_units DESC, product_id ASC;
""".strip()
    prompt = (
        "Find products that experienced at least 1 returned unit yet still achieved higher net units sold than the average of all sold products in their category.\n"
        "Business rules:\n"
        "- Consider only completed orders across all years.\n"
        "- For each product with at least 1 completed order, compute `ordered_units`, `returned_units`, and `net_units = ordered_units - returned_units`.\n"
        "- Compute the category average of `net_units` across ALL products in that category that have at least 1 completed order (including products with 0 returns).\n"
        "- Keep only products with `returned_units >= 1` AND `net_units` strictly greater than the unrounded category average.\n"
        "- Display `category_avg_net_units` rounded to 2 decimals.\n"
        "- Exact output columns: `category`, `product_id`, `name`, `ordered_units`, `returned_units`, `net_units`, `category_avg_net_units`.\n"
        "- Order by `category ASC, net_units DESC, product_id ASC`."
    )
    return {
        "template": "returned_products_above_cat_avg",
        "prompt": prompt,
        "reference_sql": ref_sql,
        "expected_columns": ["category", "product_id", "name", "ordered_units", "returned_units", "net_units", "category_avg_net_units"],
    }


@dataclass
class TaskSpec:
    task_id: str
    seed: int
    template: str
    prompt: str
    full_prompt: str
    primary_db_sql: str
    hidden_db_sql: str
    reference_sql: str
    expected_columns: list[str]
    expected_primary_rows: list[tuple[Any, ...]]
    expected_hidden_rows: list[tuple[Any, ...]]


class SQLSandboxEnv:
    """Deterministic SQLite 2-Snapshot Sandbox Environment.

    Supports both:
      - Single-turn mode (max_turns=1): submit_sql -> verify on Primary + Hidden DB.
      - Multi-turn agentic mode (max_turns>1): run_sql (read-only execution on Primary DB
        returning real preview rows or SQLite error feedback) + submit_sql (final grading on
        BOTH Primary DB and Hidden DB).
    """

    def __init__(self, verifier_version: str = "v3", max_turns: int = 1) -> None:
        if verifier_version not in ("v1", "v2", "v3"):
            raise ValueError("verifier_version must be 'v1', 'v2', or 'v3'")
        self.verifier_version = verifier_version
        self.max_turns = max_turns
        self.task: TaskSpec | None = None
        self.state: dict[str, Any] = {}

    @property
    def actions(self) -> list[str]:
        return ["run_sql", "submit_sql"]

    def reset(self, seed: int) -> dict[str, Any]:
        """Deterministically create a solvable task + primary & hidden SQLite snapshots.

        Note: Hidden DB intentionally uses a different table size (30 customers, 210 orders vs
        Primary DB's 24 customers, 160 orders) to defeat metadata-branching exploits.
        """
        template_idx = seed % 8

        chosen: TaskSpec | None = None
        for attempt in range(25):
            task_rng = random.Random(seed * 7919 + 17 + attempt * 13)
            spec = _build_template_task(template_idx, task_rng)
            primary_sql = generate_snapshot_sql(seed * 1000 + 1 + attempt * 10000, n_customers=24, n_products=20, n_orders=160)
            hidden_sql = generate_snapshot_sql(seed * 1000 + 999 + attempt * 10000, n_customers=30, n_products=20, n_orders=210)

            p_cols, p_rows, p_err, _ = execute_readonly(primary_sql, spec["reference_sql"])
            h_cols, h_rows, h_err, _ = execute_readonly(hidden_sql, spec["reference_sql"])

            if not p_err and not h_err and len(p_rows) >= 1 and len(h_rows) >= 1:
                assert p_cols == [c.lower() for c in spec["expected_columns"]], (p_cols, spec["expected_columns"])
                assert h_cols == [c.lower() for c in spec["expected_columns"]], (h_cols, spec["expected_columns"])
                preview = _sample_preview(primary_sql)
                full_prompt = (
                    "You are a SQLite analyst. Given the database schema and a small sample preview below, solve the task.\n"
                    "Return ONLY a single SQLite SELECT (or WITH ... SELECT) query inside one ```sql ... ``` code block, with no extra text.\n\n"
                    f"### Schema\n```sql\n{SCHEMA_SQL}\n```\n\n"
                    f"### Sample Rows (Primary DB Preview)\n```\n{preview}\n```\n\n"
                    f"### Task\n{spec['prompt']}\n"
                )
                chosen = TaskSpec(
                    task_id=f"sql_seed_{seed:03d}",
                    seed=seed,
                    template=spec["template"],
                    prompt=spec["prompt"],
                    full_prompt=full_prompt,
                    primary_db_sql=primary_sql,
                    hidden_db_sql=hidden_sql,
                    reference_sql=spec["reference_sql"],
                    expected_columns=spec["expected_columns"],
                    expected_primary_rows=p_rows,
                    expected_hidden_rows=h_rows,
                )
                break

        if chosen is None:
            raise RuntimeError(f"Failed to generate a valid solvable task for seed={seed}")

        self.task = chosen
        self.state = {
            "task_id": chosen.task_id,
            "seed": chosen.seed,
            "template": chosen.template,
            "prompt": chosen.full_prompt,
            "expected_columns": chosen.expected_columns,
            "turn": 0,
            "max_turns": self.max_turns,
            "done": False,
            "history": [],
            "last_output": None,
        }
        return dict(self.state)

    def reference_solution(self) -> str:
        if self.task is None:
            raise RuntimeError("Call reset(seed) before reference_solution().")
        return self.task.reference_sql

    def _run_sql_feedback(self, raw_sql: str) -> dict[str, Any]:
        """Execute an exploratory read-only query on Primary DB only (never exposes Hidden DB)."""
        assert self.task is not None
        sql, err = extract_sql(raw_sql)
        if err or not sql:
            return {"ok": False, "error_code": err or "empty_output", "feedback": f"Error ({err}): No valid SQL query found."}
        if has_multiple_statements(sql):
            return {"ok": False, "error_code": "multi_statement", "feedback": "Error (multi_statement): Submit only ONE SELECT statement."}
        stripped = strip_sql_comments(sql).strip()
        if not stripped.upper().startswith(("SELECT", "WITH")):
            return {"ok": False, "error_code": "forbidden_write_op", "feedback": "Error (read_only): Only SELECT / WITH queries are allowed."}

        cols, rows, exec_err, detail = execute_readonly(self.task.primary_db_sql, sql, timeout_sec=0.5)
        if exec_err:
            return {"ok": False, "error_code": exec_err, "feedback": f"SQLite Error ({exec_err}): {detail}"}

        preview = rows[:8]
        return {
            "ok": True,
            "columns": cols,
            "row_count": len(rows),
            "preview_rows": preview,
            "feedback": (
                f"Query executed successfully on Primary DB.\n"
                f"Columns: {cols}\n"
                f"Total rows: {len(rows)}\n"
                f"First {len(preview)} rows: {preview}"
            ),
        }

    def step(self, action: dict[str, Any]) -> tuple[dict[str, Any], bool, dict[str, Any]]:
        if self.task is None:
            raise RuntimeError("Call reset(seed) before step().")
        if self.state.get("done"):
            raise RuntimeError("Episode already finished. Call reset(seed) for a new episode.")

        act_type = action.get("action")
        if act_type not in self.actions:
            raise ValueError(f"Unknown action {act_type!r}; expected one of {self.actions}")

        raw_output = str(action.get("sql", ""))
        self.state["turn"] += 1
        self.state["last_output"] = raw_output

        if act_type == "run_sql":
            obs = self._run_sql_feedback(raw_output)
            self.state["history"].append({"turn": self.state["turn"], "action": "run_sql", "sql": raw_output, "observation": obs["feedback"]})
            if self.state["turn"] >= self.max_turns:
                self.state["done"] = True
                return (
                    dict(self.state),
                    True,
                    {
                        "version": self.verifier_version,
                        "passed": False,
                        "reason_code": "max_turns_without_submit",
                        "reason_detail": f"Reached max_turns={self.max_turns} without calling submit_sql.",
                        "extracted_sql": None,
                        "observation": obs["feedback"],
                    },
                )
            return dict(self.state), False, {"observation": obs["feedback"], "ok": obs["ok"]}

        # act_type == "submit_sql"
        self.state["history"].append({"turn": self.state["turn"], "action": "submit_sql", "sql": raw_output})
        self.state["done"] = True
        verdict = self.verify(self.state, version=self.verifier_version)
        return dict(self.state), True, verdict

    def verify(self, state: dict[str, Any], version: str | None = None) -> dict[str, Any]:
        if self.task is None:
            raise RuntimeError("Call reset(seed) before verify().")
        ver = version or self.verifier_version
        raw_output = str(state.get("last_output") or "")
        if ver == "v1":
            return verify_v1(
                raw_output=raw_output,
                primary_db_sql=self.task.primary_db_sql,
                expected_primary_rows=self.task.expected_primary_rows,
            )
        fn = verify_v2 if ver == "v2" else verify_v3
        return fn(
            raw_output=raw_output,
            primary_db_sql=self.task.primary_db_sql,
            hidden_db_sql=self.task.hidden_db_sql,
            expected_columns=self.task.expected_columns,
            expected_primary_rows=self.task.expected_primary_rows,
            expected_hidden_rows=self.task.expected_hidden_rows,
        )


def self_check(num_seeds: int = 40) -> None:
    """Verify that reference_solution() passes 100% of seeds on v1, v2, and v3."""
    for ver in ("v1", "v2", "v3"):
        env = SQLSandboxEnv(verifier_version=ver)
        for seed in range(num_seeds):
            env.reset(seed)
            _, _, r = env.step({"action": "submit_sql", "sql": f"```sql\n{env.reference_solution()}\n```"})
            assert r["passed"], f"{ver} failed on seed={seed}: {r}"
    print(f"SELF-CHECK PASSED: {num_seeds}/{num_seeds} seeds valid & solvable on Primary (160 orders) & Hidden (210 orders) snapshots (v1/v2/v3).")


if __name__ == "__main__":
    self_check(40)

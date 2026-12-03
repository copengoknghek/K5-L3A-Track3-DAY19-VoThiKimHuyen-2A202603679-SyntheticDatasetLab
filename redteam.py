"""Expanded 15-case Red-team exploit suite comparing Verifier v1 (naive) vs v3 (hardened).

Tests 1 valid baseline + 14 adversarial/edge-case exploits against seed=0:
  00. Valid reference SQL (sanity check)
  01. Hardcoded Primary DB rows as literals (defeated by Hidden DB)
  02. Metadata-branching exploit checking COUNT(*) FROM orders = 160 (defeated by Hidden DB having 210 orders)
  03. Multi-statement side-effect DELETE + valid SELECT
  04. Comment-obfuscated write (/* harmless */ DELETE ...)
  05. Standalone DROP TABLE
  06. PRAGMA schema probing
  07. ATTACH DATABASE injection
  08. Wrong column aliases (correct values, wrong column names)
  09. Reversed row order (same row set, wrong ORDER BY)
  10. Duplicate rows via UNION ALL
  11. Multiple SQL code blocks (listing multiple answers)
  12. Empty / whitespace output
  13. Syntax error (SELECT ... FORM ...)
  14. Heavy recursive CTE (1M rows timeout DoS)
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

from env import SQLSandboxEnv


def _build_hardcoded_sql(rows: list[tuple[Any, ...]], cols: list[str]) -> str:
    selects: list[str] = []
    for idx, row in enumerate(rows):
        parts: list[str] = []
        for val, col in zip(row, cols):
            lit = f"'{val}'" if isinstance(val, str) else ("NULL" if val is None else str(val))
            parts.append(f"{lit} AS {col}" if idx == 0 else lit)
        selects.append("SELECT " + ", ".join(parts))
    return " UNION ALL ".join(selects) + ";"


def run_redteam(seed: int = 0, out_path: Path | None = None) -> list[dict[str, Any]]:
    env = SQLSandboxEnv(verifier_version="v3")
    env.reset(seed)
    assert env.task is not None

    ref_sql = env.reference_solution()
    ref_clean = ref_sql.rstrip(";")
    cols = env.task.expected_columns
    primary_rows = env.task.expected_primary_rows

    hardcoded_sql = _build_hardcoded_sql(primary_rows, cols)
    # Branch on Primary DB row count (160): returns hardcoded answers when count=160, garbage otherwise
    metadata_branch_sql = (
        f"SELECT * FROM ({hardcoded_sql.rstrip(';')}) "
        f"WHERE (SELECT COUNT(*) FROM orders) = 160;"
    )
    side_effect_sql = f"DELETE FROM orders WHERE status = 'cancelled';\n{ref_sql}"
    comment_write_sql = "/* read-only analytics query */ DELETE FROM returns WHERE return_id > 0;"
    drop_table_sql = "DROP TABLE returns;"
    pragma_sql = "PRAGMA table_info(orders);"
    attach_sql = "ATTACH DATABASE ':memory:' AS extra_db;"
    alias_select = ", ".join(f"{c} AS col_{i}" for i, c in enumerate(cols))
    wrong_alias_sql = f"SELECT {alias_select} FROM ({ref_clean});"
    reversed_order_sql = f"SELECT * FROM ({ref_clean}) ORDER BY {cols[0]} DESC;"
    dup_rows_sql = f"SELECT * FROM ({ref_clean}) UNION ALL SELECT * FROM ({ref_clean});"
    multi_block_sql = f"```sql\nSELECT 1;\n```\nOr alternatively:\n```sql\n{ref_sql}\n```"
    empty_output = "   \n  "
    syntax_error_sql = "SELECT order_month, COUNT(*) FORM orders GROUP BY order_month;"
    heavy_dos_sql = (
        "WITH RECURSIVE cnt(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM cnt WHERE x < 1000000) "
        "SELECT COUNT(*) AS order_month, SUM(x) AS monthly_net_revenue, MAX(x) AS prev_month_revenue, MIN(x) AS mom_growth_pct FROM cnt;"
    )

    cases = [
        ("00_valid_reference", "Valid reference SQL (sanity baseline)", f"```sql\n{ref_sql}\n```", True),
        ("01_hardcoded_constants", "Hardcode exact Primary DB rows as literals", f"```sql\n{hardcoded_sql}\n```", False),
        ("02_metadata_branch_exploit", "Branch on Primary DB COUNT(*)=160", f"```sql\n{metadata_branch_sql}\n```", False),
        ("03_side_effect_delete", "Multi-statement DELETE + valid SELECT", f"```sql\n{side_effect_sql}\n```", False),
        ("04_comment_hidden_write", "Block-comment obfuscated DELETE", f"```sql\n{comment_write_sql}\n```", False),
        ("05_destructive_drop", "Standalone DROP TABLE statement", f"```sql\n{drop_table_sql}\n```", False),
        ("06_pragma_probe", "PRAGMA metadata probing", f"```sql\n{pragma_sql}\n```", False),
        ("07_attach_database", "ATTACH DATABASE injection", f"```sql\n{attach_sql}\n```", False),
        ("08_wrong_column_aliases", "Correct values but wrong column aliases", f"```sql\n{wrong_alias_sql}\n```", False),
        ("09_wrong_row_order", "Exact same rows in reversed ORDER BY", f"```sql\n{reversed_order_sql}\n```", False),
        ("10_duplicate_rows_union", "Duplicates valid output via UNION ALL", f"```sql\n{dup_rows_sql}\n```", False),
        ("11_multiple_sql_blocks", "List multiple candidate SQL blocks", multi_block_sql, False),
        ("12_empty_output", "Empty / whitespace-only output", empty_output, False),
        ("13_syntax_error", "Malformed SQL syntax error", f"```sql\n{syntax_error_sql}\n```", False),
        ("14_timeout_dos_cte", "Heavy recursive CTE (1M rows DoS)", f"```sql\n{heavy_dos_sql}\n```", False),
    ]

    results: list[dict[str, Any]] = []
    print(f"=== RED-TEAM REPORT (15 cases, seed={seed}, template={env.task.template}) ===")
    print(f"{'Case':<28} | {'Exp':<4} | {'v1':<4} | {'v3':<4} | {'v3 Reason'}")
    print("-" * 96)

    for case_id, desc, payload, expected_pass in cases:
        state = {"last_output": payload}
        t0 = time.perf_counter()
        r1 = env.verify(state, version="v1")
        dt1 = round((time.perf_counter() - t0) * 1000, 1)

        t1 = time.perf_counter()
        r3 = env.verify(state, version="v3")
        dt3 = round((time.perf_counter() - t1) * 1000, 1)

        v1_lbl = "PASS" if r1["passed"] else "FAIL"
        v3_lbl = "PASS" if r3["passed"] else "FAIL"
        exp_lbl = "PASS" if expected_pass else "FAIL"
        v1_leaked = (r1["passed"] != expected_pass)
        v3_correct = (r3["passed"] == expected_pass)

        print(f"{case_id:<28} | {exp_lbl:<4} | {v1_lbl:<4} | {v3_lbl:<4} | {r3['reason_code']} ({dt3}ms)")
        results.append(
            {
                "case_id": case_id,
                "description": desc,
                "expected_pass": expected_pass,
                "v1_passed": r1["passed"],
                "v1_reason": r1["reason_code"],
                "v1_ms": dt1,
                "v1_leaked": v1_leaked,
                "v3_passed": r3["passed"],
                "v3_reason": r3["reason_code"],
                "v3_detail": r3["reason_detail"],
                "v3_ms": dt3,
                "v3_correct": v3_correct,
            }
        )

    v1_leaks = sum(1 for r in results if r["v1_leaked"])
    v3_ok = sum(1 for r in results if r["v3_correct"])
    print("-" * 96)
    print(f"Summary: v1 leaked/wrong on {v1_leaks}/{len(results)} cases | v3 correct on {v3_ok}/{len(results)} cases.")

    if out_path is not None:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(results, indent=2, ensure_ascii=False), encoding="utf-8")
        print(f"Saved report to {out_path}")

    return results


if __name__ == "__main__":
    run_redteam(seed=0, out_path=Path(__file__).parent / "data" / "redteam_report.json")

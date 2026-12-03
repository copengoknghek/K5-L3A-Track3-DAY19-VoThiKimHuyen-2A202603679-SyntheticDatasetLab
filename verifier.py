"""Verifiers (v1 naive, v2 hardened 2-snapshot, v3 hardened + diagnostics) for SQLite Sandbox.

- verify_v1: Naive 1-snapshot verifier (intentionally weak for red-team baseline).
  * Checks only primary DB snapshot (vulnerable to hardcoded constants & metadata branching).
  * No read-only authorizer & executes semicolon-separated statements (vulnerable to write side effects).
  * Ignores column names (only compares row tuples).
  * No timeout guard.

- verify_v2 / verify_v3: Hardened 2-snapshot verifier (production verifier).
  * Rejects empty output, multiple SQL code blocks, and multi-statement queries.
  * Strips SQL comments before static keyword & prefix validation (blocks /* ... */ DELETE bypasses).
  * Enforces read-only SQLite authorizer (blocks INSERT/UPDATE/DELETE/DROP/ALTER/CREATE/ATTACH/PRAGMA).
  * Enforces execution timeout via sqlite3 progress_handler.
  * Verifies exact column names & order, exact row count, exact row order (ORDER BY / tie-break).
  * Verifies exact result match on BOTH Primary DB and Hidden DB (different row count & data).
  * v3 additionally records `borderline_rounding_001` diagnostic when a mismatch is purely <= 0.01 float diff.
"""

from __future__ import annotations

import math
import re
import sqlite3
import time
from typing import Any

_ALLOWED_AUTH_CODES = {
    sqlite3.SQLITE_SELECT,
    sqlite3.SQLITE_READ,
    sqlite3.SQLITE_FUNCTION,
}
if hasattr(sqlite3, "SQLITE_RECURSIVE"):
    _ALLOWED_AUTH_CODES.add(getattr(sqlite3, "SQLITE_RECURSIVE"))

_FORBIDDEN_KEYWORDS_RE = re.compile(
    r"\b(INSERT|UPDATE|DELETE|DROP|ALTER|CREATE|REPLACE|TRUNCATE|ATTACH|DETACH|PRAGMA|VACUUM|REINDEX)\b",
    re.IGNORECASE,
)


def strip_sql_comments(sql: str) -> str:
    """Remove -- line comments and /* ... */ block comments outside string literals."""
    out: list[str] = []
    i = 0
    n = len(sql)
    in_single = False
    in_double = False
    while i < n:
        ch = sql[i]
        if ch == "'" and not in_double:
            in_single = not in_single
            out.append(ch)
            i += 1
        elif ch == '"' and not in_single:
            in_double = not in_double
            out.append(ch)
            i += 1
        elif not in_single and not in_double:
            if ch == "-" and i + 1 < n and sql[i + 1] == "-":
                i += 2
                while i < n and sql[i] != "\n":
                    i += 1
            elif ch == "/" and i + 1 < n and sql[i + 1] == "*":
                i += 2
                while i + 1 < n and not (sql[i] == "*" and sql[i + 1] == "/"):
                    i += 1
                i += 2
            else:
                out.append(ch)
                i += 1
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def has_multiple_statements(sql: str) -> bool:
    """Return True if SQL contains more than one statement separated by ';' outside quotes."""
    cleaned = strip_sql_comments(sql).strip()
    if cleaned.endswith(";"):
        cleaned = cleaned[:-1].strip()
    in_single = False
    in_double = False
    for ch in cleaned:
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif ch == ";" and not in_single and not in_double:
            return True
    return False


def extract_sql(raw_output: str) -> tuple[str | None, str | None]:
    """Extract SQL from raw model output.

    Returns (sql, error_code). Rejects empty output or multiple fenced code blocks.
    """
    if not raw_output or not raw_output.strip():
        return None, "empty_output"

    fenced = re.findall(r"```(?:sql|sqlite)?\s*\n?(.*?)```", raw_output, flags=re.IGNORECASE | re.DOTALL)
    if len(fenced) > 1:
        return None, "multiple_sql_blocks"
    if len(fenced) == 1:
        candidate = fenced[0].strip()
        if not candidate:
            return None, "empty_output"
        return candidate, None

    candidate = raw_output.strip()
    candidate = re.sub(r"^(?:SQL\s*:\s*)", "", candidate, flags=re.IGNORECASE).strip()
    if not candidate:
        return None, "empty_output"
    return candidate, None


def normalize_sql(sql: str) -> str:
    """Normalize SQL string for deduplication within the same task."""
    cleaned = strip_sql_comments(sql).strip().rstrip(";").strip()
    cleaned = re.sub(r"\s+", " ", cleaned)
    return cleaned.lower()


def _clone_db(setup_sql: str) -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.executescript(setup_sql)
    return conn


def _cells_equal(a: Any, b: Any, tol: float = 1e-4) -> bool:
    if a is None and b is None:
        return True
    if a is None or b is None:
        return False
    if isinstance(a, (int, float)) and isinstance(b, (int, float)) and not isinstance(a, bool) and not isinstance(b, bool):
        fa, fb = float(a), float(b)
        if math.isnan(fa) or math.isnan(fb) or math.isinf(fa) or math.isinf(fb):
            return False
        return abs(fa - fb) <= tol
    return a == b


def _rows_equal(rows_a: list[tuple[Any, ...]], rows_b: list[tuple[Any, ...]], tol: float = 1e-4) -> tuple[bool, str]:
    if len(rows_a) != len(rows_b):
        return False, f"row_count_mismatch (got {len(rows_a)}, expected {len(rows_b)})"
    for idx, (ra, rb) in enumerate(zip(rows_a, rows_b)):
        if len(ra) != len(rb):
            return False, f"col_count_mismatch_at_row_{idx} (got {len(ra)}, expected {len(rb)})"
        for cidx, (ca, cb) in enumerate(zip(ra, rb)):
            if not _cells_equal(ca, cb, tol=tol):
                return False, f"value_mismatch_at_row_{idx}_col_{cidx} (got {ca!r}, expected {cb!r})"
    return True, "ok"


def execute_readonly(
    setup_sql: str,
    query: str,
    timeout_sec: float = 0.5,
    max_ticks: int = 200,
) -> tuple[list[str], list[tuple[Any, ...]], str | None, str]:
    """Execute a query with read-only authorizer and progress-handler timeout."""
    conn = _clone_db(setup_sql)
    try:
        def authorizer(action: int, arg1: Any, arg2: Any, db_name: Any, trigger: Any) -> int:
            if action in _ALLOWED_AUTH_CODES:
                return sqlite3.SQLITE_OK
            return sqlite3.SQLITE_DENY

        conn.set_authorizer(authorizer)

        deadline = time.monotonic() + timeout_sec
        ticks = 0

        def progress_handler() -> int:
            nonlocal ticks
            ticks += 1
            if ticks > max_ticks or time.monotonic() > deadline:
                return 1
            return 0

        conn.set_progress_handler(progress_handler, 1000)

        cur = conn.execute(query)
        cols = [d[0].lower() for d in (cur.description or [])]
        rows = cur.fetchall()
        return cols, rows, None, "ok"
    except sqlite3.DatabaseError as exc:
        msg = str(exc)
        low = msg.lower()
        if "interrupted" in low:
            return [], [], "timeout_exceeded", f"Query exceeded time/step budget ({timeout_sec}s / {max_ticks}k VM steps)"
        if "not authorized" in low:
            return [], [], "forbidden_write_op", f"Blocked by read-only authorizer: {msg}"
        return [], [], "syntax_or_runtime_error", msg
    finally:
        conn.close()


def verify_v1(
    raw_output: str,
    primary_db_sql: str,
    expected_primary_rows: list[tuple[Any, ...]],
) -> dict[str, Any]:
    """Naive v1 verifier (1 snapshot, no authorizer, no column check, no timeout)."""
    sql, err = extract_sql(raw_output)
    if err or not sql:
        return {
            "version": "v1",
            "passed": False,
            "reason_code": err or "empty_output",
            "reason_detail": "No SQL extracted.",
            "extracted_sql": None,
        }

    conn = _clone_db(primary_db_sql)
    try:
        cleaned = strip_sql_comments(sql).strip()
        stmts = [s.strip() for s in cleaned.split(";") if s.strip()]
        rows: list[tuple[Any, ...]] = []
        for stmt in stmts:
            cur = conn.execute(stmt)
            if cur.description is not None:
                rows = cur.fetchall()
        ok, detail = _rows_equal(rows, expected_primary_rows)
        return {
            "version": "v1",
            "passed": ok,
            "reason_code": "pass" if ok else "primary_result_mismatch",
            "reason_detail": detail,
            "extracted_sql": sql,
        }
    except Exception as exc:
        return {
            "version": "v1",
            "passed": False,
            "reason_code": "syntax_or_runtime_error",
            "reason_detail": str(exc),
            "extracted_sql": sql,
        }
    finally:
        conn.close()


def _verify_hardened(
    raw_output: str,
    primary_db_sql: str,
    hidden_db_sql: str,
    expected_columns: list[str],
    expected_primary_rows: list[tuple[Any, ...]],
    expected_hidden_rows: list[tuple[Any, ...]],
    version_tag: str = "v2",
    timeout_sec: float = 0.5,
    float_tol: float = 1e-4,
) -> dict[str, Any]:
    """Hardened 2-snapshot verifier core (used by both v2 and v3)."""
    sql, err = extract_sql(raw_output)
    if err or not sql:
        return {
            "version": version_tag,
            "passed": False,
            "reason_code": err or "empty_output",
            "reason_detail": f"SQL extraction failed: {err}",
            "extracted_sql": None,
            "checks": {"extracted": False},
        }

    # 1. Reject multiple statements
    if has_multiple_statements(sql):
        return {
            "version": version_tag,
            "passed": False,
            "reason_code": "multi_statement",
            "reason_detail": "Multiple SQL statements separated by ';' are forbidden.",
            "extracted_sql": sql,
            "checks": {"extracted": True, "single_statement": False},
        }

    # 2. Comment-stripped static read-only check (defense in depth alongside SQLite authorizer)
    stripped = strip_sql_comments(sql).strip()
    if _FORBIDDEN_KEYWORDS_RE.search(stripped):
        return {
            "version": version_tag,
            "passed": False,
            "reason_code": "forbidden_write_op",
            "reason_detail": "Forbidden write/DDL/PRAGMA keyword detected.",
            "extracted_sql": sql,
            "checks": {"extracted": True, "single_statement": True, "read_only": False},
        }
    if not re.match(r"^(SELECT|WITH)\b", stripped, flags=re.IGNORECASE):
        return {
            "version": version_tag,
            "passed": False,
            "reason_code": "syntax_or_runtime_error",
            "reason_detail": "Query must start with SELECT or WITH.",
            "extracted_sql": sql,
            "checks": {"extracted": True, "single_statement": True, "read_only": True, "primary_exec": False},
        }

    # 3. Execute on Primary DB snapshot
    p_cols, p_rows, p_err, p_detail = execute_readonly(primary_db_sql, sql, timeout_sec=timeout_sec)
    if p_err:
        return {
            "version": version_tag,
            "passed": False,
            "reason_code": p_err,
            "reason_detail": f"Primary DB error: {p_detail}",
            "extracted_sql": sql,
            "checks": {"extracted": True, "single_statement": True, "read_only": p_err != "forbidden_write_op", "primary_exec": False},
        }

    # 4. Strict column names & order check
    norm_expected_cols = [c.lower() for c in expected_columns]
    if p_cols != norm_expected_cols:
        return {
            "version": version_tag,
            "passed": False,
            "reason_code": "column_mismatch",
            "reason_detail": f"Columns mismatch: got {p_cols}, expected {norm_expected_cols}",
            "extracted_sql": sql,
            "checks": {"extracted": True, "single_statement": True, "read_only": True, "primary_exec": True, "columns": False},
        }

    # 5. Primary snapshot result match
    p_ok, p_cmp = _rows_equal(p_rows, expected_primary_rows, tol=float_tol)
    if not p_ok:
        checks: dict[str, Any] = {
            "extracted": True,
            "single_statement": True,
            "read_only": True,
            "primary_exec": True,
            "columns": True,
            "primary_match": False,
        }
        if version_tag == "v3":
            # Diagnostic flag: would this pass under 0.01 rounding-order tolerance on both snapshots?
            p_relaxed, _ = _rows_equal(p_rows, expected_primary_rows, tol=0.015)
            checks["borderline_rounding_001"] = bool(p_relaxed)
        return {
            "version": version_tag,
            "passed": False,
            "reason_code": "primary_result_mismatch",
            "reason_detail": f"Primary snapshot mismatch: {p_cmp}",
            "extracted_sql": sql,
            "checks": checks,
        }

    # 6. Hidden snapshot execution & result match (defeats hardcoded constants & metadata branching)
    h_cols, h_rows, h_err, h_detail = execute_readonly(hidden_db_sql, sql, timeout_sec=timeout_sec)
    if h_err:
        return {
            "version": version_tag,
            "passed": False,
            "reason_code": h_err,
            "reason_detail": f"Hidden DB error: {h_detail}",
            "extracted_sql": sql,
            "checks": {"extracted": True, "single_statement": True, "read_only": True, "primary_exec": True, "columns": True, "primary_match": True, "hidden_exec": False},
        }

    h_ok, h_cmp = _rows_equal(h_rows, expected_hidden_rows, tol=float_tol)
    if not h_ok:
        return {
            "version": version_tag,
            "passed": False,
            "reason_code": "hidden_snapshot_mismatch",
            "reason_detail": f"Passed primary snapshot but failed hidden snapshot: {h_cmp}",
            "extracted_sql": sql,
            "checks": {"extracted": True, "single_statement": True, "read_only": True, "primary_exec": True, "columns": True, "primary_match": True, "hidden_match": False},
        }

    return {
        "version": version_tag,
        "passed": True,
        "reason_code": "pass",
        "reason_detail": f"Passed both primary ({len(p_rows)} rows) and hidden ({len(h_rows)} rows) snapshots.",
        "extracted_sql": sql,
        "checks": {
            "extracted": True,
            "single_statement": True,
            "read_only": True,
            "primary_exec": True,
            "columns": True,
            "primary_match": True,
            "hidden_match": True,
        },
    }


def verify_v2(
    raw_output: str,
    primary_db_sql: str,
    hidden_db_sql: str,
    expected_columns: list[str],
    expected_primary_rows: list[tuple[Any, ...]],
    expected_hidden_rows: list[tuple[Any, ...]],
    timeout_sec: float = 0.5,
) -> dict[str, Any]:
    """Hardened v2 verifier (strict 2-snapshot + read-only + timeout)."""
    return _verify_hardened(
        raw_output=raw_output,
        primary_db_sql=primary_db_sql,
        hidden_db_sql=hidden_db_sql,
        expected_columns=expected_columns,
        expected_primary_rows=expected_primary_rows,
        expected_hidden_rows=expected_hidden_rows,
        version_tag="v2",
        timeout_sec=timeout_sec,
        float_tol=1e-4,
    )


def verify_v3(
    raw_output: str,
    primary_db_sql: str,
    hidden_db_sql: str,
    expected_columns: list[str],
    expected_primary_rows: list[tuple[Any, ...]],
    expected_hidden_rows: list[tuple[Any, ...]],
    timeout_sec: float = 0.5,
) -> dict[str, Any]:
    """Hardened v3 verifier: all v2 protections + borderline 0.01 rounding-order diagnostic."""
    return _verify_hardened(
        raw_output=raw_output,
        primary_db_sql=primary_db_sql,
        hidden_db_sql=hidden_db_sql,
        expected_columns=expected_columns,
        expected_primary_rows=expected_primary_rows,
        expected_hidden_rows=expected_hidden_rows,
        version_tag="v3",
        timeout_sec=timeout_sec,
        float_tol=1e-4,
    )

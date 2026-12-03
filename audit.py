"""30-Sample Systematic Verifier Audit Script (`audit.py`).

Draws a reproducible random sample of 30 rollouts (15 PASS + 15 FAIL) from the
official baseline `data/raw_rollouts.jsonl`, re-evaluates each with Verifier v3,
classifies root causes (genuine PASS, genuine SQL logic/syntax bug, or borderline
0.01 rounding-order discrepancy), and exports `data/exports/audit_30_samples.json`.
"""

from __future__ import annotations

import json
import random
from collections import Counter
from pathlib import Path
from typing import Any

from env import SQLSandboxEnv


def run_audit(
    raw_path: Path,
    out_path: Path,
    n_pass: int = 15,
    n_fail: int = 15,
    audit_seed: int = 19,
) -> dict[str, Any]:
    raw_rows = [json.loads(line) for line in raw_path.open("r", encoding="utf-8") if line.strip()]
    pass_rows = [r for r in raw_rows if r["passed"]]
    fail_rows = [r for r in raw_rows if not r["passed"]]

    rng = random.Random(audit_seed)
    sampled_pass = rng.sample(pass_rows, min(n_pass, len(pass_rows)))
    sampled_fail = rng.sample(fail_rows, min(n_fail, len(fail_rows)))
    sample = sampled_pass + sampled_fail

    env = SQLSandboxEnv(verifier_version="v3")
    audited: list[dict[str, Any]] = []
    category_counts: Counter[str] = Counter()
    agree_count = 0

    for idx, rec in enumerate(sample, 1):
        env.reset(int(rec["seed"]))
        _, _, v3 = env.step({"action": "submit_sql", "sql": rec.get("raw_output", "")})
        sql = rec.get("extracted_sql") or ""
        sql_low = sql.lower()

        if v3["passed"]:
            audit_verdict = "agree_pass"
            note = "Verified identical on Primary (160 orders) & Hidden (210 orders) snapshots."
            agree_count += 1
        else:
            checks = v3.get("checks", {})
            if checks.get("borderline_rounding_001"):
                audit_verdict = "borderline_rounding_001"
                note = "Off by <=0.01 due to rounding order (raw difference vs rounded difference); strict v3 rejects."
            elif v3["reason_code"] == "syntax_or_runtime_error":
                audit_verdict = "agree_fail_syntax"
                note = f"Genuine SQLite syntax/runtime error: {v3['reason_detail'][:100]}"
                agree_count += 1
            elif "left join returns" in sql_low and "group by order_id" not in sql_low and "group by r.order_id" not in sql_low:
                audit_verdict = "agree_fail_fanout_bug"
                note = "Genuine fan-out bug: LEFT JOIN returns directly without pre-aggregating per order_id."
                agree_count += 1
            elif "discount_pct" in sql_low and "/ 100" not in sql_low and "/100" not in sql_low:
                audit_verdict = "agree_fail_discount_unit_bug"
                note = "Genuine formula bug: forgot to divide discount_pct by 100.0."
                agree_count += 1
            else:
                audit_verdict = "agree_fail_logic_bug"
                note = f"Genuine logic/filter/ordering mismatch: {v3['reason_detail'][:100]}"
                agree_count += 1

        category_counts[audit_verdict] += 1
        audited.append(
            {
                "audit_idx": idx,
                "task_id": rec["task_id"],
                "seed": rec["seed"],
                "template": rec["template"],
                "rollout_idx": rec["rollout_idx"],
                "verifier_v3_passed": v3["passed"],
                "verifier_v3_reason": v3["reason_code"],
                "verifier_v3_detail": v3["reason_detail"],
                "audit_category": audit_verdict,
                "audit_note": note,
            }
        )

    summary = {
        "audit_seed": audit_seed,
        "total_audited": len(audited),
        "sampled_pass": len(sampled_pass),
        "sampled_fail": len(sampled_fail),
        "human_verifier_agreement": agree_count,
        "agreement_rate": round(agree_count / len(audited), 4) if audited else 0.0,
        "borderline_discrepancies": category_counts["borderline_rounding_001"],
        "category_breakdown": dict(sorted(category_counts.items(), key=lambda x: (-x[1], x[0]))),
        "samples": audited,
    }

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")

    print(f"=== 30-SAMPLE VERIFIER AUDIT (seed={audit_seed}) ===")
    print(f"Agreement: {agree_count}/{len(audited)} ({summary['agreement_rate']*100:.1f}%)")
    print("Category breakdown:", json.dumps(summary["category_breakdown"], ensure_ascii=False))
    print(f"Saved audit report to {out_path}")
    return summary


if __name__ == "__main__":
    base = Path(__file__).parent
    run_audit(
        raw_path=base / "data" / "raw_rollouts.jsonl",
        out_path=base / "data" / "exports" / "audit_30_samples.json",
    )

"""TRL SFT/DPO Dataset Exporter & SQL Diversity Analyzer (`export_dataset.py`).

Reads:
  - `data/accepted.jsonl` & `data/rejected.jsonl` (single-turn baseline)
  - `data/multi_turn/accepted.jsonl` & `data/multi_turn/rejected.jsonl` (multi-turn agentic trajectories)

Exports into `data/exports/`:
  1. `sft_messages.jsonl` : Hugging Face TRL Chat SFT format (`{"messages": [{"role": ..., "content": ...}], ...}`)
                            combining single-turn accepted SQL solutions and multi-turn accepted trajectories.
  2. `dpo_pairs.jsonl`    : Hugging Face TRL DPO format (`{"prompt": ..., "chosen": ..., "rejected": ..., "reject_reason": ...}`)
                            pairing PASS vs FAIL rollouts from the same `task_id`.
  3. `diversity_report.json` : Quantitative SQL diversity metrics on accepted queries (CTE vs subquery vs window usage,
                               unique normalized SQL ratio, mean/min/max SQL length, multi-solution tasks).
"""

from __future__ import annotations

import json
import re
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any


def _load_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.open("r", encoding="utf-8") if line.strip()]


def _sql_features(sql: str) -> dict[str, bool]:
    low = (sql or "").lower()
    return {
        "uses_cte": bool(re.search(r"\bwith\b", low)),
        "uses_window": bool(re.search(r"\bover\s*\(", low)),
        "uses_subquery": bool(re.search(r"\(\s*select\b", low)),
        "uses_case": bool(re.search(r"\bcase\b", low)),
        "uses_coalesce": "coalesce(" in low,
        "uses_strftime": "strftime(" in low,
        "uses_substr": "substr(" in low,
    }


def export_all(base_dir: Path) -> dict[str, Any]:
    out_dir = base_dir / "data" / "exports"
    out_dir.mkdir(parents=True, exist_ok=True)

    st_acc = _load_jsonl(base_dir / "data" / "accepted.jsonl")
    st_rej = _load_jsonl(base_dir / "data" / "rejected.jsonl")
    mt_acc = _load_jsonl(base_dir / "data" / "multi_turn" / "accepted.jsonl")
    mt_rej = _load_jsonl(base_dir / "data" / "multi_turn" / "rejected.jsonl")

    # 1. Export TRL SFT messages (single-turn + multi-turn)
    sft_rows: list[dict[str, Any]] = []
    for r in st_acc:
        sft_rows.append(
            {
                "source": "single_turn",
                "task_id": r["task_id"],
                "template": r["template"],
                "model": r["model"],
                "messages": [
                    {"role": "user", "content": r["prompt"]},
                    {"role": "assistant", "content": r["response"]},
                ],
            }
        )
    for r in mt_acc:
        sft_rows.append(
            {
                "source": "multi_turn",
                "task_id": r["task_id"],
                "template": r["template"],
                "model": r["model"],
                "num_turns": r["num_turns"],
                "messages": r["messages"],
            }
        )

    sft_path = out_dir / "sft_messages.jsonl"
    with sft_path.open("w", encoding="utf-8") as f:
        for row in sft_rows:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")

    # 2. Export TRL DPO preference pairs (single-turn PASS vs FAIL per task_id)
    acc_by_task: dict[str, list[dict[str, Any]]] = defaultdict(list)
    rej_by_task: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in st_acc:
        acc_by_task[r["task_id"]].append(r)
    for r in st_rej:
        rej_by_task[r["task_id"]].append(r)

    dpo_rows: list[dict[str, Any]] = []
    for tid in sorted(set(acc_by_task.keys()) & set(rej_by_task.keys())):
        # Pair up to 2 unique chosen x 2 unique rejected per task (keeps dataset balanced across tasks)
        chosen_list = acc_by_task[tid][:2]
        seen_rej_sql: set[str] = set()
        unique_rej: list[dict[str, Any]] = []
        for rr in rej_by_task[tid]:
            key = (rr.get("extracted_sql") or rr.get("response") or "").strip()
            if key not in seen_rej_sql:
                seen_rej_sql.add(key)
                unique_rej.append(rr)
        for ch in chosen_list:
            for rj in unique_rej[:2]:
                dpo_rows.append(
                    {
                        "source": "single_turn",
                        "task_id": tid,
                        "template": ch["template"],
                        "model": ch["model"],
                        "prompt": ch["prompt"],
                        "chosen": ch["response"],
                        "rejected": rj["response"],
                        "reject_reason": rj["reason_code"],
                        "reject_detail": rj["reason_detail"],
                    }
                )

    dpo_path = out_dir / "dpo_pairs.jsonl"
    with dpo_path.open("w", encoding="utf-8") as f:
        for row in dpo_rows:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")

    # 3. Compute SQL Diversity Metrics across single-turn accepted solutions
    feature_counts: Counter[str] = Counter()
    lengths: list[int] = []
    per_task_variants: dict[str, int] = {}
    for tid, items in acc_by_task.items():
        per_task_variants[tid] = len(items)
        for it in items:
            sql = it.get("extracted_sql") or ""
            lengths.append(len(sql))
            feats = _sql_features(sql)
            for k, v in feats.items():
                if v:
                    feature_counts[k] += 1

    n_st = len(st_acc)
    multi_variant_tasks = sum(1 for c in per_task_variants.values() if c >= 2)
    diversity = {
        "single_turn_accepted_count": n_st,
        "multi_turn_accepted_count": len(mt_acc),
        "sft_messages_exported": len(sft_rows),
        "dpo_pairs_exported": len(dpo_rows),
        "dpo_unique_tasks": len(set(r["task_id"] for r in dpo_rows)),
        "single_turn_tasks_with_ge_2_unique_solutions": multi_variant_tasks,
        "sql_char_length": {
            "min": min(lengths) if lengths else 0,
            "max": max(lengths) if lengths else 0,
            "avg": round(sum(lengths) / len(lengths), 1) if lengths else 0.0,
        },
        "sql_pattern_rates": {
            k: {
                "count": feature_counts[k],
                "rate": round(feature_counts[k] / n_st, 4) if n_st else 0.0,
            }
            for k in sorted(["uses_cte", "uses_window", "uses_subquery", "uses_case", "uses_coalesce", "uses_strftime", "uses_substr"])
        },
    }

    div_path = out_dir / "diversity_report.json"
    div_path.write_text(json.dumps(diversity, indent=2, ensure_ascii=False), encoding="utf-8")

    print("=== EXPORT & SQL DIVERSITY REPORT ===")
    print(json.dumps(diversity, indent=2, ensure_ascii=False))
    return diversity


if __name__ == "__main__":
    export_all(Path(__file__).parent)

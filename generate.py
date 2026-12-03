"""Synthetic SQL Dataset Generator & Verifier-Based Filter (LAB 19).

Calls Google Gemini API (`google-genai`) across N deterministic SQLSandboxEnv tasks
x k rollouts per task, verifies every rollout with Verifier v2 (2-snapshot + read-only),
deduplicates accepted solutions per task, saves both accepted and rejected samples,
and writes an honest, reproducible `stats.json` summary.

Usage:
  Pilot (N=10, k=3):
    python generate.py --num-tasks 10 --k 3 --out-dir data/pilot

  Official (N=40, k=4):
    python generate.py --num-tasks 40 --k 4 --out-dir data

  Re-verify existing raw_rollouts.jsonl without API calls:
    python generate.py --reverify-only --out-dir data
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from dotenv import load_dotenv
from google import genai
from google.genai import types

from env import SQLSandboxEnv
from verifier import normalize_sql


def call_gemini_with_retry(
    client: genai.Client,
    model: str,
    prompt: str,
    temperature: float,
    max_retries: int = 5,
    base_backoff: float = 4.0,
) -> tuple[str, str | None, float]:
    """Call Gemini API with gentle exponential backoff on 429 / transient errors.

    Returns (text, api_error, latency_sec).
    """
    t0 = time.perf_counter()
    last_err: str | None = None
    for attempt in range(max_retries):
        try:
            resp = client.models.generate_content(
                model=model,
                contents=prompt,
                config=types.GenerateContentConfig(
                    temperature=temperature,
                    max_output_tokens=1024,
                ),
            )
            text = (resp.text or "").strip()
            return text, None, round(time.perf_counter() - t0, 3)
        except Exception as exc:
            last_err = f"{type(exc).__name__}: {exc}"
            msg = str(exc).lower()
            is_retryable = any(tok in msg for tok in ("429", "resource_exhausted", "quota", "rate", "503", "500", "unavailable", "timeout"))
            if is_retryable and attempt < max_retries - 1:
                wait_s = base_backoff * (2 ** attempt)
                print(f"    [retry {attempt + 1}/{max_retries - 1}] {type(exc).__name__} -> sleeping {wait_s:.1f}s", flush=True)
                time.sleep(wait_s)
            else:
                break
    return "", last_err, round(time.perf_counter() - t0, 3)


def filter_and_summarize(
    raw_records: list[dict[str, Any]],
    config: dict[str, Any],
    out_dir: Path,
) -> dict[str, Any]:
    """Filter raw rollouts into accepted (PASS + deduped) and rejected (FAIL + reason),
    write JSONL files, and compute honest statistics.
    """
    accepted: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []
    seen_per_task: dict[str, set[str]] = defaultdict(set)
    duplicate_pass_count = 0

    reason_counts: Counter[str] = Counter()
    template_total: Counter[str] = Counter()
    template_pass: Counter[str] = Counter()
    task_outcomes: dict[str, list[bool]] = defaultdict(list)

    for rec in raw_records:
        tid = rec["task_id"]
        tmpl = rec["template"]
        passed = bool(rec["passed"])
        reason = rec["reason_code"]

        template_total[tmpl] += 1
        reason_counts[reason] += 1
        task_outcomes[tid].append(passed)

        if passed:
            template_pass[tmpl] += 1
            norm = rec.get("normalized_sql") or normalize_sql(rec.get("extracted_sql") or "")
            if norm in seen_per_task[tid]:
                duplicate_pass_count += 1
                continue
            seen_per_task[tid].add(norm)
            accepted.append(
                {
                    "task_id": tid,
                    "seed": rec["seed"],
                    "template": tmpl,
                    "rollout_idx": rec["rollout_idx"],
                    "model": rec["model"],
                    "prompt": rec["prompt"],
                    "response": rec["raw_output"],
                    "extracted_sql": rec["extracted_sql"],
                    "normalized_sql": norm,
                    "verifier_version": rec["verifier_version"],
                    "reason_code": reason,
                }
            )
        else:
            rejected.append(
                {
                    "task_id": tid,
                    "seed": rec["seed"],
                    "template": tmpl,
                    "rollout_idx": rec["rollout_idx"],
                    "model": rec["model"],
                    "response": rec["raw_output"],
                    "extracted_sql": rec["extracted_sql"],
                    "verifier_version": rec["verifier_version"],
                    "reason_code": reason,
                    "reason_detail": rec["reason_detail"],
                    "api_error": rec.get("api_error"),
                }
            )

    out_dir.mkdir(parents=True, exist_ok=True)
    accepted_path = out_dir / "accepted.jsonl"
    rejected_path = out_dir / "rejected.jsonl"
    stats_path = out_dir / "stats.json"

    with accepted_path.open("w", encoding="utf-8") as f:
        for row in accepted:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")

    with rejected_path.open("w", encoding="utf-8") as f:
        for row in rejected:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")

    total_rollouts = len(raw_records)
    total_pass = sum(1 for r in raw_records if r["passed"])
    total_fail = total_rollouts - total_pass
    api_errors = sum(1 for r in raw_records if r.get("api_error"))

    n_tasks = len(task_outcomes)
    tasks_at_least_one_pass = sum(1 for v in task_outcomes.values() if any(v))
    tasks_mixed = sum(1 for v in task_outcomes.values() if any(v) and not all(v))
    tasks_all_pass = sum(1 for v in task_outcomes.values() if all(v))
    tasks_all_fail = sum(1 for v in task_outcomes.values() if not any(v))

    per_template = {
        tmpl: {
            "total": template_total[tmpl],
            "pass": template_pass[tmpl],
            "pass_rate": round(template_pass[tmpl] / template_total[tmpl], 4) if template_total[tmpl] else 0.0,
        }
        for tmpl in sorted(template_total.keys())
    }

    stats = {
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "config": config,
        "counts": {
            "num_tasks": n_tasks,
            "total_rollouts": total_rollouts,
            "api_errors": api_errors,
            "total_pass": total_pass,
            "total_fail": total_fail,
            "pass_rate": round(total_pass / total_rollouts, 4) if total_rollouts else 0.0,
            "accepted_after_dedupe": len(accepted),
            "duplicate_pass_removed": duplicate_pass_count,
            "rejected_saved": len(rejected),
        },
        "task_signal_breakdown": {
            "tasks_with_ge_1_pass_sft": tasks_at_least_one_pass,
            "tasks_with_both_pass_and_fail_dpo_rl": tasks_mixed,
            "tasks_all_pass": tasks_all_pass,
            "tasks_all_fail": tasks_all_fail,
            "pass_at_k_rate": round(tasks_at_least_one_pass / n_tasks, 4) if n_tasks else 0.0,
        },
        "reason_code_breakdown": dict(sorted(reason_counts.items(), key=lambda x: (-x[1], x[0]))),
        "per_template_pass_rate": per_template,
    }

    stats_path.write_text(json.dumps(stats, indent=2, ensure_ascii=False), encoding="utf-8")
    return stats


def reverify_existing(out_dir: Path) -> dict[str, Any]:
    """Re-verify an existing raw_rollouts.jsonl using current Verifier v2 without API calls."""
    raw_path = out_dir / "raw_rollouts.jsonl"
    if not raw_path.exists():
        raise FileNotFoundError(f"Missing {raw_path}")

    env = SQLSandboxEnv(verifier_version="v2")
    updated: list[dict[str, Any]] = []
    seeds: set[int] = set()
    models: set[str] = set()

    with raw_path.open("r", encoding="utf-8") as f:
        for line in f:
            if not line.strip():
                continue
            rec = json.loads(line)
            seed = int(rec["seed"])
            seeds.add(seed)
            models.add(rec.get("model", "unknown"))
            env.reset(seed)
            _, _, verdict = env.step({"action": "submit_sql", "sql": rec.get("raw_output", "")})
            rec["passed"] = verdict["passed"]
            rec["verifier_version"] = verdict["version"]
            rec["reason_code"] = verdict["reason_code"]
            rec["reason_detail"] = verdict["reason_detail"]
            rec["extracted_sql"] = verdict.get("extracted_sql")
            rec["normalized_sql"] = normalize_sql(verdict["extracted_sql"]) if verdict.get("extracted_sql") else ""
            rec["checks"] = verdict.get("checks", {})
            updated.append(rec)

    with raw_path.open("w", encoding="utf-8") as f:
        for rec in updated:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")

    temps = sorted({rec.get("temperature") for rec in updated if rec.get("temperature") is not None})
    per_task_k = Counter(rec["task_id"] for rec in updated)
    k_vals = sorted(set(per_task_k.values()))
    cfg = {
        "mode": "reverify_only",
        "model": sorted(models)[0] if len(models) == 1 else sorted(models),
        "num_tasks": len(seeds),
        "k": k_vals[0] if len(k_vals) == 1 else k_vals,
        "start_seed": min(seeds) if seeds else 0,
        "end_seed": max(seeds) if seeds else 0,
        "temperature": temps[0] if len(temps) == 1 else temps,
        "verifier_version": "v2",
    }
    return filter_and_summarize(updated, cfg, out_dir)


def main() -> None:
    parser = argparse.ArgumentParser(description="Generate and verify synthetic SQL dataset (LAB 19).")
    parser.add_argument("--model", type=str, default="gemini-3.5-flash-lite", help="Gemini model name")
    parser.add_argument("--num-tasks", type=int, default=40, help="Number of tasks (N)")
    parser.add_argument("--k", type=int, default=4, help="Number of rollouts per task (k)")
    parser.add_argument("--start-seed", type=int, default=0, help="Starting seed")
    parser.add_argument("--temperature", type=float, default=0.7, help="Sampling temperature")
    parser.add_argument("--sleep", type=float, default=0.6, help="Seconds to sleep between API calls")
    parser.add_argument("--max-retries", type=int, default=5, help="Max retries on 429/transient errors")
    parser.add_argument("--out-dir", type=str, default="data", help="Output directory relative to script or absolute")
    parser.add_argument("--reverify-only", action="store_true", help="Re-verify existing raw_rollouts.jsonl without calling API")
    args = parser.parse_args()

    base_dir = Path(__file__).parent
    out_dir = Path(args.out_dir) if Path(args.out_dir).is_absolute() else (base_dir / args.out_dir)

    if args.reverify_only:
        stats = reverify_existing(out_dir)
        print(json.dumps(stats, indent=2, ensure_ascii=False))
        return

    load_dotenv(base_dir / ".env")
    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    if not api_key or api_key == "your_api_key_here":
        print("ERROR: GEMINI_API_KEY not set in .env", file=sys.stderr)
        sys.exit(1)

    client = genai.Client(api_key=api_key)
    env = SQLSandboxEnv(verifier_version="v2")

    out_dir.mkdir(parents=True, exist_ok=True)
    raw_path = out_dir / "raw_rollouts.jsonl"

    # Load existing rollouts if resuming? Start fresh by default to keep runs clean & exact.
    raw_records: list[dict[str, Any]] = []
    if raw_path.exists():
        raw_path.unlink()

    total_calls = args.num_tasks * args.k
    call_idx = 0
    print(
        f"Starting generation: model={args.model}, N={args.num_tasks}, k={args.k} "
        f"(total={total_calls} rollouts), temp={args.temperature}, seeds={args.start_seed}..{args.start_seed + args.num_tasks - 1}",
        flush=True,
    )

    with raw_path.open("w", encoding="utf-8") as raw_f:
        for seed in range(args.start_seed, args.start_seed + args.num_tasks):
            obs = env.reset(seed)
            assert env.task is not None
            task_pass = 0
            for r_idx in range(args.k):
                obs = env.reset(seed)
                call_idx += 1
                raw_text, api_err, latency = call_gemini_with_retry(
                    client=client,
                    model=args.model,
                    prompt=obs["prompt"],
                    temperature=args.temperature,
                    max_retries=args.max_retries,
                )

                if api_err:
                    verdict = {
                        "version": "v2",
                        "passed": False,
                        "reason_code": "api_error",
                        "reason_detail": api_err,
                        "extracted_sql": None,
                        "checks": {},
                    }
                else:
                    _, _, verdict = env.step({"action": "submit_sql", "sql": raw_text})

                if verdict["passed"]:
                    task_pass += 1

                rec = {
                    "task_id": obs["task_id"],
                    "seed": seed,
                    "template": obs["template"],
                    "rollout_idx": r_idx,
                    "model": args.model,
                    "temperature": args.temperature,
                    "prompt": obs["prompt"],
                    "raw_output": raw_text,
                    "extracted_sql": verdict.get("extracted_sql"),
                    "normalized_sql": normalize_sql(verdict["extracted_sql"]) if verdict.get("extracted_sql") else "",
                    "verifier_version": verdict["version"],
                    "passed": verdict["passed"],
                    "reason_code": verdict["reason_code"],
                    "reason_detail": verdict["reason_detail"],
                    "checks": verdict.get("checks", {}),
                    "api_error": api_err,
                    "latency_sec": latency,
                }
                raw_records.append(rec)
                raw_f.write(json.dumps(rec, ensure_ascii=False) + "\n")
                raw_f.flush()

                if args.sleep > 0 and call_idx < total_calls:
                    time.sleep(args.sleep)

            print(
                f"  [{seed - args.start_seed + 1:02d}/{args.num_tasks:02d}] {obs['task_id']} ({obs['template']:<28}) -> {task_pass}/{args.k} PASS",
                flush=True,
            )

    config = {
        "model": args.model,
        "num_tasks": args.num_tasks,
        "k": args.k,
        "start_seed": args.start_seed,
        "end_seed": args.start_seed + args.num_tasks - 1,
        "temperature": args.temperature,
        "sleep_sec": args.sleep,
        "verifier_version": "v2",
    }
    stats = filter_and_summarize(raw_records, config, out_dir)
    print("\n=== SUMMARY ===")
    print(json.dumps(stats, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()

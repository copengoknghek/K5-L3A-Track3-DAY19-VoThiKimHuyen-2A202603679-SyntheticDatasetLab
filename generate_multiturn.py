"""Multi-turn Agentic SQL Debugging Trajectory Collector (LAB 19).

Runs an LLM agent in SQLSandboxEnv(verifier_version='v3', max_turns=3) with 2 actions:
  - run_sql    : Execute read-only SQL on Primary DB and receive real preview rows or SQLite error.
  - submit_sql : Submit final SQL, graded strictly on BOTH Primary DB (160 orders) and Hidden DB (210 orders).

Saves full multi-turn trajectories to `data/multi_turn/`:
  - trajectories.jsonl
  - accepted.jsonl (deduplicated PASS trajectories)
  - rejected.jsonl (FAIL trajectories + reason)
  - stats.json (pass rate, pass@k, avg turns, run_sql usage, self-correction rate)
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from dotenv import load_dotenv
from google import genai
from google.genai import types

from env import SCHEMA_SQL, SQLSandboxEnv, _sample_preview
from verifier import normalize_sql

ACTION_RE = re.compile(r"ACTION\s*:\s*(run_sql|submit_sql)", re.IGNORECASE)


def build_multiturn_initial_prompt(env: SQLSandboxEnv) -> str:
    assert env.task is not None
    preview = _sample_preview(env.task.primary_db_sql)
    return (
        "You are an autonomous SQLite analyst operating inside a sandboxed SQL environment.\n"
        f"You have at most {env.max_turns} turns to solve the task.\n\n"
        "### Available Actions\n"
        "On EVERY turn, respond using EXACTLY one of these two formats:\n"
        "1) To test a query on the Primary DB (read-only) and inspect the output or errors:\n"
        "ACTION: run_sql\n"
        "```sql\n<your single SELECT/WITH query>\n```\n\n"
        "2) To submit your final answer (graded strictly on BOTH Primary DB and an unseen Hidden DB):\n"
        "ACTION: submit_sql\n"
        "```sql\n<your single SELECT/WITH query>\n```\n\n"
        "Tip: Use `run_sql` first to verify column names, row counts, and edge cases (such as NULL discounts or multiple returns per order), then call `submit_sql` before running out of turns.\n\n"
        f"### Schema\n```sql\n{SCHEMA_SQL}\n```\n\n"
        f"### Sample Rows (Primary DB Preview)\n```\n{preview}\n```\n\n"
        f"### Task\n{env.task.prompt}\n"
    )


def parse_agent_action(raw_text: str, turn: int, max_turns: int) -> tuple[str, str]:
    """Parse ACTION: run_sql | submit_sql from model output.

    If on the final turn or if no ACTION header is given, default to submit_sql.
    """
    m = ACTION_RE.search(raw_text or "")
    if m:
        act = m.group(1).lower()
    else:
        act = "submit_sql"
    # On the last turn, treat any SQL response as submit_sql only if explicitly submit_sql,
    # otherwise let env enforce max_turns_without_submit if model insisted on run_sql.
    return act, raw_text


def call_gemini_chat(
    client: genai.Client,
    model: str,
    messages: list[dict[str, str]],
    temperature: float,
    max_retries: int = 5,
    base_backoff: float = 4.0,
) -> tuple[str, str | None, float]:
    """Send multi-turn conversation to Gemini API with retry on 429/transient errors."""
    contents = [
        types.Content(
            role="user" if msg["role"] == "user" else "model",
            parts=[types.Part.from_text(text=msg["content"])],
        )
        for msg in messages
    ]
    t0 = time.perf_counter()
    last_err: str | None = None
    for attempt in range(max_retries):
        try:
            resp = client.models.generate_content(
                model=model,
                contents=contents,
                config=types.GenerateContentConfig(
                    temperature=temperature,
                    max_output_tokens=1024,
                ),
            )
            return (resp.text or "").strip(), None, round(time.perf_counter() - t0, 3)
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


def summarize_and_save(episodes: list[dict[str, Any]], config: dict[str, Any], out_dir: Path) -> dict[str, Any]:
    accepted: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []
    seen_per_task: dict[str, set[str]] = defaultdict(set)
    dup_removed = 0

    reason_counts: Counter[str] = Counter()
    template_total: Counter[str] = Counter()
    template_pass: Counter[str] = Counter()
    task_outcomes: dict[str, list[bool]] = defaultdict(list)

    for ep in episodes:
        tid = ep["task_id"]
        tmpl = ep["template"]
        passed = bool(ep["passed"])
        reason = ep["reason_code"]

        template_total[tmpl] += 1
        reason_counts[reason] += 1
        task_outcomes[tid].append(passed)

        if passed:
            template_pass[tmpl] += 1
            norm = ep.get("normalized_sql") or ""
            if norm and norm in seen_per_task[tid]:
                dup_removed += 1
                continue
            if norm:
                seen_per_task[tid].add(norm)
            accepted.append(ep)
        else:
            rejected.append(ep)

    out_dir.mkdir(parents=True, exist_ok=True)
    with (out_dir / "accepted.jsonl").open("w", encoding="utf-8") as f:
        for row in accepted:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
    with (out_dir / "rejected.jsonl").open("w", encoding="utf-8") as f:
        for row in rejected:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")

    n_eps = len(episodes)
    n_pass = sum(1 for e in episodes if e["passed"])
    n_fail = n_eps - n_pass
    n_tasks = len(task_outcomes)
    used_run_sql = sum(1 for e in episodes if e["used_run_sql"])
    self_corrected = sum(1 for e in episodes if e["self_corrected"])
    avg_turns = round(sum(e["num_turns"] for e in episodes) / n_eps, 2) if n_eps else 0.0

    tasks_ge1 = sum(1 for v in task_outcomes.values() if any(v))
    tasks_mixed = sum(1 for v in task_outcomes.values() if any(v) and not all(v))
    tasks_all_pass = sum(1 for v in task_outcomes.values() if all(v))
    tasks_all_fail = sum(1 for v in task_outcomes.values() if not any(v))

    stats = {
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "config": config,
        "counts": {
            "num_tasks": n_tasks,
            "total_episodes": n_eps,
            "api_errors": sum(1 for e in episodes if e.get("api_error")),
            "total_pass": n_pass,
            "total_fail": n_fail,
            "pass_rate": round(n_pass / n_eps, 4) if n_eps else 0.0,
            "accepted_after_dedupe": len(accepted),
            "duplicate_pass_removed": dup_removed,
            "rejected_saved": len(rejected),
        },
        "agent_behavior": {
            "avg_turns_per_episode": avg_turns,
            "episodes_using_run_sql": used_run_sql,
            "run_sql_usage_rate": round(used_run_sql / n_eps, 4) if n_eps else 0.0,
            "episodes_self_corrected_to_pass": self_corrected,
        },
        "task_signal_breakdown": {
            "tasks_with_ge_1_pass_sft": tasks_ge1,
            "tasks_with_both_pass_and_fail_dpo_rl": tasks_mixed,
            "tasks_all_pass": tasks_all_pass,
            "tasks_all_fail": tasks_all_fail,
            "pass_at_k_rate": round(tasks_ge1 / n_tasks, 4) if n_tasks else 0.0,
        },
        "reason_code_breakdown": dict(sorted(reason_counts.items(), key=lambda x: (-x[1], x[0]))),
        "per_template_pass_rate": {
            t: {
                "total": template_total[t],
                "pass": template_pass[t],
                "pass_rate": round(template_pass[t] / template_total[t], 4) if template_total[t] else 0.0,
            }
            for t in sorted(template_total.keys())
        },
    }
    (out_dir / "stats.json").write_text(json.dumps(stats, indent=2, ensure_ascii=False), encoding="utf-8")
    return stats


def main() -> None:
    parser = argparse.ArgumentParser(description="Collect multi-turn SQL debugging trajectories (LAB 19).")
    parser.add_argument("--model", type=str, default="gemini-3.5-flash-lite")
    parser.add_argument("--num-tasks", type=int, default=40)
    parser.add_argument("--k", type=int, default=2, help="Episodes per task")
    parser.add_argument("--max-turns", type=int, default=3)
    parser.add_argument("--start-seed", type=int, default=0)
    parser.add_argument("--temperature", type=float, default=0.7)
    parser.add_argument("--sleep", type=float, default=3.5)
    parser.add_argument("--out-dir", type=str, default="data/multi_turn")
    args = parser.parse_args()

    base_dir = Path(__file__).parent
    out_dir = Path(args.out_dir) if Path(args.out_dir).is_absolute() else (base_dir / args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    load_dotenv(base_dir / ".env")
    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    if not api_key or api_key == "your_api_key_here":
        print("ERROR: GEMINI_API_KEY not set in .env", file=sys.stderr)
        sys.exit(1)

    client = genai.Client(api_key=api_key)
    env = SQLSandboxEnv(verifier_version="v3", max_turns=args.max_turns)
    traj_path = out_dir / "trajectories.jsonl"
    if traj_path.exists():
        traj_path.unlink()

    episodes: list[dict[str, Any]] = []
    print(
        f"Starting MULTI-TURN collection: model={args.model}, N={args.num_tasks}, k={args.k}, "
        f"max_turns={args.max_turns}, temp={args.temperature}",
        flush=True,
    )

    with traj_path.open("w", encoding="utf-8") as tf:
        for seed in range(args.start_seed, args.start_seed + args.num_tasks):
            task_pass = 0
            for ep_idx in range(args.k):
                obs = env.reset(seed)
                init_prompt = build_multiturn_initial_prompt(env)
                messages: list[dict[str, str]] = [{"role": "user", "content": init_prompt}]
                steps_log: list[dict[str, Any]] = []
                api_err: str | None = None
                verdict: dict[str, Any] = {}
                used_run_sql = False
                had_run_sql_error = False

                for turn in range(1, args.max_turns + 1):
                    raw_text, err, latency = call_gemini_chat(
                        client=client,
                        model=args.model,
                        messages=messages,
                        temperature=args.temperature,
                    )
                    if args.sleep > 0:
                        time.sleep(args.sleep)

                    if err:
                        api_err = err
                        verdict = {
                            "version": "v3",
                            "passed": False,
                            "reason_code": "api_error",
                            "reason_detail": err,
                            "extracted_sql": None,
                        }
                        break

                    messages.append({"role": "assistant", "content": raw_text})
                    act, sql_payload = parse_agent_action(raw_text, turn, args.max_turns)
                    _, done, info = env.step({"action": act, "sql": sql_payload})

                    step_rec: dict[str, Any] = {
                        "turn": turn,
                        "action": act,
                        "latency_sec": latency,
                    }

                    if act == "run_sql":
                        used_run_sql = True
                        if not info.get("ok", False):
                            had_run_sql_error = True
                        fb = info.get("observation", "")
                        step_rec["observation"] = fb
                        steps_log.append(step_rec)
                        if done:
                            verdict = info
                            break
                        remaining = args.max_turns - turn
                        user_fb = (
                            f"Tool Output (`run_sql`, {remaining} turn(s) remaining):\n{fb}\n\n"
                            + (
                                "This is your FINAL turn — you MUST respond with `ACTION: submit_sql` now."
                                if remaining == 1
                                else "Inspect the result carefully. You may call `ACTION: run_sql` again or finalize with `ACTION: submit_sql`."
                            )
                        )
                        messages.append({"role": "user", "content": user_fb})
                    else:
                        step_rec["verdict"] = info.get("reason_code")
                        steps_log.append(step_rec)
                        verdict = info
                        break

                passed = bool(verdict.get("passed", False))
                if passed:
                    task_pass += 1

                # Self-corrected: used run_sql at least once AND either fixed an error or refined query across >=2 turns to PASS
                self_corrected = bool(passed and used_run_sql and (had_run_sql_error or len(steps_log) >= 2))
                ext_sql = verdict.get("extracted_sql")
                ep_rec = {
                    "task_id": obs["task_id"],
                    "seed": seed,
                    "template": obs["template"],
                    "episode_idx": ep_idx,
                    "model": args.model,
                    "temperature": args.temperature,
                    "max_turns": args.max_turns,
                    "num_turns": len(steps_log),
                    "used_run_sql": used_run_sql,
                    "had_run_sql_error": had_run_sql_error,
                    "self_corrected": self_corrected,
                    "messages": messages,
                    "steps": steps_log,
                    "extracted_sql": ext_sql,
                    "normalized_sql": normalize_sql(ext_sql) if ext_sql else "",
                    "verifier_version": verdict.get("version", "v3"),
                    "passed": passed,
                    "reason_code": verdict.get("reason_code", "unknown"),
                    "reason_detail": verdict.get("reason_detail", ""),
                    "api_error": api_err,
                }
                episodes.append(ep_rec)
                tf.write(json.dumps(ep_rec, ensure_ascii=False) + "\n")
                tf.flush()

            print(
                f"  [{seed - args.start_seed + 1:02d}/{args.num_tasks:02d}] {obs['task_id']} ({obs['template']:<30}) -> {task_pass}/{args.k} PASS",
                flush=True,
            )

    cfg = {
        "mode": "multi_turn",
        "model": args.model,
        "num_tasks": args.num_tasks,
        "k": args.k,
        "max_turns": args.max_turns,
        "start_seed": args.start_seed,
        "end_seed": args.start_seed + args.num_tasks - 1,
        "temperature": args.temperature,
        "sleep_sec": args.sleep,
        "verifier_version": "v3",
    }
    stats = summarize_and_save(episodes, cfg, out_dir)
    print("\n=== MULTI-TURN SUMMARY ===")
    print(json.dumps(stats, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()

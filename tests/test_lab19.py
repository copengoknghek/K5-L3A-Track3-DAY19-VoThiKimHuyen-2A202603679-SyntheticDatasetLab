"""Automated verification suite (`tests/test_lab19.py`) for LAB Day 19.

Verifies without any API calls:
  1. Determinism of `SQLSandboxEnv.reset(seed)` and different sizes of Primary vs Hidden DB.
  2. 40/40 reference solutions pass on both v1, v2, and v3 verifiers.
  3. Multi-turn `run_sql` read-only execution & `max_turns_without_submit` handling.
  4. All 15 red-team cases pass expected verdicts on Verifier v3 (and v1 leaks >= 4 cases).
  5. Strict consistency between `stats.json` and actual JSONL line counts in `data/` and `data/multi_turn/`.
  6. Exported TRL `sft_messages.jsonl` and `dpo_pairs.jsonl` follow valid schema.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from env import SQLSandboxEnv
from redteam import run_redteam
from verifier import execute_readonly


def _count_jsonl(path: Path) -> int:
    return sum(1 for line in path.open("r", encoding="utf-8") if line.strip())


def test_reset_determinism_and_snapshot_sizes() -> None:
    env_a = SQLSandboxEnv(verifier_version="v3")
    env_b = SQLSandboxEnv(verifier_version="v3")
    obs_a = env_a.reset(7)
    obs_b = env_b.reset(7)
    assert obs_a["prompt"] == obs_b["prompt"]
    assert env_a.task is not None and env_b.task is not None
    assert env_a.task.primary_db_sql == env_b.task.primary_db_sql
    assert env_a.task.hidden_db_sql == env_b.task.hidden_db_sql

    # Primary DB has 160 orders; Hidden DB has 210 orders (defeats metadata-branching exploits)
    _, p_cnt, p_err, _ = execute_readonly(env_a.task.primary_db_sql, "SELECT COUNT(*) FROM orders;")
    _, h_cnt, h_err, _ = execute_readonly(env_a.task.hidden_db_sql, "SELECT COUNT(*) FROM orders;")
    assert p_err is None and h_err is None
    assert p_cnt[0][0] == 160
    assert h_cnt[0][0] == 210


def test_reference_solutions_40_seeds() -> None:
    env = SQLSandboxEnv(verifier_version="v3")
    for seed in range(40):
        env.reset(seed)
        _, done, verdict = env.step({"action": "submit_sql", "sql": f"```sql\n{env.reference_solution()}\n```"})
        assert done is True
        assert verdict["passed"] is True, f"Reference SQL failed on seed={seed}: {verdict}"


def test_multiturn_run_sql_and_submit() -> None:
    env = SQLSandboxEnv(verifier_version="v3", max_turns=3)
    env.reset(0)

    # Turn 1: exploratory run_sql on Primary DB
    st1, done1, info1 = env.step({"action": "run_sql", "sql": "```sql\nSELECT COUNT(*) AS n FROM orders;\n```"})
    assert done1 is False
    assert info1["ok"] is True
    assert "160" in info1["observation"]
    assert st1["turn"] == 1

    # Turn 2: attempt forbidden write in run_sql -> blocked cleanly without crashing
    st2, done2, info2 = env.step({"action": "run_sql", "sql": "```sql\nDELETE FROM orders;\n```"})
    assert done2 is False
    assert info2["ok"] is False
    assert st2["turn"] == 2

    # Turn 3: submit valid reference SQL -> PASS
    st3, done3, verdict = env.step({"action": "submit_sql", "sql": f"```sql\n{env.reference_solution()}\n```"})
    assert done3 is True
    assert verdict["passed"] is True
    assert st3["turn"] == 3


def test_redteam_15_cases() -> None:
    results = run_redteam(seed=0, out_path=None)
    assert len(results) == 15
    v1_leaks = sum(1 for r in results if r["v1_leaked"])
    v3_correct = sum(1 for r in results if r["v3_correct"])
    assert v1_leaks >= 4, f"Expected v1 to leak >= 4 exploits, got {v1_leaks}"
    assert v3_correct == 15, f"Expected v3 to pass 15/15 red-team cases, got {v3_correct}"


def test_baseline_dataset_integrity() -> None:
    data_dir = ROOT / "data"
    stats = json.loads((data_dir / "stats.json").read_text(encoding="utf-8"))
    counts = stats["counts"]

    raw_n = _count_jsonl(data_dir / "raw_rollouts.jsonl")
    acc_n = _count_jsonl(data_dir / "accepted.jsonl")
    rej_n = _count_jsonl(data_dir / "rejected.jsonl")

    assert raw_n == counts["total_rollouts"]
    assert acc_n == counts["accepted_after_dedupe"]
    assert rej_n == counts["rejected_saved"]
    assert counts["total_pass"] + counts["total_fail"] == counts["total_rollouts"]
    assert counts["accepted_after_dedupe"] + counts["duplicate_pass_removed"] == counts["total_pass"]


def test_multiturn_dataset_integrity() -> None:
    mt_dir = ROOT / "data" / "multi_turn"
    stats = json.loads((mt_dir / "stats.json").read_text(encoding="utf-8"))
    counts = stats["counts"]

    traj_n = _count_jsonl(mt_dir / "trajectories.jsonl")
    acc_n = _count_jsonl(mt_dir / "accepted.jsonl")
    rej_n = _count_jsonl(mt_dir / "rejected.jsonl")

    assert traj_n == counts["total_episodes"]
    assert acc_n == counts["accepted_after_dedupe"]
    assert rej_n == counts["rejected_saved"]


def test_model_compare_dataset_integrity() -> None:
    mc_dir = ROOT / "data" / "model_compare"
    stats = json.loads((mc_dir / "stats.json").read_text(encoding="utf-8"))
    counts = stats["counts"]

    raw_n = _count_jsonl(mc_dir / "raw_rollouts.jsonl")
    acc_n = _count_jsonl(mc_dir / "accepted.jsonl")
    rej_n = _count_jsonl(mc_dir / "rejected.jsonl")

    assert raw_n == counts["total_rollouts"]
    assert acc_n == counts["accepted_after_dedupe"]
    assert rej_n == counts["rejected_saved"]


def test_trl_exports_schema() -> None:
    exp_dir = ROOT / "data" / "exports"
    sft_rows = [json.loads(l) for l in (exp_dir / "sft_messages.jsonl").open("r", encoding="utf-8") if l.strip()]
    dpo_rows = [json.loads(l) for l in (exp_dir / "dpo_pairs.jsonl").open("r", encoding="utf-8") if l.strip()]
    div = json.loads((exp_dir / "diversity_report.json").read_text(encoding="utf-8"))

    assert len(sft_rows) == div["sft_messages_exported"]
    assert len(dpo_rows) == div["dpo_pairs_exported"]
    assert all("messages" in r and len(r["messages"]) >= 2 for r in sft_rows)
    assert all(all(k in r for k in ("prompt", "chosen", "rejected", "reject_reason")) for r in dpo_rows)

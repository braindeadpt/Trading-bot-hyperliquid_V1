"""Run the full pre-commit/pre-push gate: CI battery + security audit + config_hash.

One command to run before commit/push, combining the three validations that
keep the repo green:

  0. Preflight (optional, --preflight) - `scripts/ops/preflight_feed_check.py`
                    against the deployment state (contracted feeds + per-
                    symbol candle freshness). Deployment concern, not code:
                    a stale feed here blocks the gate before the CI battery
                    spends minutes. Exit 1 blocks; exit 2 (past the warn
                    fraction but still delivering) warns and continues — the
                    same semantics as the boot-time integration in main.py.
  1. CI battery  - `scripts/ops/run_ci_tests.py` (unit + integration_offline;
                    optionally --network / --testnet-live). Since
                    run_ci_tests.py itself runs the full trio (CI + audit +
                    hash), the gate passes --skip-audit --skip-hash so each
                    check runs exactly once — in this gate's own stages.
  2. Security    - static audit (`security.audit`); fails on CRITICAL
                    findings; --fail-on-high also fails on HIGH; always
                    fails on NEW HIGH findings beyond the accepted baseline
                    (ACCEPTED_HIGH_BASELINE, tracked by rule/file — see
                    docs/ops/SECURITY.md §2.4).
  3. config_hash - effective `config/settings.yaml` hash must equal the
                    Fase 10 frozen manifest hash (the same assert main.py
                    runs at startup — a drift here means the bot would
                    refuse to start).

Returns non-zero (and stops early) if any stage fails. Safe to wire into
a git pre-commit/pre-push hook:

    # .git/hooks/pre-push
    python scripts/ops/run_pre_push_gate.py || exit 1

Exit codes:
  0  all stages passed
  1  CI / audit / hash failed (or preflight exit 1 — feed/candle stale)
  2  stage unreachable (broken import / missing manifest)
"""

from __future__ import annotations

import argparse
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

# scripts/ops must be importable both when this file runs as a script (its
# directory is sys.path[0]) and when tests load it via importlib (it is not).
sys.path.insert(0, str(Path(__file__).resolve().parent))
import gate_run  # noqa: E402

# Compare the effective config hash against the Fase 10 frozen manifest,
# mirroring src/research/phase10_preregister.assert_config_matches_preregister
# (the same check main.py runs at startup). Exit 1 on drift, 2 on missing
# manifest, 0 when hashes match.
#
# Reads the manifest JSON directly instead of importing phase10_preregister:
# that module's import chain pulls numpy/pandas through src.utils.helpers,
# which costs 10-20s+ in a cold subprocess (and is flaky under AV scans).
# The manifest is read exactly as load_preregister_manifest() reads it
# (DEFAULT_PATH, relative to cwd), so the check is behaviour-identical, just
# cheap. Must stay byte-identical to the snippet in scripts/ops/run_ci_tests.py.
_HASH_CHECK_SNIPPET = (
    "import json, sys; "
    "sys.stdout.reconfigure(encoding='utf-8', errors='replace'); "
    "from pathlib import Path; "
    "from src.utils.config import load_config, compute_config_hash; "
    "cfg = load_config(); "
    "p = Path('data/research/phase10/phase10_preregister.json'); "
    "m = json.loads(p.read_text(encoding='utf-8')) if p.exists() else None; "
    "sys.exit(2 if m is None else 0 if compute_config_hash(cfg) == m.get('config_hash') else 1)"
)


def _run(cmd: list, label: str, timeout_s: float, log_handle=None) -> int:
    print(f"\n{'=' * 70}\n>>> {label} (timeout {int(timeout_s // 60)} min)\n{'=' * 70}")
    stage_start = datetime.now(timezone.utc)
    rc, timed_out, duration = gate_run.run_with_timeout(
        cmd, timeout_s=timeout_s, cwd=str(ROOT), env=gate_run.env_without_git_local_vars(),
    )
    if log_handle is not None:
        gate_run.log_stage(log_handle, label, stage_start, duration, rc, timed_out)
    if timed_out:
        print(
            f"\n[FAIL] {label} TIMEOUT - exceeded its {int(timeout_s // 60)} min "
            "budget; the whole process tree was killed. Investigate the wedged "
            "stage before pushing (run log in ~/.hyperliquid/gate-logs/)."
        )
        return 1
    if rc != 0:
        print(f"\n[FAIL] {label} FAILED (exit {rc})")
        return rc
    print(f"\n[PASS] {label} PASSED")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--network",
        action="store_true",
        help="also run the network suite (real HTTP/WS calls)",
    )
    parser.add_argument(
        "--testnet-live",
        action="store_true",
        help="also run the testnet_live suite (real testnet orders)",
    )
    parser.add_argument(
        "--fail-on-high",
        action="store_true",
        help="security audit fails on HIGH findings too (default: CRITICAL only)",
    )
    parser.add_argument(
        "--skip-audit",
        action="store_true",
        help="run only the CI battery (audit runs separately)",
    )
    parser.add_argument(
        "--skip-hash",
        action="store_true",
        help="skip the config_hash vs frozen-manifest check (hash runs separately)",
    )
    parser.add_argument(
        "--preflight",
        action="store_true",
        help="also run scripts/ops/preflight_feed_check.py against the deployment "
             "state (contracted feeds + per-symbol candle freshness) before "
             "the CI battery — validate feeds before a deploy commit. Exit 1 "
             "blocks the gate; exit 2 (past the warn fraction, still "
             "delivering) warns and continues.",
    )
    args = parser.parse_args()

    log_path, log_handle = gate_run.open_run_log("run_pre_push_gate")
    gate_run.log_event(log_handle, event="run_start", script="run_pre_push_gate")
    if log_path is not None:
        print(f"[gate] run log: {log_path}")

    # Stage 0 (optional): preflight feed check against the deployment state.
    # Deployment concern, not code — a stale contracted feed here should stop
    # the gate before the CI battery spends minutes on code that is fine. Same
    # exit-code semantics as the boot-time wiring in main.py: 1 blocks, 2
    # (past the warn fraction but still delivering) warns and continues.
    if args.preflight:
        preflight_cmd = [
            sys.executable,
            str(ROOT / "scripts" / "ops" / "preflight_feed_check.py"),
        ]
        print(f"\n{'=' * 70}\n>>> Preflight feed check (deployment feeds + candles)\n{'=' * 70}")
        pf_start = datetime.now(timezone.utc)
        pf_rc, pf_timed_out, pf_duration = gate_run.run_with_timeout(
            preflight_cmd, timeout_s=gate_run.PREFLIGHT_TIMEOUT_S, cwd=str(ROOT),
            env=gate_run.env_without_git_local_vars(),
        )
        gate_run.log_stage(log_handle, "preflight", pf_start, pf_duration, pf_rc, pf_timed_out)
        if pf_timed_out:
            print(
                "\n[FAIL] Preflight feed check TIMEOUT - GATE BLOCKED: exceeded "
                "its 5 min budget; process tree killed."
            )
            return 1
        if pf_rc == 1:
            print(
                "\n[FAIL] Preflight feed check FAILED - GATE BLOCKED: a "
                "contracted feed or candle is stale/missing. Fix the "
                "deployment before commit/push (or drop --preflight for a "
                "code-only gate)."
            )
            return 1
        if pf_rc == 2:
            print(
                "\n[WARN] Preflight feed check WARN - a feed is past the warn "
                "fraction of its silence threshold but still delivering; "
                "continuing."
            )
        else:
            print("\n[PASS] Preflight feed check PASSED")

    # Stage 1: CI battery. run_ci_tests.py itself runs the full trio (CI +
    # audit + hash); pass --skip-audit --skip-hash so this gate's own audit /
    # hash stages below run each check exactly once instead of doubling work.
    ci_cmd = [
        sys.executable, str(ROOT / "scripts" / "ops" / "run_ci_tests.py"),
        "--skip-audit", "--skip-hash",
    ]
    if args.network:
        ci_cmd.append("--network")
    if args.testnet_live:
        ci_cmd.append("--testnet-live")
    # The outer budget wraps run_ci_tests.py's own per-stage budgets — it must
    # exceed the inner pytest worst case plus startup/teardown slack, or the
    # gate would kill the runner before the runner's own (more informative)
    # timeout fires.
    ci_budget = (
        gate_run.CI_BATTERY_TIMEOUT_LIVE_SUITES_S
        if (args.network or args.testnet_live)
        else gate_run.CI_BATTERY_TIMEOUT_S
    )
    ci_rc = _run(ci_cmd, "CI battery (pytest)", timeout_s=ci_budget, log_handle=log_handle)
    if ci_rc != 0:
        print("\n[BLOCKED] GATE BLOCKED: CI failures. Fix before commit/push.")
        return ci_rc

    # Stage 2: security audit. Call the audit module directly (main.py's
    # --audit fast-path only forwards --src-dir, not --fail-on-high).
    if not args.skip_audit:
        sep = os.pathsep
        audit_env = {
            **gate_run.env_without_git_local_vars(),
            "PYTHONPATH": f"{ROOT}{sep}{ROOT / 'src'}",
        }
        audit_cmd = [
            sys.executable, "-c",
            "import sys; "
            "sys.stdout.reconfigure(encoding='utf-8', errors='replace'); "
            "from security.audit import main; raise SystemExit(main())",
            "--src-dir", str(ROOT / "src"),
        ]
        if args.fail_on_high:
            audit_cmd.append("--fail-on-high")
        # Baseline tracking by rule/file: a NEW HIGH finding beyond the
        # documented accepted baseline (ACCEPTED_HIGH_BASELINE) blocks the
        # gate even without --fail-on-high.
        audit_cmd.append("--enforce-baseline")
        audit_cmd.append("-v")
        print(f"\n{'=' * 70}\n>>> Security audit (security.audit)\n{'=' * 70}")
        audit_start = datetime.now(timezone.utc)
        audit_rc, audit_timed_out, audit_duration = gate_run.run_with_timeout(
            audit_cmd, timeout_s=gate_run.AUDIT_TIMEOUT_S, cwd=str(ROOT), env=audit_env,
        )
        gate_run.log_stage(log_handle, "audit", audit_start, audit_duration, audit_rc, audit_timed_out)
        if audit_timed_out:
            print("\n[FAIL] Security audit TIMEOUT - GATE BLOCKED: exceeded its 5 min budget; process tree killed.")
            return 1
        if audit_rc != 0:
            print("\n[FAIL] Security audit FAILED - GATE BLOCKED: review findings before commit/push.")
            return audit_rc
        print("\n[PASS] Security audit PASSED")

    # Stage 3: config_hash vs Fase 10 frozen manifest. Replicates the startup
    # assert in main.py (assert_phase10_preregister) so a drift that would
    # refuse to boot is caught before commit/push.
    if not args.skip_hash:
        sep = os.pathsep
        hash_env = {
            **gate_run.env_without_git_local_vars(),
            "PYTHONPATH": f"{ROOT}{sep}{ROOT / 'src'}",
        }
        hash_cmd = [
            sys.executable, "-c", _HASH_CHECK_SNIPPET,
        ]
        print(f"\n{'=' * 70}\n>>> config_hash vs Fase 10 frozen manifest\n{'=' * 70}")
        hash_start = datetime.now(timezone.utc)
        hash_rc, hash_timed_out, hash_duration = gate_run.run_with_timeout(
            hash_cmd, timeout_s=gate_run.HASH_CHECK_TIMEOUT_S, cwd=str(ROOT), env=hash_env,
        )
        gate_run.log_stage(log_handle, "config_hash", hash_start, hash_duration, hash_rc, hash_timed_out)
        if hash_timed_out:
            print("\n[FAIL] config_hash check TIMEOUT - GATE BLOCKED: exceeded its 2 min budget; process tree killed.")
            return 1
        if hash_rc != 0:
            print(
                "\n[FAIL] config_hash check FAILED - GATE BLOCKED: settings.yaml "
                "drifted from the Fase 10 frozen window. Restore it or re-freeze "
                "before commit/push."
            )
            return hash_rc
        print("\n[PASS] config_hash matches the frozen Fase 10 manifest")

    gate_run.log_event(log_handle, event="run_end", script="run_pre_push_gate", result="PASS")
    print("\n[PASS] PRE-PUSH GATE PASSED - safe to commit/push.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

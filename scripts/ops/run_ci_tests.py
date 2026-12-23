"""Run the full pre-push trio in one command: pytest battery + security audit + config_hash.

Suites (see pytest.ini markers):
  unit                 - fast, no network, no cross-module wiring
  integration_offline  - multi-component (OMS, reconciliation, engine boot,
                          walk-forward, shutdown), mocks only, no network
  network              - requires real HTTP/WebSocket calls (opt-in, not run by CI)
  testnet_live         - requires a live Hyperliquid testnet connection (opt-in)

Default CI run = unit + integration_offline. Pass --network or --testnet-live
to additionally include those suites (they hit real endpoints).

After the pytest battery passes, the same two stages as
``scripts/ops/run_pre_push_gate.py`` run automatically — the static security
audit and the config_hash-vs-Fase-10-frozen-manifest check — so a single
command gives the full trio (CI + audit + hash). Pass --skip-audit /
--skip-hash to opt out of a stage (the pre-push gate does exactly this,
since it runs those stages itself and must not double-run them).

Exit codes mirror the gate: 0 all green, non-zero on the first failing stage
(pytest rc / audit rc / 1 for hash drift / 2 for a missing frozen manifest).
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
# (the same check main.py runs at startup). Must stay byte-identical to the
# snippet in scripts/ops/run_pre_push_gate.py — both replicate the startup assert.
#
# Reads the manifest JSON directly instead of importing phase10_preregister:
# that module's import chain pulls numpy/pandas through src.utils.helpers,
# which costs 10-20s+ in a cold subprocess (and is flaky under AV scans).
# The manifest is read exactly as load_preregister_manifest() reads it
# (DEFAULT_PATH, relative to cwd), so the check is behaviour-identical, just
# cheap.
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


def _banner(label: str) -> None:
    print(f"\n{'=' * 70}\n>>> {label}\n{'=' * 70}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--network", action="store_true", help="also run the network suite")
    parser.add_argument("--testnet-live", action="store_true", help="also run the testnet_live suite")
    parser.add_argument(
        "--fail-on-high",
        action="store_true",
        help="security audit fails on HIGH findings too (default: CRITICAL only)",
    )
    parser.add_argument(
        "--skip-audit",
        action="store_true",
        help="run only the CI battery (audit + hash run separately)",
    )
    parser.add_argument(
        "--skip-hash",
        action="store_true",
        help="skip the config_hash vs frozen-manifest check (runs separately)",
    )
    args = parser.parse_args()

    sep = os.pathsep
    env = {
        **gate_run.env_without_git_local_vars(),
        "PYTHONPATH": f"{ROOT}{sep}{ROOT / 'src'}",
        # UTF-8 mode must propagate to Python subprocesses spawned by the
        # tests: ``-X utf8`` applies only to the pytest process, while the
        # inherited PYTHONUTF8 makes child interpreters emit UTF-8 too.
        # Without both halves Windows cp1252 output can be decoded as UTF-8
        # (or vice versa) and the battery fails in subprocess capture code.
        "PYTHONUTF8": "1",
    }

    # Stage 1: pytest battery
    marker_expr = "unit or integration_offline"
    if args.network:
        marker_expr += " or network"
    if args.testnet_live:
        marker_expr += " or testnet_live"

    log_path, log_handle = gate_run.open_run_log("run_ci_tests")
    gate_run.log_event(log_handle, event="run_start", script="run_ci_tests")
    if log_path is not None:
        print(f"[gate] run log: {log_path}")

    # Hard wall-clock budget — before this, a single wedged child held the
    # battery open indefinitely (13h stuck run, 2025-12-22). The budget is
    # ~8x the slowest observed full CI run (~2.5 min); opt-in live suites
    # hit real endpoints and get a doubled budget.
    pytest_budget = (
        gate_run.PYTEST_TIMEOUT_LIVE_SUITES_S
        if (args.network or args.testnet_live)
        else gate_run.PYTEST_TIMEOUT_S
    )
    print(f">>> Running pytest -m \"{marker_expr}\" (timeout {pytest_budget // 60} min)")
    stage_start = datetime.now(timezone.utc)
    rc, timed_out, duration = gate_run.run_with_timeout(
        [sys.executable, "-X", "utf8", "-m", "pytest", "-m", marker_expr, "-v",
         "--durations=20"],
        timeout_s=pytest_budget,
        cwd=str(ROOT),
        env=env,
    )
    gate_run.log_stage(log_handle, "pytest", stage_start, duration, rc, timed_out)
    if timed_out:
        print(
            f"\nCI TEST TIMEOUT: pytest exceeded its {pytest_budget // 60} min "
            "budget and the whole process tree was killed. Investigate the "
            "wedged test before pushing — see the run log above."
        )
        return 1
    if rc != 0:
        print(f"\nCI TEST FAILURES (pytest exit code {rc})")
        return rc
    print("\nAll CI tests passed.")

    # Stage 2: security audit — same module + flags as the pre-push gate and
    # main.py --audit (fails on CRITICAL findings by default). Always passes
    # --enforce-baseline: a NEW HIGH finding beyond the accepted baseline
    # (ACCEPTED_HIGH_BASELINE, tracked by rule/file) fails CI even without
    # --fail-on-high.
    if not args.skip_audit:
        _banner("Security audit (security.audit)")
        audit_cmd = [
            sys.executable, "-c",
            "import sys; "
            "sys.stdout.reconfigure(encoding='utf-8', errors='replace'); "
            "from security.audit import main; raise SystemExit(main())",
            "--src-dir", str(ROOT / "src"),
        ]
        if args.fail_on_high:
            audit_cmd.append("--fail-on-high")
        audit_cmd.append("--enforce-baseline")
        audit_cmd.append("-v")
        audit_start = datetime.now(timezone.utc)
        audit_rc, audit_timed_out, audit_duration = gate_run.run_with_timeout(
            audit_cmd, timeout_s=gate_run.AUDIT_TIMEOUT_S, cwd=str(ROOT), env=env,
        )
        gate_run.log_stage(log_handle, "audit", audit_start, audit_duration, audit_rc, audit_timed_out)
        if audit_timed_out:
            print("\n[FAIL] Security audit TIMEOUT - exceeded its 5 min budget; process tree killed.")
            return 1
        if audit_rc != 0:
            print("\n[FAIL] Security audit FAILED - review findings before commit/push.")
            return audit_rc
        print("[PASS] Security audit PASSED")

    # Stage 3: config_hash vs the Fase 10 frozen manifest — replicates the
    # startup assert in main.py (assert_phase10_preregister) so a drift that
    # would refuse to boot is caught before commit/push.
    if not args.skip_hash:
        _banner("config_hash vs Fase 10 frozen manifest")
        hash_start = datetime.now(timezone.utc)
        hash_rc, hash_timed_out, hash_duration = gate_run.run_with_timeout(
            [sys.executable, "-c", _HASH_CHECK_SNIPPET],
            timeout_s=gate_run.HASH_CHECK_TIMEOUT_S, cwd=str(ROOT), env=env,
        )
        gate_run.log_stage(log_handle, "config_hash", hash_start, hash_duration, hash_rc, hash_timed_out)
        if hash_timed_out:
            print("\n[FAIL] config_hash check TIMEOUT - exceeded its 2 min budget; process tree killed.")
            return 1
        if hash_rc != 0:
            print(
                "\n[FAIL] config_hash check FAILED - settings.yaml drifted from the "
                "Fase 10 frozen window. Restore it or re-freeze before commit/push."
            )
            return hash_rc
        print("[PASS] config_hash matches the frozen Fase 10 manifest")

    gate_run.log_event(log_handle, event="run_end", script="run_ci_tests", result="PASS")
    print("\n[PASS] CI + security audit + config_hash - all green.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

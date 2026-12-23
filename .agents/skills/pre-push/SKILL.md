---
name: pre-push
description: Use before pushing changes or when checking why the local pre-push hook selected fast or full verification.
argument-hint: "[--preflight] [--skip-audit] [--skip-hash]"
triggers:
  - user
  - model
allowed-tools:
  - exec
  - read
  - grep
  - glob
---

# Pre-push gate

Canonical behavior lives in `scripts/ops/run_git_hooks.py` (hook entry point) and `scripts/ops/run_pre_push_gate.py` (full battery). Install hooks with `python scripts/ops/install_git_hooks.py`.

## Fast local gate (default pre-push)

Git supplies every pushed ref on stdin. The hook diffs all commits being pushed: existing refs against the remote SHA from stdin; new refs against the merge-base with `origin/feat/post-cutover`. Genuinely empty hook stdin exits 0 with `nada para enviar`. If any pushed non-delete object does not peel to the commit checked out at `HEAD` (annotated tags are peeled), the hook abstains: it warns, prints no PASS for that push, exits 0, and lets CI decide. When the pushed commit is `HEAD` but tracked files have uncommitted changes, the gate still runs — fast or full, `BOT_PRE_PUSH_FULL=1` is respected — and the dirty files are listed: a failure blocks the push; a pass exits 0 but is reported as *not verified exactly*, never PASS. The fast gate runs, stopping at the first failure:

1. syntax check of pushed `.py` files;
2. full security audit of `src/` with the accepted-HIGH baseline enforced;
3. `config_hash` vs the frozen Fase 10 manifest;
4. `python audit_all.py` (prints all component failures and exits nonzero if any occurred);
5. `python scripts/ops/lookahead_audit.py --ci`;
6. pytest `unit or integration_offline` over:
   - changed test files;
   - `tests/test_<name>.py` matches for changed Python files (`run_x.py` / `install_x.py` also match `test_x.py`);
   - the fixed critical subset: `test_critical_fixes.py`, `test_cascade_simulation.py`, `test_engine_boot_integration.py`, `test_mainnet_readiness_5_6.py`, `test_config_dual_module_identity.py`.

The output must state which tests ran and why. The full battery remains in CI.

## Full-gate fallback

Use the full gate when the hook says it fell back, or force it with `BOT_PRE_PUSH_FULL=1 git push`. Fallback is mandatory for changes to root `requirements*.txt`, any `conftest.py`, `pytest.ini`, or `config/`, when hook stdin cannot be interpreted, when the diff base cannot be resolved, and when the script is invoked manually in a terminal. The hook, full gate, and CI runner remove the repository-local variables listed by `git rev-parse --local-env-vars` from subprocess environments; this prevents nested test git commands from operating on the pushing repository in linked worktrees. Manual full run:

```bash
python scripts/ops/run_pre_push_gate.py              # CI battery + audit + config-hash
python scripts/ops/run_pre_push_gate.py --preflight  # adds deployment feed freshness; never while live
```

## Reporting

Report per-stage PASS/FAIL with the failing command and first failing test/finding. Do not push when red unless the user explicitly accepts the risk in writing.

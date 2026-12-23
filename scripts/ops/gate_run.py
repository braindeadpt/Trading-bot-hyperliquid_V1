"""Shared subprocess runner for the ops gates: hard timeouts + tree kill + local run log.

Why this exists: the pre-push gate / CI battery historically invoked pytest,
the security audit and the config-hash check with bare ``subprocess.run`` and
no timeout anywhere. A single wedged child (a subprocess-spawning test, a git
hook probe, an AV-locked interpreter) then held the gate open indefinitely —
one run on 2025-12-22 stayed stuck for 13+ hours with zero artifacts left
behind. This module gives every gate stage:

  * a hard wall-clock timeout — on expiry the whole process TREE is killed
    (not just the direct child), on Windows via ``taskkill /F /T`` and on
    POSIX via the child's process group;
  * a local run log (JSON lines, one file per run) written OUTSIDE the git
    tree under ``~/.hyperliquid/gate-logs/`` — start/end/duration/result of
    every stage survives even when the stage itself wedges and has to be
    killed, which is exactly the case that previously left no evidence.

Log rotation: files older than the newest 30 runs per script are pruned on
each new run.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

# Wall-clock budgets per stage, in seconds. The pytest budget covers the
# default unit+integration_offline battery with a 5x margin over the slowest
# observed CI run (~2.5 min on GitHub's runner); network/testnet-live opt-in
# suites hit real endpoints and get a doubled budget.
PYTEST_TIMEOUT_S = 20 * 60
PYTEST_TIMEOUT_LIVE_SUITES_S = 40 * 60
AUDIT_TIMEOUT_S = 5 * 60
HASH_CHECK_TIMEOUT_S = 2 * 60
PREFLIGHT_TIMEOUT_S = 5 * 60
# The outer gate wraps run_ci_tests.py, which itself enforces the pytest
# budget — the outer budget must exceed the inner worst case plus startup/
# teardown slack, or the gate would kill the runner before the runner's own
# (more informative) timeout fires.
CI_BATTERY_TIMEOUT_S = PYTEST_TIMEOUT_S + 5 * 60
CI_BATTERY_TIMEOUT_LIVE_SUITES_S = PYTEST_TIMEOUT_LIVE_SUITES_S + 5 * 60

LOG_DIR = Path.home() / ".hyperliquid" / "gate-logs"
_LOG_KEEP = 30

# Fallback for `git rev-parse --local-env-vars` (git 2.56 output). The hook
# environment is repository-local state: a child running git in another cwd
# must never inherit it, or that child operates on the pushing repository.
_GIT_LOCAL_ENV_VARS_FALLBACK = (
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_CONFIG",
    "GIT_CONFIG_PARAMETERS",
    "GIT_CONFIG_COUNT",
    "GIT_OBJECT_DIRECTORY",
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_IMPLICIT_WORK_TREE",
    "GIT_GRAFT_FILE",
    "GIT_INDEX_FILE",
    "GIT_NO_REPLACE_OBJECTS",
    "GIT_REPLACE_REF_BASE",
    "GIT_PREFIX",
    "GIT_SHALLOW_FILE",
    "GIT_COMMON_DIR",
)


def _probe_git_local_env_vars() -> tuple[str, ...]:
    # The probe itself must not inherit any GIT_* value: a hook-exported
    # GIT_DIR/GIT_CONFIG_PARAMETERS pair can otherwise influence even this
    # repository-independent query in future git versions.
    probe_env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    try:
        r = subprocess.run(
            ["git", "rev-parse", "--local-env-vars"],
            capture_output=True, text=True, check=False, env=probe_env,
        )
    except OSError:
        r = None
    if r is not None and r.returncode == 0:
        names = tuple(line.strip() for line in r.stdout.splitlines() if line.strip())
        return names or _GIT_LOCAL_ENV_VARS_FALLBACK
    return _GIT_LOCAL_ENV_VARS_FALLBACK


# Resolve once at module import. Resolving lazily inside run_with_timeout
# would add an extra subprocess to the timed operation itself (and tests that
# patch subprocess/Popen would see the probe rather than the gate child).
_GIT_LOCAL_ENV_VARS = _probe_git_local_env_vars()


def git_local_env_vars() -> tuple[str, ...]:
    """Return git's repository-local environment variable names."""
    return _GIT_LOCAL_ENV_VARS


def env_without_git_local_vars(env: dict | None = None) -> dict:
    """Copy *env* (default: os.environ) without repository-local git state."""
    source = os.environ if env is None else env
    cleaned = dict(source)
    for name in git_local_env_vars():
        cleaned.pop(name, None)
    return cleaned


def kill_process_tree(pid: int) -> None:
    """Kill the process tree rooted at ``pid`` — best-effort, never raises."""
    if sys.platform == "win32":
        # taskkill /T walks the whole tree; /F forces. There is no POSIX-style
        # process-group kill on Windows, and gate children spawn grandchildren
        # of their own (pytest spawning per-test subprocesses), so the tree
        # walk is what actually prevents the orphaned-grandchild leak.
        subprocess.run(
            ["taskkill", "/F", "/T", "/PID", str(pid)],
            capture_output=True,
            check=False,
        )
    else:
        try:
            os.killpg(os.getpgid(pid), signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            pass


def run_with_timeout(
    cmd: list,
    timeout_s: float,
    cwd: str | None = None,
    env: dict | None = None,
) -> tuple[int, bool, float]:
    """Run ``cmd`` with a hard wall-clock timeout; kill the tree on expiry.

    Returns ``(returncode, timed_out, duration_s)``. On timeout the whole
    process tree is terminated and the returncode is the killed process's
    (negative on POSIX signals, or whatever Windows reports); callers should
    branch on ``timed_out``, not the code.
    """
    kwargs: dict = {"cwd": cwd, "env": env_without_git_local_vars(env)}
    if sys.platform == "win32":
        # CREATE_NEW_PROCESS_GROUP is not needed for taskkill /T (it walks the
        # tree parentally), but keeping the child out of our console control
        # events is still the safer default for a gate process.
        kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP  # type: ignore[attr-defined]
    else:
        kwargs["start_new_session"] = True
    started = time.monotonic()
    proc = subprocess.Popen(cmd, **kwargs)
    try:
        rc = proc.wait(timeout=timeout_s)
        return rc, False, time.monotonic() - started
    except subprocess.TimeoutExpired:
        kill_process_tree(proc.pid)
        rc = _reap_after_kill(proc)
        return rc, True, time.monotonic() - started
    except BaseException:
        # KeyboardInterrupt (Ctrl+C) or any other exception mid-wait: the
        # caller is unwinding and cannot clean up later, so the tree must die
        # HERE — otherwise the gate's child (and its test-spawned
        # grandchildren) outlives the interrupted run as orphaned python.exe
        # processes. Kill, reap, then re-raise the original exception.
        kill_process_tree(proc.pid)
        _reap_after_kill(proc)
        raise


def _reap_after_kill(proc: subprocess.Popen) -> int:
    """Reap a process whose tree was just killed, escalating to a direct
    kill if the tree kill somehow left the direct child standing."""
    try:
        return proc.wait(timeout=15)
    except subprocess.TimeoutExpired:
        proc.kill()
        return proc.wait()


def _log_dir() -> Path:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    return LOG_DIR


class _NullLog:
    """No-op stand-in when the log directory is not writable — the gate must
    never fail because its own telemetry could not be written."""

    def write(self, *_args) -> None:
        pass

    def flush(self) -> None:
        pass

    def close(self) -> None:
        pass


def open_run_log(script_name: str) -> tuple[Path | None, object]:
    """Open a new per-run JSONL log for ``script_name`` and prune old ones.

    Lives outside the git tree so the log survives branch switches, worktree
    removals and ``git clean`` — and so multiple worktrees share one history.
    Returns ``(None, null_handle)`` if the log directory is not writable.
    """
    try:
        log_dir = _log_dir()
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        path = log_dir / f"{script_name}-{stamp}-{os.getpid()}.jsonl"
        handle = path.open("w", encoding="utf-8")
    except OSError as exc:
        print(f"[gate] run log unavailable ({exc}) — continuing without local log", file=sys.stderr)
        return None, _NullLog()
    # Rotation: keep the newest _LOG_KEEP files per script prefix.
    try:
        siblings = sorted(log_dir.glob(f"{script_name}-*.jsonl"))
        for old in siblings[: max(0, len(siblings) - _LOG_KEEP)]:
            try:
                old.unlink()
            except OSError:
                pass
    except OSError:
        pass
    return path, handle


def log_event(handle: object, **fields) -> None:
    """Append one JSON-lines event to a run log opened by open_run_log()."""
    fields.setdefault("ts", datetime.now(timezone.utc).isoformat())
    handle.write(json.dumps(fields, default=str) + "\n")
    handle.flush()


def log_stage(
    handle: object,
    stage: str,
    started_wall: datetime,
    duration_s: float,
    rc: int,
    timed_out: bool,
) -> None:
    """Convenience wrapper recording one finished stage with start/end/result."""
    log_event(
        handle,
        event="stage",
        stage=stage,
        start=started_wall.isoformat(),
        end=datetime.now(timezone.utc).isoformat(),
        duration_s=round(duration_s, 1),
        rc=rc,
        result="TIMEOUT" if timed_out else ("PASS" if rc == 0 else "FAIL"),
    )

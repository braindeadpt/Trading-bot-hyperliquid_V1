"""Tests for scripts/ops/gate_run.py — the hard-timeout subprocess runner.

Pins the contract that ended the 13-hour stuck gate run (2025-12-22): when a
gate stage exceeds its wall-clock budget, the whole process TREE dies — not
just the direct child — on Windows as well as POSIX. The core test spawns a
child that itself spawns a detached grandchild and then sleeps forever; both
must be dead after the timeout fires. A leak here means orphaned python.exe
processes accumulating on the owner's 16 GB machine, which is exactly the
failure mode this module exists to prevent.
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
MODULE_PATH = ROOT / "scripts" / "ops" / "gate_run.py"

pytestmark = pytest.mark.unit


def _load_gate_run():
    spec = importlib.util.spec_from_file_location("gate_run", MODULE_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _pid_alive(pid: int) -> bool:
    """Cross-platform liveness probe. os.kill(pid, 0) is POSIX-only semantics;
    on Windows it is unreliable, so probe with tasklist there."""
    if sys.platform == "win32":
        out = subprocess.run(
            ["tasklist", "/FI", f"PID eq {pid}", "/NH"],
            capture_output=True, text=True, check=False,
        ).stdout
        return str(pid) in out
    try:
        import os
        os.kill(pid, 0)
        return True
    except OSError:
        return False


# Child program: spawn a detached grandchild (which also sleeps forever),
# write both pids to the given file, then sleep forever itself. If the tree
# kill only terminates the direct child, the grandchild leaks — the test
# catches exactly that.
_CHILD_PROGRAM = """
import subprocess, sys, time
pidfile = sys.argv[1]
grandchild = subprocess.Popen(
    [sys.executable, "-c", "import time; time.sleep(600)"],
)
with open(pidfile, "w") as f:
    f.write(f"{__import__('os').getpid()} {grandchild.pid}")
time.sleep(600)
"""


@pytest.mark.timeout(30)  # the test itself must never hang the suite
def test_hung_child_tree_is_killed(tmp_path: Path) -> None:
    gate_run = _load_gate_run()
    pidfile = tmp_path / "pids.txt"
    cmd = [sys.executable, "-c", _CHILD_PROGRAM, str(pidfile)]

    # The child writes the pidfile immediately after spawning the grandchild,
    # so the pids are already on disk when the 4s budget fires.
    rc, timed_out, duration = gate_run.run_with_timeout(cmd, timeout_s=4.0)

    assert timed_out, "a 600s sleeper must hit the 4s budget"
    assert duration < 20, f"kill took too long: {duration:.1f}s"
    assert pidfile.exists(), "child never wrote its pidfile — harness broken"
    child_pid, grandchild_pid = (int(x) for x in pidfile.read_text().split())

    # taskkill is asynchronous on Windows — give the tree a moment to die.
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        if not _pid_alive(child_pid) and not _pid_alive(grandchild_pid):
            break
        time.sleep(0.3)

    assert not _pid_alive(child_pid), f"child pid {child_pid} survived the timeout kill"
    assert not _pid_alive(grandchild_pid), (
        f"grandchild pid {grandchild_pid} leaked — the tree kill does not "
        f"reach grandchildren, orphaned python.exe processes will accumulate"
    )


@pytest.mark.timeout(30)  # the test itself must never hang the suite
def test_exception_during_wait_kills_tree(tmp_path: Path, monkeypatch) -> None:
    """KeyboardInterrupt (or any exception) mid-wait must kill the tree and
    re-raise — an interrupted gate must never leak the child it was running.

    Injects the interrupt by patching ``Popen.wait`` once: the first wait
    (which is run_with_timeout's own) raises KeyboardInterrupt after the
    child has written its pidfile; later waits (taskkill's inside the kill
    path, the reap) run the real implementation.
    """
    gate_run = _load_gate_run()
    pidfile = tmp_path / "pids.txt"
    cmd = [sys.executable, "-c", _CHILD_PROGRAM, str(pidfile)]

    real_wait = subprocess.Popen.wait
    state = {"fired": False}

    def raising_wait(self, timeout=None):
        if not state["fired"]:
            state["fired"] = True
            # Let the child start, spawn the grandchild and write the pidfile
            # BEFORE the interrupt lands — otherwise there is nothing to probe.
            deadline = time.monotonic() + 10
            while not pidfile.exists() and time.monotonic() < deadline:
                time.sleep(0.1)
            raise KeyboardInterrupt
        return real_wait(self, timeout=timeout)

    monkeypatch.setattr(subprocess.Popen, "wait", raising_wait)

    with pytest.raises(KeyboardInterrupt):
        gate_run.run_with_timeout(cmd, timeout_s=30.0)

    assert pidfile.exists(), "harness broken — child never wrote its pidfile"
    child_pid, grandchild_pid = (int(x) for x in pidfile.read_text().split())

    # taskkill is asynchronous on Windows — give the tree a moment to die.
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        if not _pid_alive(child_pid) and not _pid_alive(grandchild_pid):
            break
        time.sleep(0.3)

    assert not _pid_alive(child_pid), f"child pid {child_pid} survived the interrupt-time kill"
    assert not _pid_alive(grandchild_pid), (
        f"grandchild pid {grandchild_pid} leaked — an interrupted gate run "
        f"would leave orphaned python.exe processes behind"
    )


@pytest.mark.timeout(20)
def test_fast_command_completes_without_timeout() -> None:
    gate_run = _load_gate_run()
    rc, timed_out, duration = gate_run.run_with_timeout(
        [sys.executable, "-c", "import sys; sys.exit(3)"],
        timeout_s=15.0,
    )
    assert not timed_out
    assert rc == 3, "the child's own exit code must pass through untouched"
    assert duration < 10


@pytest.mark.timeout(20)
def test_run_log_records_stage_events(tmp_path: Path, monkeypatch) -> None:
    gate_run = _load_gate_run()
    monkeypatch.setattr(gate_run, "LOG_DIR", tmp_path)
    path, handle = gate_run.open_run_log("testscript")
    from datetime import datetime, timezone
    gate_run.log_event(handle, event="run_start", script="testscript")
    gate_run.log_stage(
        handle, "pytest", datetime.now(timezone.utc), 12.5, rc=1, timed_out=False,
    )
    gate_run.log_stage(
        handle, "audit", datetime.now(timezone.utc), 300.0, rc=-1, timed_out=True,
    )
    handle.close()

    lines = [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines()]
    assert lines[0]["event"] == "run_start"
    stage = lines[1]
    assert stage["stage"] == "pytest" and stage["result"] == "FAIL"
    assert stage["duration_s"] == 12.5
    assert "start" in stage and "end" in stage
    assert lines[2]["result"] == "TIMEOUT", "a killed stage must read TIMEOUT, not FAIL"


@pytest.mark.timeout(20)
def test_run_log_rotation_keeps_newest(tmp_path: Path, monkeypatch) -> None:
    gate_run = _load_gate_run()
    monkeypatch.setattr(gate_run, "LOG_DIR", tmp_path)
    monkeypatch.setattr(gate_run, "_LOG_KEEP", 5)
    # Pre-seed 8 older logs for the same script prefix.
    for i in range(8):
        (tmp_path / f"testscript-2025010{i}T000000Z-1.jsonl").write_text("{}")
    gate_run.open_run_log("testscript")
    remaining = sorted(tmp_path.glob("testscript-*.jsonl"))
    assert len(remaining) <= 6, f"rotation failed: {len(remaining)} files remain"
    # The newest file (the one just opened) always survives.
    assert any("20250100T" not in p.name for p in remaining)


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))

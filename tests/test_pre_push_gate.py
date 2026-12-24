"""Tests for the pre-push gate script (scripts/ops/run_pre_push_gate.py).

Pins the gate contract documented in the script docstring:

  * the script compiles,
  * ``main()`` drives exactly three stages in order — CI battery, security
    audit, config_hash vs the Fase 10 frozen manifest — returns 0 when all
    pass, short-circuits on failure, and honours the ``--skip-*`` flags,
  * a simulated drift in ``settings.yaml`` (a parameter change that alters
    the effective config hash) makes the gate return **exit 1**, exactly as
    it would block a commit/push.

The drift is simulated without touching the repo's real
``config/settings.yaml``: a temp deployment root receives a copy of the real
settings (+ ``.env`` and the frozen manifest), the copy is drifted, and the
gate's real hash subprocess (``_HASH_CHECK_SNIPPET``) runs against that temp
root. A clean copy is the control — it must pass, proving the harness isn't
a false positive.
"""

from __future__ import annotations

import importlib.util
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "ops" / "run_pre_push_gate.py"
REAL_SETTINGS = ROOT / "config" / "settings.yaml"
REAL_ENV = ROOT / ".env"
REAL_MANIFEST = (
    ROOT / "data" / "research" / "phase10" / "phase10_preregister.json"
)

pytestmark = pytest.mark.unit


def _load_gate():
    """Import scripts/ops/run_pre_push_gate.py by path (scripts/ is not a package)."""
    spec = importlib.util.spec_from_file_location("run_pre_push_gate", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


class _FakeResult:
    """Minimal subprocess.CompletedProcess stand-in for stage short-circuits."""

    def __init__(self, returncode: int) -> None:
        self.returncode = returncode


def _stage_of(cmd) -> str:
    """Classify a gate subprocess command by its stage."""
    joined = " ".join(cmd) if isinstance(cmd, list) else str(cmd)
    if "preflight_feed_check.py" in joined:
        return "preflight"
    if "run_ci_tests.py" in joined:
        return "ci"
    if "security.audit" in joined:
        return "audit"
    if "-c" in joined and "compute_config_hash" in joined:
        return "hash"
    return "other"


def _patch_stages(monkeypatch, gate, fake_run) -> None:
    """Intercept the gate's single subprocess chokepoint with an old-style fake.

    The gate no longer calls ``subprocess.run`` — every stage goes through
    ``gate_run.run_with_timeout`` (hard timeout + tree kill). Patching the
    old target would let the REAL battery loose inside the test suite
    (regression 2025-12-23: patching subprocess.run after the refactor let
    2702 real tests start inside this unit test). Fakes keep the old shape —
    ``fake_run(cmd, **kwargs)`` returning ``_FakeResult`` — and the wrapper
    normalizes to the ``(rc, timed_out, duration)`` tuple the gate expects.
    """
    def wrapper(cmd, timeout_s, cwd=None, env=None):
        kwargs = {}
        if cwd is not None:
            kwargs["cwd"] = cwd
        if env is not None:
            kwargs["env"] = env
        result = fake_run(cmd, **kwargs)
        return (result.returncode, False, 0.1)

    monkeypatch.setattr(gate.gate_run, "run_with_timeout", wrapper)


# ---------------------------------------------------------------------------
# 1. The script compiles
# ---------------------------------------------------------------------------

def test_script_compiles() -> None:
    r = subprocess.run(
        [sys.executable, "-m", "py_compile", str(SCRIPT)],
        capture_output=True, text=True, cwd=str(ROOT),
    )
    assert r.returncode == 0, r.stderr


# ---------------------------------------------------------------------------
# 2. The three stages
# ---------------------------------------------------------------------------

def test_main_drives_three_stages_in_order(monkeypatch, capsys) -> None:
    """No flags => CI, audit, hash run in that order and the gate passes."""
    gate = _load_gate()
    calls: list = []

    def fake_run(cmd, **kwargs):
        calls.append(list(cmd) if isinstance(cmd, list) else [str(cmd)])
        return _FakeResult(0)

    _patch_stages(monkeypatch, gate, fake_run)
    monkeypatch.setattr(sys, "argv", ["run_pre_push_gate.py"])

    assert gate.main() == 0

    assert [_stage_of(c) for c in calls] == ["ci", "audit", "hash"], calls
    # The audit stage always enforces the accepted-HIGH baseline (by rule/file).
    assert "--enforce-baseline" in " ".join(calls[1]), calls[1]
    out = capsys.readouterr().out
    assert "[PASS] CI battery (pytest) PASSED" in out
    assert "[PASS] Security audit PASSED" in out
    assert "[PASS] config_hash matches the frozen Fase 10 manifest" in out
    assert "[PASS] PRE-PUSH GATE PASSED" in out


def test_audit_failure_blocks_gate_before_hash(monkeypatch, capsys) -> None:
    """A failing audit (e.g. a new HIGH beyond the baseline) stops the gate
    with the audit exit code — the hash stage never runs."""
    gate = _load_gate()
    calls: list = []

    def fake_run(cmd, **kwargs):
        stage = _stage_of(cmd)
        calls.append(stage)
        return _FakeResult(1 if stage == "audit" else 0)

    _patch_stages(monkeypatch, gate, fake_run)
    monkeypatch.setattr(sys, "argv", ["run_pre_push_gate.py"])

    assert gate.main() == 1
    assert calls == ["ci", "audit"], calls
    out = capsys.readouterr().out
    assert "[FAIL] Security audit FAILED" in out
    assert "[PASS] PRE-PUSH GATE PASSED" not in out


def test_ci_failure_short_circuits_before_audit_and_hash(monkeypatch, capsys) -> None:
    """A failing stage stops the gate early with its exit code (no audit/hash)."""
    gate = _load_gate()
    calls: list = []

    def fake_run(cmd, **kwargs):
        calls.append(_stage_of(cmd))
        rc = 3 if _stage_of(cmd) == "ci" else 0
        return _FakeResult(rc)

    _patch_stages(monkeypatch, gate, fake_run)
    monkeypatch.setattr(sys, "argv", ["run_pre_push_gate.py"])

    assert gate.main() == 3
    assert calls == ["ci"], calls
    out = capsys.readouterr().out
    assert "[BLOCKED] GATE BLOCKED: CI failures" in out


def test_skip_flags_remove_stages(monkeypatch) -> None:
    """--skip-audit --skip-hash leaves only the CI stage (default flags path)."""
    gate = _load_gate()
    calls: list = []

    def fake_run(cmd, **kwargs):
        calls.append(_stage_of(cmd))
        return _FakeResult(0)

    _patch_stages(monkeypatch, gate, fake_run)
    monkeypatch.setattr(
        sys, "argv", ["run_pre_push_gate.py", "--skip-audit", "--skip-hash"],
    )

    assert gate.main() == 0
    assert calls == ["ci"], calls


def test_gate_stages_strip_git_local_env_vars(monkeypatch) -> None:
    gate = _load_gate()
    kwargs_seen: list = []

    def fake_run(cmd, **kwargs):
        kwargs_seen.append(kwargs)
        return _FakeResult(0)

    monkeypatch.setenv("GIT_DIR", "/poison/.git")
    monkeypatch.setenv("GIT_INDEX_FILE", "/poison/index")
    monkeypatch.setenv("GIT_CONFIG_PARAMETERS", "poison")
    _patch_stages(monkeypatch, gate, fake_run)
    monkeypatch.setattr(sys, "argv", ["run_pre_push_gate.py"])

    assert gate.main() == 0
    assert len(kwargs_seen) == 3
    for kwargs in kwargs_seen:
        assert kwargs.get("env") is not None
        assert "GIT_DIR" not in kwargs["env"]
        assert "GIT_INDEX_FILE" not in kwargs["env"]
        assert "GIT_CONFIG_PARAMETERS" not in kwargs["env"]


# ---------------------------------------------------------------------------
# 2b. Optional preflight stage (--preflight)
# ---------------------------------------------------------------------------

def test_preflight_runs_before_ci_battery(monkeypatch, capsys) -> None:
    """--preflight adds a stage 0 (preflight feed check) before the CI
    battery; on rc 0 all four stages run in order and the gate passes."""
    gate = _load_gate()
    calls: list = []
    cmds: list = []

    def fake_run(cmd, **kwargs):
        cmds.append(list(cmd) if isinstance(cmd, list) else [str(cmd)])
        calls.append(_stage_of(cmd))
        return _FakeResult(0)

    _patch_stages(monkeypatch, gate, fake_run)
    monkeypatch.setattr(sys, "argv", ["run_pre_push_gate.py", "--preflight"])

    assert gate.main() == 0

    assert calls == ["preflight", "ci", "audit", "hash"], calls
    # The preflight stage invokes the script itself, cwd = repo root (so the
    # script's ROOT-relative default db/config resolve to the deployment).
    assert "preflight_feed_check.py" in " ".join(cmds[0]), cmds[0]
    out = capsys.readouterr().out
    assert "[PASS] Preflight feed check PASSED" in out
    assert "[PASS] PRE-PUSH GATE PASSED" in out


def test_preflight_failure_blocks_before_ci(monkeypatch, capsys) -> None:
    """A stale/missing contracted feed (preflight exit 1) blocks the gate
    before the CI battery runs — fail fast on deployment problems."""
    gate = _load_gate()
    calls: list = []

    def fake_run(cmd, **kwargs):
        stage = _stage_of(cmd)
        calls.append(stage)
        return _FakeResult(1 if stage == "preflight" else 0)

    _patch_stages(monkeypatch, gate, fake_run)
    monkeypatch.setattr(sys, "argv", ["run_pre_push_gate.py", "--preflight"])

    assert gate.main() == 1
    assert calls == ["preflight"], calls
    out = capsys.readouterr().out
    assert "[FAIL] Preflight feed check FAILED" in out
    assert "GATE BLOCKED" in out
    assert "[PASS] PRE-PUSH GATE PASSED" not in out


def test_preflight_warn_continues(monkeypatch, capsys) -> None:
    """Preflight exit 2 (past the warn fraction, still delivering) warns and
    continues — the remaining stages still run and the gate passes."""
    gate = _load_gate()
    calls: list = []

    def fake_run(cmd, **kwargs):
        stage = _stage_of(cmd)
        calls.append(stage)
        return _FakeResult(2 if stage == "preflight" else 0)

    _patch_stages(monkeypatch, gate, fake_run)
    monkeypatch.setattr(sys, "argv", ["run_pre_push_gate.py", "--preflight"])

    assert gate.main() == 0
    assert calls == ["preflight", "ci", "audit", "hash"], calls
    out = capsys.readouterr().out
    assert "[WARN] Preflight feed check WARN" in out
    assert "[PASS] PRE-PUSH GATE PASSED" in out


def test_no_preflight_flag_skips_stage(monkeypatch, capsys) -> None:
    """Without --preflight the preflight stage never runs — the default gate
    stays exactly three stages (CI, audit, hash)."""
    gate = _load_gate()
    calls: list = []

    def fake_run(cmd, **kwargs):
        calls.append(_stage_of(cmd))
        return _FakeResult(0)

    _patch_stages(monkeypatch, gate, fake_run)
    monkeypatch.setattr(sys, "argv", ["run_pre_push_gate.py"])

    assert gate.main() == 0
    assert calls == ["ci", "audit", "hash"], calls
    out = capsys.readouterr().out
    assert "Preflight feed check" not in out


# ---------------------------------------------------------------------------
# 3. A drifted settings.yaml makes the gate exit 1
# ---------------------------------------------------------------------------

def _build_temp_root(tmp_path: Path, *, drift: bool) -> Path:
    """Temp deployment root with copies of the real settings / .env / manifest.

    ``load_config()`` and ``load_preregister_manifest()`` both resolve
    relative to the subprocess cwd, so a temp root holding the real frozen
    manifest plus a (possibly drifted) copy of settings.yaml reproduces the
    repo's hash check without touching the repo files. When ``drift`` is set,
    ``risk.max_positions`` is flipped 3 -> 5, which alters the effective hash.
    """
    (tmp_path / "config").mkdir(parents=True, exist_ok=True)
    (tmp_path / "data" / "research" / "phase10").mkdir(parents=True, exist_ok=True)

    text = REAL_SETTINGS.read_text(encoding="utf-8")
    if drift:
        text = re.sub(r"max_positions:\s*\d+", "max_positions: 5", text)
    (tmp_path / "config" / "settings.yaml").write_text(text, encoding="utf-8")

    if REAL_ENV.exists():
        shutil.copy2(REAL_ENV, tmp_path / ".env")
    shutil.copy2(
        REAL_MANIFEST, tmp_path / "data" / "research" / "phase10" / REAL_MANIFEST.name,
    )
    return tmp_path


def _run_gate_with_temp_root(tmp_path: Path, monkeypatch, capsys, gate):
    """Run the real gate, short-circuiting CI/audit and pointing the real
    hash subprocess at *tmp_path* (so settings + manifest resolve there)."""
    real_rwt = gate.gate_run.run_with_timeout
    calls: list = []

    def fake_run(cmd, **kwargs):
        stage = _stage_of(cmd)
        calls.append(stage)
        if stage in ("ci", "audit"):
            return _FakeResult(0)
        if stage == "hash":
            # The REAL python -c snippet, with cwd redirected to the temp root.
            rc, _timed_out, _d = real_rwt(
                cmd, timeout_s=120, cwd=str(tmp_path), env=kwargs.get("env"),
            )
            return _FakeResult(rc)
        rc, _timed_out, _d = real_rwt(
            cmd, timeout_s=120, cwd=kwargs.get("cwd"), env=kwargs.get("env"),
        )
        return _FakeResult(rc)

    _patch_stages(monkeypatch, gate, fake_run)
    monkeypatch.setattr(sys, "argv", ["run_pre_push_gate.py"])
    rc = gate.main()
    return rc, calls, capsys.readouterr().out


def test_drifted_settings_yaml_makes_gate_exit_1(tmp_path, monkeypatch, capsys) -> None:
    """A parameter drift in settings.yaml => the hash stage fails => exit 1."""
    gate = _load_gate()
    root = _build_temp_root(tmp_path, drift=True)

    rc, calls, out = _run_gate_with_temp_root(root, monkeypatch, capsys, gate)

    assert calls == ["ci", "audit", "hash"], calls
    assert rc == 1, out
    assert "[FAIL] config_hash check FAILED" in out
    assert "GATE BLOCKED" in out
    assert "[PASS] PRE-PUSH GATE PASSED" not in out


def test_clean_settings_yaml_passes_hash_stage(tmp_path, monkeypatch, capsys) -> None:
    """Control: the same harness with an un-drifted settings copy => exit 0.

    Proves the drift test above is a real signal (the temp root itself is a
    faithful reproduction of the repo's frozen state), not a harness bug.
    """
    gate = _load_gate()
    root = _build_temp_root(tmp_path, drift=False)

    rc, calls, out = _run_gate_with_temp_root(root, monkeypatch, capsys, gate)

    assert calls == ["ci", "audit", "hash"], calls
    assert rc == 0, out
    assert "[PASS] config_hash matches the frozen Fase 10 manifest" in out
    assert "[PASS] PRE-PUSH GATE PASSED" in out


def test_missing_manifest_exits_two(tmp_path, monkeypatch, capsys) -> None:
    """Contract pin: a missing frozen manifest => exit 2 (unreachable stage)."""
    gate = _load_gate()
    root = _build_temp_root(tmp_path, drift=False)
    # Remove the manifest from the temp root — the hash stage then sees None.
    manifest = root / "data" / "research" / "phase10" / REAL_MANIFEST.name
    manifest.unlink()

    rc, calls, out = _run_gate_with_temp_root(root, monkeypatch, capsys, gate)

    assert calls == ["ci", "audit", "hash"], calls
    assert rc == 2, out
    assert "[FAIL] config_hash check FAILED" in out

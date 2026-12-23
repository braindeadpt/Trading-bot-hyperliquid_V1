"""Tests for the git hooks: scripts/ops/run_git_hooks.py + scripts/ops/install_git_hooks.py.

Pins the contract:

  * pre-commit fast path only touches STAGED files — syntax check, scoped
    security audit of staged src/ files, and the frozen config_hash — and
    stays green on a clean commit while blocking bad syntax, CRITICAL
    findings, a drifted settings.yaml (exit 1) and a missing frozen manifest
    (exit 2);
  * pre-push resolves the refs being pushed, runs quick static checks plus
    changed/name-matched/critical tests, and falls back to the full gate for
    high-risk changes, unresolved bases, or BOT_PRE_PUSH_FULL=1;
  * the installer is idempotent, never clobbers foreign hooks without
    --force (backing up to .bak), and uninstalls only its own hooks.

The git flow is exercised against a real temp repository (git init) with the
real settings / .env / frozen manifest copied in — the same temp-root pattern
used by the pre-push gate tests.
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
RUNNER = ROOT / "scripts" / "ops" / "run_git_hooks.py"
INSTALLER = ROOT / "scripts" / "ops" / "install_git_hooks.py"
REAL_SETTINGS = ROOT / "config" / "settings.yaml"
REAL_ENV = ROOT / ".env"
REAL_MANIFEST = (
    ROOT / "data" / "research" / "phase10" / "phase10_preregister.json"
)

pytestmark = pytest.mark.unit


def _load_hook():
    spec = importlib.util.spec_from_file_location("run_git_hooks", RUNNER)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


class _FakeResult:
    def __init__(self, returncode: int, stdout: str = "") -> None:
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = ""


# ---------------------------------------------------------------------------
# Helpers: a temp git repo with the real config / manifest copied in
# ---------------------------------------------------------------------------

def _make_repo(base: Path, *, drift: bool = False, with_manifest: bool = True) -> Path:
    """Create a fresh temp git repo under *base* (callers pass a unique base
    per repo so several repos can share one tmp_path fixture)."""
    repo = base / "repo"
    (repo / "src").mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(repo)], check=True)

    (repo / "config").mkdir(parents=True)
    text = REAL_SETTINGS.read_text(encoding="utf-8")
    if drift:
        text = re.sub(r"max_positions:\s*\d+", "max_positions: 5", text)
    (repo / "config" / "settings.yaml").write_text(text, encoding="utf-8")
    if REAL_ENV.exists():
        shutil.copy2(REAL_ENV, repo / ".env")
    if with_manifest:
        (repo / "data" / "research" / "phase10").mkdir(parents=True)
        shutil.copy2(
            REAL_MANIFEST,
            repo / "data" / "research" / "phase10" / REAL_MANIFEST.name,
        )
    return repo


def _stage(repo: Path, rel: str, content: str) -> None:
    p = repo / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content, encoding="utf-8")
    subprocess.run(["git", "add", rel], cwd=str(repo), check=True)


ZERO_SHA = "0" * 40
CRITICAL_TEST_FILES = (
    "tests/test_critical_fixes.py",
    "tests/test_cascade_simulation.py",
    "tests/test_engine_boot_integration.py",
    "tests/test_mainnet_readiness_5_6.py",
    "tests/test_config_dual_module_identity.py",
)


def _git(repo: Path, *args: str) -> str:
    r = subprocess.run(
        ["git", *args], cwd=str(repo), capture_output=True, text=True, check=True,
    )
    return r.stdout.strip()


def _commit_file(repo: Path, rel: str, content: str, message: str) -> str:
    p = repo / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content, encoding="utf-8")
    subprocess.run(["git", "add", rel], cwd=str(repo), check=True)
    subprocess.run(
        [
            "git", "-c", "user.name=Hook Test", "-c", "user.email=hook-test@example.com",
            "commit", "-q", "-m", message,
        ],
        cwd=str(repo), check=True,
    )
    return _git(repo, "rev-parse", "HEAD")


def _make_history_repo(base: Path) -> tuple[Path, str]:
    """Temp repo with one base commit and origin/feat/post-cutover pointing at it."""
    repo = _make_repo(base)
    base_sha = _commit_file(repo, "src/base.py", "x = 1\n", "base")
    _git(repo, "update-ref", "refs/remotes/origin/feat/post-cutover", base_sha)
    return repo, base_sha


def _push_stdin_line(local_sha: str, remote_sha: str, ref: str = "refs/heads/lightning/work") -> str:
    return f"{ref} {local_sha} {ref} {remote_sha}\n"


def _write_critical_test_files(repo: Path) -> None:
    for rel in CRITICAL_TEST_FILES:
        p = repo / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("# placeholder used only for path selection\n", encoding="utf-8")


def _run_hook(repo: Path, *args: str):
    return subprocess.run(
        [sys.executable, str(RUNNER), *args],
        capture_output=True, text=True, cwd=str(repo),
    )


def _run_installer(repo: Path, *args: str):
    return subprocess.run(
        [sys.executable, str(INSTALLER), *args],
        capture_output=True, text=True, cwd=str(repo),
    )


# ---------------------------------------------------------------------------
# Fast-path pieces (in-process)
# ---------------------------------------------------------------------------

def test_syntax_check_flags_bad_and_passes_good(tmp_path) -> None:
    mod = _load_hook()
    repo = _make_repo(tmp_path)
    (repo / "src" / "bad.py").write_text("def f(:\n", encoding="utf-8")
    (repo / "src" / "ok.py").write_text("x = 1\n", encoding="utf-8")

    assert mod._syntax_check(repo, ["src/ok.py"]) == 0
    assert mod._syntax_check(repo, ["src/bad.py"]) == 1
    # missing file (rename side) is skipped, not failed
    assert mod._syntax_check(repo, ["src/gone.py"]) == 0


def test_scoped_audit_blocks_critical_in_staged_file(tmp_path) -> None:
    mod = _load_hook()
    repo = _make_repo(tmp_path)
    (repo / "src" / "evil.py").write_text("x = eval('1+1')\n", encoding="utf-8")
    (repo / "src" / "ok.py").write_text("x = 1\n", encoding="utf-8")

    assert mod._scoped_audit(repo, ["src/ok.py"], fail_on_high=False) == 0
    assert mod._scoped_audit(repo, ["src/evil.py"], fail_on_high=False) == 1


def test_config_hash_check_clean_drift_missing(tmp_path) -> None:
    mod = _load_hook()

    clean = _make_repo(tmp_path / "clean", drift=False)
    assert mod._config_hash_check(clean) == 0

    drifted = _make_repo(tmp_path / "drift", drift=True)
    assert mod._config_hash_check(drifted) == 1

    no_manifest = _make_repo(tmp_path / "nomanifest", with_manifest=False)
    assert mod._config_hash_check(no_manifest) == 2


def test_pre_push_full_env_delegates_to_full_gate(monkeypatch, capsys) -> None:
    mod = _load_hook()
    calls: list = []

    def fake_run(cmd, **kwargs):
        calls.append(" ".join(cmd) if isinstance(cmd, list) else str(cmd))
        return _FakeResult(7)

    monkeypatch.setenv("BOT_PRE_PUSH_FULL", "1")
    monkeypatch.setattr(subprocess, "run", fake_run)

    assert mod._pre_push(ROOT, stdin_text="") == 7
    assert len(calls) == 1
    assert "run_pre_push_gate.py" in calls[0]
    out = capsys.readouterr().out
    assert "BOT_PRE_PUSH_FULL=1" in out
    assert "full battery stays in CI" in out


# ---------------------------------------------------------------------------
# pre-push diff resolution and fast-gate test selection
# ---------------------------------------------------------------------------

def test_pre_push_diff_new_branch_uses_merge_base_with_feat_post_cutover(tmp_path) -> None:
    mod = _load_hook()
    repo, base_sha = _make_history_repo(tmp_path)
    _git(repo, "switch", "-q", "-c", "lightning/new")
    _commit_file(repo, "src/foo.py", "x = 2\n", "change foo")
    local_sha = _commit_file(repo, "tests/test_foo.py", "def test_foo():\n    assert True\n", "add foo test")

    resolution = mod._resolve_push_diff(repo, _push_stdin_line(local_sha, ZERO_SHA))

    assert not resolution.requires_full
    assert set(resolution.files) == {"src/foo.py", "tests/test_foo.py"}
    assert any("origin/feat/post-cutover" in reason for reason in resolution.reasons)
    assert base_sha != local_sha


def test_pre_push_diff_existing_branch_uses_remote_sha_from_hook_stdin(tmp_path) -> None:
    mod = _load_hook()
    repo, base_sha = _make_history_repo(tmp_path)
    _commit_file(repo, "src/foo.py", "x = 2\n", "change foo")
    local_sha = _commit_file(repo, "tests/test_foo.py", "def test_foo():\n    assert True\n", "add foo test")

    resolution = mod._resolve_push_diff(repo, _push_stdin_line(local_sha, base_sha))

    assert not resolution.requires_full
    assert set(resolution.files) == {"src/foo.py", "tests/test_foo.py"}
    assert any("remote ref" in reason for reason in resolution.reasons)


def test_pre_push_diff_branch_deletion_has_no_files_and_does_not_require_full(tmp_path) -> None:
    mod = _load_hook()
    repo, base_sha = _make_history_repo(tmp_path)

    resolution = mod._resolve_push_diff(repo, _push_stdin_line(ZERO_SHA, base_sha))

    assert not resolution.requires_full
    assert resolution.files == ()
    assert any("delete" in reason.lower() for reason in resolution.reasons)


def test_pre_push_diff_unresolvable_new_branch_base_requires_full_gate(tmp_path) -> None:
    mod = _load_hook()
    repo = _make_repo(tmp_path)
    local_sha = _commit_file(repo, "src/foo.py", "x = 1\n", "change foo")

    resolution = mod._resolve_push_diff(repo, _push_stdin_line(local_sha, ZERO_SHA))

    assert resolution.requires_full
    assert any("base" in reason.lower() for reason in resolution.reasons)


def test_pre_push_diff_existing_branch_missing_remote_object_requires_full_gate(tmp_path) -> None:
    mod = _load_hook()
    repo, _base_sha = _make_history_repo(tmp_path)
    local_sha = _commit_file(repo, "src/foo.py", "x = 2\n", "change foo")
    missing_sha = "1" * 40

    resolution = mod._resolve_push_diff(repo, _push_stdin_line(local_sha, missing_sha))

    assert resolution.requires_full
    assert any("not usable" in reason for reason in resolution.reasons)


def test_pre_push_diff_multiple_refs_aggregates_all_pushed_commits(tmp_path) -> None:
    mod = _load_hook()
    repo, base_sha = _make_history_repo(tmp_path)
    _git(repo, "switch", "-q", "-c", "lightning/one")
    first_sha = _commit_file(repo, "src/foo.py", "x = 2\n", "change foo")
    _git(repo, "switch", "-q", "-c", "lightning/two", base_sha)
    second_sha = _commit_file(repo, "src/bar.py", "x = 3\n", "change bar")

    stdin_text = (
        _push_stdin_line(first_sha, ZERO_SHA, ref="refs/heads/lightning/one")
        + _push_stdin_line(second_sha, ZERO_SHA, ref="refs/heads/lightning/two")
    )
    resolution = mod._resolve_push_diff(repo, stdin_text)

    assert not resolution.requires_full
    assert set(resolution.files) == {"src/foo.py", "src/bar.py"}


def test_pre_push_high_risk_file_invokes_full_gate(monkeypatch, tmp_path, capsys) -> None:
    mod = _load_hook()
    repo, _base_sha = _make_history_repo(tmp_path)
    local_sha = _commit_file(repo, "requirements.txt", "pytest==9.1.1\n", "change requirements")
    monkeypatch.setattr(mod, "_run_full_pre_push_gate", lambda root: 9)

    rc = mod._pre_push(repo, stdin_text=_push_stdin_line(local_sha, ZERO_SHA))

    assert rc == 9
    out = capsys.readouterr().out
    assert "requirements.txt" in out
    assert "full battery stays in CI" in out


def test_pre_push_syntax_failure_still_states_full_battery_stays_in_ci(tmp_path, capsys) -> None:
    mod = _load_hook()
    repo, _base_sha = _make_history_repo(tmp_path)
    local_sha = _commit_file(repo, "src/bad.py", "def f(:\n", "bad syntax")

    rc = mod._pre_push(repo, stdin_text=_push_stdin_line(local_sha, ZERO_SHA))

    assert rc == 1
    out = capsys.readouterr().out
    assert "[BLOCKED] syntax errors" in out
    assert "full battery stays in CI" in out


@pytest.mark.parametrize(
    "path",
    ["requirements.txt", "tests/conftest.py", "pytest.ini", "config/settings.yaml"],
)
def test_pre_push_high_risk_files_require_full_gate(path) -> None:
    mod = _load_hook()

    reason = mod._full_gate_reason_for_files([path])

    assert reason is not None
    assert path in reason


def test_fast_test_selection_includes_changed_name_matched_and_critical_tests(tmp_path) -> None:
    mod = _load_hook()
    repo = _make_repo(tmp_path)
    _write_critical_test_files(repo)
    for rel in ("tests/test_foo.py", "tests/test_bar.py", "tests/test_git_hooks.py"):
        p = repo / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("# placeholder\n", encoding="utf-8")

    selection = mod._select_fast_tests(
        repo,
        [
            "src/foo.py",
            "scripts/ops/run_git_hooks.py",
            "tests/test_bar.py",
            "src/lonely.py",
        ],
    )

    assert "tests/test_foo.py" in selection.files
    assert "tests/test_git_hooks.py" in selection.files
    assert "tests/test_bar.py" in selection.files
    for rel in CRITICAL_TEST_FILES:
        assert rel in selection.files
    assert "tests/test_lonely.py" not in selection.files
    assert selection.unmatched == ("src/lonely.py",)
    assert any("src/foo.py" in reason for reason in selection.reasons["tests/test_foo.py"])
    assert any("changed test" in reason for reason in selection.reasons["tests/test_bar.py"])
    assert any("critical" in reason for reason in selection.reasons["tests/test_critical_fixes.py"])


@pytest.mark.parametrize("script_name", ["run_git_hooks.py", "install_git_hooks.py"])
def test_fast_test_selection_matches_ops_action_scripts_to_git_hooks_tests(tmp_path, script_name) -> None:
    mod = _load_hook()
    repo = _make_repo(tmp_path)
    _write_critical_test_files(repo)
    p = repo / "tests" / "test_git_hooks.py"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("# placeholder\n", encoding="utf-8")

    selection = mod._select_fast_tests(repo, [f"scripts/ops/{script_name}"])

    assert "tests/test_git_hooks.py" in selection.files
    assert selection.unmatched == ()
    assert any(script_name in reason for reason in selection.reasons["tests/test_git_hooks.py"])


def test_pre_push_fast_path_runs_static_checks_and_selected_tests(monkeypatch, tmp_path, capsys) -> None:
    mod = _load_hook()
    repo, _base_sha = _make_history_repo(tmp_path)
    _git(repo, "switch", "-q", "-c", "lightning/fast")
    _commit_file(repo, "src/foo.py", "x = 2\n", "change foo")
    local_sha = _commit_file(repo, "tests/test_foo.py", "def test_foo():\n    assert True\n", "add foo test")
    _write_critical_test_files(repo)
    calls: list[list[str]] = []

    def fake_run_with_timeout(cmd, timeout_s, cwd=None, env=None):
        calls.append([str(part) for part in cmd])
        return 0, False, 0.1

    monkeypatch.setattr(mod.gate_run, "run_with_timeout", fake_run_with_timeout)
    monkeypatch.setattr(
        mod, "_run_full_pre_push_gate", lambda root: pytest.fail("fast path must not run the full gate")
    )

    rc = mod._pre_push(repo, stdin_text=_push_stdin_line(local_sha, ZERO_SHA))

    assert rc == 0
    rendered = [" ".join(cmd) for cmd in calls]
    assert any("security.audit" in cmd for cmd in rendered)
    assert any("audit_all.py" in cmd for cmd in rendered)
    assert any("lookahead_audit.py" in cmd and "--ci" in cmd for cmd in rendered)
    pytest_cmds = [cmd for cmd in calls if "-m" in cmd and "pytest" in cmd]
    assert len(pytest_cmds) == 1
    pytest_cmd = pytest_cmds[0]
    assert "tests/test_foo.py" in pytest_cmd
    for rel in CRITICAL_TEST_FILES:
        assert rel in pytest_cmd

    out = capsys.readouterr().out
    assert "tests/test_foo.py" in out
    assert "src/foo.py" in out
    assert "critical" in out
    assert "full battery stays in CI" in out


# ---------------------------------------------------------------------------
# pre-commit fast path against a real temp git repo
# ---------------------------------------------------------------------------

def test_pre_commit_clean_staged_file_exits_zero(tmp_path) -> None:
    repo = _make_repo(tmp_path)
    _stage(repo, "src/ok.py", "x = 1\n")
    r = _run_hook(repo, "--hook", "pre-commit")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "[PASS] pre-commit fast path OK." in r.stdout


def test_pre_commit_no_staged_files_exits_zero(tmp_path) -> None:
    repo = _make_repo(tmp_path)
    r = _run_hook(repo, "--hook", "pre-commit")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "No staged files" in r.stdout


def test_pre_commit_bad_syntax_exits_one(tmp_path) -> None:
    repo = _make_repo(tmp_path)
    _stage(repo, "src/bad.py", "def f(:\n")
    r = _run_hook(repo, "--hook", "pre-commit")
    assert r.returncode == 1, r.stdout + r.stderr
    assert "src/bad.py" in r.stdout
    assert "[BLOCKED] syntax errors" in r.stdout


def test_pre_commit_critical_finding_exits_one(tmp_path) -> None:
    repo = _make_repo(tmp_path)
    _stage(repo, "src/evil.py", "x = eval('1+1')\n")
    r = _run_hook(repo, "--hook", "pre-commit")
    assert r.returncode == 1, r.stdout + r.stderr
    assert "AUDIT-001" in r.stdout


def test_pre_commit_config_drift_exits_one(tmp_path) -> None:
    repo = _make_repo(tmp_path, drift=True)
    _stage(repo, "src/ok.py", "x = 1\n")
    r = _run_hook(repo, "--hook", "pre-commit")
    assert r.returncode == 1, r.stdout + r.stderr
    assert "config_hash drifted" in r.stdout


def test_pre_commit_missing_manifest_exits_two(tmp_path) -> None:
    repo = _make_repo(tmp_path, with_manifest=False)
    _stage(repo, "src/ok.py", "x = 1\n")
    r = _run_hook(repo, "--hook", "pre-commit")
    assert r.returncode == 2, r.stdout + r.stderr
    assert "frozen Fase 10 manifest missing" in r.stdout


# ---------------------------------------------------------------------------
# Installer
# ---------------------------------------------------------------------------

def test_install_creates_both_hooks(tmp_path) -> None:
    repo = _make_repo(tmp_path)
    r = _run_installer(repo)
    assert r.returncode == 0, r.stdout + r.stderr
    for name in ("pre-commit", "pre-push"):
        hook = repo / ".git" / "hooks" / name
        assert hook.exists()
        body = hook.read_text(encoding="utf-8")
        assert "Managed by scripts/ops/install_git_hooks.py" in body
        assert "run_git_hooks.py" in body
        assert name in body  # the --hook argument matches the file name


def test_install_is_idempotent(tmp_path) -> None:
    repo = _make_repo(tmp_path)
    assert _run_installer(repo).returncode == 0
    first = (repo / ".git" / "hooks" / "pre-commit").read_text(encoding="utf-8")
    r2 = _run_installer(repo)
    assert r2.returncode == 0, r2.stdout + r2.stderr
    second = (repo / ".git" / "hooks" / "pre-commit").read_text(encoding="utf-8")
    assert first == second


def test_install_refuses_foreign_hook_without_force(tmp_path) -> None:
    repo = _make_repo(tmp_path)
    foreign = repo / ".git" / "hooks" / "pre-commit"
    foreign.parent.mkdir(parents=True, exist_ok=True)
    foreign.write_text("#!/bin/sh\necho my own hook\n", encoding="utf-8")

    r = _run_installer(repo)
    assert r.returncode == 1
    assert "foreign hook" in r.stdout
    assert foreign.read_text(encoding="utf-8") == "#!/bin/sh\necho my own hook\n"


def test_install_force_backs_up_foreign_hook(tmp_path) -> None:
    repo = _make_repo(tmp_path)
    foreign = repo / ".git" / "hooks" / "pre-commit"
    foreign.parent.mkdir(parents=True, exist_ok=True)
    foreign.write_text("#!/bin/sh\necho my own hook\n", encoding="utf-8")

    r = _run_installer(repo, "--force")
    assert r.returncode == 0, r.stdout + r.stderr
    assert (repo / ".git" / "hooks" / "pre-commit.bak").exists()
    body = foreign.read_text(encoding="utf-8")
    assert "Managed by scripts/ops/install_git_hooks.py" in body


def test_uninstall_removes_managed_only(tmp_path) -> None:
    repo = _make_repo(tmp_path)
    assert _run_installer(repo).returncode == 0
    foreign = repo / ".git" / "hooks" / "pre-commit"
    foreign.write_text("#!/bin/sh\necho foreign\n", encoding="utf-8")

    r = _run_installer(repo, "--uninstall")
    assert r.returncode == 0, r.stdout + r.stderr
    # pre-push was managed -> removed; pre-commit is now foreign -> left alone
    assert not (repo / ".git" / "hooks" / "pre-push").exists()
    assert foreign.read_text(encoding="utf-8") == "#!/bin/sh\necho foreign\n"


def test_list_reports_states(tmp_path) -> None:
    repo = _make_repo(tmp_path)
    r = _run_installer(repo, "--list")
    assert "not installed" in r.stdout
    assert _run_installer(repo).returncode == 0
    r2 = _run_installer(repo, "--list")
    assert "managed hook installed" in r2.stdout

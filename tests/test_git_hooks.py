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
import textwrap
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


def _git_local_env_vars() -> tuple[str, ...]:
    probe_env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    r = subprocess.run(
        ["git", "rev-parse", "--local-env-vars"],
        capture_output=True, text=True, check=False, env=probe_env,
    )
    if r.returncode == 0:
        return tuple(line.strip() for line in r.stdout.splitlines() if line.strip())
    return (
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


_GIT_LOCAL_ENV_VARS = _git_local_env_vars()


@pytest.fixture(autouse=True)
def _strip_git_local_env_vars(monkeypatch):
    """Test repos must never inherit the hook's repository-local git environment."""
    for name in _GIT_LOCAL_ENV_VARS:
        monkeypatch.delenv(name, raising=False)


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


def _repo_state(repo: Path) -> tuple[str, str, str]:
    return (
        _git(repo, "rev-parse", "HEAD"),
        _git(repo, "ls-files", "--stage"),
        _git(repo, "status", "--porcelain=v1", "--untracked-files=all"),
    )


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


def test_pre_push_full_env_delegates_to_full_gate(monkeypatch, capsys, tmp_path) -> None:
    mod = _load_hook()
    repo, _base_sha = _make_history_repo(tmp_path)
    local_sha = _commit_file(repo, "src/foo.py", "x = 1\n", "commit foo")
    calls: list = []
    kwargs_seen: list = []
    real_run = subprocess.run

    def fake_run(cmd, **kwargs):
        rendered = " ".join(cmd) if isinstance(cmd, list) else str(cmd)
        if "run_pre_push_gate.py" not in rendered:
            return real_run(cmd, **kwargs)
        calls.append(rendered)
        kwargs_seen.append(kwargs)
        return _FakeResult(7)

    monkeypatch.setenv("BOT_PRE_PUSH_FULL", "1")
    monkeypatch.setenv("GIT_DIR", "/poison/.git")
    monkeypatch.setenv("GIT_INDEX_FILE", "/poison/index")
    monkeypatch.setattr(subprocess, "run", fake_run)

    assert mod._pre_push(repo, stdin_text=_push_stdin_line(local_sha, ZERO_SHA)) == 7
    assert len(calls) == 1
    assert "run_pre_push_gate.py" in calls[0]
    assert "env" in kwargs_seen[0]
    assert "GIT_DIR" not in kwargs_seen[0]["env"]
    assert "GIT_INDEX_FILE" not in kwargs_seen[0]["env"]
    out = capsys.readouterr().out
    assert "BOT_PRE_PUSH_FULL=1" in out
    assert "full battery stays in CI" in out


def test_gate_env_strips_all_git_local_env_vars(monkeypatch, tmp_path) -> None:
    mod = _load_hook()
    for name in _GIT_LOCAL_ENV_VARS:
        monkeypatch.setenv(name, "poison")

    env = mod._gate_env(tmp_path)

    for name in _GIT_LOCAL_ENV_VARS:
        assert name not in env


def test_pre_push_empty_stdin_exits_zero_with_nothing_to_push(monkeypatch, capsys) -> None:
    mod = _load_hook()
    monkeypatch.setattr(
        mod, "_run_full_pre_push_gate", lambda root: pytest.fail("empty stdin must not run the full gate")
    )
    monkeypatch.setattr(
        mod, "_fast_pre_push", lambda root, resolution: pytest.fail("empty stdin must not run the fast gate")
    )

    assert mod._pre_push(ROOT, stdin_text="") == 0
    assert "nada para enviar" in capsys.readouterr().out


def test_pre_push_empty_stdin_exits_zero_even_when_full_env_is_set(monkeypatch, capsys) -> None:
    mod = _load_hook()
    monkeypatch.setenv("BOT_PRE_PUSH_FULL", "1")
    monkeypatch.setattr(
        mod, "_run_full_pre_push_gate", lambda root: pytest.fail("empty hook stdin means nothing to push")
    )

    assert mod._pre_push(ROOT, stdin_text="") == 0
    assert "nada para enviar" in capsys.readouterr().out


def test_pre_push_malformed_stdin_line_falls_back_to_full_gate(monkeypatch, capsys) -> None:
    mod = _load_hook()
    monkeypatch.setattr(mod, "_run_full_pre_push_gate", lambda root: 11)

    assert mod._pre_push(ROOT, stdin_text="refs/heads/x only-two-fields\n") == 11
    assert "não foi possível interpretar" in capsys.readouterr().out


def test_pre_push_manual_terminal_without_stdin_falls_back_to_full_gate(monkeypatch) -> None:
    mod = _load_hook()

    class _TerminalStdin:
        def isatty(self) -> bool:
            return True

        def read(self) -> str:
            raise AssertionError("terminal stdin must not be read")

    monkeypatch.setattr(sys, "stdin", _TerminalStdin())
    monkeypatch.setattr(mod, "_run_full_pre_push_gate", lambda root: 13)

    assert mod._pre_push(ROOT) == 13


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


def test_pre_push_sha_not_head_is_not_claimed_as_locally_verified(monkeypatch, tmp_path, capsys) -> None:
    mod = _load_hook()
    repo, base_sha = _make_history_repo(tmp_path)
    _commit_file(repo, "src/current.py", "x = 1\n", "move HEAD beyond the pushed object")
    monkeypatch.setattr(
        mod, "_run_full_pre_push_gate", lambda root: pytest.fail("mismatched SHA must not run the full gate")
    )
    monkeypatch.setattr(
        mod, "_fast_pre_push", lambda root, resolution: pytest.fail("mismatched SHA must not run the fast gate")
    )

    rc = mod._pre_push(repo, stdin_text=_push_stdin_line(base_sha, ZERO_SHA))

    assert rc == 0
    out = capsys.readouterr().out
    assert "not checked out at HEAD" in out
    assert "not verified locally" in out
    assert "CI decides" in out
    assert "[PASS]" not in out


def test_pre_push_full_env_still_does_not_verify_mismatched_sha(monkeypatch, tmp_path, capsys) -> None:
    mod = _load_hook()
    repo, base_sha = _make_history_repo(tmp_path)
    _commit_file(repo, "src/current.py", "x = 1\n", "move HEAD beyond the pushed object")
    monkeypatch.setenv("BOT_PRE_PUSH_FULL", "1")
    monkeypatch.setattr(
        mod, "_run_full_pre_push_gate", lambda root: pytest.fail("full mode cannot verify a mismatched SHA")
    )
    monkeypatch.setattr(
        mod, "_fast_pre_push", lambda root, resolution: pytest.fail("full mode must not use the fast gate")
    )

    rc = mod._pre_push(repo, stdin_text=_push_stdin_line(base_sha, ZERO_SHA))

    assert rc == 0
    out = capsys.readouterr().out
    assert "not checked out at HEAD" in out
    assert "CI decides" in out


def test_pre_push_dirty_tracked_files_run_gate_but_never_pass(monkeypatch, tmp_path, capsys) -> None:
    """Dirty tree + pushed commit == HEAD: the gate RUNS (fast path here),
    a pass exits 0 but is reported as não verificado exactamente — never PASS."""
    mod = _load_hook()
    repo, _base_sha = _make_history_repo(tmp_path)
    local_sha = _commit_file(repo, "src/foo.py", "x = 1\n", "commit foo")
    (repo / "src" / "foo.py").write_text("x = 2\n", encoding="utf-8")
    seen: dict = {}

    def fake_fast(root, resolution, **kwargs):
        seen.update(kwargs)
        return 0

    monkeypatch.setattr(mod, "_fast_pre_push", fake_fast)
    monkeypatch.setattr(
        mod, "_run_full_pre_push_gate", lambda root, **kw: pytest.fail("clean-diff push must not run the full gate")
    )

    rc = mod._pre_push(repo, stdin_text=_push_stdin_line(local_sha, ZERO_SHA))

    assert rc == 0
    assert seen.get("exact") is False, "dirty tree must pass exact=False into the gate"
    out = capsys.readouterr().out
    assert "uncommitted changes in tracked files" in out
    assert "src/foo.py" in out
    assert "não verificado exactamente" in out
    assert "verifier of record" in out
    assert "[PASS]" not in out


def test_pre_push_dirty_tracked_files_gate_failure_blocks_and_lists(monkeypatch, tmp_path, capsys) -> None:
    """A failing gate on a dirty tree blocks the push and lists the
    uncommitted files."""
    mod = _load_hook()
    repo, _base_sha = _make_history_repo(tmp_path)
    local_sha = _commit_file(repo, "src/foo.py", "x = 1\n", "commit foo")
    (repo / "src" / "foo.py").write_text("x = 2\n", encoding="utf-8")
    monkeypatch.setattr(mod, "_fast_pre_push", lambda root, resolution, **kw: 1)
    monkeypatch.setattr(
        mod, "_run_full_pre_push_gate", lambda root, **kw: pytest.fail("clean-diff push must not run the full gate")
    )

    rc = mod._pre_push(repo, stdin_text=_push_stdin_line(local_sha, ZERO_SHA))

    assert rc == 1
    out = capsys.readouterr().out
    assert "BLOCKED" in out
    assert "src/foo.py" in out
    assert "não verificado exactamente" not in out


def test_pre_push_dirty_tracked_files_full_env_runs_full_gate_inexact(monkeypatch, tmp_path, capsys) -> None:
    """BOT_PRE_PUSH_FULL=1 must be respected on a dirty tree: the full gate
    runs, still inexact."""
    mod = _load_hook()
    repo, _base_sha = _make_history_repo(tmp_path)
    local_sha = _commit_file(repo, "src/foo.py", "x = 1\n", "commit foo")
    (repo / "src" / "foo.py").write_text("x = 2\n", encoding="utf-8")
    seen: dict = {}

    def fake_full(root, **kwargs):
        seen.update(kwargs)
        return 0

    monkeypatch.setenv("BOT_PRE_PUSH_FULL", "1")
    monkeypatch.setattr(mod, "_run_full_pre_push_gate", fake_full)
    monkeypatch.setattr(
        mod, "_fast_pre_push", lambda root, resolution, **kw: pytest.fail("full mode must not use the fast gate")
    )

    rc = mod._pre_push(repo, stdin_text=_push_stdin_line(local_sha, ZERO_SHA))

    assert rc == 0
    assert seen.get("exact") is False, "dirty tree must pass exact=False into the full gate"
    out = capsys.readouterr().out
    assert "BOT_PRE_PUSH_FULL=1" in out
    assert "não verificado exactamente" in out
    assert "[PASS]" not in out


def test_full_gate_inexact_replaces_pass_banner(monkeypatch, tmp_path, capsys) -> None:
    """In inexact mode the full gate's own '[PASS] ... safe to commit/push'
    banner would overclaim — it must be replaced, never printed."""
    mod = _load_hook()

    class FakeCompleted:
        returncode = 0
        stdout = "lots of gate output\n[PASS] PRE-PUSH GATE PASSED - safe to commit/push.\n"
        stderr = ""

    monkeypatch.setattr(mod.subprocess, "run", lambda *a, **kw: FakeCompleted())

    rc = mod._run_full_pre_push_gate(tmp_path, exact=False)

    assert rc == 0
    out = capsys.readouterr().out
    assert "NOT exactly verified" in out
    assert "[PASS]" not in out


def test_full_gate_exact_keeps_live_output_and_banner(monkeypatch, tmp_path, capsys) -> None:
    """Exact mode streams the gate live and leaves its PASS banner untouched."""
    mod = _load_hook()

    class FakeCompleted:
        returncode = 0

    fake_run_kwargs = []

    def recording_run(*args, **kwargs):
        fake_run_kwargs.append(kwargs)
        return FakeCompleted()

    monkeypatch.setattr(mod.subprocess, "run", recording_run)

    rc = mod._run_full_pre_push_gate(tmp_path, exact=True)

    assert rc == 0
    assert "capture_output" not in fake_run_kwargs[0], "exact mode must stream live"


def test_pushed_object_commit_peels_annotated_tag(tmp_path) -> None:
    mod = _load_hook()
    repo, _base_sha = _make_history_repo(tmp_path)
    head_sha = _commit_file(repo, "src/foo.py", "x = 1\n", "commit foo")
    _git(
        repo,
        "-c", "user.name=Hook Test", "-c", "user.email=hook-test@example.com",
        "tag", "-a", "-m", "tag foo", "v1", head_sha,
    )
    tag_sha = _git(repo, "rev-parse", "refs/tags/v1")

    assert tag_sha != head_sha
    assert mod._commit_sha_for_object(repo, tag_sha) == head_sha
    assert mod._commit_sha_for_object(repo, head_sha) == head_sha


def test_pre_push_annotated_tag_pointing_at_head_uses_peeled_commit(monkeypatch, tmp_path, capsys) -> None:
    mod = _load_hook()
    repo, _base_sha = _make_history_repo(tmp_path)
    head_sha = _commit_file(repo, "src/foo.py", "x = 1\n", "commit foo")
    _git(
        repo,
        "-c", "user.name=Hook Test", "-c", "user.email=hook-test@example.com",
        "tag", "-a", "-m", "tag foo", "v1", head_sha,
    )
    tag_sha = _git(repo, "rev-parse", "refs/tags/v1")
    monkeypatch.setattr(mod, "_fast_pre_push", lambda root, resolution: 5)

    rc = mod._pre_push(repo, stdin_text=_push_stdin_line(tag_sha, ZERO_SHA, ref="refs/tags/v1"))

    assert rc == 5
    out = capsys.readouterr().out
    assert "not checked out at HEAD" not in out
    assert "not verified locally" not in out


def test_pre_push_diff_rename_out_of_config_lists_source_and_destination(tmp_path) -> None:
    mod = _load_hook()
    repo = _make_repo(tmp_path)
    base_sha = _commit_file(repo, "config/.env.example", "EXAMPLE=1\n", "base config example")
    _git(repo, "update-ref", "refs/remotes/origin/feat/post-cutover", base_sha)
    _git(repo, "switch", "-q", "-c", "lightning/rename")
    (repo / "docs").mkdir(exist_ok=True)
    subprocess.run(["git", "mv", "config/.env.example", "docs/env.example"], cwd=str(repo), check=True)
    subprocess.run(
        [
            "git", "-c", "user.name=Hook Test", "-c", "user.email=hook-test@example.com",
            "commit", "-q", "-m", "move env example out of config",
        ],
        cwd=str(repo), check=True,
    )
    local_sha = _git(repo, "rev-parse", "HEAD")

    resolution = mod._resolve_push_diff(repo, _push_stdin_line(local_sha, ZERO_SHA))

    assert "config/.env.example" in resolution.files
    assert "docs/env.example" in resolution.files
    reason = mod._full_gate_reason_for_files(resolution.files)
    assert reason is not None
    assert "config/.env.example" in reason


def test_pre_push_invalid_base_invokes_full_gate(monkeypatch, tmp_path) -> None:
    mod = _load_hook()
    repo = _make_repo(tmp_path)
    local_sha = _commit_file(repo, "src/foo.py", "x = 1\n", "commit without default base")
    monkeypatch.setattr(mod, "_run_full_pre_push_gate", lambda root: 9)
    monkeypatch.setattr(
        mod, "_fast_pre_push", lambda root, resolution: pytest.fail("invalid base must not use the fast gate")
    )

    assert mod._pre_push(repo, stdin_text=_push_stdin_line(local_sha, ZERO_SHA)) == 9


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


def test_pre_push_fast_path_without_python_files_runs_critical_subset(monkeypatch, tmp_path, capsys) -> None:
    mod = _load_hook()
    repo, _base_sha = _make_history_repo(tmp_path)
    _git(repo, "switch", "-q", "-c", "lightning/docs-only")
    local_sha = _commit_file(repo, "docs/notes.md", "# notes\n", "docs only")
    _write_critical_test_files(repo)
    calls: list[list[str]] = []

    def fake_run_with_timeout(cmd, timeout_s, cwd=None, env=None):
        calls.append([str(part) for part in cmd])
        return 0, False, 0.1

    monkeypatch.setattr(mod.gate_run, "run_with_timeout", fake_run_with_timeout)
    monkeypatch.setattr(
        mod, "_run_full_pre_push_gate", lambda root: pytest.fail("docs-only diff must not run the full gate")
    )

    rc = mod._pre_push(repo, stdin_text=_push_stdin_line(local_sha, ZERO_SHA))

    assert rc == 0
    pytest_cmds = [cmd for cmd in calls if "-m" in cmd and "pytest" in cmd]
    assert len(pytest_cmds) == 1
    pytest_cmd = pytest_cmds[0]
    selected = [part for part in pytest_cmd if part.startswith("tests/")]
    assert set(selected) == set(CRITICAL_TEST_FILES)
    out = capsys.readouterr().out
    assert "No Python files in the pushed diff; critical tests still run." in out


def test_pre_push_worktree_hook_git_env_does_not_leak_into_gate_subprocesses(tmp_path) -> None:
    """Real worktree + real push to a local bare repo.

    The hook child performs the same kind of git init/add/commit subprocesses
    that tests run in tmp_path. Without stripping the hook-exported local git
    environment, those commands operate on the pushing worktree instead of
    the child cwd, moving HEAD and poisoning its index.
    """
    origin = tmp_path / "origin.git"
    main = tmp_path / "main"
    wt = tmp_path / "wt"
    victim = tmp_path / "victim"
    hooks = tmp_path / "hooks"
    hooks.mkdir()
    subprocess.run(["git", "init", "-q", "--bare", str(origin)], check=True)
    subprocess.run(["git", "init", "-q", str(main)], check=True)
    _commit_file(main, "f.txt", "x\n", "base")
    _git(main, "branch", "-M", "main")
    _git(main, "remote", "add", "origin", str(origin))
    _git(main, "push", "-q", "-u", "origin", "main")

    _git(main, "worktree", "add", "-q", "-b", "feature", str(wt))
    _commit_file(wt, "f.txt", "x\ny\n", "feature change")
    before_main = _repo_state(main)
    before_wt = _repo_state(wt)

    helper = tmp_path / "hook_child.py"
    helper.write_text(
        textwrap.dedent(
            """
            import importlib.util
            import sys
            from pathlib import Path

            ops_dir = Path(sys.argv[1])
            victim = Path(sys.argv[2])
            spec = importlib.util.spec_from_file_location("gate_run", ops_dir / "gate_run.py")
            gate_run = importlib.util.module_from_spec(spec)
            assert spec.loader is not None
            spec.loader.exec_module(gate_run)

            victim.mkdir(parents=True, exist_ok=True)

            def run(*args):
                rc, timed_out, _duration = gate_run.run_with_timeout(
                    list(args), timeout_s=20, cwd=str(victim),
                )
                if timed_out or rc != 0:
                    raise SystemExit(90 + max(rc, 0))

            run("git", "init", "-q")
            (victim / "poison.txt").write_text("poison\\n", encoding="utf-8")
            run("git", "add", "poison.txt")
            run(
                "git", "-c", "user.name=Hook Test", "-c", "user.email=hook-test@example.com",
                "commit", "-q", "-m", "poison",
            )
            """
        ).lstrip(),
        encoding="utf-8",
    )
    python = sys.executable.replace("\\", "/")
    hook = hooks / "pre-push"
    hook.write_text(
        "#!/usr/bin/env sh\n"
        "cat >/dev/null\n"
        f'exec "{python}" "{helper.as_posix()}" '
        f'"{(ROOT / "scripts" / "ops").as_posix()}" "{victim.as_posix()}"\n',
        encoding="utf-8",
    )
    hook.chmod(0o755)
    _git(main, "config", "core.hooksPath", str(hooks))

    push = subprocess.run(
        ["git", "push", "origin", "feature"], cwd=str(wt), capture_output=True, text=True,
    )

    assert push.returncode == 0, push.stdout + push.stderr
    assert (victim / ".git").exists(), "child git init did not create an independent repo"
    assert _repo_state(wt) == before_wt
    assert _repo_state(main) == before_main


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

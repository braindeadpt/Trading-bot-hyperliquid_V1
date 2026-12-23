"""Git hook runner: fast pre-commit path + diff-aware fast pre-push gate.

Two modes (install via scripts/ops/install_git_hooks.py):

  --hook pre-commit  Fast path — runs on every commit, must stay in seconds.
                     Only the STAGED files are checked, plus the frozen
                     config hash:
                       1. Syntax-check every staged ``.py`` file (in-process
                          ``compile()``; no .pyc written, imports unresolved).
                       2. Scoped security audit over ONLY the staged ``.py``
                          files under ``src/`` (CRITICAL blocks;
                          ``--fail-on-high`` also blocks HIGH) — the same
                          rules the full audit runs, restricted to the diff.
                       3. config_hash vs the Fase 10 frozen manifest (always
                          — catches drift even from a ``DEFAULT_CONFIG``
                          change in ``src/utils/config.py``).
                     The slow full pytest battery stays in CI (or in the
                     opt-in full pre-push fallback).

  --hook pre-push    Fast diff-aware gate — resolves every ref update supplied
                     by git on stdin, then runs quick static checks plus the
                     tests affected by the pushed diff and the fixed critical
                     subset. High-risk changes (requirements, conftest.py,
                     pytest.ini, config/), an unresolvable diff base, or
                     BOT_PRE_PUSH_FULL=1 delegate to the full
                     ``scripts/ops/run_pre_push_gate.py`` battery instead.
                     Genuinely empty hook stdin exits 0 with ``nada para
                     enviar``; malformed stdin and manual terminal invocation
                     use the full gate. When a pushed non-delete object does
                     not peel to the commit checked out at HEAD (annotated
                     tags are peeled), the hook abstains — prints no PASS,
                     exits 0, CI decides. Uncommitted changes in tracked files
                     do NOT abstain: the gate runs normally (fast or full,
                     BOT_PRE_PUSH_FULL=1 included) on the working tree — a
                     failure blocks with the dirty files listed, a pass exits
                     0 as "não verificado exactamente", never PASS. Exit code
                     passes through. The full battery stays in CI.

Exit codes: 0 pass · 1 a check failed · 2 infrastructure error (git
unavailable / missing frozen manifest).
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import NamedTuple

ROOT = Path(__file__).resolve().parents[2]
# scripts/ops must be importable both when this file runs as a script (its
# directory is sys.path[0]) and when tests load it via importlib (it is not).
sys.path.insert(0, str(Path(__file__).resolve().parent))
# Bare-import convention shared with main.py: repo root AND src/ on sys.path.
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "src"))

import gate_run  # noqa: E402
from run_pre_push_gate import _HASH_CHECK_SNIPPET  # noqa: E402

DEFAULT_BASE_REF = "origin/feat/post-cutover"
CRITICAL_TEST_FILES = (
    "tests/test_critical_fixes.py",
    "tests/test_cascade_simulation.py",
    "tests/test_engine_boot_integration.py",
    "tests/test_mainnet_readiness_5_6.py",
    "tests/test_config_dual_module_identity.py",
)


class PushDiff(NamedTuple):
    """Files changed by the commits being pushed, or why the full gate is needed."""

    files: tuple[str, ...]
    requires_full: bool
    reasons: tuple[str, ...]
    verification_warnings: tuple[str, ...] = ()
    dirty_files: tuple[str, ...] = ()


class TestSelection(NamedTuple):
    """Pytest files selected for the fast gate, with user-visible reasons."""

    files: tuple[str, ...]
    reasons: dict[str, tuple[str, ...]]
    unmatched: tuple[str, ...]


class HookStdin(NamedTuple):
    """stdin read result that preserves terminal/read-error distinctions."""

    text: str
    interactive: bool
    readable: bool


def _is_zero_sha(value: str) -> bool:
    return bool(value) and set(value) == {"0"}


def _git_stdout(root: Path, *args: str) -> str | None:
    r = subprocess.run(
        ["git", *args], cwd=str(root), capture_output=True, text=True, check=False,
        env=gate_run.env_without_git_local_vars(),
    )
    if r.returncode != 0:
        return None
    return r.stdout.strip()


def _commit_sha_for_object(root: Path, object_sha: str) -> str | None:
    """Return the commit reached by a pushed object, peeling annotated tags."""
    return _git_stdout(root, "rev-parse", f"{object_sha}^{{commit}}")


def _parse_pre_push_stdin(stdin_text: str) -> tuple[list[tuple[str, str, str, str]], int]:
    updates: list[tuple[str, str, str, str]] = []
    malformed = 0
    for line in stdin_text.splitlines():
        parts = line.split()
        if len(parts) == 4:
            updates.append((parts[0], parts[1], parts[2], parts[3]))
        else:
            malformed += 1
    return updates, malformed


def _resolve_push_diff(root: Path, stdin_text: str) -> PushDiff:
    """Resolve pushed refs from pre-push stdin to the files changed by them.

    Existing refs diff against the remote object supplied by git. New refs
    diff against the merge-base with origin/feat/post-cutover. Deletions have
    no new objects to inspect. Any unresolvable base is conservative: full gate.
    """
    updates, malformed = _parse_pre_push_stdin(stdin_text)
    if malformed:
        return PushDiff(
            files=(),
            requires_full=True,
            reasons=(
                f"não foi possível interpretar {malformed} linha(s) do stdin do pre-push; "
                "running the full gate",
            ),
        )
    if not updates:
        return PushDiff(
            files=(),
            requires_full=True,
            reasons=("no ref updates received on pre-push stdin; cannot determine the pushed commits",),
        )

    verification_warnings: list[str] = []
    dirty_files: list[str] = []
    commit_by_object: dict[str, str | None] = {}
    head_sha = _git_stdout(root, "rev-parse", "HEAD")
    dirty_status = _git_stdout(
        root, "status", "--porcelain=v1", "--untracked-files=no",
    )
    if dirty_status is None:
        verification_warnings.append(
            "could not determine whether tracked files are clean; local checkout cannot be trusted"
        )
    elif dirty_status:
        # Uncommitted changes are NOT an abstain case when the pushed commit
        # IS the checkout: the gate still runs on the working tree (fast or
        # full), but a pass is reported as "not verified exactly" — never
        # PASS — and a failure blocks with the dirty files listed.
        for line in dirty_status.splitlines():
            if line.strip():
                # NOTE: porcelain v1 is "XY <path>" but _git_stdout strips the
                # whole output, eating the leading status space of the FIRST
                # line — never slice fixed positions here.
                parts = line.split(maxsplit=1)
                dirty_files.append(parts[1].strip() if len(parts) == 2 else line.strip())
    if not head_sha:
        verification_warnings.append(
            "HEAD could not be resolved; pushed objects cannot be matched to the local checkout"
        )

    for local_ref, local_sha, _remote_ref, _remote_sha in updates:
        if _is_zero_sha(local_sha):
            continue
        commit_sha = _commit_sha_for_object(root, local_sha)
        commit_by_object[local_sha] = commit_sha
        if commit_sha is None:
            verification_warnings.append(
                f"{local_ref}: pushed object {local_sha[:12]} does not peel to a commit"
            )
        elif head_sha and commit_sha != head_sha:
            if commit_sha != local_sha:
                object_description = (
                    f"tag object {local_sha[:12]} points at commit {commit_sha[:12]}"
                )
            else:
                object_description = f"commit {commit_sha[:12]}"
            verification_warnings.append(
                f"{local_ref}: {object_description} is not checked out at HEAD {head_sha[:12]}"
            )

    changed: list[str] = []
    reasons: list[str] = []
    for local_ref, local_sha, remote_ref, remote_sha in updates:
        if _is_zero_sha(local_sha):
            reasons.append(f"{remote_ref}: branch delete — no new commits to inspect")
            continue

        local_commit = commit_by_object.get(local_sha) or local_sha
        if _is_zero_sha(remote_sha):
            base = _git_stdout(root, "merge-base", DEFAULT_BASE_REF, local_commit)
            if not base:
                return PushDiff(
                    files=(),
                    requires_full=True,
                    reasons=(
                        f"{local_ref}: new ref base could not be resolved against "
                        f"{DEFAULT_BASE_REF}; running the full gate",
                    ),
                    verification_warnings=tuple(verification_warnings),
                    dirty_files=tuple(dirty_files),
                )
            reasons.append(
                f"{local_ref}: new ref — diffing merge-base with {DEFAULT_BASE_REF} "
                f"({base[:12]}..{local_commit[:12]})"
            )
        else:
            base = remote_sha
            reasons.append(
                f"{local_ref}: diffing remote ref {remote_ref} "
                f"({base[:12]}..{local_commit[:12]})"
            )

        diff = _git_stdout(root, "diff", "--no-renames", "--name-only", base, local_commit)
        if diff is None:
            return PushDiff(
                files=(),
                requires_full=True,
                reasons=(
                    f"{local_ref}: diff base {base[:12]} is not usable locally; "
                    "running the full gate",
                ),
                verification_warnings=tuple(verification_warnings),
                dirty_files=tuple(dirty_files),
            )
        for path in diff.splitlines():
            normalized = path.strip().replace("\\", "/")
            if normalized:
                changed.append(normalized)

    return PushDiff(
        files=tuple(dict.fromkeys(changed)),
        requires_full=False,
        reasons=tuple(reasons),
        verification_warnings=tuple(verification_warnings),
        dirty_files=tuple(dirty_files),
    )


def _full_gate_reason_for_files(files: list[str] | tuple[str, ...]) -> str | None:
    """Return why the pushed file set must use the full gate, or None."""
    for raw in files:
        path = raw.replace("\\", "/")
        name = PurePosixPath(path).name
        if "/" not in path and name.startswith("requirements") and name.endswith(".txt"):
            return f"{path} changes dependencies; running the full gate"
        if name == "conftest.py":
            return f"{path} changes pytest shared fixtures; running the full gate"
        if name == "pytest.ini":
            return f"{path} changes pytest configuration; running the full gate"
        if path == "config" or path.startswith("config/"):
            return f"{path} changes frozen runtime configuration; running the full gate"
    return None


def _add_selected_test(
    selected: dict[str, list[str]], test_path: str, reason: str,
) -> None:
    selected.setdefault(test_path, [])
    if reason not in selected[test_path]:
        selected[test_path].append(reason)


def _select_fast_tests(root: Path, files: list[str] | tuple[str, ...]) -> TestSelection:
    """Select changed tests, same-name tests, and the fixed critical subset."""
    selected: dict[str, list[str]] = {}
    unmatched: list[str] = []
    normalized_files = [path.replace("\\", "/") for path in files]

    for test_path in CRITICAL_TEST_FILES:
        _add_selected_test(selected, test_path, "fixed critical subset — always runs")

    for path in normalized_files:
        if not path.endswith(".py"):
            continue
        posix = PurePosixPath(path)
        is_test_file = path.startswith("tests/") and posix.name.startswith("test_")
        if is_test_file and (root / path).exists():
            _add_selected_test(selected, path, "changed test file")

        stem = posix.stem
        candidates = [f"tests/test_{stem}.py"]
        for action_prefix in ("run_", "install_"):
            if stem.startswith(action_prefix):
                candidates.append(f"tests/test_{stem[len(action_prefix):]}.py")
        matched = False
        for candidate in candidates:
            if (root / candidate).exists():
                _add_selected_test(selected, candidate, f"name match for changed file {path}")
                matched = True
        if not matched and not is_test_file:
            unmatched.append(path)

    return TestSelection(
        files=tuple(selected.keys()),
        reasons={path: tuple(reasons) for path, reasons in selected.items()},
        unmatched=tuple(unmatched),
    )


def _staged_files(root: Path) -> list:
    """Return the paths staged for commit (added/copied/modified), relative to *root*."""
    r = subprocess.run(
        ["git", "diff", "--cached", "--name-only", "--diff-filter=ACM"],
        cwd=str(root), capture_output=True, text=True, check=False,
        env=gate_run.env_without_git_local_vars(),
    )
    if r.returncode != 0:
        print(f"[FAIL] cannot read staged files from git: {r.stderr.strip()}")
        raise SystemExit(2)
    return [line.strip() for line in r.stdout.splitlines() if line.strip()]


def _syntax_check(root: Path, py_files: list) -> int:
    """In-process compile() of each staged .py file; no .pyc written."""
    bad = 0
    for rel in py_files:
        p = root / rel
        if not p.exists():
            continue  # renamed/deleted side of a rename — nothing to check
        try:
            compile(p.read_text(encoding="utf-8"), str(p), "exec")
        except SyntaxError as exc:
            print(f"  [FAIL] {rel}:{exc.lineno}: {exc.msg}")
            bad += 1
        except (OSError, UnicodeDecodeError) as exc:
            print(f"  [FAIL] {rel}: cannot read: {exc}")
            bad += 1
    return 1 if bad else 0


def _scoped_audit(root: Path, py_files: list, *, fail_on_high: bool) -> int:
    """Run the security rules over ONLY the staged .py files under src/."""
    from security.audit import SecurityAuditor, Severity

    auditor = SecurityAuditor(src_dir=root / "src")
    auditor.run(targets=[root / f for f in py_files])

    blocking = [
        f for f in auditor.findings
        if f.severity >= Severity.CRITICAL
        or (fail_on_high and f.severity >= Severity.HIGH)
    ]
    for finding in blocking:
        print(
            f"  [FAIL] {finding.rule_id} {finding.file}:{finding.line} "
            f"({finding.severity.name}) {finding.message}"
        )
    if blocking:
        return 1
    print(
        f"  [PASS] scoped audit: {auditor.files_scanned} file(s) under src/, "
        f"{len(auditor.findings)} finding(s)"
    )
    return 0


def _config_hash_check(root: Path) -> int:
    """Effective settings.yaml hash must equal the frozen Fase 10 manifest.

    Mirrors the light snippet in run_pre_push_gate.py / run_ci_tests.py
    (reads the manifest JSON directly — no pandas through src.utils.helpers).
    """
    from src.utils.config import load_config, compute_config_hash

    manifest_path = root / "data" / "research" / "phase10" / "phase10_preregister.json"
    if not manifest_path.exists():
        print("[FAIL] frozen Fase 10 manifest missing — the bot would refuse to start.")
        return 2
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))

    cfg = load_config(root / "config" / "settings.yaml")
    if compute_config_hash(cfg) == manifest.get("config_hash"):
        print("  [PASS] config_hash matches the frozen Fase 10 manifest")
        return 0
    print("[FAIL] config_hash drifted from the frozen Fase 10 window")
    return 1


def _pre_commit(root: Path, *, fail_on_high: bool) -> int:
    staged = _staged_files(root)
    if not staged:
        print("No staged files — nothing to check.")
        return 0
    py_files = [f for f in staged if f.endswith(".py")]
    print(f">>> pre-commit fast path: {len(staged)} staged file(s), {len(py_files)} .py")

    if py_files:
        rc = _syntax_check(root, py_files)
        if rc != 0:
            print("\n[BLOCKED] syntax errors in staged files. Fix before commit.")
            return rc
        rc = _scoped_audit(root, py_files, fail_on_high=fail_on_high)
        if rc != 0:
            print("\n[BLOCKED] scoped security audit failed. Fix before commit.")
            return rc
    else:
        print("  (no staged .py files — skipping syntax + scoped audit)")

    rc = _config_hash_check(root)
    if rc != 0:
        print(
            "\n[BLOCKED] config_hash drifted from the frozen window. "
            "Restore it or re-freeze before commit."
        )
        return rc

    print("\n[PASS] pre-commit fast path OK.")
    return 0


def _run_full_pre_push_gate(root: Path, *, exact: bool = True) -> int:
    print(">>> pre-push: full gate (CI battery + security audit + config_hash)")
    cmd = [sys.executable, str(root / "scripts" / "ops" / "run_pre_push_gate.py")]
    if exact:
        return subprocess.run(
            cmd, cwd=str(root), check=False, env=gate_run.env_without_git_local_vars(),
        ).returncode
    # Dirty tree: the full gate's own final banner ("PRE-PUSH GATE PASSED —
    # safe to commit/push") would overclaim — the pushed commit does not
    # include the uncommitted changes. Capture and replace only that verdict;
    # the hook prints its own honest verdict after. Cost: no live progress.
    r = subprocess.run(
        cmd, cwd=str(root), check=False, capture_output=True, text=True,
        env=gate_run.env_without_git_local_vars(),
    )
    out = r.stdout or ""
    pass_line = "[PASS] PRE-PUSH GATE PASSED - safe to commit/push."
    if r.returncode == 0 and pass_line in out:
        out = out.replace(
            pass_line,
            "[pre-push] full-gate checks passed on the working tree — the push itself\n"
            "[pre-push] is NOT exactly verified (uncommitted changes); CI decides.",
        )
    sys.stdout.write(out)
    if r.stderr:
        sys.stderr.write(r.stderr)
    return r.returncode


def _read_hook_stdin() -> HookStdin:
    try:
        if sys.stdin.isatty():
            return HookStdin("", interactive=True, readable=True)
        return HookStdin(sys.stdin.read(), interactive=False, readable=True)
    except (OSError, ValueError):
        return HookStdin("", interactive=False, readable=False)


def _gate_env(root: Path) -> dict:
    sep = os.pathsep
    return {
        **gate_run.env_without_git_local_vars(),
        "PYTHONPATH": f"{root}{sep}{root / 'src'}",
        # UTF-8 mode must propagate to Python subprocesses spawned by the
        # tests, mirroring run_ci_tests.py; without both halves Windows cp1252
        # output can be decoded as UTF-8 (or vice versa).
        "PYTHONUTF8": "1",
    }


def _run_fast_stage(
    stage: str,
    label: str,
    cmd: list[str],
    timeout_s: int,
    root: Path,
    env: dict,
    log_handle: object,
) -> tuple[int, bool]:
    print(f"\n>>> {label} (timeout {timeout_s // 60} min)")
    stage_start = datetime.now(timezone.utc)
    rc, timed_out, duration = gate_run.run_with_timeout(
        cmd, timeout_s=timeout_s, cwd=str(root), env=env,
    )
    gate_run.log_stage(log_handle, stage, stage_start, duration, rc, timed_out)
    if timed_out:
        print(f"[FAIL] {label} TIMEOUT — process tree killed.")
    elif rc != 0:
        print(f"[FAIL] {label} failed with exit code {rc}.")
    else:
        print(f"[PASS] {label}")
    return rc, timed_out


def _print_test_selection(selection: TestSelection) -> None:
    print("\n[pre-push] Test selection — what runs locally and why:")
    for test_path in selection.files:
        print(f"  - {test_path}")
        for reason in selection.reasons[test_path]:
            print(f"      why: {reason}")
    if selection.unmatched:
        print("  No name-matched test found for:")
        for path in selection.unmatched:
            print(f"  - {path}")


def _fast_pre_push(root: Path, resolution: PushDiff, *, exact: bool = True) -> int:
    print("\n>>> pre-push: fast gate (quick checks + affected tests)")
    print("[pre-push] The full battery stays in CI; BOT_PRE_PUSH_FULL=1 runs it locally.")
    changed_py = [path for path in resolution.files if path.endswith(".py")]
    if changed_py:
        print("[pre-push] Python files in the pushed diff:")
        for path in changed_py:
            print(f"  - {path}")
    else:
        print("[pre-push] No Python files in the pushed diff; critical tests still run.")

    syntax_rc = _syntax_check(root, changed_py)
    if syntax_rc != 0:
        print("\n[BLOCKED] syntax errors in pushed Python files. Fix before push.")
        return syntax_rc

    selection = _select_fast_tests(root, resolution.files)
    _print_test_selection(selection)

    env = _gate_env(root)
    log_path, log_handle = gate_run.open_run_log("run_git_hooks_pre_push")
    gate_run.log_event(log_handle, event="run_start", script="run_git_hooks_pre_push", mode="fast")
    if log_path is not None:
        print(f"[gate] run log: {log_path}")

    result = "FAIL"
    try:
        audit_cmd = [
            sys.executable, "-c",
            "import sys; "
            "sys.stdout.reconfigure(encoding='utf-8', errors='replace'); "
            "from security.audit import main; raise SystemExit(main())",
            "--src-dir", str(root / "src"),
            "--enforce-baseline",
            "-v",
        ]
        hash_cmd = [sys.executable, "-c", _HASH_CHECK_SNIPPET]
        audit_all_cmd = [sys.executable, str(root / "audit_all.py")]
        lookahead_cmd = [
            sys.executable,
            str(root / "scripts" / "ops" / "lookahead_audit.py"),
            "--ci",
        ]
        pytest_cmd = [
            sys.executable, "-X", "utf8", "-m", "pytest",
            "-m", "unit or integration_offline",
            "-q", "--durations=10",
            *selection.files,
        ]
        stages = [
            ("security_audit", "Security audit (full src/)", audit_cmd, gate_run.AUDIT_TIMEOUT_S),
            ("config_hash", "config_hash vs Fase 10 frozen manifest", hash_cmd, gate_run.HASH_CHECK_TIMEOUT_S),
            ("audit_all", "audit_all.py component health check", audit_all_cmd, gate_run.AUDIT_TIMEOUT_S),
            ("lookahead_audit", "lookahead_audit.py --ci", lookahead_cmd, gate_run.AUDIT_TIMEOUT_S),
            ("affected_pytest", "affected pytest selection", pytest_cmd, gate_run.PYTEST_TIMEOUT_S),
        ]
        for stage, label, cmd, timeout_s in stages:
            rc, timed_out = _run_fast_stage(stage, label, cmd, timeout_s, root, env, log_handle)
            if timed_out:
                return 1
            if rc != 0:
                return rc

        if exact:
            print("\n[PASS] pre-push fast gate OK.")
        else:
            print("\n[pre-push] fast-gate checks passed on the working tree — the push itself")
            print("[pre-push] is NOT exactly verified (uncommitted changes); CI decides.")
        result = "PASS"
        return 0
    finally:
        gate_run.log_event(log_handle, event="run_end", script="run_git_hooks_pre_push", result=result)
        log_handle.close()


def _print_full_gate_ci_note() -> None:
    print("[pre-push] The full battery stays in CI; this push requires it locally.")


def _pre_push(root: Path, stdin_text: str | None = None) -> int:
    interactive = False
    readable = True
    if stdin_text is None:
        hook_input = _read_hook_stdin()
        stdin_text = hook_input.text
        interactive = hook_input.interactive
        readable = hook_input.readable

    if interactive:
        print("[pre-push] Manual terminal invocation has no pushed-ref stdin — running the full gate.")
        _print_full_gate_ci_note()
        return _run_full_pre_push_gate(root)
    if not readable:
        print("[pre-push] não foi possível interpretar o stdin do hook — running the full gate.")
        _print_full_gate_ci_note()
        return _run_full_pre_push_gate(root)
    if stdin_text == "":
        print("[pre-push] nada para enviar.")
        return 0

    resolution = _resolve_push_diff(root, stdin_text)

    print(">>> pre-push: resolving refs and commits being pushed")
    for reason in resolution.reasons:
        print(f"  - {reason}")

    if resolution.verification_warnings:
        for warning in resolution.verification_warnings:
            print(f"[pre-push] WARNING: {warning}")
        print("[pre-push] Pushed object(s) were not verified locally; CI decides.")
        return 0

    # Dirty tree with the pushed commit == HEAD: the gate runs normally (fast
    # or full — BOT_PRE_PUSH_FULL=1 included), but the verdict is never PASS:
    # a pass is "não verificado exactamente" and a failure blocks with the
    # uncommitted files listed.
    dirty = resolution.dirty_files
    if dirty:
        print("[pre-push] uncommitted changes in tracked files — running the gate on the")
        print("[pre-push] working tree; the push can never be reported as exactly verified:")
        for path in dirty[:20]:
            print(f"  - {path}")
        if len(dirty) > 20:
            print(f"  ... and {len(dirty) - 20} more")
    exact_kwargs = {"exact": False} if dirty else {}

    if os.environ.get("BOT_PRE_PUSH_FULL") == "1":
        print("[pre-push] BOT_PRE_PUSH_FULL=1 — running the full gate.")
        _print_full_gate_ci_note()
        rc = _run_full_pre_push_gate(root, **exact_kwargs)
    elif resolution.requires_full:
        print("[pre-push] Diff base unavailable — falling back to the full gate.")
        _print_full_gate_ci_note()
        rc = _run_full_pre_push_gate(root, **exact_kwargs)
    else:
        full_reason = _full_gate_reason_for_files(resolution.files)
        if full_reason is not None:
            print(f"[pre-push] {full_reason}")
            _print_full_gate_ci_note()
            rc = _run_full_pre_push_gate(root, **exact_kwargs)
        else:
            rc = _fast_pre_push(root, resolution, **exact_kwargs)

    if not dirty:
        return rc
    if rc != 0:
        print("\n[pre-push] BLOCKED — the gate failed and the working tree has uncommitted")
        print("[pre-push] changes in tracked files:")
        for path in dirty[:20]:
            print(f"  - {path}")
        if len(dirty) > 20:
            print(f"  ... and {len(dirty) - 20} more")
        return rc
    print("\n[pre-push] não verificado exactamente — the checks above ran on the working")
    print("[pre-push] tree, which has uncommitted changes the pushed commit does not include.")
    print("[pre-push] This push is NOT verified exactly; CI is the verifier of record.")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--hook", required=True, choices=["pre-commit", "pre-push"],
        help="which hook to run",
    )
    parser.add_argument(
        "--fail-on-high",
        action="store_true",
        help="pre-commit scoped audit also blocks HIGH findings",
    )
    args = parser.parse_args()

    # Resolve the repo root from git (cwd), not from __file__: the installed
    # hooks cd to the toplevel before invoking, and tests drive the script
    # against a temp git repo. scripts/ops/run_pre_push_gate.py and src/ are then
    # resolved relative to that root.
    root = _git_root()
    if args.hook == "pre-commit":
        return _pre_commit(root, fail_on_high=args.fail_on_high)
    return _pre_push(root)


def _git_root() -> Path:
    """Fallback: resolve the repo root from git when the script is copied out."""
    r = subprocess.run(
        ["git", "rev-parse", "--show-toplevel"],
        capture_output=True, text=True, check=False,
        env=gate_run.env_without_git_local_vars(),
    )
    if r.returncode != 0:
        print(f"[FAIL] not inside a git repository: {r.stderr.strip()}")
        raise SystemExit(2)
    return Path(r.stdout.strip())


if __name__ == "__main__":
    raise SystemExit(main())

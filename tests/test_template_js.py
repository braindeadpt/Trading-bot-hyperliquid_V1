"""Template JavaScript validity — runs the check_template_js guardrail
inside the pytest battery so a template edit that breaks page JS fails CI
even when every Python test is green.

Skips cleanly when node is absent (the script itself is lenient by design);
when node IS present the guardrail must pass.
"""
from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "ops" / "check_template_js.py"

pytestmark = pytest.mark.unit


def _load_guardrail():
    """Import scripts/ops/check_template_js.py by path (scripts/ is not a package)."""
    import importlib.util
    spec = importlib.util.spec_from_file_location("check_template_js", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


def test_script_exists_and_compiles():
    assert SCRIPT.exists()
    compile(SCRIPT.read_text(encoding="utf-8"), str(SCRIPT), "exec")


def test_neutralize_strips_jinja():
    mod = _load_guardrail()
    out = mod.neutralize("const a = {{ x }};{% if y %}var b=1;{% endif %}")
    assert "{{" not in out and "{%" not in out
    assert "null" in out and "var b=1;" in out


def test_extract_blocks_finds_inline_scripts():
    mod = _load_guardrail()
    for tpl in mod.DEFAULT_TEMPLATES:
        blocks = mod.extract_blocks(tpl)
        assert len(blocks) >= 1, f"{tpl.name}: no inline script blocks found"


def test_extract_blocks_catches_attribute_bearing_scripts(tmp_path):
    """Regression pin: <script type="module"> or <script defer> used to slip
    through the attribute-less regex unvalidated; external src-only tags
    (nothing to lint) must be dropped as empty."""
    mod = _load_guardrail()
    tpl = tmp_path / "t.html"
    tpl.write_text(
        '<script type="module">const a = 1;</script>'
        '<script defer>const b = 2;</script>'
        '<script src="ext.js"></script>'
        '<script>const c = 3;</script>', encoding="utf-8")
    blocks = mod.extract_blocks(tpl)
    assert len(blocks) == 3  # module + defer + plain; NOT the src-only one


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_templates_have_valid_js():
    proc = subprocess.run([sys.executable, str(SCRIPT)],
                          capture_output=True, text=True, cwd=str(ROOT))
    assert proc.returncode == 0, (
        "template JS invalid:\n" + proc.stdout + "\n" + proc.stderr)
    assert "valid" in proc.stdout

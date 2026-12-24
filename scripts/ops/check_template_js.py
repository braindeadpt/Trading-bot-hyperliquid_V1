"""CI guardrail: every <script> block in the dashboard templates must be
syntactically valid JavaScript.

Extraction neutralizes Jinja expressions (``{{ ... }}`` -> ``null``,
``{% ... %}`` -> removed) before handing each block to ``node --check`` —
the templates are server-rendered, so raw extraction would choke on the
templating syntax rather than real JS errors.

Catches the regression class where a template edit breaks the page's JS
and the dashboard renders dead-on-arrival while every Python test stays
green. Exits 1 with per-block diagnostics when any block fails; skips
(exit 0 with a warning) when node is not on PATH so minimal environments
never hard-fail on tooling absence.

Usage:
    python scripts/ops/check_template_js.py [template ...]
"""
from __future__ import annotations

import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_TEMPLATES = [
    ROOT / "src" / "dashboard" / "templates" / "index.html",
    ROOT / "src" / "dashboard" / "templates" / "ops.html",
]

_JINJA_EXPR = re.compile(r"\{\{[^}]*\}\}")
_JINJA_STMT = re.compile(r"\{%[^%]*%\}")
# <script\b[^>]*> — attribute-bearing tags (type="module", defer, async)
# still contain executable inline JS and must be checked; empty bodies are
# dropped in extract_blocks so external <script src=...> tags (nothing to
# lint) never reach node.
_SCRIPT_BLOCK = re.compile(r"<script\b[^>]*>(.*?)</script>", re.S)


def extract_blocks(path: Path) -> list:
    html = path.read_text(encoding="utf-8")
    return [b for b in _SCRIPT_BLOCK.findall(html) if b.strip()]


def neutralize(block: str) -> str:
    out = _JINJA_EXPR.sub("null", block)
    return _JINJA_STMT.sub("", out)


def check_block(js: str, node: str) -> tuple:
    with tempfile.NamedTemporaryFile(
            "w", suffix=".js", delete=False, encoding="utf-8") as fh:
        fh.write(js)
        tmp = fh.name
    try:
        proc = subprocess.run([node, "--check", tmp],
                              capture_output=True, text=True, timeout=30)
        return proc.returncode == 0, (proc.stderr or "")[:400]
    finally:
        Path(tmp).unlink(missing_ok=True)


def main(argv: list) -> int:
    node = shutil.which("node")
    if node is None:
        print("check_template_js: node not on PATH — skipping (warn)")
        return 0
    templates = [Path(a) for a in argv[1:]] or DEFAULT_TEMPLATES
    failures = 0
    checked = 0
    for tpl in templates:
        if not tpl.exists():
            print(f"check_template_js: {tpl} missing")
            failures += 1
            continue
        for idx, block in enumerate(extract_blocks(tpl)):
            checked += 1
            ok, err = check_block(neutralize(block), node)
            if not ok:
                failures += 1
                print(f"FAIL {tpl.name} script block {idx}:\n{err}")
    if failures:
        print(f"check_template_js: {failures} invalid block(s) in {checked}")
        return 1
    print(f"check_template_js: {checked} block(s) valid across "
          f"{len(templates)} template(s)")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))

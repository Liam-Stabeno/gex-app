"""
The page's JavaScript under pytest: every tests/*.test.js runs in node, and the dashboard's
inline scripts (as Flask renders them) must parse. Skipped where node isn't installed.

Run from the project root:   python -m pytest tests/test_js.py -q
"""
import re
import shutil
import subprocess
from pathlib import Path

import jinja2
import pytest

TESTS = Path(__file__).resolve().parent
NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(NODE is None, reason="node not installed")


@pytest.mark.parametrize("script", sorted(p.name for p in TESTS.glob("*.test.js")))
def test_node_script(script):
    r = subprocess.run([NODE, str(TESTS / script)], capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stdout[-2000:] + r.stderr[-2000:]


def test_dashboard_scripts_parse(tmp_path):
    env = jinja2.Environment(loader=jinja2.FileSystemLoader(str(TESTS.parent / "templates")))
    html = env.get_template("dashboard.html").render()
    blocks = re.findall(r"<script>([\s\S]*?)</script>", html)
    assert blocks
    for i, src in enumerate(blocks):
        p = tmp_path / f"block_{i}.js"
        p.write_text(src, encoding="utf-8")
        r = subprocess.run([NODE, "--check", str(p)], capture_output=True, text=True, timeout=60)
        assert r.returncode == 0, f"inline script {i}: {r.stderr[-2000:]}"

"""保活脚本交易日判定的回归测试：导入必须能解析到域公共接口。"""

from __future__ import annotations

import ast
import re
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
GUARD = ROOT / "wake_guard.sh"
PY = ROOT / ".venv" / "bin" / "python"


def _embedded_python() -> str:
    """取出 wake_guard.sh 中 heredoc 里的交易日判定代码。"""
    text = GUARD.read_text(encoding="utf-8")
    match = re.search(r"<<'EOF'\n(.*?)\nEOF", text, re.S)
    if not match:
        raise AssertionError("wake_guard.sh 中找不到交易日判定的 heredoc")
    return match.group(1)


class TestWakeGuard(unittest.TestCase):
    def test_embedded_import_resolves_to_common_api(self):
        code = _embedded_python()
        tree = ast.parse(code)
        imports = [node for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)]
        pairs = [(node.module, [a.name for a in node.names]) for node in imports]
        self.assertIn(("domains.common.api", ["trading_day_status"]), pairs)
        self.assertNotIn(("utils", ["trading_day_status"]), pairs)

        # 只执行 import 行：不调用真实 trading_day_status，避免触发港股分钟线探针
        lines = "\n".join(ast.get_source_segment(code, node) for node in imports)
        proc = subprocess.run([str(PY), "-c", lines], cwd=ROOT,
                              capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_guard_keeps_any_branch_and_caffeinate(self):
        text = GUARD.read_text(encoding="utf-8")
        self.assertIn('sys.exit(0 if st["any"] else 1)', text)
        self.assertIn('exec /usr/bin/caffeinate -ims -t "$HOLD_SECONDS"', text)

    def test_shell_syntax_is_valid(self):
        proc = subprocess.run(["bash", "-n", str(GUARD)],
                              capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)


if __name__ == "__main__":
    unittest.main()

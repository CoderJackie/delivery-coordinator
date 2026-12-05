#!/usr/bin/env python3
"""运行离线验收测试并把输出留作证据。

用法：python tests/run_tests.py [证据输出文件]
默认写到 evidence/test-results.txt。
"""
from __future__ import annotations

import io
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import test_dotq  # noqa: E402


class Tee(io.StringIO):
    def write(self, s):
        sys.__stdout__.write(s)
        return super().write(s)


def main() -> int:
    out_path = Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT / "evidence" / "test-results.txt"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    stream = Tee()
    suite = unittest.TestLoader().loadTestsFromModule(test_dotq)
    result = unittest.TextTestRunner(stream=stream, verbosity=2).run(suite)
    ok = result.testsRun - len(result.failures) - len(result.errors) - len(result.skipped)
    stream.write(
        "\n=== 汇总 ===\n运行用例: %d  成功: %d  失败: %d  错误: %d  跳过: %d\n"
        % (result.testsRun, ok, len(result.failures), len(result.errors), len(result.skipped))
    )
    out_path.write_text(stream.getvalue(), encoding="utf-8")
    print("证据已写入：%s" % out_path)
    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    raise SystemExit(main())

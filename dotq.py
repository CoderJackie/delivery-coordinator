#!/usr/bin/env python3
"""dotq 启动脚本：python dotq.py <command> ...

仅使用标准库。所有目录/仓库/分支/账号都通过参数或配置文件传入。
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from dotq.cli import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""快捷入口：在 email_kit 根目录执行 python demo.py ..."""

import os
import sys

# 保证本目录在 sys.path，从而能 import email_kit
_ROOT = os.path.dirname(os.path.abspath(__file__))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from email_kit.demo_cli import main

if __name__ == "__main__":
    raise SystemExit(main())

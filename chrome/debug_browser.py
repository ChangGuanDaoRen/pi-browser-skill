#!/usr/bin/env python3
"""Chrome 引擎垫片 — 复用上级的 debug_browser.py，只切换 BROWSER_ENGINE。

真正的逻辑只有一份（../debug_browser.py），引擎差异由 chrome/config.json 决定。
保留这个文件是为了让旧启动器、快捷方式和 `chrome\\debug_browser.py doctor` 继续可用。
"""
import os
import sys

os.environ["BROWSER_ENGINE"] = "chrome"

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import debug_browser as impl  # noqa: E402

if __name__ == "__main__":
    sys.exit(impl.main())

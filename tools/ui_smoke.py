# -*- coding: utf-8 -*-
"""用 Streamlit 官方 AppTest 无头执行 app.py，确认脚本真的能跑完、没有异常、筛选项有效。"""
import sys
from pathlib import Path
HERE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
from streamlit.testing.v1 import AppTest

at = AppTest.from_file(str(HERE / "app.py"), default_timeout=180)
at.run()

if at.exception:
    print("[失败] 脚本抛异常：")
    for e in at.exception:
        print("  ", e.value)
    sys.exit(1)

print("[通过] 脚本无异常")
print("  指标卡：", [m.value for m in at.metric])
print("  侧栏分组数：", len(at.sidebar.expander) if hasattr(at.sidebar, "expander") else "-")
print("  滑条数：", len(at.slider))
print("  导出按钮存在：", len(at.download_button) > 0)

# 拖一次门槛，验证过滤链路会重算
if at.slider:
    at.slider[-1].set_value(0).run()
    if at.exception:
        print("[失败] 交互后抛异常")
        for e in at.exception:
            print("  ", e.value)
        sys.exit(1)
    print("[通过] 交互（改滑条）后仍无异常，筛选结果：", [m.value for m in at.metric][:2])

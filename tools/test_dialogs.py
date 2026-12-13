# -*- coding: utf-8 -*-
"""弹窗状态的自测（锁住 2026-12-12 用户报的那两个毛病）。

    venv\\Scripts\\python.exe tools/test_dialogs.py

测的是「弹窗什么时候该出现」，不是界面好不好看：

1. 没有请求时不出现。
2. 请求了才出现（preview_id 设上 → 出现一个 dialog）。
3. **关掉之后不许自己回来**：点 ✕ / Esc 走的是 on_dismiss 回调，它必须把
   session_state 里的标记清掉。不清的话，用户接着点删除/改详情（触发 fragment
   重绘），旧弹窗会照着残留的标记再建一次——现象就是「莫名其妙打开刚才的预览」。
4. **三个弹窗互斥**：开新弹窗必须把另外两个的标记清掉，否则会排队叠出来。
5. 三个 @st.dialog 都得挂 on_dismiss（这条用源码断言，因为 st.dialog 包完之后
   拿不到回调对象）。

不用真去点按钮：直接把标记塞进 session_state 再跑一次脚本，就是弹窗触发时
Streamlit 看到的状态。
"""
from __future__ import annotations

import re
import sqlite3
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))

from streamlit.testing.v1 import AppTest  # noqa: E402

APP = HERE / "app.py"
ok_all = True


def check(cond: bool, what: str, detail: str = "") -> None:
    global ok_all
    ok_all = ok_all and bool(cond)
    print(f"  {'✓' if cond else '✗'} {what}" + (f"\n      {detail}" if detail and not cond else ""))


def _ids() -> tuple[int, int]:
    con = sqlite3.connect(f"file:{HERE / 'index.db'}?mode=ro", uri=True)
    try:
        rows = [r[0] for r in con.execute(
            "SELECT id FROM assets WHERE kind='video' AND status='ok' "
            "ORDER BY id DESC LIMIT 2")]
    finally:
        con.close()
    if len(rows) < 2:
        sys.exit("库里没有两个视频，没法测弹窗")
    return rows[0], rows[1]


def n_dialogs(at: AppTest) -> int:
    try:
        return len(at.get("dialog"))
    except Exception:                       # noqa: BLE001
        return 0


def main() -> int:
    vid, vid2 = _ids()
    print(f"用视频 id={vid} / {vid2} 测\n")

    at = AppTest.from_file(str(APP), default_timeout=600)
    at.run()
    check(not at.exception, "首屏不报错", str(at.exception))
    check(n_dialogs(at) == 0, "没有请求时不弹窗")

    # 2. 请求预览 → 出现一个
    at.session_state["preview_id"] = vid
    at.run()
    check(n_dialogs(at) == 1, "设了 preview_id 就弹出一个预览窗", f"dialog={n_dialogs(at)}")

    # 3. 模拟 ✕ 被点（on_dismiss 干的事：删标记）→ 再跑，弹窗必须消失
    del at.session_state["preview_id"]
    at.run()
    check(n_dialogs(at) == 0, "清掉标记后不再弹窗（关掉就是关掉）")

    # 但用户「关掉后做别的操作」这个场景要真的复现一次：标记清掉后点删除
    at.session_state["del_id"] = vid2
    at.run()
    check(n_dialogs(at) == 1, "关掉预览后再点删除，只弹删除确认",
          f"dialog={n_dialogs(at)}")
    check("preview_id" not in at.session_state,
          "此时 session_state 里没有残留的 preview_id（不会再弹旧预览）")
    del at.session_state["del_id"]
    at.run()

    # 4. 四个标记互斥：连开两个，只留后一个
    at2 = AppTest.from_string(
        "import sys; sys.path.insert(0, r'%s')\n"
        "import app\n"
        "app._open_dialog('preview_id', 1)\n"
        "app._open_dialog('del_id', 2)\n"
        "app._open_dialog('detail_id', 3)\n" % HERE,
        default_timeout=120)
    at2.run()
    st = at2.session_state
    check(st.get("detail_id") == 3 and "preview_id" not in st and "del_id" not in st,
          "_open_dialog 开新弹窗会清掉旧的标记",
          f"detail_id={st.get('detail_id')} del_id={st.get('del_id')} "
          f"preview_id={st.get('preview_id')}")

    # 5. 四个 dialog 都挂了 on_dismiss
    # 只看 def 之前那一段装饰器（st.dialog 包完就拿不到回调对象了，只能看源码）
    src = APP.read_text(encoding="utf-8")
    for fn, key in (("video_preview_dialog", "preview_id"),
                    ("delete_dialog", "del_id"),
                    ("edit_dialog", "edit_id"),
                    ("detail_dialog", "detail_id")):
        idx = src.find(f"def {fn}(")
        window = src[max(0, idx - 400):idx]
        check(idx > 0 and "@st.dialog(" in window and f'_dismiss("{key}")' in window,
              f"{fn} 挂了 on_dismiss 清 {key}",
              "点 ✕ 关掉后标记还在 → 下次操作会把它弹回来")

    print()
    print("[通过] 弹窗状态（关闭/互斥/on_dismiss）" if ok_all else "[失败] 见上面的 ✗")
    return 0 if ok_all else 1


if __name__ == "__main__":
    sys.exit(main())

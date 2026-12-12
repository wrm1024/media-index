"""界面响应速度基准：把「卡在哪」量化出来，别凭感觉优化。

测四件事，对应真实使用中最常被抱怨的几个动作：
    1. 冷启动首屏（缓存全空，含读 3.9 万行 + 漏斗过滤 + 渲染 60 张卡片）
    2. 热重跑（缓存命中，相当于点了个按钮后的整页刷新）
    3. 关键词检索（在 3.9 万行上做多列 str.contains）
    4. 切换页签 / 翻页

注意它的边界
------------
Streamlit 的 `AppTest` 只跑**脚本本身**，不走浏览器、不传输图片，
所以它测不到 `st.image` 的网络与浏览器解码开销（真实环境里那是最大的一项，
约 46ms/张）。想看那部分要看 `logs/ui_perf.log`（app.py 里的 perf 埋点，
真实浏览器访问时才会写）。

    venv\\Scripts\\python.exe tools\\bench_ui.py
    venv\\Scripts\\python.exe tools\\bench_ui.py --rounds 3
"""
from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))

from streamlit.testing.v1 import AppTest  # noqa: E402

APP = str(HERE / "app.py")


def ms(t0: float) -> float:
    return (time.perf_counter() - t0) * 1000


def timed(label: str, at: AppTest, fn=None) -> float:
    """跑一次交互并计时。fn 为 None 表示只做一次纯重跑。"""
    t0 = time.perf_counter()
    if fn is None:
        at.run()
    else:
        fn()
        at.run()
    dt = ms(t0)
    if at.exception:
        print(f"  ✗ {label}: 抛异常 {at.exception}")
    else:
        print(f"  {label:<28} {dt:7.0f} ms")
    return dt


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--app", default=APP,
                    help="要测的脚本路径，默认 app.py（改成备份可做改前/改后对比）")
    ap.add_argument("--rounds", type=int, default=1,
                    help="重复几轮取中位数（缓存已经在第一轮建立，后续轮次更接近日常手感）")
    args = ap.parse_args()

    rows: dict[str, list[float]] = {}

    for r in range(args.rounds):
        print(f"\n===== 第 {r+1} 轮 =====")
        t0 = time.perf_counter()
        at = AppTest.from_file(args.app, default_timeout=600)
        at.run()
        cold = ms(t0)
        if at.exception:
            sys.exit(f"首屏抛异常：{at.exception}")
        print(f"  {'冷启动首屏':<28} {cold:7.0f} ms")
        rows.setdefault("冷启动首屏", []).append(cold)

        rows.setdefault("热重跑（无操作）", []).append(
            timed("热重跑（无操作）", at))

        # 关键词检索：这是用户抱怨"检索慢"的主路径
        kw = [t for t in at.text_input if "关键词" in (t.label or "")]
        if kw:
            rows.setdefault("关键词检索", []).append(
                timed("关键词检索（2024）", at,
                      lambda: kw[0].set_value("2024")))
            # 还原，避免影响后面的测量
            at.run()
            kw[0].set_value("")
            at.run()
        else:
            print("  （没找到关键词输入框，跳过检索测试）")

        # 切换页签：segmented_control
        seg = [s for s in at.get("segmented_control") if s.key == "main_tab"]
        if seg:
            labels = [str(o) for o in seg[0].options]
            geo = next((l for l in labels if "地点" in l), None)
            if geo:
                rows.setdefault("切换到「按地点分组」", []).append(
                    timed("切换到「按地点分组」", at,
                          lambda: seg[0].set_value(geo)))
            grid = next((l for l in labels if "网格" in l or "🖼" in l), labels[0])
            if grid:
                rows.setdefault("切回「网格浏览」", []).append(
                    timed("切回「网格浏览」", at,
                          lambda: seg[0].set_value(grid)))

        # 翻页
        pn = [n for n in at.number_input if "页码" in (n.label or "")]
        if pn:
            rows.setdefault("翻到第 2 页", []).append(
                timed("翻到第 2 页", at, lambda: pn[0].set_value(2)))

        # 顺手数一下 widget 个数：这是渲染开销的直接指标
        n_widget = sum(len(list(at.get(kind))) for kind in
                       ("button", "checkbox", "text_input", "selectbox",
                        "multiselect", "slider", "number_input",
                        "segmented_control", "radio"))
        print(f"  widget 总数 {n_widget}（渲染开销的主要来源）")

    print("\n" + "=" * 46)
    print("  汇总（中位数）")
    print("=" * 46)
    for k, v in rows.items():
        v = sorted(v)
        mid = v[len(v) // 2]
        print(f"  {k:<28} {mid:7.0f} ms")


if __name__ == "__main__":
    main()

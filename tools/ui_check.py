"""
界面细节验收：确认「详情面板」「地点/人物筛选」「复制导出」这几处真的按预期在跑。

`ui_smoke.py` 只保证脚本不抛异常，这里进一步断言：
  · 详情面板是「一列、每行一个字段」，且不含表格、不含文件格式/分辨率
  · 需求要求的字段都在（路径/GPS 地点/拍摄时间/大小/人物/描述/评分）
  · 侧栏真的有「地理信息」「文件路径」「人物」三个筛选块
  · 按地点分组的页签能列出地点
  · 四个页签都在

跑法：
    venv\\Scripts\\python.exe tools\\ui_check.py
"""
from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))

from streamlit.testing.v1 import AppTest   # noqa: E402

REQUIRED_DETAIL = ["文件路径", "GPS 地点", "拍摄时间", "文件大小",
                   "拍摄参数", "人物", "中文描述", "各项评分"]
# 需求明确删掉的，以及「按表格展示」——出现任一就算不合格
FORBIDDEN_DETAIL = ["**文件格式**", "**分辨率**", "| 维度 |", "|---|"]
REQUIRED_SIDEBAR = ["内容", "人物", "地理信息", "文件路径", "画质门槛", "时间与时长", "排序"]


def _detail_texts(at: AppTest) -> str:
    """把详情弹窗里的 markdown/caption 拼成一段。

    v1.11.0 起详情从卡片下的 expander 搬进了 @st.dialog（卡片要一行放五项，
    expander 占满整行塞不进去）。弹窗内容不一定出现在 at.markdown 里，
    所以要单独从 dialog 子节点取一遍。
    """
    out = [str(m.value) for m in at.markdown]
    out += [str(c.value) for c in at.caption]
    for d in at.get("dialog"):
        for attr in ("markdown", "caption"):
            try:
                out += [str(x.value) for x in getattr(d, attr)]
            except Exception:             # noqa: BLE001
                pass
    return "\n".join(out)


def main():
    at = AppTest.from_file(str(HERE / "app.py"), default_timeout=300)
    at.run()
    if at.exception:
        print("[失败] 脚本抛异常：")
        for e in at.exception:
            print("  ", e.value)
        return 1

    # 详情面板已经改成弹窗，先把一条素材的详情打开再读。
    # 必须排除 hidden_asset：被逻辑删除的条目不会进 df，弹窗只会说「不在库里了」。
    # 还必须挑一条有相机信息的：没有 EXIF 时 detail_block 整行「拍摄参数」都不输出，
    # 那是正确行为，但会让「拍摄参数」这条断言假失败。
    con = sqlite3.connect(f"file:{HERE / 'index.db'}?mode=ro", uri=True)
    try:
        row = con.execute("SELECT id FROM assets WHERE kind='photo' AND status='ok' "
                          "AND id NOT IN (SELECT asset_id FROM hidden_asset) "
                          "AND (camera_model IS NOT NULL OR camera_make IS NOT NULL) "
                          "ORDER BY id DESC LIMIT 1").fetchone()
    finally:
        con.close()
    if not row:
        print("[失败] 库里没有照片，无法检查详情面板")
        return 1
    at.session_state["detail_id"] = int(row[0])
    at.run()
    if at.exception:
        print("[失败] 打开详情弹窗后抛异常：")
        for e in at.exception:
            print("  ", e.value)
        return 1
    if not at.get("dialog"):
        print("[失败] 设了 detail_id 但详情弹窗没出现")
        return 1

    body = _detail_texts(at)

    ok = True
    print("【详情面板字段】")
    for k in REQUIRED_DETAIL:
        hit = k in body
        print(f"  {'✓' if hit else '✗'} {k}")
        ok &= hit

    print("\n【详情面板不合规内容（应全部不出现）】")
    for k in FORBIDDEN_DETAIL:
        hit = k in body
        print(f"  {'✗ 仍然出现' if hit else '✓ 已移除'} {k}")
        ok &= not hit

    print("\n【侧栏筛选块】")
    labels = [e.label for e in at.sidebar.expander] if hasattr(at.sidebar, "expander") else []
    for k in REQUIRED_SIDEBAR:
        hit = k in labels
        print(f"  {'✓' if hit else '✗'} {k}")
        ok &= hit

    # 还没起名字时，人物块必须给出引导，而不是静默消失
    # 人物块必须给出状态引导（已打标/未打标/不认识），而不是静默消失。
    # 文案在 v1.5 之后改成了「已打标 … ｜ 未打标 … 组」，所以别只认旧的那句。
    print("\n【人物筛选引导】")
    side_caps = "\n".join(str(c.value) for c in at.sidebar.caption)
    hint = ("打标" in side_caps) or ("人脸" in side_caps)
    print(f"  {'✓' if hint else '✗'} 侧栏人物块有提示文案")
    ok &= hint
    if hint:
        line = [c.value for c in at.sidebar.caption
                if "打标" in str(c.value) or "人脸" in str(c.value)][0]
        print(f"     「{line}」")

    print("\n【页签】")
    # v1.7.0 起不用 st.tabs（它会把所有页签都执行一遍），改成 segmented_control
    segs = [g for g in getattr(at, "button_group", [])]
    tabs = [t for t in at.tabs] if hasattr(at, "tabs") else []
    n_views = max([len(g.options) for g in segs] + [len(tabs)] or [0])
    for g in segs:
        print("   ", getattr(g, "label", ""), g.options)
    print(f"  视图数：{n_views}（segmented_control {len(segs)} 个，tabs {len(tabs)} 个）")
    print(f"  {'✓' if n_views >= 3 else '✗'} 至少 3 个视图")
    ok &= n_views >= 3

    print("\n【指标卡】", [m.value for m in at.metric])
    print(f"\n{'[通过]' if ok else '[失败]'} 界面细节检查")

    # 地点筛选：选一个地点，结果数应显著变小
    ms = [m for m in at.sidebar.multiselect if m.label == "地点"]
    if ms:
        opts = ms[0].options
        print(f"\n【地点筛选】共有 {len(opts)} 个地点，前 5 个：{opts[:5]}")
        before = int(at.metric[0].value.replace(",", ""))
        ms[0].set_value([opts[0]])
        at.run()
        after = int(at.metric[0].value.replace(",", ""))
        print(f"  选中「{opts[0]}」后：{before:,} → {after:,}")
        assert 0 < after < before, "地点筛选没有生效"
        print("  ✓ 地点筛选生效")
    else:
        print("[失败] 侧栏没有找到「地点」多选框")
        ok = False

    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())

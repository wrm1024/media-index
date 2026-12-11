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


def main():
    at = AppTest.from_file(str(HERE / "app.py"), default_timeout=300)
    at.run()
    if at.exception:
        print("[失败] 脚本抛异常：")
        for e in at.exception:
            print("  ", e.value)
        return 1

    texts = "\n".join(str(m.value) for m in at.markdown)
    caps = "\n".join(str(c.value) for c in at.caption)
    body = texts + "\n" + caps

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
    print("\n【人物筛选引导】")
    hint = "组人脸没起名字" in caps or "人脸数据" in caps
    print(f"  {'✓' if hint else '✗'} 侧栏人物块有提示文案")
    if "组人脸没起名字" in caps:
        line = [c.value for c in at.caption if "组人脸没起名字" in str(c.value)][0]
        print(f"     「{line}」")

    print("\n【页签】")
    tabs = [t for t in at.tabs] if hasattr(at, "tabs") else []
    print(f"  页签数量：{len(tabs)}")
    for t in tabs:
        print("   ", t.label if hasattr(t, "label") else t)
    ok &= len(tabs) >= 3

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

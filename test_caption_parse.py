"""`stage5_caption.py` 的 `split_caption()` 回归测试。

背景：OCR 字段曾经全库 32,071 条都是 NULL，查下来不是模型没读字，而是解析器
只认**行首**的「文字：」。模型实际上把标记写在描述同一行里。这个测试锁死
「行中也要认」这个行为，以及几种必须判为「没有文字」的否定写法。

    venv\\Scripts\\python.exe test_caption_parse.py
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from stage5_caption import split_caption  # noqa: E402

CASES = [
    # (原始输出, 期望 ocr, 说明)
    ("兰花盆栽，画中文字：东篱把酒黄昏后，有暗香盈袖。",
     "东篱把酒黄昏后，有暗香盈袖", "行中标记 + 尾部句号要剥掉"),
    ("主体：电脑屏幕，显示网页，文字：民生银行网上银行管理系统",
     "民生银行网上银行管理系统", "最常见的真实输出形态"),
    ("主体：电脑屏幕，显示网址“yuanmomo.net/archives/449”，文字：至此，我们合我们",
     "至此，我们合我们", "描述里带引号也能正确切分"),
    ("一段描述\n文字：abc123", "abc123", "真的另起一行时也要认"),
    ("一段描述\n文字:半角冒号", "半角冒号", "半角冒号"),
    # 以下都必须判为「没有文字」
    ("主体：木板，木质纹理，室内环境，无文字", None, "「无文字」没有冒号，不是标记"),
    ("主体：两栋建筑，没有明显的文字。", None, "否定句"),
    ("文字：无", None, "标记后是「无」"),
    ("文字：没有", None, "标记后是「没有」"),
    ("文字：", None, "标记后是空"),
    ("一张白纸，上面有一些文字。", None, "「文字」不带冒号，不拆"),
    ("纯粹没有标记的一段描述", None, "完全没有标记"),
]


def main() -> int:
    bad = 0
    for raw, want, why in CASES:
        _, got = split_caption(raw)
        ok = got == want
        if not ok:
            bad += 1
        flag = "✓" if ok else "✗"
        print(f"{flag} {why}")
        print(f"    输入: {raw!r}")
        print(f"    得到: {got!r}")
        if not ok:
            print(f"    期望: {want!r}")

    # caption 必须原样保留（不因拆 OCR 而丢内容）
    raw = "兰花盆栽，画中文字：东篱把酒黄昏后，有暗香盈袖。"
    cap, _ = split_caption(raw)
    if cap != raw:
        bad += 1
        print("✗ caption 应原样保留，实际被改动")
        print(f"    得到: {cap!r}")
    else:
        print("✓ caption 原样保留（拆 OCR 不破坏描述文本）")

    print(f"\n{'全部通过' if not bad else f'{bad} 个用例失败'}（{len(CASES)} + 1 项）")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())

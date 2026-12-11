"""提示词探针：拿几张已知含文字/不含文字的素材，对比不同 PROMPT 的实际输出。

为什么需要它
------------
Qwen2-VL-2B 这种 2B 小模型对「另起一行以『文字：』开头」这类格式指令的遵循度
很不稳定。2026-12-10 就发现：全库 32,071 条描述的 `ocr_text` 全是 NULL，
但抽查发现模型其实**输出过**「文字：xxx」——只是写在同一行而不是行首，
被 `line.startswith(("文字：","文字:"))` 这个只认行首的判断漏掉了。

改 PROMPT 之前先跑这个脚本看实际输出，别盲改：改完不生效的话，
重跑一遍全量要 6 小时，代价太高。

用法
----
    venv\\Scripts\\python.exe tools\\probe_prompt.py                 # 默认候选 + 默认素材
    venv\\Scripts\\python.exe tools\\probe_prompt.py --ids 1641 7463 9578
    venv\\Scripts\\python.exe tools\\probe_prompt.py --max-new-tokens 160

**只读**：不写库、不改 captions，只打印对照表。
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
DB = HERE / "index.db"
THUMBS = HERE / "thumbs"
MODEL_DIR = HERE / "models" / "Qwen2-VL-2B-Instruct"

# 用线上同一套解析，这样看到的「会存成什么」就是真实结果
from stage5_caption import split_caption  # noqa: E402

# 候选提示词。key 只是给日志看的名字。
CANDIDATES: dict[str, str] = {
    # 现在线上用的（stage5_caption.py 里的原文）
    "current": (
        "用一句简洁的中文描述这张画面，不超过40字。只讲画面里客观存在的内容："
        "主体是什么、在哪里、在做什么、光线或天气、什么色调。"
        "不要评价画质，不要用『这张照片』开头。"
        "如果画面里有明显的文字，另起一行以『文字：』开头列出。"
    ),
    # 强化格式：给死模板 + 明确「照原样抄」
    "strict": (
        "用一句简洁的中文描述这张画面，不超过40字。只讲画面里客观存在的内容："
        "主体是什么、在哪里、在做什么、光线或天气、什么色调。"
        "不要评价画质，不要用『这张照片』开头。\n"
        "如果画面里能读出文字（屏幕、招牌、书页、表情包、条幅上的字），"
        "在描述后面换一行，以「文字：」开头，把看到的字照原样抄下来，"
        "多个用 | 分隔。读不出任何字就只输出一行描述，不要写「无」。"
    ),
    # 两行模板：不管有没有文字都固定两行，解析最好写，但会多一行噪声
    "twoline": (
        "严格按下面两行输出，不要多写任何解释：\n"
        "第一行：用一句简洁的中文描述画面，不超过40字，只讲客观内容"
        "（主体、位置、动作、光线天气、色调），不评价画质，不用「这张照片」开头。\n"
        "第二行：画面里能读出的文字，照原样抄写，多个用 | 分隔；"
        "读不出任何文字就写「无」。"
    ),
}

# 默认测试集：前几个已知有字，后几个是无字的风景/合影
DEFAULT_IDS = [1641, 7463, 9578, 10385, 8201, 9880, 4462, 9086]


def thumb_file(aid: int) -> Path:
    s = f"{aid:08d}"
    return THUMBS / s[-2:] / f"{s}.webp"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--ids", type=int, nargs="*", default=None)
    ap.add_argument("--only", nargs="*", default=None,
                    help=f"只测这几个候选，可选：{' '.join(CANDIDATES)}")
    ap.add_argument("--max-new-tokens", type=int, default=96)
    ap.add_argument("--repeat", type=int, default=1,
                    help="每个组合跑几遍（do_sample=False 时结果一样，主要用来确认稳定性）")
    args = ap.parse_args()

    ids = args.ids or DEFAULT_IDS
    names = args.only or list(CANDIDATES)

    import torch
    from PIL import Image
    from transformers import AutoProcessor, Qwen2VLForConditionalGeneration

    device = "cuda" if torch.cuda.is_available() else "cpu"
    dtype = torch.bfloat16 if device == "cuda" else torch.float32
    t0 = time.time()
    print(f"加载模型（{device}）……", flush=True)
    model = Qwen2VLForConditionalGeneration.from_pretrained(
        str(MODEL_DIR), torch_dtype=dtype, local_files_only=True,
        low_cpu_mem_usage=True,
    ).to(device).eval()
    proc = AutoProcessor.from_pretrained(str(MODEL_DIR), local_files_only=True)
    print(f"就绪 {time.time()-t0:.1f}s\n", flush=True)

    con = sqlite3.connect(DB)
    for aid in ids:
        p = thumb_file(aid)
        if not p.exists():
            print(f"[{aid}] 缩略图不存在，跳过")
            continue
        img = Image.open(p).convert("RGB")
        img.thumbnail((768, 768), Image.LANCZOS)
        old = con.execute("SELECT caption, ocr_text FROM captions WHERE asset_id=?",
                          (aid,)).fetchone()
        print("=" * 72)
        print(f"id={aid}  尺寸 {img.size}")
        if old:
            print(f"  库里现存的描述: {old[0]}")
            print(f"  库里现存的 OCR : {old[1]}")
        for name in names:
            prompt = CANDIDATES[name]
            msgs = [{"role": "user", "content": [
                {"type": "image"}, {"type": "text", "text": prompt}]}]
            text = proc.apply_chat_template(msgs, tokenize=False,
                                            add_generation_prompt=True)
            inputs = proc(text=[text], images=[img], return_tensors="pt").to(device)
            with torch.no_grad():
                out = model.generate(**inputs, max_new_tokens=args.max_new_tokens,
                                     do_sample=False, temperature=None, top_p=None)
            gen = out[:, inputs["input_ids"].shape[1]:]
            raw = proc.batch_decode(gen, skip_special_tokens=True)[0].strip()
            del inputs, out, gen
            n_lines = len([l for l in raw.splitlines() if l.strip()])
            head_ok = any(l.strip().startswith(("文字：", "文字:"))
                          for l in raw.splitlines())
            _, ocr = split_caption(raw)
            print(f"  --- {name} ---  {n_lines} 行  "
                  f"{'✓行首有「文字：」' if head_ok else '✗没有行首标记'}")
            for line in raw.splitlines():
                if line.strip():
                    print(f"      | {line.strip()}")
            # 关键一栏：线上解析器实际会把这句拆成什么
            print(f"      → 会存进 ocr_text: {ocr!r}" if ocr
                  else "      → 会存进 ocr_text: None（判定为画面里没有文字）")
        del img

    con.close()


if __name__ == "__main__":
    main()

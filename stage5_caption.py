"""
阶段 5：中文画面描述（Qwen2-VL-2B-Instruct，本地 GPU）

模型选择理由：
  · Qwen2-VL-2B 的 bf16 权重约 4.4GB，8G 卡完全放得下（实测峰值约 5.5GB）
  · 原生支持中文，能读画面里的文字
  · transformers 4.45+ 已内置 Qwen2VL，不需要额外的量化工具
  · Qwen2.5-VL-3B 要 7.5GB 权重会 OOM，且需要 transformers >= 4.49

**为什么默认不全量跑**：
视觉语言模型生成一句描述约 1–2 秒，4.4 万张就是 12–24 小时。
真正的用法是分层漏斗——先按评分粗筛出候选（比如 5000 个），只给候选做描述。
所以默认带 --min-total，也可以用 --limit 或 --where 控制范围。

用法：
    python stage5_caption.py --check
    python stage5_caption.py --limit 5                  # 试跑
    python stage5_caption.py --min-total 55             # 给评分较高的候选做描述
    python stage5_caption.py --where "vertical_score>=70 AND duration>=5"
"""
from __future__ import annotations

import argparse
import re
import sqlite3
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
DB = HERE / "index.db"
THUMBS = HERE / "thumbs"
MODEL_DIR = HERE / "models" / "Qwen2-VL-2B-Instruct"

PROMPT = (
    "用一句简洁的中文描述这张画面，不超过40字。只讲画面里客观存在的内容："
    "主体是什么、在哪里、在做什么、光线或天气、什么色调。"
    "不要评价画质，不要用『这张照片』开头。"
    "如果画面里有明显的文字，另起一行以『文字：』开头列出。"
)
# 提示词**故意不改**。2026-12-10 用 tools/probe_prompt.py 实测过三个候选：
# 强化的「换一行、照原样抄」版本反而更差（读不出字、还陷入复读机死循环），
# 固定两行模板更糟（模型把「第一行/第二行」当字面内容输出）。
# 现用这版是三者里唯一稳定读出文字的——问题从来不在提示词，在解析（见下）。

# 「文字：xxx」标记。模型几乎从不按 PROMPT 说的"另起一行"输出，而是写在
# 描述同一行里："主体：电脑屏幕，显示网页，文字：民生银行网上银行管理系统"。
# 所以必须用 search 而不是 startswith——全库 32,071 条描述里命中行首写法的
# 是 0 条，命中行中写法的 68 条。这就是 ocr_text 全为 NULL 的真正原因。
OCR_MARK = re.compile(r"文字[：:]")
# 否定式：「文字：无」「文字：没有」「文字：无明显文字」都不算 OCR 内容
_OCR_NEG = re.compile(r"^(无|没有|不含|未见|未发现|看不清|无法辨认)")


def split_caption(raw: str) -> tuple[str, str | None]:
    """把模型输出拆成（完整描述, 画面里抄下来的文字）。

    caption 保留**完整**原文（含「文字：」那一段），ocr_text 另存一份。
    为什么不从 caption 里删掉这一段：界面详情面板只展示 caption（app.py 的
    detail_block），删了会留下"兰花盆栽，画中"这种半截话；而 ocr_text 在界面里
    只参与关键词匹配（app.py 的 kw 过滤），不单独展示，所以冗余没有副作用。
    """
    text = " ".join(line.strip() for line in raw.splitlines() if line.strip())
    m = OCR_MARK.search(text)
    if not m:
        return text, None
    ocr = text[m.end():].strip(" 。.，,、；;：:")
    if not ocr or _OCR_NEG.match(ocr):
        return text, None
    return text, ocr


def thumb_file(aid: int) -> Path:
    s = f"{aid:08d}"
    return THUMBS / s[-2:] / f"{s}.webp"


def ensure_skip_table(con):
    """建 caption_skip 表（幂等）。

    为什么需要这张表
    ----------------
    有一批素材**永远**描述不出来：窄长截图（宽或高不足 28，Qwen2-VL 的视觉
    编码器按 28×28 切 patch，会直接抛 ValueError）、缩略图没生成出来的。
    它们不进 captions 表，于是"待描述"永远不为 0 —— 守护任务每 5 分钟把
    4GB 的模型重新加载一遍、跑一遍、全失败、再退出，一晚上白烧 CPU/GPU。

    所以把"永久跳过"单独记一张表（和 manual_edit / hidden_asset 同一个道理：
    captions 会被 --redo 重算覆盖，skip 记录不能跟着丢），三处判定统一排除它：
    本脚本的待描述查询、tools/pipeline_guard.py 的 pending_captions。

    临时性失败（CUDA OOM、读图异常）**不写这张表**，下一轮还会重试。
    """
    con.execute("""
        CREATE TABLE IF NOT EXISTS caption_skip (
            asset_id   INTEGER PRIMARY KEY,
            reason     TEXT NOT NULL,
            created_at TEXT DEFAULT (datetime('now','localtime'))
        )
    """)


def mark_skip(cur, aid: int, reason: str):
    cur.execute(
        "INSERT INTO caption_skip (asset_id, reason) VALUES (?,?) "
        "ON CONFLICT(asset_id) DO UPDATE SET reason=excluded.reason",
        (aid, reason))


def skippable_reason(aid: int):
    """这个素材是不是永久描述不了？是就返回原因，不是返回 None。

    不加载模型，纯 PIL 判断，给 --mark-skippable 和主循环共用。
    """
    from PIL import Image
    p = thumb_file(aid)
    if not p.exists():
        return "no_thumb"
    try:
        with Image.open(p) as im:
            w, h = im.size
    except Exception as e:      # noqa: BLE001  缩略图损坏，重跑 stage2 才有救
        return f"bad_thumb:{type(e).__name__}"
    if min(w, h) < 28:
        return f"too_small:{w}x{h}"
    return None


def check() -> bool:
    need = ["config.json", "preprocessor_config.json", "tokenizer.json",
            "model.safetensors.index.json",
            "model-00001-of-00002.safetensors", "model-00002-of-00002.safetensors"]
    missing = [f for f in need if not (MODEL_DIR / f).exists()]
    print(f"模型目录: {MODEL_DIR}")
    if missing:
        print("缺文件:")
        for f in missing:
            print("  ", f)
        return False
    total = sum((MODEL_DIR / f).stat().st_size for f in need) / 1024**3
    print(f"文件齐全（约 {total:.1f} GB）")
    return True


def build_messages(img):
    return [{
        "role": "user",
        "content": [
            {"type": "image"},
            {"type": "text", "text": PROMPT},
        ],
    }]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--min-total", type=float, default=0,
                    help="只描述综合分 >= 该值的素材")
    ap.add_argument("--where", default="", help='额外 SQL 条件，如 "vertical_score>=70"')
    ap.add_argument("--search", default="",
                    help='先做中文语义搜索，只描述搜出来的候选（如 "海边日落 逆光"）。'
                         '这是推荐用法：描述很贵，应该只给真正要用的候选做。')
    ap.add_argument("--search-topk", type=int, default=300,
                    help="配合 --search，取语义相似度前 N 个")
    ap.add_argument("--max-new-tokens", type=int, default=96)
    ap.add_argument("--redo", action="store_true")
    ap.add_argument("--mark-skippable", action="store_true",
                    help="不加载模型，只扫一遍待描述清单，把永久描述不了的"
                         "（窄长图/缺缩略图）记进 caption_skip 表后退出。")
    ap.add_argument("--clear-skips", action="store_true",
                    help="清空 caption_skip 表。缩略图重跑过 stage2 之后用。")
    ap.add_argument("--backfill-ocr", action="store_true",
                    help="不加载模型，从已存的 caption 里把「文字：xxx」拆进 "
                         "ocr_text 字段（只填空的，不覆盖已有值）。")
    args = ap.parse_args()

    # 这三个开关都不需要模型，必须在 check()/加载模型之前处理掉，
    # 否则光加载 4GB 权重就白等半分钟。
    if args.backfill_ocr:
        con = sqlite3.connect(DB, timeout=120)
        con.execute("PRAGMA journal_mode=WAL")
        cur = con.cursor()
        rows = cur.execute(
            "SELECT asset_id, caption FROM captions "
            "WHERE (ocr_text IS NULL OR TRIM(ocr_text)='') AND caption IS NOT NULL"
        ).fetchall()
        print(f"扫 {len(rows):,} 条没有 OCR 的描述……", flush=True)
        n = 0
        for aid, cap in rows:
            _, ocr = split_caption(cap)
            if ocr:
                cur.execute("UPDATE captions SET ocr_text=? WHERE asset_id=?",
                            (ocr[:300], aid))
                n += 1
                if n <= 10:
                    print(f"  [回填] id={aid} → {ocr[:60]}")
        con.commit()
        left = cur.execute(
            "SELECT COUNT(*) FROM captions "
            "WHERE ocr_text IS NOT NULL AND TRIM(ocr_text)!=''"
        ).fetchone()[0]
        print(f"回填 {n:,} 条，现共有 OCR 的 {left:,} 条")
        print("  说明：只从已有描述里拆，没有重跑模型；caption 原文未改动。")
        con.close()
        return

    if args.mark_skippable or args.clear_skips:
        con = sqlite3.connect(DB, timeout=120)
        con.execute("PRAGMA journal_mode=WAL")
        cur = con.cursor()
        ensure_skip_table(con)
        if args.clear_skips:
            n = cur.execute("SELECT COUNT(*) FROM caption_skip").fetchone()[0]
            cur.execute("DELETE FROM caption_skip")
            con.commit()
            print(f"已清空 caption_skip（原来 {n:,} 条）")
            con.close()
            return
        todo = [r[0] for r in cur.execute("""
            SELECT a.id FROM assets a
            LEFT JOIN scores s ON s.asset_id = a.id
            WHERE a.status='ok' AND a.kind != 'live'
              AND a.id NOT IN (SELECT asset_id FROM captions)
              AND a.id NOT IN (SELECT asset_id FROM caption_skip)
            ORDER BY s.total_score DESC NULLS LAST, a.id
        """)]
        print(f"待描述 {len(todo):,} 个，逐个检查能否描述……", flush=True)
        n = 0
        for aid in todo:
            why = skippable_reason(aid)
            if why:
                mark_skip(cur, aid, why)
                n += 1
                print(f"  [永久跳过] id={aid} {why}")
        con.commit()
        left = cur.execute("""
            SELECT COUNT(*) FROM assets a
            WHERE a.status='ok' AND a.kind != 'live'
              AND a.id NOT IN (SELECT asset_id FROM captions)
              AND a.id NOT IN (SELECT asset_id FROM caption_skip)
        """).fetchone()[0]
        print(f"标记 {n:,} 个永久跳过，剩余真正待描述 {left:,} 个")
        con.close()
        return

    ok = check()
    if args.check:
        return
    if not ok:
        sys.exit("模型文件不全，先下载到上面的目录")

    import torch
    from PIL import Image
    from transformers import AutoProcessor, Qwen2VLForConditionalGeneration

    device = "cuda" if torch.cuda.is_available() else "cpu"
    dtype = torch.bfloat16 if device == "cuda" else torch.float32
    print(f"设备 {device}，加载模型……", flush=True)
    t0 = time.time()
    # low_cpu_mem_usage 必须开着（依赖 accelerate）。关掉的话 transformers 走
    # 老路径：先在 CPU 上建一份完整模型再 .to(device)，加上 safetensors 的
    # mmap，私有内存实测能到 12 GB——机器只有 15.7 GB，整份模型被换出到
    # 页面文件，每张图推理都要换入换出，速度从 1.5 个/秒掉到 0.2 个/秒。
    # 开着就直接按需把权重搬进 GPU，不建 CPU 副本。
    try:
        model = Qwen2VLForConditionalGeneration.from_pretrained(
            str(MODEL_DIR), torch_dtype=dtype, local_files_only=True,
            low_cpu_mem_usage=True,
        ).to(device).eval()
    except ImportError:
        print("  没装 accelerate，退回普通加载（会多占几 GB 内存）", flush=True)
        model = Qwen2VLForConditionalGeneration.from_pretrained(
            str(MODEL_DIR), torch_dtype=dtype, local_files_only=True,
        ).to(device).eval()
    proc = AutoProcessor.from_pretrained(str(MODEL_DIR), local_files_only=True)
    import gc
    gc.collect()
    if device == "cuda":
        torch.cuda.empty_cache()
    print(f"模型就绪 {time.time()-t0:.1f}s，显存 {torch.cuda.memory_allocated()/1024**2:.0f} MB",
          flush=True)

    con = sqlite3.connect(DB, timeout=120)
    con.execute("PRAGMA journal_mode=WAL")
    cur = con.cursor()
    ensure_skip_table(con)

    conds = ["a.status='ok'", "a.kind != 'live'"]
    params = []
    if not args.redo:
        conds.append("a.id NOT IN (SELECT asset_id FROM captions)")
        # 永久描述不了的（窄长图/缺缩略图）不再进待办，否则每次都白加载一遍模型
        conds.append("a.id NOT IN (SELECT asset_id FROM caption_skip)")
    if args.min_total:
        conds.append("s.total_score >= ?")
        params.append(args.min_total)
    if args.where:
        conds.append(f"({args.where})")
    sql = f"""
        SELECT a.id FROM assets a
        LEFT JOIN scores s ON s.asset_id = a.id
        WHERE {' AND '.join(conds)}
        ORDER BY s.total_score DESC NULLS LAST, a.id
    """
    todo = [r[0] for r in cur.execute(sql, params)]

    # 语义搜索模式：只描述「按中文描述搜出来的候选」。
    # 这是整套流水线推荐的用法——VLM 生成一句要 1-2 秒，全量 4 万张要 12-24 小时，
    # 而实际选片时人只会用到某次搜索的前几百个结果。
    # 用子进程调 search.py 而不是在本进程里 import，是为了避免 CLIP(782MB)
    # 和 Qwen2-VL(4.2GB) 同时驻留显存——8G 卡会很紧张。
    if args.search:
        import subprocess
        print(f"语义搜索取候选：『{args.search}』 top {args.search_topk}", flush=True)
        r = subprocess.run(
            [sys.executable, str(HERE / "search.py"), args.search,
             "--ids-only", "--top", str(args.search_topk)],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
        )
        if r.returncode != 0:
            sys.exit("语义搜索失败：" + (r.stderr or r.stdout or "")[-500:])
        sem_ids = [int(x) for x in r.stdout.split() if x.strip().isdigit()]
        if not args.redo:
            done_set = {x[0] for x in cur.execute("SELECT asset_id FROM captions")}
            sem_ids = [i for i in sem_ids if i not in done_set]
        todo = sem_ids
        print(f"  语义命中 {len(sem_ids):,} 个待描述", flush=True)

    if args.limit:
        todo = todo[:args.limit]
    total = len(todo)
    print(f"待描述: {total:,} 个", flush=True)

    t0 = time.time()
    done = fail = skipped = 0
    for i, aid in enumerate(todo, 1):
        # 永久描述不了的（窄长图/缺缩略图/缩略图损坏）记进 caption_skip，
        # 下一轮就不会再出现在待办里。注意只有**永久性**原因才写这张表——
        # 后面 except 里的临时异常（CUDA OOM 之类）不写，下一轮还会重试。
        why = skippable_reason(aid)
        if why:
            mark_skip(cur, aid, why)
            skipped += 1
            if skipped % 50 == 0:
                con.commit()          # 别攥着写锁，界面那边还在写
            if skipped <= 5:
                print(f"  [永久跳过] id={aid} {why}")
            continue
        try:
            img = Image.open(thumb_file(aid)).convert("RGB")
            img.thumbnail((768, 768), Image.LANCZOS)
            msgs = build_messages(img)
            text = proc.apply_chat_template(msgs, tokenize=False, add_generation_prompt=True)
            inputs = proc(text=[text], images=[img], return_tensors="pt").to(device)
            with torch.no_grad():
                out = model.generate(
                    **inputs, max_new_tokens=args.max_new_tokens,
                    do_sample=False, temperature=None, top_p=None,
                )
            gen = out[:, inputs["input_ids"].shape[1]:]
            raw = proc.batch_decode(gen, skip_special_tokens=True)[0].strip()
            # 每张图都显式释放：inputs/out 是 GPU 上的大张量，靠引用计数回收
            # 在长循环里会攒出可观的碎片。实测内存被压到 0 MB 可用时，
            # 速度从 1.5 个/秒掉到 0.2 个/秒。
            del inputs, out, gen, img
        except Exception as e:  # noqa: BLE001
            fail += 1
            if fail <= 3:
                print(f"  [失败] id={aid} {type(e).__name__}: {str(e)[:120]}")
            continue

        caption, ocr_text = split_caption(raw)
        cur.execute("""
            INSERT INTO captions (asset_id, caption, ocr_text, vlm_model)
            VALUES (?,?,?,?)
            ON CONFLICT(asset_id) DO UPDATE SET
              caption=excluded.caption, ocr_text=excluded.ocr_text,
              vlm_model=excluded.vlm_model,
              updated_at=datetime('now','localtime')
        """, (aid, caption[:300], (ocr_text or "")[:300] or None,
              "Qwen2-VL-2B-Instruct"))
        done += 1
        if i % 10 == 0:
            con.commit()
            # 每 10 张回收一次。torch 的 CUDA 缓存分配器自己管显存，但主机侧
            # 的 Python 堆碎片要靠 gc 清——不清的话跑几万张后私有内存能涨到
            # 十几 GB，把模型挤出物理内存。
            gc.collect()
            if device == "cuda" and i % 100 == 0:
                torch.cuda.empty_cache()
            el = time.time() - t0
            rate = i / el if el else 0
            print(f"  {i:,}/{total:,}  成功 {done:,} 失败 {fail:,} 跳过 {skipped:,}  "
                  f"{rate:.2f} 个/秒  剩余 {(total-i)/max(rate,1e-6)/60:.0f} 分", flush=True)

    con.commit()
    el = time.time() - t0
    print(f"\n完成 {done:,}，失败 {fail:,}，永久跳过 {skipped:,}，耗时 {el/60:.1f} 分")
    if skipped:
        print("  永久跳过的已记入 caption_skip 表（原因：窄长图/缺缩略图）。"
              "缩略图重跑 stage2 后可用 --clear-skips 清掉重试。")
    print(f"captions 表累计: {cur.execute('SELECT COUNT(*) FROM captions').fetchone()[0]:,}")
    con.close()


if __name__ == "__main__":
    main()

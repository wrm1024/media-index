# -*- coding: utf-8 -*-
"""在下游批量跑之前，先用 2 个真实视频验证「抽帧 → 解码 → 缩略图 → 评分」全链路。"""
import sqlite3, sys, time
from pathlib import Path
HERE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
import stage2_thumb_score as S2
from PIL import Image

con = sqlite3.connect(str(HERE / "index.db"))
rows = con.execute("""
    SELECT id, full_path, duration FROM assets
     WHERE kind='video' AND status='ok'
     ORDER BY random() LIMIT 3
""").fetchall()

for aid, path, dur in rows:
    t0 = time.time()
    fp = S2.FRAMES / f"precheck_{aid:08d}"
    fp.mkdir(parents=True, exist_ok=True)
    got = None
    is_hdr = S2.probe_is_hdr(path)   # HDR 视频需 tone mapping，和主流程保持一致
    for k, pos in enumerate(S2.VIDEO_FRAME_POS):
        o = fp / f"f{k}.jpg"
        if S2.extract_video_frame(path, dur or 0, pos, o, None, is_hdr):
            got = o
            break
    if got is None:
        print(f"[FAIL] id={aid} 抽帧失败 {Path(path).name} 时长={dur}")
        continue
    im = S2.load_image(str(got))
    if im is None:
        print(f"[FAIL] id={aid} 帧解码失败")
        continue
    th = im.copy(); th.thumbnail((S2.THUMB_MAX, S2.THUMB_MAX), Image.LANCZOS)
    out = HERE / "logs" / f"precheck_{aid:08d}.webp"
    th.save(out, "WEBP", quality=82)
    s = S2.compute_all(im)
    print(f"[OK]   id={aid} {Path(path).name} 时长={dur}s "
          f"帧={im.size} 耗时={time.time()-t0:.2f}s")
    print(f"       曝光={s['exposure_score']} 清晰={s['sharpness_score']} "
          f"构图={s['composition_score']} 竖屏={s['vertical_score']} -> {out}")

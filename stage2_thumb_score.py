"""
阶段 2+3 合并：一次解码 → 缩略图 + 关键帧 + 质量分项评分 + pHash

为什么合并：缩略图和评分都要把像素读进来，分开做等于把几十 GB 素材
从 NAS 读两遍。合并后只读一遍，整体耗时少一半。

评分维度（全部输出分项，不给单一总分）：
  曝光    mean_luma / over_ratio / under_ratio / contrast → exposure_score
  清晰度  laplacian_var → sharpness_score
  构图    rule_of_thirds / horizon_tilt / subject_center → composition_score
  竖屏    aspect_ratio / 9:16 裁剪保留度 → vertical_score

用法：
    python stage2_thumb_score.py --limit 20      # 试跑
    python stage2_thumb_score.py                 # 全量（可反复跑，自动跳过已处理）
    python stage2_thumb_score.py --redo          # 强制重算
"""
from __future__ import annotations

import argparse
import io
import math
import os
import sqlite3
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import cv2
import numpy as np
from PIL import Image, ImageOps

try:
    import pillow_heif
    pillow_heif.register_heif_opener()
    HEIF_OK = True
except ImportError:
    HEIF_OK = False

HERE = Path(__file__).resolve().parent
DB = HERE / "index.db"
THUMBS = HERE / "thumbs"
FRAMES = HERE / "frames"
THUMB_MAX = 320
SCORE_MAX = 768          # 评分用的工作分辨率
VIDEO_FRAME_POS = (0.4,)   # 默认只抽 1 帧：评分和缩略图够用，速度快 3 倍


# ---------------------------------------------------------------- 工具
def ensure_dirs():
    for d in (THUMBS, FRAMES):
        d.mkdir(parents=True, exist_ok=True)


def thumb_path(asset_id: int) -> Path:
    s = f"{asset_id:08d}"
    p = THUMBS / s[-2:]
    p.mkdir(parents=True, exist_ok=True)
    return p / f"{s}.webp"


def load_image(path: str, max_side: int = SCORE_MAX) -> Image.Image | None:
    """读图，自动处理 EXIF 旋转、HEIC、超大图缩放到工作分辨率"""
    try:
        im = Image.open(path)
        im = ImageOps.exif_transpose(im)
        if im.mode not in ("RGB", "L"):
            im = im.convert("RGB")
        else:
            im = im.convert("RGB")
        w, h = im.size
        m = max(w, h)
        if m > max_side:
            k = max_side / m
            im = im.resize((max(1, int(w * k)), max(1, int(h * k))), Image.LANCZOS)
        return im
    except Exception:
        return None


def probe_is_hdr(path: str) -> bool:
    """
    判断视频是不是 HDR（10bit / BT.2020 / HLG 或 PQ）。

    为什么必须单独探测：iPhone（约 iPhone 12 起）默认拍 10bit HLG / 杜比视界，
    元数据是 BT.2020 + arib-std-b67(或 smpte2084)。这种帧如果直接 scale 成 8bit
    jpg，等于把 HDR 的高亮数据当普通 SDR 塞进去，画面会泛白发灰、颜色被洗掉。
    必须先 tone map 到 SDR。老的 8bit bt709 视频（如 iPhone 8）返 False，行为不变。

    判据（满足任一即视为 HDR）：
      - pix_fmt 是 10bit：yuv420p10le / yuv422p10le / p010le 等
      - color_primaries=bt2020 或 color_space=bt2020nc
      - color_transfer=arib-std-b67(HLG) 或 smpte2084(PQ)
    ffprobe 失败时 return False（保守：宁可按老办法抽，也不误伤 SDR）。
    """
    try:
        r = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0",
             "-show_entries",
             "stream=pix_fmt,color_primaries,color_space,color_transfer",
             "-of", "default=nw=1", path],
            capture_output=True, text=True, timeout=30)
    except (subprocess.TimeoutExpired, OSError):
        return False
    if r.returncode != 0:
        return False
    info = r.stdout.lower()
    hdr_tokens = ("yuv420p10le", "yuv422p10le", "yuv444p10le", "p010le",
                  "bt2020", "arib-std-b67", "smpte2084")
    return any(tok in info for tok in hdr_tokens)


# HLG/PQ → SDR 的色调映射链。npl=250 是 HLG 场景的经验值。曲线选 mobius 不是 hable：
#   - hable：中间调压暗 18%、白物亮度 162→128（白变灰）、暗部死黑，用户反馈"不如原版"。
#   - mobius：亮度基本不变（170）、白柱 167、饱和度 0.155→0.224，最接近 iPhone 观感；
#     代价是高光轻微裁剪（约 9% 像素贴顶），但高光区仍有细节，视觉可接受。
# 顺序很重要：**先缩到目标尺寸再做映射**。在 4K 原始分辨率上跑 zscale 实测 72 秒/12帧，
# 缩到 240 宽后只要 1.6 秒（差的不是算法是像素数），且 240px 的缩略图看不出区别。
# libplacebo 在本机 ffmpeg 会崩（0xC0000005），所以走 zscale + tonemap。
VIDEO_TONEMAP = ("zscale=t=linear:npl=250,tonemap=mobius,"
                 "zscale=t=bt709:p=bt709:m=bt709:r=tv,format=yuv420p")


def video_filter(width: int, is_hdr: bool, extra: str = "") -> str:
    """视频滤镜链：缩放到 width → （HDR 时）色调映射。

    宽高都强制偶数（zscale 的 yuv420 子采样要求），所以用 -2 而不是 -1：
    实测 -1 算出奇数高度会让 zscale 直接报 "image dimensions must be divisible
    by subsampling factor" 并输出 0 帧。
    """
    vf = f"scale='trunc(min({width},iw)/2)*2':-2"
    if extra:
        vf = extra + "," + vf
    if is_hdr:
        vf += "," + VIDEO_TONEMAP
    return vf


# 兼容旧名（历史脚本按「映射链 + 自己的 scale」拼接，现已改走 video_filter）
HDR_TONEMAP = VIDEO_TONEMAP + ","


def extract_video_frame(path: str, duration: float, pos: float, out: Path,
                        vcodec: str | None = None, is_hdr: bool = False) -> bool:
    """
    抽一帧存成 jpg。软件解码失败时，对 HEVC 退回 NVDEC 硬件解码。

    为什么要这个回退：实测本机这套 ffmpeg（gyan.dev 2025-02-13 构建）的
    HEVC **10bit（Main 10 / yuv420p10le，iPhone HDR 视频）** 软解会直接崩，
    报 "Error processing packet in decoder: File exists"（-17），连整段解码也一样。
    换 -hwaccel / -pix_fmt / -threads / PNG 输出全部无效，说明问题在解码器本身。
    而 -c:v hevc_cuvid 走 NVDEC 是另一套实现，同一个文件 0.6 秒就能出帧。
    8bit HEVC 和 H.264 的软解是正常的，所以先试软解、失败再退硬解，避免无谓改动行为。

    is_hdr=True 时在 scale 前插入色调映射链，把 HDR 转成 SDR，修复发灰。
    """
    t = max(0.0, duration * pos) if duration else 0.5
    # 先缩放再映射（见 VIDEO_TONEMAP 注释），HDR 与 SDR 共用同一条链
    vf = video_filter(SCORE_MAX, is_hdr)

    def run(prefix):
        cmd = ["ffmpeg", "-y", "-v", "error", *prefix,
               "-ss", f"{t:.3f}", "-i", path,
               "-frames:v", "1", "-vf", vf, str(out)]
        try:
            r = subprocess.run(cmd, capture_output=True, timeout=120)
            return r.returncode == 0 and out.exists() and out.stat().st_size > 0
        except (subprocess.TimeoutExpired, OSError):
            return False

    # HDR 视频直接走硬解：软解对 10bit HEVC 必崩，先试只是白等一次超时。
    if is_hdr and (vcodec or "").lower() in ("hevc", "h265", "hvc1", "hev1"):
        return run(["-c:v", "hevc_cuvid"])
    if run([]):
        return True

    codec = (vcodec or "").lower()
    if codec in ("hevc", "h265", "hvc1", "hev1"):
        return run(["-c:v", "hevc_cuvid"])
    return False


# ---------------------------------------------------------------- 评分
def score_exposure(gray: np.ndarray) -> dict:
    luma = gray.astype(np.float32)
    mean = float(luma.mean())
    p5, p95 = np.percentile(luma, [5, 95])
    over = float((luma >= 250).mean())
    under = float((luma <= 5).mean())
    contrast = float(p95 - p5)

    # 均值偏离中间调 118 扣分；过曝/欠曝像素更强扣分
    penalty = abs(mean - 118.0) / 118.0 * 40.0
    penalty += over * 300.0
    penalty += under * 200.0
    # 动态范围太窄（灰蒙蒙）也扣
    if contrast < 60:
        penalty += (60 - contrast) / 60 * 20
    score = max(0.0, min(100.0, 100.0 - penalty))
    return {
        "mean_luma": round(mean, 2),
        "over_ratio": round(over, 5),
        "under_ratio": round(under, 5),
        "contrast": round(contrast, 2),
        "exposure_score": round(score, 1),
    }


def score_sharpness(gray: np.ndarray) -> dict:
    lap = cv2.Laplacian(gray, cv2.CV_64F)
    var = float(lap.var())
    # log10 映射：20 → 0 分，500 → 100 分
    v = math.log10(max(1.0, var))
    score = (v - math.log10(20)) / (math.log10(500) - math.log10(20)) * 100.0
    return {
        "laplacian_var": round(var, 2),
        "sharpness_score": round(max(0.0, min(100.0, score)), 1),
    }


def _saliency(gray: np.ndarray) -> np.ndarray:
    """梯度幅值当作简易显著性图，归一化到 0-1"""
    gx = cv2.Sobel(gray, cv2.CV_32F, 1, 0, ksize=3)
    gy = cv2.Sobel(gray, cv2.CV_32F, 0, 1, ksize=3)
    mag = cv2.magnitude(gx, gy)
    mag = cv2.GaussianBlur(mag, (0, 0), 9)
    mx = mag.max()
    return mag / mx if mx > 1e-6 else np.zeros_like(mag)


def score_composition(gray: np.ndarray) -> dict:
    h, w = gray.shape
    sal = _saliency(gray)
    total = sal.sum()
    if total < 1e-6:
        return {"rule_of_thirds": 0.0, "horizon_tilt": 0.0,
                "subject_center": 0.0, "composition_score": 0.0}

    # 1) 三分法：显著性重心到最近三分点的距离（归一化）
    #    标定说明：均匀分布时重心落在画面正中 (0.5,0.5)，到最近三分点的距离
    #    恒为 D_NEUTRAL = hypot(1/6,1/6) ≈ 0.2357。所以把「重心居中」定为中性 50 分，
    #    「重心正好压在三分点」为 100 分，「偏离到 2 倍中性距离」为 0 分。
    #    这样居中构图不会被当成差构图（短视频里主体居中完全可用），
    #    只有主体被挤到边角、重心明显偏离时才扣分。
    ys, xs = np.mgrid[0:h, 0:w]
    cx = float((sal * xs).sum() / total) / w
    cy = float((sal * ys).sum() / total) / h
    thirds = [(1/3, 1/3), (2/3, 1/3), (1/3, 2/3), (2/3, 2/3)]
    d = min(math.hypot(cx - tx, cy - ty) for tx, ty in thirds)
    D_NEUTRAL = math.hypot(1 / 6, 1 / 6)          # 0.2357
    thirds_score = max(0.0, min(100.0,
        50.0 + (D_NEUTRAL - d) / D_NEUTRAL * 50.0))

    # 2) 主体居中程度：中心 1/3 区域的显著性占比
    #    中心区只占画面 1/9，均匀分布时占比恰好 U=0.111，并不是 0。
    #    原来拿 0.55 当满分基准，等于给均匀分布的图只打 20 分，
    #    所有正常照片被白扣 30 分。改成「相对均匀分布的集中倍数」：
    #    U → 50 分，2U → 100 分。
    c0y, c0x = int(h / 3), int(w / 3)
    center_mass = float(sal[c0y:h - c0y, c0x:w - c0x].sum() / total)
    U = 1.0 / 9.0
    center_score = max(0.0, min(100.0, center_mass / U * 50.0))

    # 3) 地平线倾斜：Hough 找长直线，取接近水平的线的角度中位数
    small = cv2.resize(gray, (640, max(1, int(640 * h / w))))
    edges = cv2.Canny(small, 60, 160)
    lines = cv2.HoughLinesP(edges, 1, np.pi / 180, threshold=80,
                            minLineLength=int(small.shape[1] * 0.25), maxLineGap=8)
    tilt = 0.0
    if lines is not None:
        angs = []
        for seg in np.asarray(lines).reshape(-1, 4):
            x1, y1, x2, y2 = (float(v) for v in seg)
            a = math.degrees(math.atan2(y2 - y1, x2 - x1))
            if a > 90:
                a -= 180
            elif a < -90:
                a += 180
            if abs(a) <= 15:
                angs.append(a)
        if angs:
            tilt = float(np.median(angs))
    horizon_score = max(0.0, min(100.0, 100.0 - abs(tilt) * 12))  # 8° 以上判 0

    comp = 0.45 * thirds_score + 0.30 * center_score + 0.25 * horizon_score
    return {
        "rule_of_thirds": round(thirds_score, 1),
        "horizon_tilt": round(tilt, 2),
        "subject_center": round(center_score, 1),
        "composition_score": round(comp, 1),
    }


def score_vertical(gray: np.ndarray) -> dict:
    """短视频友好度：横屏素材能否裁出可用的 9:16"""
    h, w = gray.shape
    ar = w / h if h else 1.0
    if ar <= 0.75:
        # 原生竖屏，直接高
        base = 90.0
    elif ar <= 1.05:
        base = 65.0
    else:
        # 横屏：模拟中心 9:16 裁剪，看保留了多少显著性
        crop_w = int(h * 9 / 16)
        if crop_w >= w:
            base = 55.0
        else:
            sal = _saliency(gray)
            x0 = (w - crop_w) // 2
            inside = float(sal[:, x0:x0 + crop_w].sum())
            total = float(sal.sum())
            keep = inside / total if total > 1e-6 else 0.0
            # 横屏裁竖屏本身要损失画面，保留度 0.5 以上就算可接受
            base = 10.0 + min(60.0, keep / 0.7 * 60.0)
    return {"aspect_ratio": round(ar, 3), "vertical_score": round(base, 1)}


def phash(im: Image.Image) -> str:
    """64 位感知哈希，用于去重和同场景归组"""
    g = im.convert("L").resize((32, 32), Image.LANCZOS)
    a = np.asarray(g, dtype=np.float32)
    d = cv2.dct(a)[:8, :8]
    med = np.median(d[1:].flatten())
    bits = (d.flatten() > med).astype(np.uint8)
    return "".join(f"{int(''.join(map(str, bits[i:i+4])), 2):x}" for i in range(0, 64, 4))


def compute_all(im: Image.Image) -> dict:
    gray = cv2.cvtColor(np.asarray(im), cv2.COLOR_RGB2GRAY)
    out = {}
    out.update(score_exposure(gray))
    out.update(score_sharpness(gray))
    out.update(score_composition(gray))
    out.update(score_vertical(gray))
    # 综合分只作参考排序，筛选请用分项
    out["total_score"] = round(
        0.3 * out["exposure_score"] + 0.25 * out["sharpness_score"]
        + 0.25 * out["composition_score"] + 0.2 * out["vertical_score"], 1)
    return out


# ---------------------------------------------------------------- 主流程
SCORE_COLS = [
    "mean_luma", "over_ratio", "under_ratio", "contrast", "exposure_score",
    "laplacian_var", "sharpness_score",
    "rule_of_thirds", "horizon_tilt", "subject_center", "composition_score",
    "aspect_ratio", "vertical_score", "total_score",
]


def process_one(task):
    """
    在一个工作线程里完成「读图 → 解码 → 缩略图 → 评分 → pHash」，全程不碰数据库。
    返回 (asset_id, kind, scores|null, phash|null, err|null)。

    为什么可以多线程：PIL 解码、OpenCV 计算、SMB 网络读取都会释放 GIL，
    所以线程池能拿到接近线性的加速；SQLite 写入留在主线程，避免锁竞争。
    """
    aid, path, kind, dur, vcodec = task
    try:
        if kind in ("photo", "raw"):
            im = load_image(path)
            if im is None:
                return aid, kind, None, None, "decode_failed"
        else:
            fp = FRAMES / f"{aid:08d}"
            fp.mkdir(parents=True, exist_ok=True)
            # HDR（iPhone 12+ 的 10bit HLG/杜比视界）必须先探测：直接抽帧会把
            # HDR 的高光当 SDR 存 jpg，画面发灰。探测只一次，多个帧位置共用。
            is_hdr = probe_is_hdr(path)
            fpath = None
            for k, pos in enumerate(VIDEO_FRAME_POS):
                o = fp / f"f{k}.jpg"
                if extract_video_frame(path, dur or 0, pos, o, vcodec, is_hdr):
                    fpath = o
                    break
            if fpath is None:
                return aid, kind, None, None, "frame_failed"
            im = load_image(str(fpath))
            if im is None:
                return aid, kind, None, None, "decode_failed"

        th = im.copy()
        th.thumbnail((THUMB_MAX, THUMB_MAX), Image.LANCZOS)
        # 保存有可能被瞬时占用（实测：Windows Defender 实时扫描会锁住刚创建的
        # webp 文件，多线程下偶发 [Errno 13] Permission denied，占 0.05%）。
        # 这类失败跟内容无关，隔一下重试一次就能过，不值得让整条记录变成错误。
        dst = thumb_path(aid)
        for attempt in (1, 2):
            try:
                th.save(dst, "WEBP", quality=82, method=4)
                break
            except PermissionError:
                if attempt == 2:
                    raise
                time.sleep(0.35)

        s = compute_all(im)
        return aid, kind, s, phash(im), None
    except Exception as e:  # noqa: BLE001
        return aid, kind, None, None, str(e)[:180]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--redo", action="store_true", help="强制重算已处理的")
    ap.add_argument("--photos-only", action="store_true")
    ap.add_argument("--workers", type=int, default=12, help="并行解码线程数")
    ap.add_argument("--retry-errors", action="store_true",
                    help="把之前失败的记录也纳入重跑（默认跳过 status='error'）。"
                         "像 Defender 锁文件这类偶发错误，重跑一次就能过。")
    args = ap.parse_args()

    if not DB.exists():
        sys.exit("数据库不存在，请先跑 stage1_collect.py")
    ensure_dirs()

    con = sqlite3.connect(DB, timeout=120)
    con.row_factory = sqlite3.Row
    cur = con.cursor()

    where = ["a.kind != 'live'"]
    if args.retry_errors:
        # 失败过的重跑：不要求 status='ok'，也不看 scores 里有没有残留
        where.append("(a.status != 'ok' OR a.id NOT IN (SELECT asset_id FROM scores))")
    else:
        where.insert(0, "a.status = 'ok'")
        if not args.redo:
            where.append("a.id NOT IN (SELECT asset_id FROM scores)")
    if args.photos_only:
        where.append("a.kind IN ('photo','raw')")
    sql = f"""
        SELECT a.id, a.full_path, a.kind, a.duration, a.ext, a.width, a.height, a.vcodec
        FROM assets a
        WHERE {' AND '.join(where)}
        ORDER BY a.kind, a.id
    """
    todo = list(cur.execute(sql))
    if args.limit:
        todo = todo[:args.limit]
    total = len(todo)
    print(f"待处理: {total:,} 个素材{'' if HEIF_OK else '  [警告] 未装 pillow-heif，HEIC 会跳过'}")

    upsert = f"""
        INSERT INTO scores (asset_id, {','.join(SCORE_COLS)})
        VALUES (?, {','.join('?' * len(SCORE_COLS))})
        ON CONFLICT(asset_id) DO UPDATE SET
        {','.join(f'{c}=excluded.{c}' for c in SCORE_COLS)}
    """

    t0 = time.time()
    done = fail = 0
    n_photo = n_video = 0
    tasks = [(r["id"], r["full_path"], r["kind"], r["duration"], r["vcodec"]) for r in todo]

    with ThreadPoolExecutor(max_workers=args.workers) as ex:
        for i, fut in enumerate(as_completed([ex.submit(process_one, t) for t in tasks]), 1):
            aid, kind, s, ph, err = fut.result()
            if s is None:
                fail += 1
                try:
                    cur.execute("UPDATE assets SET status='error', err=? WHERE id=?", (err, aid))
                except sqlite3.Error:
                    pass
            else:
                cur.execute(upsert, [aid] + [s[c] for c in SCORE_COLS])
                # 成功时必须把 status 改回 ok、清掉 err：否则 --retry-errors 重跑成功的
                # 记录会一直挂着 'error'，后面 stage4/stage5 都按 status='ok' 过滤，等于白跑。
                cur.execute("UPDATE assets SET phash=?, status='ok', err=NULL WHERE id=?",
                            (ph, aid))
                done += 1
                if kind == "photo":
                    n_photo += 1
                else:
                    n_video += 1

            if i % 200 == 0:
                con.commit()
                el = time.time() - t0
                rate = i / el if el else 0
                eta = (total - i) / rate / 60 if rate else 0
                print(f"  {i:,}/{total:,}  成功 {done:,}  失败 {fail:,}  "
                      f"{rate:.1f} 个/秒  已用 {el/60:.1f} 分  剩余 {eta:.0f} 分", flush=True)

    con.commit()
    el = time.time() - t0
    print("\n" + "=" * 60)
    print(f"完成 {done:,} 个（照片 {n_photo:,} / 视频 {n_video:,}），失败 {fail:,}")
    print(f"耗时 {el/60:.1f} 分钟，速度 {done/el if el else 0:.1f} 个/秒")

    cur.execute("""
        SELECT COUNT(*) n, ROUND(AVG(exposure_score),1) exp, ROUND(AVG(sharpness_score),1) sharp,
               ROUND(AVG(composition_score),1) comp, ROUND(AVG(vertical_score),1) vert
        FROM scores
    """)
    r = cur.fetchone()
    print(f"平均分：曝光 {r['exp']} / 清晰 {r['sharp']} / 构图 {r['comp']} / 竖屏 {r['vert']}  (共 {r['n']:,} 条)")
    con.close()


if __name__ == "__main__":
    main()

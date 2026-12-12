# -*- coding: utf-8 -*-
"""视频 12 帧悬浮预览：按需抽帧 + 落盘缓存。

点击视频缩略图的「🎞 预览」时调用 ensure_preview()：
  - 已有 12 帧 → 直接返回（秒开）
  - 没有 → 一次 ffmpeg 命令抽 12 帧覆盖全片，存到 previews/{id后两位}/{id}/，
    下次任何人再看都秒开。

HDR 处理复用 stage2_thumb_score 的探测与 tonemap 常量，保证和缩略图同一套色彩逻辑
（否则预览彩色、缩略图发灰，用户会以为又坏了）。

抽帧命令：fps=12/duration + -frames:v 12，一条命令出齐 12 帧（比循环 12 次快得多，
实测 SDR 1.7s / HDR 5.5s）。短于 12 秒的视频 fps>1 会重复采帧，可接受——
目的是"覆盖全片"而不是严格等间隔去重。
"""
from __future__ import annotations

import subprocess
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
PREVIEWS = HERE / "previews"
N_FRAMES = 12
FRAME_W = 240           # 弹窗里 4 列网格，240px 宽足够看清，12 张体积也小

# 复用 stage2 的 HDR 逻辑（单一数据源）
from stage2_thumb_score import probe_is_hdr, HDR_TONEMAP  # noqa: E402


def preview_dir(asset_id: int) -> Path:
    s = f"{asset_id:08d}"
    return PREVIEWS / s[-2:] / s


def preview_frames(asset_id: int) -> list[Path] | None:
    """已有完整 12 帧就返回路径列表，否则 None。"""
    d = preview_dir(asset_id)
    # ffmpeg 的 %02d 从 01 开始编号（f01.jpg ~ f12.jpg），不是从 00
    fs = [d / f"f{i:02d}.jpg" for i in range(1, N_FRAMES + 1)]
    return fs if all(p.exists() and p.stat().st_size > 0 for p in fs) else None


def ensure_preview(asset_id: int, path: str, duration: float,
                   vcodec: str | None = None,
                   is_hdr: bool | None = None,
                   timeout: int = 180) -> list[Path] | None:
    """保证该视频有 12 帧预览，返回帧路径列表；失败返回 None。

    is_hdr 传 None 时自动探测。写盘用「临时目录 → 原子改名」，
    避免弹窗读到生成到一半的帧。
    """
    cached = preview_frames(asset_id)
    if cached:
        return cached

    pp = str(path).replace("\\", "/")
    if not Path(pp).exists():
        return None
    if is_hdr is None:
        is_hdr = probe_is_hdr(pp)
    dur = max(float(duration or 0), 1.0)
    fps = N_FRAMES / dur

    filt = ""
    if is_hdr:
        filt += HDR_TONEMAP
    filt += f"fps={fps:.5f},scale={FRAME_W}:-1"

    dst = preview_dir(asset_id)
    tmp = dst.parent / f"_tmp_{asset_id:08d}_{int(time.time() * 1000)}"
    try:
        tmp.mkdir(parents=True, exist_ok=True)
        cmd = ["ffmpeg", "-y", "-v", "error"]
        if is_hdr and (vcodec or "").lower() in ("hevc", "h265", "hvc1", "hev1"):
            cmd += ["-c:v", "hevc_cuvid"]   # 10bit HEVC 软解必崩，直接硬解
        cmd += ["-i", pp, "-vf", filt, "-frames:v", str(N_FRAMES),
                str(tmp / "f%02d.jpg")]
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        if r.returncode != 0:
            return None
        files = sorted(tmp.glob("f*.jpg"))
        if len(files) < N_FRAMES:
            return None
        # 原子替换：先清旧目录，再改名。旧的不完整帧直接丢弃。
        if dst.exists():
            import shutil
            shutil.rmtree(dst, ignore_errors=True)
        dst.parent.mkdir(parents=True, exist_ok=True)
        tmp.rename(dst)
        return preview_frames(asset_id)
    except (subprocess.TimeoutExpired, OSError):
        return None
    finally:
        # 异常时清掉临时目录，别留垃圾
        if tmp.exists():
            import shutil
            shutil.rmtree(tmp, ignore_errors=True)

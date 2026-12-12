# -*- coding: utf-8 -*-
"""视频 12 帧悬浮预览：抽帧 + 落盘缓存。

点击视频缩略图的「🎞 预览」时调用 ensure_preview()：
  - 已有 12 帧 → 直接返回（秒开）
  - 没有 → 抽 12 帧覆盖全片，存到 previews/{id后两位}/{id}/，之后谁看都秒开。
批量预生成走 tools/batch_previews.py（同一个 ensure_preview，逻辑只有一份）。

抽帧有两种策略，按视频长短自动选：
  - 短片（≤ SHORT_SEC）：一条 ffmpeg 用 fps=12/duration 一次出齐 12 帧。
    短片解码快，省掉 12 次进程启动的开销。
  - 长片（> SHORT_SEC）：12 次独立 `-ss` 定位抽帧。
    实测 35 秒的 4K HDR：整段解码 16.3 秒，12 次 seek 只要 8.3 秒——
    因为 -ss 放在 -i 前是输入侧 seek，只解码目标附近的 GOP。

HDR 处理复用 stage2_thumb_score 的 video_filter（先缩放、再色调映射），
保证预览帧与缩略图同一套色彩逻辑（否则预览彩色、缩略图发灰，用户会以为又坏了）。
"""
from __future__ import annotations

import shutil
import subprocess
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
PREVIEWS = HERE / "previews"
N_FRAMES = 12
FRAME_W = 240           # 弹窗里 4 列网格，240px 宽足够看清，12 张体积也小
SHORT_SEC = 20          # 短于这个长度用单次解码，长于它用逐帧 seek

# 复用 stage2 的 HDR 逻辑（单一数据源）
from stage2_thumb_score import probe_is_hdr, video_filter  # noqa: E402

HEVC = ("hevc", "h265", "hvc1", "hev1")


def preview_dir(asset_id: int) -> Path:
    s = f"{asset_id:08d}"
    return PREVIEWS / s[-2:] / s


def preview_frames(asset_id: int) -> list[Path] | None:
    """已有完整 12 帧就返回路径列表，否则 None。"""
    d = preview_dir(asset_id)
    # ffmpeg 的 %02d 从 01 开始编号（f01.jpg ~ f12.jpg），不是从 00
    fs = [d / f"f{i:02d}.jpg" for i in range(1, N_FRAMES + 1)]
    return fs if all(p.exists() and p.stat().st_size > 0 for p in fs) else None


def _run(cmd: list[str], timeout: int) -> bool:
    try:
        r = subprocess.run(cmd, capture_output=True, timeout=timeout)
        return r.returncode == 0
    except (subprocess.TimeoutExpired, OSError):
        return False


def _render(pp: str, dur: float, is_hdr: bool, vcodec: str,
            tmp: Path, timeout: int) -> bool:
    """把 12 帧渲染到 tmp 目录。"""
    dec = ["-c:v", "hevc_cuvid"] if (vcodec or "").lower() in HEVC else []

    if dur <= SHORT_SEC:
        # 一次解码：fps 滤镜均匀取 12 帧（首帧约在 dur/24 处）
        vf = video_filter(FRAME_W, is_hdr, extra=f"fps={N_FRAMES / max(dur, 1.0):.5f}")
        return _run(["ffmpeg", "-y", "-v", "error", *dec, "-i", pp,
                     "-vf", vf, "-frames:v", str(N_FRAMES),
                     str(tmp / "f%02d.jpg")], timeout)

    # 逐帧 seek：取每段中点，均匀覆盖全片且不越界
    vf = video_filter(FRAME_W, is_hdr)
    for i in range(1, N_FRAMES + 1):
        t = dur * (i - 0.5) / N_FRAMES
        ok = _run(["ffmpeg", "-y", "-v", "error", *dec,
                   "-ss", f"{t:.3f}", "-i", pp, "-frames:v", "1",
                   "-vf", vf, str(tmp / f"f{i:02d}.jpg")], timeout)
        if not ok:
            return False
    return True


def ensure_preview(asset_id: int, path: str, duration: float,
                   vcodec: str | None = None,
                   is_hdr: bool | None = None,
                   timeout: int = 180) -> list[Path] | None:
    """保证该视频有 12 帧预览，返回帧路径列表；失败返回 None。

    is_hdr 传 None 时自动探测。写盘用「临时目录 → 原子改名」，
    避免弹窗或批处理读到生成到一半的帧。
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

    dst = preview_dir(asset_id)
    tmp = dst.parent / f"_tmp_{asset_id:08d}_{int(time.time() * 1000)}"
    try:
        tmp.mkdir(parents=True, exist_ok=True)
        if not _render(pp, dur, is_hdr, vcodec or "", tmp, timeout):
            return None
        files = sorted(tmp.glob("f*.jpg"))
        if len(files) < N_FRAMES:
            return None
        # 原子替换：先清旧目录，再改名。旧的不完整帧直接丢弃。
        if dst.exists():
            shutil.rmtree(dst, ignore_errors=True)
        dst.parent.mkdir(parents=True, exist_ok=True)
        tmp.rename(dst)
        return preview_frames(asset_id)
    except OSError:
        return None
    finally:
        # 异常时清掉临时目录，别留垃圾
        if tmp.exists():
            shutil.rmtree(tmp, ignore_errors=True)

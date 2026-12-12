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


def _ok(p: Path) -> bool:
    """文件存在且非空才算抽帧成功（ffmpeg 有时 rc=0 却什么都没写）。"""
    try:
        return p.exists() and p.stat().st_size > 0
    except OSError:
        return False


def _grab(pp: str, dec: list[str], vf: str, t: float, out: Path,
          timeout: int) -> bool:
    """在 t 秒处抽一帧到 out。"""
    out.unlink(missing_ok=True)
    if not _run(["ffmpeg", "-y", "-v", "error", *dec,
                 "-ss", f"{t:.3f}", "-i", pp, "-frames:v", "1",
                 "-vf", vf, str(out)], timeout):
        return False
    return _ok(out)


def _pad_tail(tmp: Path) -> bool:
    """缺的帧用上一张已有的补齐；连首帧都没有就当失败。"""
    if not _ok(tmp / "f01.jpg"):
        return False
    last = tmp / "f01.jpg"
    for i in range(1, N_FRAMES + 1):
        p = tmp / f"f{i:02d}.jpg"
        if _ok(p):
            last = p
        else:
            shutil.copyfile(last, p)
    return True


def _render(pp: str, dur: float, is_hdr: bool, vcodec: str,
            tmp: Path, timeout: int) -> bool:
    """把 12 帧渲染到 tmp 目录。"""
    # 只有 HDR（10bit）才走 NVDEC：8bit 的 yuvj420p HEVC 用 cuvid 解不出帧，
    # 实测「软解正常、加 -c:v hevc_cuvid 就 0 帧」，所以判断条件必须带 is_hdr。
    dec = ["-c:v", "hevc_cuvid"] if is_hdr and (vcodec or "").lower() in HEVC else []

    # 极短视频（<1 秒，库里 35 个，多为 Live 伴生或误拍）：整条只有个位数帧，
    # 任何 seek 都取不到 12 个时刻。抽首帧后复制 12 份，界面照样是 4×3 网格。
    if dur < 1.0:
        first = tmp / "f01.jpg"
        ok = _run(["ffmpeg", "-y", "-v", "error", *dec, "-ss", "0", "-i", pp,
                   "-frames:v", "1", "-vf", video_filter(FRAME_W, is_hdr),
                   str(first)], timeout)
        if not ok or not first.exists():
            return False
        for j in range(2, N_FRAMES + 1):
            shutil.copyfile(first, tmp / f"f{j:02d}.jpg")
        return True

    # 12~20 秒：一条命令 fps 均匀取 12 帧（每帧都能落到不同时刻）
    if N_FRAMES <= dur <= SHORT_SEC:
        vf = video_filter(FRAME_W, is_hdr, extra=f"fps={N_FRAMES / max(dur, 1.0):.5f}")
        _run(["ffmpeg", "-y", "-v", "error", *dec, "-i", pp,
              "-vf", vf, "-frames:v", str(N_FRAMES),
              str(tmp / "f%02d.jpg")], timeout)
        # fps 滤镜不补帧：时长算得偏大时可能只出 11 张，末尾几张用最后一张补齐
        return _pad_tail(tmp)

    # 1~12 秒或 >20 秒：逐帧 seek（短片多个时刻会落到同一帧，重复是有意的；
    # 长片靠它省掉整段解码，35 秒 4K 从 16.3 秒降到 8.3 秒）
    vf = video_filter(FRAME_W, is_hdr)
    for i in range(1, N_FRAMES + 1):
        out = tmp / f"f{i:02d}.jpg"
        t = dur * (i - 0.5) / N_FRAMES
        # 容器时长常比视频流长（音轨更长、尾部丢帧的旧手机视频），末尾 seek 会一帧
        # 都取不到，ffmpeg 报 "Nothing was written into output file" 并返回非 0。
        # 依次往前退着试；实在取不到就复制上一帧——宁可重复也不能缺格。
        for back in (0.0, 0.12, 0.35, 0.8, 1.6):
            tt = max(0.0, min(t, dur * 0.97) - back)
            if _grab(pp, dec, vf, tt, out, timeout):
                break
        else:
            prev = tmp / f"f{i - 1:02d}.jpg" if i > 1 else None
            if not (prev and _ok(prev)):
                return False
            shutil.copyfile(prev, out)
    return _pad_tail(tmp) is True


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
    # 不能把极短视频的时长夹到 1.0：夹了之后 dur<1 的静态帧分支永远走不到，
    # 0.07 秒的视频会被当成 1 秒去做 12 次 seek，全部落空 → 0 帧（踩过）
    dur = float(duration or 0)
    if dur <= 0:
        dur = 0.5   # 时长未知：按 0.5 秒处理，走静态帧分支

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

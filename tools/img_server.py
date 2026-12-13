"""大图服务：把 NAS 原图按需转成浏览器能显示的 JPEG，供界面「点图看大图」新窗口打开。

为什么非要单独一个进程
----------------------
Streamlit 的 static 只能服务 `static/` 目录里的真实文件，而且
`build_safe_abspath()` 会用 realpath 校验，junction / 符号链接指向 NAS
一律被拒（返回 400/404）。NAS 原图又不可能复制进项目目录（474 GB）。
所以「点卡片图 → 新窗口看原图」这条链路上，必须有一个能**即时按需生成**
文件的 HTTP 端点。Streamlit 不给自定义路由，只能单起一个进程。

为什么转码而不是直接吐原文件
----------------------------
1. 库里 39% 是 HEIC（10,817 条），Chrome / Edge 都不认，直接给链接就是下载
   一个打不开的文件；
2. 原图 5–40 MB，走 Tailscale 看一张要等十几秒；
3. 手机照片带 EXIF 方向，浏览器按 EXIF 显示要看浏览器心情，转码时转正最稳。
长边 3840（4K 屏幕够用，基本等于原图观感），质量 88，单张 1–3 MB。
视频为什么必须转码，而不是直接给原片
------------------------------------
库里 10,424 个 `.mov`（Live 6,825 + 视频 3,599）、110 个 `.lrv`、54 个 `.avi`，
直接吐原文件在 Chrome / Edge 上全是**下载**，不是播放。实测原因不在编码：
iPhone 的 MOV 里面就是 h264 / avc1，浏览器完全能解。卡住的是两处元数据——

1. `ftyp` brand 是 `qt  `（QuickTime），浏览器只认 `isom` / `mp42`；
2. 音轨是 `pcm_s16le` / `lpcm`（未压缩 PCM），MP4 解复用器不认这个 tag。

所以给 `/raw/` 换个 MIME 是赌运气（很可能是 DEMUXER_ERROR 而不是能播）。
`/v/<id>` 走 ffmpeg 重封装成 H.264 + AAC 的 MP4（`+faststart`），确定能播，
顺手把 `.avi` / `.wmv` / `.lrv` 一并救回来，还能缩到 720p 省 Tailscale 带宽。

原始文件另有 `/raw/<id>` 可以下（HEIC 会走下载而不是显示）。

接口
----
    GET /t/<id>     缩略图（thumbs 里的 webp，320px，秒开）
    GET /i/<id>     屏幕大图（按需转 JPEG，缓存在 previews/large/）
    GET /v/<id>     可播放的视频（按需转 MP4，缓存在 previews/video/，支持 Range）
    GET /raw/<id>   原始文件（inline，HEIC / MOV 浏览器会自己转成下载）
    GET /health     探活，返回一行 JSON

只读：只对 index.db 做 SELECT，绝不写库、不动 NAS 文件。

启动（一般由 run_ui_bg.bat 顺带拉起）：
    venv\\Scripts\\python.exe tools\\img_server.py
"""
from __future__ import annotations

import argparse
import io
import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import threading
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
DB = HERE / "index.db"
THUMBS = HERE / "thumbs"
LARGE = HERE / "previews" / "large"
VIDEO = HERE / "previews" / "video"
LOG = HERE / "logs" / "img_server.log"

DEFAULT_PORT = 8502
# 4096 而不是 3840：手机原图多在 4000–4032，卡在 3840 会触发一次纯浪费的重采样
# （实测 4032→3840 要 1.4 秒，只换来 5% 的像素差）。真超过 4096 的（扫描件、
# 全景）才缩，那时重采样是必要的。
DEFAULT_MAX_EDGE = 4096
DEFAULT_QUALITY = 86

# 视频预览长边 1280：卡片点开只是「看清内容」，不是审片。1080p→720p 转码快一倍，
# 传输量减到三分之一；想看原画质随时可以走 /raw/ 下原片。
DEFAULT_VIDEO_EDGE = 1280
DEFAULT_VIDEO_CRF = 23
# 一条 862 秒的 GoPro 1080p 片子在 veryfast 下约 1–2 分钟。给到 30 分钟上限，
# 是为了不误杀「长片 + 慢盘」这种正常但慢的情况，而不是容忍卡死。
VIDEO_TIMEOUT = 1800

# 大图缓存上限：超了按 mtime 删最旧的。一张 1–3 MB，3000 张约 3–9 GB，
# 对本机磁盘不算什么，但也不能无限长。
LARGE_MAX_FILES = 3000
LARGE_KEEP_FILES = 2400

# 视频缓存按条数管：1280 长边 crf23 约 3–5 MB/分钟，400 条约 8–15 GB。
VIDEO_MAX_FILES = 400
VIDEO_KEEP_FILES = 300

# 这个体积以下**同步**转（Live Photo 3.4MB 只要 2 秒，用户转个圈就出来了）。
# 超过它就转后台 + 先回一个「正在转码」页面：GoPro 那条 922MB / 30 分钟的片子
# 要转一分多钟，同步等等于给用户一个白屏，他只会以为又坏了。
ASYNC_BYTES = 80 * 1024 * 1024

_log_lock = threading.Lock()


def log(msg: str) -> None:
    line = f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}"
    try:
        LOG.parent.mkdir(parents=True, exist_ok=True)
        with _log_lock, open(LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:                     # noqa: BLE001  日志失败不能影响服务
        pass
    if sys.stdout:                        # pythonw 下 stdout 是 None
        try:
            print(line, flush=True)
        except Exception:                 # noqa: BLE001
            pass


# ---------------------------------------------------------------- 视频转码
def find_ffmpeg() -> str | None:
    """找 ffmpeg。顺序：MEDIA_FFMPEG 环境变量 → PATH → 项目内 → D:\\Software 下最新的。

    为什么不写死路径：这台机器的 ffmpeg 在 `D:\\Software\\ffmpeg-2025-02-13-git-...`
    这种带日期和 commit 的目录里，升级一次目录名就变，写死等于下次静默失效
    （表现是「视频又变下载了」，但日志里什么都没有）。所以按 glob 找最新的。
    """
    env = os.environ.get("MEDIA_FFMPEG")
    if env and Path(env).exists():
        return env
    w = shutil.which("ffmpeg")
    if w:
        return w
    for c in (HERE / "ffmpeg.exe", HERE / "tools" / "ffmpeg.exe",
              HERE / "bin" / "ffmpeg.exe"):
        if c.exists():
            return str(c)
    try:
        for pat in (r"D:\Software\ffmpeg*\bin\ffmpeg.exe",
                    r"C:\ffmpeg\bin\ffmpeg.exe",
                    r"C:\Program Files\ffmpeg\bin\ffmpeg.exe"):
            hits = sorted(Path(p) for p in Path().glob(pat))
            hits = [h for h in hits if h.exists()]
            if hits:
                return str(hits[-1])              # 目录名带日期，字典序最大即最新
    except Exception:                     # noqa: BLE001  盘不存在等
        pass
    return None


FFMPEG = find_ffmpeg()
FFPROBE = None
if FFMPEG:
    _cand = Path(FFMPEG).with_name("ffprobe.exe" if os.name == "nt" else "ffprobe")
    FFPROBE = str(_cand) if _cand.exists() else shutil.which("ffprobe")

# 浏览器（Chrome/Edge/Firefox）原生能解的编码。命中就不用重编码——
# 直接 `-c:v copy` 换个容器，又快又是原画质。
BROWSER_OK = {"h264", "vp8", "vp9", "av1", "theora"}

# 同时只转两条：ffmpeg 默认吃满所有核，三四个并发会把界面拖到卡死。
_video_sem = threading.Semaphore(2)


def _video_dst(asset_id: int) -> Path:
    return VIDEO / f"{asset_id:08d}.mp4"


def has_video_cache(asset_id: int) -> bool:
    p = _video_dst(asset_id)
    return p.exists() and p.stat().st_size > 0


def _run_ff(args: list[str]) -> tuple[int, str]:
    try:
        r = subprocess.run(args, capture_output=True, timeout=VIDEO_TIMEOUT)
    except subprocess.TimeoutExpired:
        return -1, f"超时（>{VIDEO_TIMEOUT}s）"
    return r.returncode, (r.stderr or b"").decode("utf-8", "replace").strip()[:400]


def _probe_vcodec(p: Path) -> str:
    """本地文件探视频编码。探不到就返回空串（当作「不确定，要重编码」处理）。"""
    if not FFPROBE or not p.exists():
        return ""
    try:
        r = subprocess.run(
            [FFPROBE, "-v", "error", "-select_streams", "v:0",
             "-show_entries", "stream=codec_name", "-of",
             "default=nw=1:nk=1", str(p)],
            capture_output=True, timeout=60)
        return r.stdout.decode("utf-8", "replace").strip().lower()
    except Exception:                     # noqa: BLE001
        return ""


def make_video(asset_id: int, max_edge: int = DEFAULT_VIDEO_EDGE,
               crf: int = DEFAULT_VIDEO_CRF) -> Path:
    """生成（或复用）浏览器能直接播的 MP4。抛异常由调用方转 HTTP 码。

    两级策略——为什么不是「一律重编码」：
    ------
    本库抽样 50 条视频，h264 只占约 34%，其余是 hevc / mpeg4。但**重编码不是
    总能成功**：iPhone 那种 0.1–0.3 秒的极短 HEVC 片段，ffmpeg 的 hevc 解码器
    收尾时会返回 -17（File exists）直接崩，试过 -threads 1 / -err_detect
    ignore_err / -ignore_editlist / -t 限长，全都没用——文件流本身是坏的。

    而 `-c:v copy` 只搬 muxer、不解码，坏流也能过。所以：

      1. 先 `-c:v copy` 换容器（音频转 AAC）。源是 h264 就到此为止：
         0.96 秒出片、零画质损失、原分辨率；
      2. 出来的编码浏览器不认（hevc/mpeg4）→ 再重编码成 h264 并缩到 1280；
      3. 重编码失败（那种坏流）→ **退回第 1 步的 copy 结果**。Chrome/Edge 在
         Windows 上大多能解 HEVC（走系统解码器），至少不会变成下载。

    耗时实测：3 秒 Live MOV 走 copy 约 0.6–1 秒；hevc 重编码 2–3 秒。
    """
    dst = _video_dst(asset_id)
    if dst.exists() and dst.stat().st_size > 0:
        return dst

    if not FFMPEG:
        raise RuntimeError("本机没找到 ffmpeg，视频转不了（装一个或设 MEDIA_FFMPEG）")

    with _lock_for(asset_id):
        if dst.exists() and dst.stat().st_size > 0:    # 等锁期间别人已转好
            return dst

        src = asset_path(asset_id)
        if src is None:
            raise KeyError("素材不在库里")
        if not src.exists():
            raise FileNotFoundError(f"原文件读不到：{src}")

        VIDEO.mkdir(parents=True, exist_ok=True)
        tmp = dst.with_name(dst.name + ".tmp")
        tmp_enc = dst.with_name(dst.name + ".enc.tmp")
        # scale=E:E + decrease = 「缩到 E×E 框内、等比、不放大」；force_divisible_by=2
        # 保证宽高是偶数，否则 libx264（yuv420p）直接报 "width not divisible by 2"。
        vf = (f"scale={max_edge}:{max_edge}:"
              f"force_original_aspect_ratio=decrease:force_divisible_by=2")
        head = [FFMPEG, "-nostdin", "-y", "-v", "error", "-i", str(src),
                # 只留第一条视频 + 可选的第一条音频。iPhone Live 的 .MOV 里还有个
                # mebx 数据轨（Live Photo 元信息），不丢会让 mp4 muxer 直接失败。
                "-map", "0:v:0", "-map", "0:a:0?", "-sn", "-dn"]
        tail = ["-c:a", "aac", "-b:a", "96k",
                # moov 前置：不用下完整个文件就能开播，配 Range 才能拖进度。
                "-movflags", "+faststart",
                "-map_metadata", "-1",          # 顺手去掉 GPS 等元数据
                "-f", "mp4"]

        t0 = time.perf_counter()
        how = "copy"
        # 信号量放锁内：锁保证「同一个 id 只转一次」，信号量保证「全局最多两条
        # 同时在转」。反过来的话，两个请求可能都过了锁检查再各自占一条通道。
        with _video_sem:
            rc1, err1 = _run_ff(head + ["-c:v", "copy"] + tail + [str(tmp)])
            ok1 = rc1 == 0 and tmp.exists() and tmp.stat().st_size > 0
            codec = _probe_vcodec(tmp) if ok1 else ""
            if ok1 and codec in BROWSER_OK:
                pass                                    # 1 级成功，直接可用
            else:
                if ok1:
                    log(f"视频 {asset_id:08d} 源编码 {codec or '未知'}，转 h264")
                tmp_enc.unlink(missing_ok=True)
                rc2, err2 = _run_ff(
                    head + ["-vf", vf,
                            "-c:v", "libx264", "-preset", "veryfast", "-crf", str(crf),
                            # 必须 8bit：10bit HEVC 转出来浏览器仍然不认，等于白转。
                            "-pix_fmt", "yuv420p"] + tail + [str(tmp_enc)])
                if rc2 == 0 and tmp_enc.exists() and tmp_enc.stat().st_size > 0:
                    os.replace(tmp_enc, tmp)
                    how = "encode"
                elif ok1:
                    # 重编码崩了（极短损坏 HEVC 的 -17）→ 保留 copy 结果。
                    # 播不播得出来看浏览器有没有 HEVC 解码器，但绝不变下载。
                    how = "copy-fallback"
                    log(f"[警告] 视频 {asset_id:08d} 重编码失败，改用 copy 结果："
                        f"{err2[:120]}")
                else:
                    tmp.unlink(missing_ok=True)
                    raise RuntimeError(f"ffmpeg 失败（{rc1}）：{err1 or err2}")
        tmp_enc.unlink(missing_ok=True)
        os.replace(tmp, dst)                          # 原子替换，别让半个文件被读到
        log(f"视频 {asset_id:08d} {src.suffix} {how} "
            f"{dst.stat().st_size // 1024}KB {time.perf_counter() - t0:.2f}s")
    return dst


def prune_video() -> None:
    """缓存太多就按 mtime 删最旧的。跟 prune_large 同款，只在生成新片后偶尔调。"""
    try:
        files = list(VIDEO.glob("*.mp4"))
        if len(files) <= VIDEO_MAX_FILES:
            return
        files.sort(key=lambda p: p.stat().st_mtime)
        for p in files[: len(files) - VIDEO_KEEP_FILES]:
            try:
                p.unlink()
            except OSError:
                pass
        log(f"清理视频缓存：剩 {VIDEO_KEEP_FILES} 条")
    except Exception:                     # noqa: BLE001
        pass


# ---- 后台转码：长片不能同步等（见 ASYNC_BYTES）
_inflight: dict[int, float] = {}          # id -> 开始时间
_failures: dict[int, str] = {}            # id -> 上次失败原因
_inflight_lock = threading.Lock()


def start_video_job(asset_id: int) -> bool:
    """起一个后台转码线程。已在转就返回 False（不重复起）。"""
    with _inflight_lock:
        if asset_id in _inflight:
            return False
        _inflight[asset_id] = time.time()
    def run():
        try:
            make_video(asset_id)
            with _inflight_lock:
                _failures.pop(asset_id, None)
        except Exception as e:            # noqa: BLE001
            with _inflight_lock:
                _failures[asset_id] = str(e)
            log(f"[错误] 后台转码 {asset_id:08d} 失败：{e}")
        finally:
            with _inflight_lock:
                _inflight.pop(asset_id, None)
    threading.Thread(target=run, name=f"video-{asset_id}", daemon=True).start()
    return True


def video_waiting_page(asset_id: int, name: str, nbytes: int) -> str:
    """转码中的等待页。自动刷新，转完自动变成播放器。

    为什么用 meta refresh 而不是 JS 轮询：这是一个由浏览器直接打开的裸页面，
    没有前端框架可用；meta refresh 三行代码、任何浏览器都认、不需要额外接口。
    """
    import html as _h
    mb = (nbytes or 0) / 1024 / 1024
    size = f"{mb:.0f} MB" if mb >= 1 else f"{max(1, int(mb * 1024))} KB"
    return f"""<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta http-equiv="refresh" content="3">
<title>正在转码 · {_h.escape(name)}</title>
<style>
  html,body{{margin:0;height:100%;background:#faf9f6;color:#2c2c2a;
    font:15px/1.7 system-ui,-apple-system,"Segoe UI",sans-serif}}
  .w{{max-width:520px;margin:0 auto;padding:16vh 24px 0}}
  h1{{font-size:18px;font-weight:500;margin:0 0 12px}}
  p{{margin:6px 0;color:#5f5e5a;font-size:14px}}
  .bar{{height:3px;background:#e6e4dd;border-radius:2px;overflow:hidden;margin:22px 0}}
  .bar i{{display:block;height:100%;width:38%;background:#1d9e75;border-radius:2px;
    animation:s 1.6s ease-in-out infinite}}
  @keyframes s{{0%{{margin-left:-38%}}100%{{margin-left:100%}}}}
  a{{color:#185fa5}}
</style></head><body><div class="w">
<h1>正在转码这段视频</h1>
<p>{_h.escape(name)}　{size}</p>
<p>手机 MOV 的音轨是未压缩 PCM，浏览器播不了，必须先转成 H.264 + AAC 的 MP4。
第一次打开长片要等一两分钟，转完会缓存，下次点开是秒开。</p>
<div class="bar"><i></i></div>
<p>本页每 3 秒自动刷新，转好会直接开始播。</p>
<p>急着看的话，可以<a href="/raw/{asset_id}">下载原始文件</a>。</p>
</div></body></html>"""


# ---------------------------------------------------------------- 图片转码
try:
    from PIL import Image, ImageCms, ImageOps
except Exception as e:                    # pragma: no cover
    raise SystemExit(f"缺少 Pillow：{e}")

try:
    # 不 register 的话所有 HEIC 都会 UnidentifiedImageError，
    # 而 HEIC 占全库 39%，等于大图服务对近几年照片全废。
    from pillow_heif import register_heif_opener
    register_heif_opener()
except Exception as e:                    # pragma: no cover
    log(f"[警告] pillow-heif 没装上，HEIC 会打不开：{e}")

_lock_guard = threading.Lock()
_locks: dict[int, threading.Lock] = {}


def _lock_for(asset_id: int) -> threading.Lock:
    """同一张图被两个标签页同时点开时，只转一次。"""
    with _lock_guard:
        lk = _locks.get(asset_id)
        if lk is None:
            lk = _locks[asset_id] = threading.Lock()
        return lk


def query(sql: str, args: tuple = ()):
    con = sqlite3.connect(DB, timeout=30)
    con.execute("PRAGMA busy_timeout=30000")
    try:
        return con.execute(sql, args).fetchone()
    finally:
        con.close()


def asset_path(asset_id: int) -> Path | None:
    row = query("SELECT full_path FROM assets WHERE id=?", (asset_id,))
    return Path(row[0]) if row and row[0] else None


def thumb_file(asset_id: int) -> Path | None:
    s = f"{asset_id:08d}"
    p = THUMBS / s[-2:] / f"{s}.webp"
    return p if p.exists() else None


def _icc_bytes(im) -> bytes | None:
    """把原图的 ICC 原样塞回 JPEG，**不做** P3→sRGB 转换。

    为什么不做转换：profileToProfile 在 4032×3024 上要 0.6–1 秒（比 JPEG 编码
    还贵），而这台机器上 iPhone 的 HEIC 几乎全是 Display P3——每张都要付这笔钱。
    直接保留 ICC 有两个好处：零耗时，而且没有二次采样，颜色是原样。
    浏览器（Chrome / Edge / Safari / Firefox）都认 JPEG 里的 ICC，
    显示出来的颜色是对的。
    """
    icc = im.info.get("icc_profile")
    if not icc or len(icc) > 2_000_000:
        return None
    return icc


def make_large(asset_id: int, max_edge: int, quality: int) -> Path:
    """生成（或复用）屏幕大图。抛 FileNotFoundError / OSError 由调用方转 HTTP 码。

    耗时构成（实测 12MP 手机原图，HEIC 1.7MB）：
        解码 0.1s ｜ 方向 0.7s（orientation≠1 时）｜ 缩放 0–1.5s ｜ JPEG 编码 0.7s
    所以三个地方必须省：
      1. orientation==1 时**不调** exif_transpose——它是一次整图拷贝，占 0.7 秒；
      2. JPEG 先 draft() 让 libjpeg 解码时就降采样，比解全图再缩快 3–5 倍；
         这个库里 15,152 张 JPG 全能吃到；
      3. 尺寸没超出上限就**不缩**（4032 缩到 3840 毫无意义，纯烧 1.4 秒）。
    """
    dst = LARGE / f"{asset_id:08d}.jpg"
    if dst.exists() and dst.stat().st_size > 0:
        return dst

    with _lock_for(asset_id):
        if dst.exists() and dst.stat().st_size > 0:    # 等锁期间别人已转好
            return dst

        src = asset_path(asset_id)
        if src is None:
            raise KeyError("素材不在库里")
        if not src.exists():
            raise FileNotFoundError(f"原文件读不到：{src}")

        t0 = time.perf_counter()
        im = Image.open(src)
        # draft 只对 JPEG 有效（HEIC/Live 无效，但也不会报错）。要在 load 之前调，
        # 它告诉解码器「我只要 edge 这么大的」，libjpeg 会按 1/2、1/4、1/8 出图。
        try:
            im.draft("RGB", (max_edge, max_edge))
        except Exception:                 # noqa: BLE001
            pass

        orientation = 1
        try:
            orientation = int(im.getexif().get(0x0112, 1) or 1)
        except Exception:                 # noqa: BLE001
            pass
        if orientation not in (1,):
            im = ImageOps.exif_transpose(im)          # 手机竖拍的 90° 转正

        if im.mode in ("RGBA", "LA", "P"):
            # 透明底铺白：JPEG 不支持 alpha，直接 convert 会变黑
            bg = Image.new("RGB", im.size, (255, 255, 255))
            im = im.convert("RGBA")
            bg.paste(im, mask=im.split()[-1])
            im = bg
        elif im.mode != "RGB":
            im = im.convert("RGB")

        icc = _icc_bytes(im)

        if max(im.size) > max_edge:
            im.thumbnail((max_edge, max_edge), Image.BICUBIC)

        LARGE.mkdir(parents=True, exist_ok=True)
        tmp = dst.with_name(dst.name + ".tmp")
        im.save(tmp, "JPEG", quality=quality, progressive=True, icc_profile=icc)
        os.replace(tmp, dst)                          # 原子替换，别让半个文件被读到
        log(f"大图 {asset_id:08d} {im.size[0]}x{im.size[1]} "
            f"{dst.stat().st_size // 1024}KB {time.perf_counter() - t0:.2f}s")
    return dst


def prune_large() -> None:
    """缓存太多就把最旧的删掉。只在生成新图后偶尔调用，不占请求路径。"""
    try:
        files = list(LARGE.glob("*.jpg"))
        if len(files) <= LARGE_MAX_FILES:
            return
        files.sort(key=lambda p: p.stat().st_mtime)
        for p in files[: len(files) - LARGE_KEEP_FILES]:
            try:
                p.unlink()
            except OSError:
                pass
        log(f"清理大图缓存：剩 {LARGE_KEEP_FILES} 张")
    except Exception:                     # noqa: BLE001
        pass


def guess_type(p: Path) -> str:
    ext = p.suffix.lower()
    return {
        ".webp": "image/webp", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
        ".png": "image/png", ".gif": "image/gif", ".bmp": "image/bmp",
        ".heic": "image/heic", ".heif": "image/heif",
        ".mp4": "video/mp4", ".mov": "video/quicktime", ".m4v": "video/x-m4v",
        ".dng": "image/x-adobe-dng", ".raw": "image/x-raw",
        ".tif": "image/tiff", ".tiff": "image/tiff",
    }.get(ext, "application/octet-stream")


# ---------------------------------------------------------------- HTTP
class Handler(BaseHTTPRequestHandler):
    server_version = "MediaLargeImg/1.0"
    protocol_version = "HTTP/1.1"         # 支持 keep-alive，60 张图少建 60 次连接

    # 参数由 main() 注入到类属性上
    max_edge = DEFAULT_MAX_EDGE
    quality = DEFAULT_QUALITY
    video_edge = DEFAULT_VIDEO_EDGE
    video_crf = DEFAULT_VIDEO_CRF

    def log_message(self, fmt, *args):    # noqa: A003  别往 stderr 刷每一条请求
        pass

    # ---- 工具
    def _send_bytes(self, data: bytes, ctype: str, status=HTTPStatus.OK,
                    extra: dict | None = None,
                    cache: str = "public, max-age=604800"):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", cache)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("X-Content-Type-Options", "nosniff")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def _send_file(self, p: Path, ctype: str | None = None, download: bool = False):
        try:
            stt = p.stat()
        except OSError:
            return self._err(HTTPStatus.NOT_FOUND, "文件读不到")
        total = stt.st_size
        etag = f'"{stt.st_mtime_ns:x}-{stt.st_size:x}"'
        ctype = ctype or guess_type(p)
        # Range 必须支持：HTML5 <video> 拖进度条、以及 Safari 首次播放都会发
        # `Range: bytes=0-1` 探路。以前这里写 Accept-Ranges: none，等于告诉浏览器
        # 「这文件不能跳」，长片只能从头下完才能拖。
        rng = self.headers.get("Range")
        if self.headers.get("If-None-Match") == etag and not rng:
            self.send_response(HTTPStatus.NOT_MODIFIED)
            self.send_header("ETag", etag)
            self.send_header("Cache-Control", "public, max-age=604800")
            self.end_headers()
            return

        start, end = 0, total - 1
        partial = False
        if rng and rng.startswith("bytes=") and total > 0:
            spec = rng[6:].split(",", 1)[0].strip()
            a, _, b = spec.partition("-")
            try:
                if a:
                    start = int(a)
                    end = int(b) if b else total - 1
                elif b:                            # bytes=-500 取末尾 500 字节
                    start = max(0, total - int(b))
                    end = total - 1
                else:
                    start = 0
            except ValueError:
                start, end = 0, total - 1
            if start >= total or start > end:
                self.send_response(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
                self.send_header("Content-Range", f"bytes */{total}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            end = min(end, total - 1)
            partial = True

        length = end - start + 1 if partial else total
        self.send_response(HTTPStatus.PARTIAL_CONTENT if partial else HTTPStatus.OK)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(length))
        self.send_header("Cache-Control", "public, max-age=604800")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("ETag", etag)
        if partial:
            self.send_header("Content-Range", f"bytes {start}-{end}/{total}")
        if download:
            self.send_header("Content-Disposition", f'inline; filename="{p.name}"')
        self.end_headers()
        if self.command == "HEAD":
            return
        try:
            with open(p, "rb") as f:
                if start:
                    f.seek(start)
                left = length
                while left > 0:
                    chunk = f.read(min(256 * 1024, left))
                    if not chunk:
                        break                     # 文件被截短，别死循环
                    self.wfile.write(chunk)
                    left -= len(chunk)
        except (BrokenPipeError, ConnectionResetError):
            pass                          # 用户中途关新标签页，正常现象

    def _err(self, status, msg: str):
        self._send_bytes(msg.encode("utf-8"), "text/plain; charset=utf-8", status)

    def _asset_id(self) -> int | None:
        """/x/<id> 里的 id 必须是纯数字，杜绝 ../ 之类的路径花样。"""
        raw = self.path.split("?", 1)[0].rstrip("/").rsplit("/", 1)[-1]
        if not raw.isdigit() or len(raw) > 9:
            return None
        return int(raw)

    # ---- 路由
    def do_HEAD(self):                    # noqa: N802
        self.do_GET()

    def do_GET(self):                     # noqa: N802
        path = self.path.split("?", 1)[0]
        try:
            if path == "/health":
                return self._send_bytes(
                    json.dumps({"ok": True, "large": LARGE.exists(),
                                "video": VIDEO.exists(),
                                "ffmpeg": bool(FFMPEG),
                                "pid": os.getpid()}).encode(),
                    "application/json")
            if path.startswith("/t/"):
                aid = self._asset_id()
                if aid is None:
                    return self._err(HTTPStatus.BAD_REQUEST, "id 不合法")
                p = thumb_file(aid)
                if not p:
                    return self._err(HTTPStatus.NOT_FOUND, "没有缩略图")
                return self._send_file(p, "image/webp")
            if path.startswith("/i/"):
                aid = self._asset_id()
                if aid is None:
                    return self._err(HTTPStatus.BAD_REQUEST, "id 不合法")
                try:
                    p = make_large(aid, self.max_edge, self.quality)
                except KeyError:
                    return self._err(HTTPStatus.NOT_FOUND, "素材不在库里")
                except FileNotFoundError as e:
                    return self._err(HTTPStatus.NOT_FOUND, f"原文件读不到：{e}")
                except Exception as e:    # noqa: BLE001  解码失败等
                    log(f"[错误] 转码 {aid:08d} 失败：{e!r}")
                    return self._err(HTTPStatus.INTERNAL_SERVER_ERROR,
                                     f"转码失败：{e}")
                if not hasattr(self, "_pruned"):
                    self._pruned = True
                    threading.Thread(target=prune_large, daemon=True).start()
                return self._send_file(p, "image/jpeg")
            if path.startswith("/v/"):
                aid = self._asset_id()
                if aid is None:
                    return self._err(HTTPStatus.BAD_REQUEST, "id 不合法")
                if has_video_cache(aid):
                    if not getattr(self, "_vpruned", False):
                        self._vpruned = True
                        threading.Thread(target=prune_video, daemon=True).start()
                    return self._send_file(_video_dst(aid), "video/mp4")
                row = query("SELECT full_path, bytes FROM assets WHERE id=?", (aid,))
                if not row:
                    return self._err(HTTPStatus.NOT_FOUND, "素材不在库里")
                src, nbytes = row[0], (row[1] or 0)
                if not src or not Path(src).exists():
                    return self._err(HTTPStatus.NOT_FOUND, "原文件读不到")
                fail = _failures.get(aid)
                if fail:
                    return self._err(HTTPStatus.INTERNAL_SERVER_ERROR,
                                     f"视频转码失败：{fail}")
                if nbytes <= ASYNC_BYTES:
                    try:
                        p = make_video(aid, self.video_edge, self.video_crf)
                    except Exception as e:    # noqa: BLE001
                        log(f"[错误] 视频转码 {aid:08d} 失败：{e}")
                        return self._err(HTTPStatus.INTERNAL_SERVER_ERROR,
                                         f"视频转码失败：{e}")
                    if not getattr(self, "_vpruned", False):
                        self._vpruned = True
                        threading.Thread(target=prune_video, daemon=True).start()
                    return self._send_file(p, "video/mp4")
                # 长片：先回等待页，后台慢慢转，页面每 3 秒回来看一次
                start_video_job(aid)
                pg = video_waiting_page(aid, Path(src).name, nbytes)
                return self._send_bytes(pg.encode("utf-8"),
                                        "text/html; charset=utf-8",
                                        cache="no-store")
            if path.startswith("/raw/"):
                aid = self._asset_id()
                if aid is None:
                    return self._err(HTTPStatus.BAD_REQUEST, "id 不合法")
                p = asset_path(aid)
                if p is None:
                    return self._err(HTTPStatus.NOT_FOUND, "素材不在库里")
                if not p.exists():
                    return self._err(HTTPStatus.NOT_FOUND, "原文件读不到")
                return self._send_file(p, download=True)
            return self._err(HTTPStatus.NOT_FOUND, "未知路径")
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:            # noqa: BLE001
            log(f"[错误] {self.path}：{e!r}")
            try:
                self._err(HTTPStatus.INTERNAL_SERVER_ERROR, str(e))
            except Exception:             # noqa: BLE001
                pass


def serve_in_thread(port: int = DEFAULT_PORT, host: str = "0.0.0.0",
                    max_edge: int = DEFAULT_MAX_EDGE,
                    quality: int = DEFAULT_QUALITY,
                    video_edge: int = DEFAULT_VIDEO_EDGE,
                    video_crf: int = DEFAULT_VIDEO_CRF):
    """在**当前进程**里起一个后台线程跑大图服务，返回 server 对象。

    为什么不让界面另起一个进程：这个项目里 Popen 起的子进程会被按进程树
    回收（见 README.local.md「长任务必须靠计划任务脱离会话」）。把服务放进
    界面进程里，界面在它就活着，界面停它就停，不用多一个计划任务、
    也不会出现「界面起来了但点图打不开」的半死状态。

    界面侧用 st.cache_resource 包一层，保证一个进程只起一个。
    """
    Handler.max_edge = max_edge
    Handler.quality = quality
    Handler.video_edge = video_edge
    Handler.video_crf = video_crf
    try:
        srv = ThreadingHTTPServer((host, port), Handler)
    except OSError as e:
        log(f"[警告] 大图服务没法监听 {host}:{port}（可能已被占用）：{e}")
        return None
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, name="img-server", daemon=True).start()
    log(f"大图服务已在本进程内启动：{host}:{port}  长边 {max_edge} q{quality}")
    return srv


def main() -> int:
    ap = argparse.ArgumentParser(description="NAS 原图大图服务（只读）")
    ap.add_argument("--port", type=int, default=int(os.environ.get("MEDIA_IMG_PORT", DEFAULT_PORT)))
    ap.add_argument("--host", default="0.0.0.0")
    ap.add_argument("--max-edge", type=int, default=DEFAULT_MAX_EDGE)
    ap.add_argument("--quality", type=int, default=DEFAULT_QUALITY)
    ap.add_argument("--video-edge", type=int, default=DEFAULT_VIDEO_EDGE)
    ap.add_argument("--video-crf", type=int, default=DEFAULT_VIDEO_CRF)
    a = ap.parse_args()

    if not DB.exists():
        raise SystemExit(f"找不到索引库：{DB}")

    Handler.max_edge = a.max_edge
    Handler.quality = a.quality
    Handler.video_edge = a.video_edge
    Handler.video_crf = a.video_crf

    # 端口已被占（重复启动）时，先探一下是不是自己人：health 通了就直接退出，
    # 别让计划任务因为「地址已占用」报错。
    probe = socket.socket()
    probe.settimeout(0.4)
    try:
        if probe.connect_ex(("127.0.0.1", a.port)) == 0:
            log(f"端口 {a.port} 已在监听，视为已有实例在跑，本进程退出")
            return 0
    finally:
        probe.close()

    srv = ThreadingHTTPServer((a.host, a.port), Handler)
    srv.daemon_threads = True
    log(f"大图服务启动：http://{a.host}:{a.port}/  长边 {a.max_edge} q{a.quality} "
        f"视频 {a.video_edge}/crf{a.video_crf} ffmpeg={FFMPEG or '未找到'} "
        f"缓存 {LARGE} {VIDEO}")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        log("收到 Ctrl-C，退出")
    finally:
        srv.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())

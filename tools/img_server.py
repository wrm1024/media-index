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
原始文件另有 `/raw/<id>` 可以下（HEIC 会走下载而不是显示）。

接口
----
    GET /t/<id>     缩略图（thumbs 里的 webp，320px，秒开）
    GET /i/<id>     屏幕大图（按需转 JPEG，缓存在 previews/large/）
    GET /raw/<id>   原始文件（inline，HEIC 浏览器会自己转成下载）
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
import socket
import sqlite3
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
LOG = HERE / "logs" / "img_server.log"

DEFAULT_PORT = 8502
# 4096 而不是 3840：手机原图多在 4000–4032，卡在 3840 会触发一次纯浪费的重采样
# （实测 4032→3840 要 1.4 秒，只换来 5% 的像素差）。真超过 4096 的（扫描件、
# 全景）才缩，那时重采样是必要的。
DEFAULT_MAX_EDGE = 4096
DEFAULT_QUALITY = 86

# 大图缓存上限：超了按 mtime 删最旧的。一张 1–3 MB，3000 张约 3–9 GB，
# 对本机磁盘不算什么，但也不能无限长。
LARGE_MAX_FILES = 3000
LARGE_KEEP_FILES = 2400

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

    def log_message(self, fmt, *args):    # noqa: A003  别往 stderr 刷每一条请求
        pass

    # ---- 工具
    def _send_bytes(self, data: bytes, ctype: str, status=HTTPStatus.OK,
                    extra: dict | None = None):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "public, max-age=604800")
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
        etag = f'"{stt.st_mtime_ns:x}-{stt.st_size:x}"'
        if self.headers.get("If-None-Match") == etag:
            self.send_response(HTTPStatus.NOT_MODIFIED)
            self.send_header("ETag", etag)
            self.send_header("Cache-Control", "public, max-age=604800")
            self.end_headers()
            return
        ctype = ctype or guess_type(p)
        extra = {"ETag": etag}
        if download:
            extra["Content-Disposition"] = f'inline; filename="{p.name}"'
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(stt.st_size))
        self.send_header("Cache-Control", "public, max-age=604800")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Accept-Ranges", "none")
        for k, v in extra.items():
            self.send_header(k, v)
        self.end_headers()
        if self.command == "HEAD":
            return
        try:
            with open(p, "rb") as f:
                while chunk := f.read(256 * 1024):
                    self.wfile.write(chunk)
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
                    quality: int = DEFAULT_QUALITY):
    """在**当前进程**里起一个后台线程跑大图服务，返回 server 对象。

    为什么不让界面另起一个进程：这个项目里 Popen 起的子进程会被按进程树
    回收（见 README.local.md「长任务必须靠计划任务脱离会话」）。把服务放进
    界面进程里，界面在它就活着，界面停它就停，不用多一个计划任务、
    也不会出现「界面起来了但点图打不开」的半死状态。

    界面侧用 st.cache_resource 包一层，保证一个进程只起一个。
    """
    Handler.max_edge = max_edge
    Handler.quality = quality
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
    a = ap.parse_args()

    if not DB.exists():
        raise SystemExit(f"找不到索引库：{DB}")

    Handler.max_edge = a.max_edge
    Handler.quality = a.quality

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
        f"缓存 {LARGE}")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        log("收到 Ctrl-C，退出")
    finally:
        srv.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())

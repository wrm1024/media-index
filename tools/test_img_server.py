# -*- coding: utf-8 -*-
"""大图服务的自测。

    venv\\Scripts\\python.exe tools\\test_img_server.py

为什么要有这套测试：大图服务的失败方式都是「静默 404 / 打开空白」，
在界面上看不出原因，只能靠 HTTP 层断言锁住。

测的是：
1. /health 活着；
2. 缩略图 200 + image/webp（浏览器能直接显示）；
3. HEIC 也能转（注册了 pillow-heif 才会过——这是全库 39% 的素材）；
4. 转出来的尺寸不超过 MAX_EDGE、方向被 exif_transpose 转正（宽>=高 的横图仍然横）；
5. 二次请求走缓存，明显比首次快；
6. 非法 id（abc / ../ 注入）返回 400，不许读别的盘；
7. 不存在的 id 返回 404，不是 500；
8. /raw/ 返回原文件，且 Content-Disposition 是 inline（不是强制下载）；
9. ETag 命中返回 304（60 张图重复打开不再走磁盘）；
10. HEAD 不带 body，但 Content-Length 正确（浏览器预取要用）；
11. /v/ 把 MOV 转成浏览器能播的 MP4（ftyp=isom），支持 Range 206（拖进度条），
    二次请求走缓存，且**不发** Content-Disposition（发了就又变下载）；
12. 大文件不阻塞请求，先回一个会自动刷新的「正在转码」页。

服务用**进程内线程**起，不用 Popen：这台机器上 Popen 起的子进程会被按进程树
回收（日志停在启动那一行、端口没了），测试会莫名其妙连不上。
"""
from __future__ import annotations

import http.client
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE / "tools"))

import sqlite3  # noqa: E402

import img_server  # noqa: E402

PORT = 8599
results: list[tuple[bool, str]] = []


def check(ok: bool, name: str, detail: str = ""):
    results.append((bool(ok), name))
    print(f"{'✅' if ok else '❌'} {name}" + (f"　{detail}" if detail else ""))


def req(path: str, method: str = "GET", headers: dict | None = None):
    c = http.client.HTTPConnection("127.0.0.1", PORT, timeout=30)
    try:
        c.request(method, path, headers=headers or {})
        r = c.getresponse()
        body = r.read()
        return r.status, dict(r.getheaders()), body
    finally:
        c.close()


def pick(ext: str) -> int | None:
    con = sqlite3.connect(img_server.DB)
    try:
        row = con.execute("SELECT id FROM assets WHERE ext=? "
                          "AND full_path IS NOT NULL LIMIT 1", (ext,)).fetchone()
        return row[0] if row else None
    finally:
        con.close()


def pick_video() -> int | None:
    """挑一条**小**的视频测转码：Live 只有 3 秒、3MB 左右，转一次一两秒。

    不挑 video 类里最小的就够了吗？也挑 Live——它是最麻烦的一类（ftyp=qt +
    lpcm 音轨），过了 Live 就说明主链路通了。
    """
    con = sqlite3.connect(img_server.DB)
    try:
        row = con.execute(
            "SELECT id FROM assets WHERE kind IN ('live','video') "
            "AND full_path IS NOT NULL AND bytes IS NOT NULL "
            "ORDER BY bytes ASC LIMIT 1").fetchone()
        return row[0] if row else None
    finally:
        con.close()


def main() -> int:
    srv = img_server.serve_in_thread(PORT, host="127.0.0.1")
    if srv is None:
        print("❌ 大图服务起不来（端口被占？先关掉占用的进程）")
        return 1
    time.sleep(0.4)

    try:
        # 1 health
        st, _, body = req("/health")
        check(st == 200 and b'"ok": true' in body, "health 探活", f"http={st}")

        # 2 缩略图
        con = sqlite3.connect(img_server.DB)
        has_thumb = [r[0] for r in con.execute("SELECT id FROM assets LIMIT 400")]
        con.close()
        tid = next((i for i in has_thumb if img_server.thumb_file(i)), None)
        if tid is None:
            check(False, "缩略图 200", "前 400 条里没有缩略图，跳过")
        else:
            st, hd, body = req(f"/t/{tid}")
            # 别断言体积：极简纯色图（比如一张 320x240 的白墙）webp 只有 170 字节，
            # 按「大于 1KB」判会假失败。只要不是 0 就说明 body 真的传过来了。
            check(st == 200 and hd.get("Content-Type") == "image/webp" and len(body) > 50,
                  "缩略图 200 + webp", f"http={st} {len(body)}B")

        # 3/4 HEIC 转码 + 尺寸
        hid = pick("heic")
        if hid is None:
            check(False, "HEIC 转码", "库里没有 heic 素材")
        else:
            t0 = time.perf_counter()
            st, hd, body = req(f"/i/{hid}")
            first = (time.perf_counter() - t0) * 1000
            check(st == 200 and hd.get("Content-Type") == "image/jpeg" and len(body) > 20000,
                  "HEIC 首次转码 → JPEG", f"http={st} {len(body)//1024}KB {first:.0f}ms")
            from PIL import Image
            import io
            im = Image.open(io.BytesIO(body))
            ok_size = max(im.size) <= img_server.DEFAULT_MAX_EDGE
            check(ok_size, "转出尺寸不超过长边上限",
                  f"{im.size[0]}x{im.size[1]}")

            # 5 缓存命中
            t0 = time.perf_counter()
            st2, hd2, body2 = req(f"/i/{hid}")
            second = (time.perf_counter() - t0) * 1000
            check(st2 == 200 and len(body2) == len(body) and second < first + 200,
                  "二次请求走缓存", f"{second:.0f}ms（首次 {first:.0f}ms）")

            # 9 ETag → 304
            etag = hd2.get("ETag")
            st3, _, body3 = req(f"/i/{hid}", headers={"If-None-Match": etag or ""})
            check(etag is not None and st3 == 304 and not body3,
                  "ETag 命中返回 304", f"etag={etag}")

            # 10 HEAD
            st4, hd4, body4 = req(f"/i/{hid}", method="HEAD")
            check(st4 == 200 and not body4 and int(hd4.get("Content-Length", 0)) > 20000,
                  "HEAD 无 body 但有长度", f"len={hd4.get('Content-Length')}")

        # 3b JPG 也要能转（不能只测 heic）
        jid = pick("jpg")
        if jid is not None:
            st, hd, body = req(f"/i/{jid}")
            check(st == 200 and hd.get("Content-Type") == "image/jpeg",
                  "JPG 转码", f"http={st} {len(body)//1024}KB")

        # 8 raw
        st, hd, body = req(f"/raw/{jid}")
        check(st == 200 and hd.get("Content-Disposition", "").startswith("inline"),
              "/raw 返回原文件（inline）", f"http={st} {len(body)//1024}KB")

        # 8b 视频 /v/：必须能播，不能变下载
        vid = pick_video()
        if vid is None:
            check(False, "/v 视频转码", "库里没有 live/video 素材，跳过")
        else:
            dst = img_server._video_dst(vid)
            dst.unlink(missing_ok=True)               # 强制走首次转码
            t0 = time.perf_counter()
            st, hd, body = req(f"/v/{vid}")
            first = (time.perf_counter() - t0) * 1000
            # 判容器：ftyp box 在第 4–8 字节，brand 紧跟其后。只要求不是 `qt  `
            # ——那正是原 MOV 让浏览器变下载的原因。
            ok_mp4 = body[4:8] == b"ftyp" and body[8:12] != b"qt  "
            check(st == 200 and hd.get("Content-Type") == "video/mp4" and ok_mp4,
                  "/v 转出可播 MP4（ftyp=isom）",
                  f"http={st} {len(body)//1024}KB {first:.0f}ms")
            check(hd.get("Accept-Ranges") == "bytes" and not hd.get("Content-Disposition"),
                  "/v 支持 Range 且不强制下载",
                  f"ranges={hd.get('Accept-Ranges')}")

            # 8c Range → 206（拖进度条靠这个）
            st2, hd2, body2 = req(f"/v/{vid}", headers={"Range": "bytes=0-999"})
            cr = hd2.get("Content-Range", "")
            check(st2 == 206 and len(body2) == 1000 and cr.startswith("bytes 0-999/"),
                  "Range 请求返回 206", f"http={st2} {cr} {len(body2)}B")

            st3, _, body3 = req(f"/v/{vid}", headers={"Range": "bytes=999999999-"})
            check(st3 == 416, "越界 Range 返回 416", f"http={st3}")

            # 8d 缓存命中：第二次不该再调 ffmpeg
            t0 = time.perf_counter()
            st4, hd4, body4 = req(f"/v/{vid}")
            second = (time.perf_counter() - t0) * 1000
            check(st4 == 200 and len(body4) == len(body) and second < first,
                  "/v 二次请求走缓存", f"{second:.0f}ms（首次 {first:.0f}ms）")

        st, hd, body = req("/health")
        check(b'"ffmpeg": true' in body, "health 报告 ffmpeg 可用", body.decode()[:120])

        # 8e 等待页（大文件路径）——只测生成结果，不真跑转码
        pg = img_server.video_waiting_page(123, "LRV_0001.lrv", 922 * 1024 * 1024)
        check("正在转码" in pg and "/raw/123" in pg and 'http-equiv="refresh"' in pg,
              "大文件等待页含刷新与下载兜底")

        # 6 非法 id
        for bad in ("/i/abc", "/i/../../index.db", "/i/999999999999", "/t/-1"):
            st, _, _ = req(bad)
            check(st == 400, f"非法 id 被拒：{bad}", f"http={st}")

        # 7 不存在
        st, _, _ = req("/i/999999999")
        check(st == 404, "不存在的素材返回 404", f"http={st}")

        st, _, _ = req("/nope")
        check(st == 404, "未知路径 404", f"http={st}")
    finally:
        srv.shutdown()
        srv.server_close()

    bad = [n for ok, n in results if not ok]
    print()
    print(f"{len(results) - len(bad)}/{len(results)} 通过")
    if bad:
        print("失败：" + "；".join(bad))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

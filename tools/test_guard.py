"""守护逻辑的分支测试：不动真库，用 monkeypatch 造假数据。

要验的是四条分支：
1. 人脸检测还在跑 → 什么都不做
2. 人脸检测进程没了但还有待检 → 自动重启
3. 检测完成、没聚类 → 启动聚类；聚类完成 → 启动描述
4. 全部完成 → 写 DONE 标记，之后直接返回

这些分支在真实环境里要等几小时才轮得到，不测就是"看着能跑"而已。
"""
from __future__ import annotations

import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE / "tools"))

import pipeline_guard as g  # noqa: E402

ok = True


def check(label, got, want):
    global ok
    hit = got == want
    ok &= hit
    print(f"  {'✓' if hit else '✗'} {label}：{got!r}"
          + ("" if hit else f"（期望 {want!r}）"))


def scenario(name, info, state=None, expect_start=None, expect_done=False):
    """跑一次 guard_once，拦截 start_stage 和写库。"""
    print(f"\n【{name}】")
    started = []
    g.inspect = lambda: dict(info)
    g.start_stage = lambda s: (started.append(s), True)[1]
    g.load_state = lambda: dict(state or {})
    g.save_state = lambda st: None
    real_done = g.DONE_MARK
    tmp_done = HERE / "logs" / "_test_done.txt"
    if tmp_done.exists():
        tmp_done.unlink()
    g.DONE_MARK = tmp_done
    try:
        rc = g.guard_once()
    finally:
        g.DONE_MARK = real_done
        if tmp_done.exists():
            tmp_done.unlink()
    if expect_start is None:
        check("不启动任何阶段", started, [])
    else:
        check(f"启动 {expect_start}", started, [expect_start])
    check("写 DONE 标记", rc == 1, expect_done)
    return started


BASE = {"faces_running": False, "cluster_running": False,
        "caption_running": False, "faces_emb": 7600, "captions": 20}

# 1) 检测在跑
scenario("人脸检测进行中",
         {**BASE, "pending_faces": 21000, "unclustered": 6500,
          "pending_captions": 32061, "faces_running": True},
         expect_start=None)

# 2) 进程没了但还有待检 → 重启
scenario("检测进程消失，有待检",
         {**BASE, "pending_faces": 21000, "unclustered": 6500,
          "pending_captions": 32061},
         expect_start="faces")

# 3) 检测完成，没聚类 → 启动聚类
scenario("检测完成，未聚类",
         {**BASE, "pending_faces": 0, "unclustered": 6500,
          "pending_captions": 32061},
         expect_start="cluster")

# 3b) 聚类在跑
scenario("聚类进行中",
         {**BASE, "pending_faces": 0, "unclustered": 6500,
          "pending_captions": 32061, "cluster_running": True},
         expect_start=None)

# 3c) 聚类跑完（unclustered=0）→ 必须能进到阶段三，不能死循环重启聚类
#     这是修掉的那个 bug：以前靠 cluster_done 标记，没人写就永远卡在阶段二
scenario("聚类已完成 → 进阶段三",
         {**BASE, "pending_faces": 0, "unclustered": 0,
          "pending_captions": 32061},
         expect_start="caption")

# 3d) 聚类连续失败 5 次 → 放弃，不再无限重启
scenario("聚类连续失败 5 次 → 放弃",
         {**BASE, "pending_faces": 0, "unclustered": 6500,
          "pending_captions": 32061},
         state={"cluster_tries": 5},
         expect_start=None)

# 4) 聚类完成 → 启动描述
scenario("聚类完成，待描述",
         {**BASE, "pending_faces": 0, "unclustered": 0,
          "pending_captions": 32061},
         state={"cluster_done": True},
         expect_start="caption")

# 4b) 描述在跑
scenario("描述进行中",
         {**BASE, "pending_faces": 0, "unclustered": 0,
          "pending_captions": 32000, "caption_running": True},
         state={"cluster_done": True},
         expect_start=None)

# 4c) 描述进程没了但还有待描述 → 重启续跑
scenario("描述进程消失，有待描述",
         {**BASE, "pending_faces": 0, "unclustered": 0,
          "pending_captions": 32000},
         state={"cluster_done": True},
         expect_start="caption")

# 5) 全部完成
scenario("全部完成",
         {**BASE, "pending_faces": 0, "unclustered": 0,
          "pending_captions": 0, "captions": 32061},
         state={"cluster_done": True},
         expect_start=None, expect_done=True)

# 6) faces 表空（异常情况）不该崩
scenario("faces 表空",
         {**BASE, "pending_faces": 0, "unclustered": 0,
          "pending_captions": 32061, "faces_emb": 0},
         expect_start=None)

print("\n" + ("[通过] 守护分支" if ok else "[失败] 有分支不对"))
sys.exit(0 if ok else 1)

"""按资料帧逐拍驱动引擎，输出决策、通知与审计回答。

用法：
    python3 -m edge.replay                 # 完整回放 frames.jsonl
    python3 -m edge.replay --restart-at 30 # 模拟 30s 时控制服务重启
    python3 -m edge.replay --only events   # 只看服务输出（不含原始帧）
"""
from __future__ import annotations

import argparse
import json

from .engine import Engine
from .model import ROOT, load_profile, read_frames


def run(profile: dict, frames: list[dict], restart_at: int | None = None):
    """逐接收时刻回放；restart_at 时用 journal 重建引擎，验证重启不丢占用。

    重启时刻可以落在任意秒（即使该秒没有现场帧），模拟控制服务自身重启。
    """
    engine = Engine(profile)
    timeline: dict[int, list[dict]] = {}
    for frame in frames:
        timeline.setdefault(frame["received"], []).append(frame)

    restarts = []
    ordered = sorted(timeline)
    for t in ordered:
        for frame in timeline[t]:
            engine.process_frame(frame)
        engine.tick(t)
        if restart_at is not None and t == restart_at:
            journal = list(engine.journal)
            engine = Engine.restore(profile, frames, journal)
            restarts.append({"t": t, "replayed_commands": len(journal)})

    if restart_at is not None and not restarts:
        # 重启时刻没有现场帧：在最近的前一时刻之后独立重建一次。
        journal = list(engine.journal)
        engine = Engine.restore(profile, frames, journal)
        engine.now = restart_at
        restarts.append({"t": restart_at, "replayed_commands": len(journal)})
    return engine, restarts


def main():
    parser = argparse.ArgumentParser(description="门店需量边缘控制回放")
    parser.add_argument("--root", type=lambda p: __import__("pathlib").Path(p), default=ROOT)
    parser.add_argument("--restart-at", type=int, default=None,
                        help="在该接收时刻模拟控制服务重启并按 journal 重建")
    parser.add_argument("--only", choices=("events", "all"), default="all")
    args = parser.parse_args()

    profile = load_profile(args.root)
    frames = list(read_frames(args.root))
    engine, restarts = run(profile, frames, args.restart_at)

    out = {
        "restarts": restarts,
        "events": engine.events,
        "handoffs": engine.handoffs,
        "feeder_status": {f: engine.ask(f) for f in profile["topology"]["feeders"]},
        "device_status": {d: engine.ask(d) for d in profile["device_specs"]},
    }
    print(json.dumps(out, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()

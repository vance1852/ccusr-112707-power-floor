"""纯领域模型：拓扑、设备占容上界、分表口径核算。

本模块不做决策，只给出可以被测试单独核对的事实计算：

* 设备在某时刻“能证明的最大占用功率”（surge / stable / 0 / 未知上界）；
* 一块表在给定现场时刻按自身口径得到的预计用量；
* 新鲜读数下的非受控基础负荷。

功率单位均为整数 0.1 kW，数组固定按 [A 相, B 相]。
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PHASES = (0, 1)
PHASE_NAMES = ("A", "B")


def load_profile(root: Path = ROOT) -> dict:
    return json.loads((root / "data" / "site.json").read_text(encoding="utf-8"))


def read_frames(root: Path = ROOT):
    with (root / "data" / "frames.jsonl").open(encoding="utf-8") as stream:
        for line in stream:
            if line.strip():
                yield json.loads(line)


def decode(profile: dict, frame: dict) -> tuple[str, ...]:
    """按 site.json 中 wire_fields 的字段顺序把 args 解释成具名元组。"""
    fields = profile["wire_fields"][frame["type"]].split()
    return tuple(fields), tuple(frame["args"])


# ---------------------------------------------------------------- 设备侧

# 设备（或请求）的生命周期状态。
QUEUED = "queued"            # 已接单，等待时间窗或容量
DEFERRED = "deferred"        # 遇基础负荷上升延期，截止时间已重新核对
PERMITTED = "permitted"      # 启动令已发出/被确认收到，等待实载证据
PROTECTED = "protected"      # 现场保护（压缩机复电保护）阻断
RUNNING = "running"          # 有读回或计量证据证明在运行
STOPPING = "stopping"        # 停机令已确认，但负荷是否卸掉尚无证据
RELEASED = "released"        # 有证据证明该占用已消失
BLOCKED = "blocked"          # 现场条件阻断（停电、馈线人工、窗口外）
CANCELED = "canceled"        # 档口撤单
HANDOFF = "handoff"          # 无法安全安排，连保留容量交给值班电工


@dataclass
class Reading:
    """一次表计读数及其覆盖证据。"""

    meter: str
    captured: int
    power: list[int]                       # [A, B]
    included: frozenset[str] = frozenset()  # 读数已确认包含的受控设备
    none_included: bool = False

    @property
    def total(self) -> int:
        return sum(self.power)


def spec_at(spec: dict, kind: str, t: int, start_t: int | None) -> list[int]:
    """设备在 t 时刻应按 surge 还是 stable 计。

    启动后 surge_s 内按启动峰值，之后按稳定负荷；没有已知启动时刻时
    保守地按 surge（上界）处理。
    """
    if start_t is None:
        return list(spec["surge"])
    if t - start_t < spec["surge_s"]:
        return list(spec["surge"])
    return list(spec["stable"])


def claim_for_state(state: str, spec: dict, t: int, start_t: int | None,
                    held: bool = False) -> list[int]:
    """设备在给定状态下“能证明的占用上界”，[A, B]。

    关键保守口径：
    * permitted（令出待确认）：按 surge 全额保留，哪怕什么都还没读到；
    * protected：仅当是尚未启动的新请求时占用为 0；复电保护下设备
      可能仍带电（held=True），按 surge 上界保留，保护只阻断新启动；
    * stopping：停机仅被控制器确认，无读回/计量证据，占用不释放；
    * released：有新鲜证据证明无该负荷，占用为 0；
    * 复电后状态不明：调用方按 permitted 处理，即 surge 上界。
    """
    if state == PROTECTED:
        return list(spec["surge"]) if held else [0, 0]
    if state in (RELEASED, CANCELED):
        return [0, 0]
    if state == RUNNING:
        return spec_at(spec, "running", t, start_t)
    # permitted / stopping / blocked 期间的已发命令：一律上界保留
    return list(spec["surge"])


# ---------------------------------------------------------------- 表计口径

def entry_unmetered(profile: dict) -> list[int]:
    """总表口径的非受控上界：entry 直供 + 两段子馈线之和。"""
    upper = profile["policy"]["unmetered_upper"]
    return [
        upper["entry_direct"][0] + upper["bake"][0] + upper["cold"][0],
        upper["entry_direct"][1] + upper["bake"][1] + upper["cold"][1],
    ]


def unmetered_for(profile: dict, scope: str) -> list[int]:
    if scope == "entry":
        return entry_unmetered(profile)
    return list(profile["policy"]["unmetered_upper"][scope])


@dataclass
class Projection:
    """一块表在某时刻按自身口径的核算结果。"""

    meter: str
    scope: str
    t: int
    fresh: bool
    measured: list[int] | None            # 最新有效读数（过期则为 None）
    base: list[int]                       # 可证明的非受控基础负荷
    admitted: list[int]                   # 已准许但未计入该读数的受控负荷
    projected: list[int]                  # 当前实际用量的保守预计
    limits: list[int]                     # [A 限, B 限, total 限]
    headroom: list[int]                   # 逐相及 total 的剩余容量
    binding: list[str] = field(default_factory=list)  # 已经超限/顶满的约束


def project(
    profile: dict,
    meter_name: str,
    t: int,
    reading: Reading | None,
    claims: dict[str, list[int]],
) -> Projection:
    """按一块表自身的覆盖范围核算。

    claims 传入 {设备名: 当前占用上界}，函数自行按该表覆盖的馈线过滤。

    新鲜读数：当前实际用量以实测读数为准（读数已包含的设备负荷天然
    在里面）；非受控基础负荷 = 读数 − 已确认包含的受控设备当时功率。
    读数之后准许/变化、尚未出现在计量里的受控占用，再加到读数之上。
    过期读数：不相信任何旧测量，基础负荷取现场给的非受控上界，
    受控占用全部按当前上界保留。
    """
    meter_cfg = profile["meters"][meter_name]
    scope = meter_cfg["scope"]
    valid_s = meter_cfg["valid_s"]
    fresh = reading is not None and (t - reading.captured) <= valid_s

    feeder_devices = [
        name for name, spec in profile["device_specs"].items()
        if scope == "entry" or spec["feeder"] == scope
    ]

    base = [0, 0]
    admitted = [0, 0]
    measured = None

    if fresh:
        measured = list(reading.power)
        base = list(reading.power)
        for name in reading.included:
            if name not in feeder_devices:
                continue
            spec = profile["device_specs"][name]
            # 读数时刻该设备已被表计证实，按其读数时刻档位扣减
            draw = spec_at(spec, "running", reading.captured, reading.captured)
            for p in PHASES:
                base[p] -= draw[p]
        # 计量噪声下不应出现负基础负荷，归零
        base = [max(0, x) for x in base]
        for name in feeder_devices:
            if name in reading.included:
                continue  # 已在读数里，实测已含，不重复加
            for p in PHASES:
                admitted[p] += claims.get(name, [0, 0])[p]
        projected = [measured[0] + admitted[0], measured[1] + admitted[1]]
    else:
        base = unmetered_for(profile, scope)
        for name in feeder_devices:
            for p in PHASES:
                admitted[p] += claims.get(name, [0, 0])[p]
        projected = [base[0] + admitted[0], base[1] + admitted[1]]

    topo = profile["topology"]["feeders"][scope]
    limits = [topo["A"], topo["B"], topo["total"]]
    actual = [projected[0], projected[1], projected[0] + projected[1]]
    headroom = [lim - val for lim, val in zip(limits, actual)]
    binding = [
        label for label, val in zip(("A", "B", "total"), headroom) if val <= 0
    ]
    return Projection(
        meter=meter_name, scope=scope, t=t, fresh=fresh, measured=measured,
        base=base, admitted=admitted, projected=projected, limits=limits,
        headroom=headroom, binding=binding,
    )


def fits(proj: Projection, draw: list[int]) -> bool:
    """某设备的 surge 上界是否能放进该表口径（逐相 + total）。"""
    for p in PHASES:
        if draw[p] > proj.headroom[p]:
            return False
    if sum(draw) > proj.headroom[2]:
        return False
    return True

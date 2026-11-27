"""本地设备模拟联调：虚拟时钟下的表计、控制器与设备持续上报。

不接任何真实硬件，用一个虚拟现场（Plant）驱动同一个 Engine：

* 表计按固定周期持续上报，读数包含当时确实在运行的受控设备；
* 控制器对服务命令延迟应答 command_seen；
* 设备随后回 state，压缩机会在保护时间内自行拒启；
* 档口按场景提交准备时间窗。

运行：python3 -m edge.simulator
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field

from .engine import Engine
from .model import load_profile, spec_at

# 现场固定的非受控基础负荷（分馈线，[A, B]），另加 entry 直供。
BASE_LOAD = {
    "bake": [3, 2],
    "cold": [4, 3],
    "entry_direct": [1, 4],
}


@dataclass
class PlantDevice:
    name: str
    on: bool = False
    started_at: int | None = None
    protected_until: int = -1
    pending: list[tuple[int, str, str]] = field(default_factory=list)  # (生效时刻, 动作, rid)
    offline: bool = False


class Simulator:
    def __init__(self, profile: dict, meter_period: int = 4):
        self.profile = profile
        self.engine = Engine(profile)
        self.period = meter_period
        self.t = 0
        self._arrival = 0
        self.plant = {name: PlantDevice(name) for name in profile["device_specs"]}
        self.outage = False
        self.frames: list[dict] = []

    # ------------------------------------------------------------ 造帧

    def _send(self, source: str, typ: str, args: list, captured: int | None = None):
        self._arrival += 1
        frame = {
            "arrival": self._arrival, "received": self.t,
            "captured": self.t if captured is None else captured,
            "source": source, "type": typ, "args": args,
        }
        self.frames.append(frame)
        self.engine.process_frame(frame)

    def request(self, rid: str, device: str, earliest: int, deadline: int):
        self._send("shift", "request", [rid, device, earliest, deadline])

    def cancel(self, rid: str):
        self._send("shift", "cancel", [rid])

    def set_manual(self, feeder: str, mode: str):
        self._send("electrician", "control", [feeder, mode])

    def power_event(self, mode: str):
        self._send("site", "power", [mode])
        if mode == "outage":
            self.outage = True
            for pd in self.plant.values():
                pd.on = False
                pd.pending.clear()
        else:
            self.outage = False
            for name, pd in self.plant.items():
                spec = self.profile["device_specs"][name]
                if spec["protected_s"]:
                    pd.protected_until = self.t + spec["protected_s"]

    def ask(self, target: str):
        self._send("shift", "ask", [target])

    # ------------------------------------------------------------ 物理现场

    def _meter_reading(self, meter_name: str):
        # 停电期间表计无有效测量，不上报；恢复后的第一张读数才重新取证。
        if self.outage:
            return
        mcfg = self.profile["meters"][meter_name]
        scope = mcfg["scope"]
        included, power = [], [0, 0]
        if scope == "entry":
            for p in (0, 1):
                power[p] += (BASE_LOAD["bake"][p] + BASE_LOAD["cold"][p]
                             + BASE_LOAD["entry_direct"][p])
        else:
            for p in (0, 1):
                power[p] += BASE_LOAD[scope][p]
        for name, pd in self.plant.items():
            spec = self.profile["device_specs"][name]
            if scope != "entry" and spec["feeder"] != scope or not pd.on:
                continue
            draw = spec_at(spec, "running", self.t, pd.started_at)
            for p in (0, 1):
                power[p] += draw[p]
            included.append(name)
        self._send(meter_name, "meter",
                   [power[0], power[1], ",".join(included) if included else "none"])

    def _apply_command(self, entry: dict):
        """服务 journal 里的命令进入现场：控制器先应答，设备再读回。"""
        rid, action = entry["rid"], entry["action"]
        req = self.engine.requests.get(rid)
        if req is None:
            return
        pd = self.plant[req.device]
        if pd.offline:
            return  # 链路离线：控制器无应答，服务只能保留上界
        self._send(req.device, "command_seen", [rid, action])
        if action == "start":
            if self.t < pd.protected_until:
                self._send(req.device, "state", ["protected", rid])
                pd.pending.append((pd.protected_until, "start", rid))
            else:
                pd.pending.append((self.t + 1, "start", rid))
        else:
            pd.pending.append((self.t + 1, "stop", rid))

    def _settle_devices(self):
        for name, pd in self.plant.items():
            due = [x for x in pd.pending if x[0] <= self.t]
            pd.pending = [x for x in pd.pending if x[0] > self.t]
            for _, action, rid in due:
                if action == "start":
                    if self.outage or self.t < pd.protected_until:
                        continue
                    pd.on, pd.started_at = True, self.t
                    self._send(name, "state", ["running", rid])
                else:
                    pd.on, pd.started_at = False, None
                    self._send(name, "state", ["idle", rid])

    # ------------------------------------------------------------ 主循环

    def step(self):
        # 1) 到期的设备动作先读回
        self._settle_devices()
        # 2) 表计周期上报
        if self.t % self.period == 0:
            for meter_name in self.profile["meters"]:
                self._meter_reading(meter_name)
        # 3) 引擎决策
        before = len(self.engine.journal)
        self.engine.tick(self.t)
        # 4) 新命令送进现场
        for entry in self.engine.journal[before:]:
            self._apply_command(entry)
        self.t += 1

    def run(self, seconds: int, scenario=None):
        scenario = scenario or DEFAULT_SCENARIO
        for _ in range(seconds):
            scenario(self)
            self.step()
        return self.engine


# 默认联调场景：两个档口报准备窗，中段停电复电，验证保护与重新兑现。
def DEFAULT_SCENARIO(sim: Simulator):
    t = sim.t
    if t == 1:
        sim.request("run-o", "oven", 2, 30)
        sim.request("run-i", "ice", 2, 80)
    if t == 20:
        sim.power_event("outage")
    if t == 23:
        sim.power_event("restored")
    if t == 60:
        sim.ask("cold")


if __name__ == "__main__":
    sim = Simulator(load_profile())
    engine = sim.run(90)
    print(json.dumps({
        "events": engine.events,
        "handoffs": engine.handoffs,
        "devices": {d: engine.ask(d) for d in engine.devices},
        "feeders": {f: engine.ask(f) for f in engine.profile["topology"]["feeders"]},
    }, ensure_ascii=False, indent=2))

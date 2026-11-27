"""边缘控制引擎。

输入是逐帧现场消息（表计、请求、控制器应答、设备态、链路、供电态、
人工模式、撤单、查询），输出是：

* 启动/停机命令（写入 journal，重启后可重建占用事实）；
* 通知与告警（延期、降载、超限、交电工）；
* 按设备或馈线的审计回答（ask）。

所有“看不见”的情况一律按能证明的上界保留容量，宁可少承诺。
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field

from .model import (
    PHASES, PHASE_NAMES, Reading, claim_for_state, fits, project, spec_at,
    QUEUED, DEFERRED, PERMITTED, PROTECTED, RUNNING, STOPPING, RELEASED,
    BLOCKED, CANCELED, HANDOFF,
)

# 决策原因码，ask 审计直接引用，避免自由文本散落各处。
R_WINDOW = "窗口未到"
R_DEADLINE = "超过截止时间"
R_MANUAL = "馈线人工模式：设备由值班电工控制"
R_RECONCILE = "等待恢复自动控制的现场依据（新鲜表计与设备读回）"
R_PROTECTED = "压缩机保护时间内自行拒启"
R_LINK = "设备链路离线，命令无法送达确认"
R_SERIAL = "同相已有启动令待实载确认，峰值不得叠加"
R_POWER = "现场停电中"
R_CAPACITY = "无容量"
R_SHED = "降载令已发，等待负荷卸掉的读回证据"


@dataclass
class Request:
    rid: str
    device: str
    earliest: int
    deadline: int
    arrival: int
    state: str = QUEUED
    reason: str = ""
    history: list[dict] = field(default_factory=list)
    defer_notified: bool = False

    def log(self, t: int, stage: str, detail: str, basis: str):
        self.history.append({"t": t, "stage": stage, "detail": detail, "basis": basis})


@dataclass
class DeviceStatus:
    device: str
    state: str = RELEASED
    rid: str | None = None
    start_t: int | None = None
    link_online: bool = True
    protected_until: int = -1
    last_evidence_t: int = -1
    post_outage_unknown: bool = False


class Engine:
    def __init__(self, profile: dict):
        self.profile = profile
        self.now = 0
        self.power_on = True
        self.restored_at = -1
        self.outage_began = -1
        self.requests: dict[str, Request] = {}
        self.devices: dict[str, DeviceStatus] = {
            name: DeviceStatus(name) for name in profile["device_specs"]
        }
        self.device_rid: dict[str, str] = {}
        self.readings: dict[str, Reading] = {}
        self.mode: dict[str, str] = {f: "auto" for f in profile["topology"]["feeders"]}
        self.pending_reconcile: set[str] = set()
        self.events: list[dict] = []
        self.handoffs: list[dict] = []
        self.journal: list[dict] = []
        # 仅在新鲜读数之间比较基础负荷，过期转上界不算“现场基础负荷上升”。
        self._prev_base: dict[str, tuple[bool, list[int]]] = {}
        self._alarm_active: set[str] = set()
        self._scope_meter = {m["scope"]: name for name, m in profile["meters"].items()}

    # ------------------------------------------------------------ 事件记录

    def notify(self, kind: str, **payload):
        evt = {"t": self.now, "kind": kind, **payload}
        self.events.append(evt)
        return evt

    def emit_command(self, rid: str, action: str):
        """服务发出的每条命令都落 journal，重启据此重建“可能已占用”。"""
        entry = {"t": self.now, "kind": "command", "rid": rid, "action": action}
        self.journal.append(entry)
        self.events.append(entry)

    # ------------------------------------------------------------ 帧入口

    def process_frame(self, frame: dict):
        t = frame["received"]
        self.now = t
        typ, source, args = frame["type"], frame["source"], frame["args"]
        handler = getattr(self, f"_on_{typ}", None)
        if handler is None:
            raise ValueError(f"未知消息类型 {typ}")
        handler(frame, source, args)

    def _on_meter(self, frame, source, args):
        power_a, power_b, included_raw = args
        none = included_raw == "none"
        included = frozenset() if none else frozenset(included_raw.split(","))
        self.readings[source] = Reading(
            meter=source, captured=frame["captured"],
            power=[power_a, power_b], included=included, none_included=none,
        )

    def _on_request(self, frame, source, args):
        rid, device, earliest, deadline = args
        req = Request(rid=rid, device=device, earliest=earliest,
                      deadline=deadline, arrival=frame["arrival"])
        req.log(frame["captured"], "排队", f"{device} 请求入单", "档口请求报文")
        self.requests[rid] = req
        self.device_rid[device] = rid
        self.devices[device].rid = rid
        if self.now > deadline:
            self._handoff(req, R_DEADLINE)

    def _on_command_seen(self, frame, source, args):
        rid, action = args
        req = self.requests.get(rid)
        if req is None:
            self.notify("告警", detail=f"收到未知请求 {rid} 的控制器应答")
            return
        dev = self.devices[req.device]
        dev.last_evidence_t = frame["captured"]
        dev.post_outage_unknown = False
        if action == "start":
            dev.state = PERMITTED
            dev.rid = rid
            if dev.start_t is None:
                dev.start_t = frame["captured"]
            req.state = PERMITTED
            req.reason = ""
            req.log(frame["captured"], "许可", "控制器确认收到启动令", "command_seen/start")
        elif action == "stop":
            # 关键口径：只有停机应答，没有读回/计量证据，容量不释放。
            dev.state = STOPPING
            req.state = STOPPING
            req.log(frame["captured"], "降载", "控制器确认收到停机令，负荷待证", "command_seen/stop")

    def _on_state(self, frame, source, args):
        dev_state, rid = args
        dev = self.devices[source]
        dev.last_evidence_t = frame["captured"]
        dev.post_outage_unknown = False
        spec = self.profile["device_specs"][source]
        if dev_state == "running":
            dev.state = RUNNING
            dev.rid = rid
            dev.protected_until = -1
            if rid in self.requests:
                self.requests[rid].state = RUNNING
                self.requests[rid].reason = ""
                self.requests[rid].log(
                    frame["captured"], "实载", "设备读回 running", "state/running")
        elif dev_state == "protected":
            dev.state = PROTECTED
            # 保护截止以复电时刻 + 规格保护时间为准，读回只作确认。
            dev.protected_until = max(
                dev.protected_until,
                (self.restored_at if self.restored_at >= 0 else frame["captured"])
                + spec["protected_s"],
            )
            if rid in self.requests:
                self.requests[rid].state = PROTECTED
                self.requests[rid].log(frame["captured"], "阻断", "设备保护拒启", "state/protected")
        else:  # idle / off / stopped 等明确无负荷读回
            dev.state = RELEASED
            dev.start_t = None
            if rid in self.requests:
                self.requests[rid].state = RELEASED
                self.requests[rid].log(frame["captured"], "释放", f"设备读回 {dev_state}", f"state/{dev_state}")

    def _on_link(self, frame, source, args):
        (link,) = args
        self.devices[source].link_online = (link == "online")
        self.notify("链路", device=source, link=link)

    def _on_power(self, frame, source, args):
        (mode,) = args
        if mode == "outage":
            self.power_on = False
            self.outage_began = frame["captured"]
            self.notify("停电", detail="现场供电中断，停止发出命令，既有占用按上界保留")
        elif mode == "restored":
            self.power_on = True
            self.restored_at = frame["captured"]
            for name, dev in self.devices.items():
                spec = self.profile["device_specs"][name]
                if spec["protected_s"] > 0:
                    dev.protected_until = frame["captured"] + spec["protected_s"]
                    # 压缩机无论停电前处于什么态，复电保护期内都会自行拒启：
                    # 设备置保护态；已发令的按“可能仍带电”保留 surge 上界，
                    # 仅排队中的新请求占容为 0。
                    was_committed = dev.state in (PERMITTED, RUNNING, STOPPING)
                    if was_committed:
                        dev.post_outage_unknown = True
                        dev.start_t = None
                    dev.state = PROTECTED
                    if dev.rid in self.requests:
                        req = self.requests[dev.rid]
                        req.state = PROTECTED
                        req.log(frame["captured"], "阻断",
                                f"复电保护至 {dev.protected_until}s，期间自行拒启",
                                "power/restored")
                elif dev.state in (PERMITTED, RUNNING, STOPPING):
                    # 非压缩机设备状态不明，按令出待确认（surge 上界）保留。
                    dev.post_outage_unknown = True
                    dev.start_t = None
                    dev.state = PERMITTED
            self.notify("复电", restored_at=frame["captured"],
                        detail="状态不明设备按 surge 上界保留，压缩机进入保护计时")

    def _on_cancel(self, frame, source, args):
        (rid,) = args
        req = self.requests.get(rid)
        if req is None:
            return
        dev = self.devices[req.device]
        req.reason = ""
        if req.state in (QUEUED, DEFERRED, BLOCKED, PROTECTED, RELEASED):
            req.state = CANCELED  # 从未发令，撤单即释放
            dev.state = RELEASED
            req.log(frame["captured"], "撤单", "未发出启动，直接释放", "cancel")
        else:
            # 已发令/在运：撤单不等于负荷已卸掉，保留占用直到有证据。
            req.state = CANCELED
            req.log(frame["captured"], "撤单", "已发令，停机待现场证据", "cancel")
            if self.mode[dev_feeder(self.profile, req.device)] == "auto" and dev.state != STOPPING:
                self.emit_command(rid, "stop")
                dev.state = STOPPING

    def _on_control(self, frame, source, args):
        feeder, mode = args
        self.mode[feeder] = mode
        if mode == "manual":
            self.notify("人工", feeder=feeder,
                        detail="本馈线不再由服务发令，设备归值班电工控制；表计口径不变")
            for req in self.requests.values():
                if dev_feeder(self.profile, req.device) == feeder and req.state in (
                        QUEUED, DEFERRED):
                    req.state = BLOCKED
                    req.reason = R_MANUAL
                    req.log(frame["captured"], "阻断", R_MANUAL, "control/manual")
        else:
            self.pending_reconcile.add(feeder)
            self.notify("复自动申请", feeder=feeder,
                        detail="需新鲜表计与设备读回完成对账后才恢复自动发令")

    def _on_ask(self, frame, source, args):
        (target,) = args
        answer = self.ask(target)
        self.events.append({"t": self.now, "kind": "ask回答", "target": target, "answer": answer})

    # ------------------------------------------------------------ 每拍决策

    def tick(self, t: int):
        self.now = t
        # 先处理截止（过期交电工），再用本拍已有证据对账与准入。
        self._expire_deadlines()
        self._reconcile_evidence()
        if self.power_on:
            self._admit()
            self._shed_near_limit()
        self._detect_base_rise()
        self._overlimit_alarms()

    def _claims(self) -> dict[str, list[int]]:
        out = {}
        for name, dev in self.devices.items():
            spec = self.profile["device_specs"][name]
            # 复电不明的保护设备可能仍带电，按上界保留；普通保护拒启为 0。
            held = dev.post_outage_unknown or dev.state == PERMITTED
            out[name] = claim_for_state(
                dev.state, spec, self.now, dev.start_t, held=held)
        return out

    def _projections(self) -> dict[str, "object"]:
        claims = self._claims()
        return {
            name: project(self.profile, name, self.now,
                          self.readings.get(name), claims)
            for name in self.profile["meters"]
        }

    def _reconcile_evidence(self):
        """用新鲜表计释放已被证明无负荷的设备；处理复自动对账。"""
        # 保护计时到期的设备解除保护态（允许跳时调用，不依赖逐秒 tick）。
        for name, dev in self.devices.items():
            if dev.state == PROTECTED and self.now >= dev.protected_until:
                dev.state = RELEASED
                if dev.rid in self.requests and \
                        self.requests[dev.rid].state == PROTECTED:
                    self.requests[dev.rid].state = QUEUED
                    self.requests[dev.rid].reason = ""
        for meter_name, reading in self.readings.items():
            scope = self.profile["meters"][meter_name]["scope"]
            valid_s = self.profile["meters"][meter_name]["valid_s"]
            if self.now - reading.captured > valid_s:
                continue  # 过期读数不能释放任何容量
            # 停电期间或停电窗口内的读数：零负荷只证明此刻无电，不能证明
            # 复电后设备不占容。冻结表计释放，等复电后的新鲜读数重新取证。
            if not self.power_on or (
                    self.outage_began >= 0 and
                    self.outage_began <= reading.captured <= self.restored_at):
                continue
            for name, spec in self.profile["device_specs"].items():
                if scope != "entry" and spec["feeder"] != scope:
                    continue
                dev = self.devices[name]
                if name in reading.included:
                    if dev.state in (PERMITTED, PROTECTED):
                        dev.state = RUNNING
                        dev.post_outage_unknown = False
                        if dev.rid in self.requests:
                            self.requests[dev.rid].state = RUNNING
                    continue
                # 新鲜读数明确不含该设备：读数时刻不早于设备最后一次发令/
                # 读回，说明读数时刻该负荷确实不存在，可释放。复电不明设备
                # 还要求读数晚于复电时刻，否则旧读数不能证明复电后的状态。
                after_restoration = (
                    not dev.post_outage_unknown
                    or (self.restored_at < 0 or reading.captured > self.restored_at)
                )
                if dev.state in (PERMITTED, RUNNING, STOPPING) and \
                        reading.captured >= dev.last_evidence_t and after_restoration:
                    old = dev.state
                    dev.state = RELEASED
                    dev.start_t = None
                    dev.post_outage_unknown = False
                    if dev.rid in self.requests and self.requests[dev.rid].state not in (
                            CANCELED, HANDOFF):
                        req = self.requests[dev.rid]
                        req.state = RELEASED
                        req.log(
                            reading.captured, "释放",
                            f"新鲜表计 {meter_name} 证明无该负荷", f"meter:{meter_name}")
                    self.notify("容量释放", device=name, old_state=old, meter=meter_name)

        for feeder in list(self.pending_reconcile):
            if self._reconcile_ready(feeder):
                self.pending_reconcile.discard(feeder)
                for req in self.requests.values():
                    if dev_feeder(self.profile, req.device) == feeder and \
                            req.state == BLOCKED and req.reason == R_RECONCILE:
                        req.state = QUEUED
                        req.reason = ""
                self.notify("复自动完成", feeder=feeder,
                            basis="新鲜表计 + 设备在线读回，占用已对账")

    def _reconcile_ready(self, feeder: str) -> bool:
        meter_name = self._scope_meter.get(feeder)
        reading = self.readings.get(meter_name)
        if reading is None or self.now - reading.captured > \
                self.profile["meters"][meter_name]["valid_s"]:
            return False
        for name, spec in self.profile["device_specs"].items():
            if spec["feeder"] != feeder:
                continue
            dev = self.devices[name]
            if not dev.link_online:
                return False
            # 未发生过停电时无需复电依据；否则每台设备要么已有晚于复电
            # 时刻的设备读回（证明命令可达、状态已知），要么已被本拍新鲜
            # 表计明确排除（证明无负荷）。表计“计入”只证明有负荷，
            # 不能替代设备读回证明可受控。
            if self.restored_at < 0:
                continue
            fresh_excluded = (
                dev.state == RELEASED and not dev.post_outage_unknown
                and dev.last_evidence_t <= reading.captured
            )
            if dev.last_evidence_t <= self.restored_at and not fresh_excluded:
                return False
        return True

    def _expire_deadlines(self):
        for req in self.requests.values():
            # RELEASED 表示上一轮承诺已被证据释放，请求若仍在窗口内还要重新兑现。
            if req.state in (QUEUED, DEFERRED, BLOCKED, PROTECTED, RELEASED) and \
                    self.now > req.deadline:
                fulfilled = any(
                    h["stage"] in ("实载", "许可") for h in req.history)
                reason = req.reason or (
                    "曾兑现后释放，窗口内无法重新安排" if fulfilled else R_DEADLINE)
                self._handoff(req, reason)

    def _handoff(self, req: Request, reason: str):
        spec = self.profile["device_specs"][req.device]
        feeder = dev_feeder(self.profile, req.device)
        dev = self.devices[req.device]
        req.state = HANDOFF
        req.reason = reason
        req.log(self.now, "交电工", reason, "决策引擎")
        # 只有从未发出过启动令的请求，才需要替“尚未出现的负荷”预留 surge；
        # 已发令/在运过的设备按其当前实际占用上界保留，已被证据释放则为 0。
        ever_commanded = any(
            h["stage"] in ("许可", "实载", "降载") for h in req.history)
        if not ever_commanded:
            # 从未发出启动令：为“尚未出现的负荷”按 surge 预留，交电工处置。
            reserved = spec["surge"]
        elif dev.state == RELEASED:
            reserved = [0, 0]
        else:
            reserved = self._claims()[req.device]
        item = {
            "t": self.now, "rid": req.rid, "device": req.device,
            "feeder": feeder, "phase": surge_phases(spec["surge"]),
            "reserved": reserved, "reason": reason,
        }
        self.handoffs.append(item)
        self.notify("交电工", **item)

    def _admit(self):
        order = {name: i for i, name in enumerate(self.profile["policy"]["critical_first"])}
        queued = [r for r in self.requests.values()
                  if r.state in (QUEUED, DEFERRED, PROTECTED, RELEASED)]
        queued.sort(key=lambda r: (order.get(r.device, 99), r.earliest, r.arrival))
        for req in queued:
            # 本拍刚被证据释放的请求下一拍打点再重新兑现，避免同一拍
            # 出现“释放又许可”的矛盾命令，也给审计留出可回查的释放阶段。
            if req.state == RELEASED and any(
                    h["t"] == self.now and h["stage"] == "释放"
                    for h in req.history):
                continue
            verdict = self._admission_verdict(req)
            if verdict is None:
                spec = self.profile["device_specs"][req.device]
                self.emit_command(req.rid, "start")
                dev = self.devices[req.device]
                dev.state = PERMITTED
                dev.start_t = self.now
                dev.last_evidence_t = self.now
                req.state = PERMITTED
                req.reason = ""
                if req.defer_notified:
                    req.defer_notified = False
                req.log(self.now, "许可",
                        f"发启动令，surge={spec['surge']} 全额占容待证", "engine/command")
            else:
                code, detail = verdict
                if code == R_WINDOW:
                    continue
                req.reason = f"{code}：{detail}" if detail else code
                if code in (R_MANUAL, R_RECONCILE, R_LINK, R_POWER):
                    req.state = BLOCKED
                elif code == R_PROTECTED:
                    req.state = PROTECTED
                elif req.state == RELEASED:
                    # 曾兑现后被释放：重新排队，记录本轮等待原因。
                    req.state = QUEUED
                req.log(self.now, "等待", req.reason, "决策引擎")
    def _admission_verdict(self, req: Request):
        spec = self.profile["device_specs"][req.device]
        feeder = dev_feeder(self.profile, req.device)
        dev = self.devices[req.device]
        if self.now < req.earliest:
            return R_WINDOW, ""
        if self.mode[feeder] == "manual":
            return R_MANUAL, feeder
        if feeder in self.pending_reconcile:
            return R_RECONCILE, feeder
        if self.now < dev.protected_until:
            return R_PROTECTED, f"保护至 {dev.protected_until}s"
        if not dev.link_online:
            return R_LINK, req.device
        if not self.power_on:
            return R_POWER, ""
        # 同相峰值串行：任一相同相设备令出未证实，禁止再拉一台。
        for other, od in self.devices.items():
            if other == req.device or od.state != PERMITTED:
                continue
            if _same_phase(spec["surge"], self.profile["device_specs"][other]["surge"]):
                return R_SERIAL, other
        projections = self._projections()
        for meter_name, mcfg in self.profile["meters"].items():
            if mcfg["scope"] != "entry" and mcfg["scope"] != feeder:
                continue
            proj = projections[meter_name]
            if not fits(proj, spec["surge"]):
                need = spec["surge"]
                gaps = [
                    f"{PHASE_NAMES[p]}需{need[p]}余{proj.headroom[p]}"
                    for p in PHASES if need[p] > proj.headroom[p]
                ]
                if sum(need) > proj.headroom[2]:
                    gaps.append(f"total需{sum(need)}余{proj.headroom[2]}")
                stale = "（表计过期，按上界核算）" if not proj.fresh else ""
                return R_CAPACITY, f"{meter_name} {','.join(gaps)}{stale}"
        return None

    def _shed_near_limit(self):
        """先阻止超限新启动（_admit 已做），再安排可确认的降载。

        只动 interruptible 且在自动馈线、在线、有实载证据的设备；
        保障序 critical_first 中越靠后越先切除。停机后容量仍保留到
        出现读回/计量证据为止。

        触发条件必须有现场依据：新鲜读数已经超限，或确实有请求被
        无容量阻断。仅因表计过期按上界推算的“超限”不发真实停机令，
        改由 _overlimit_alarms 把保留容量交值班电工。
        """
        projections = self._projections()
        fresh_projections = [p for p in projections.values() if p.fresh]
        fresh_overlimit = any(p.binding for p in fresh_projections)
        # 被无容量阻断的请求只有伴随新鲜实测超限时才触发真实降载；
        # 纯表计过期按上界推算的阻断只告警，避免过度切除在运设备。
        capacity_blocked = fresh_overlimit and any(
            r.reason.startswith(R_CAPACITY)
            for r in self.requests.values()
            if r.state in (QUEUED, DEFERRED, BLOCKED)
        )
        if not (fresh_overlimit or capacity_blocked):
            return
        order = self.profile["policy"]["critical_first"]
        candidates = [
            name for name in sorted(self.devices, key=lambda n: -order.index(n) if n in order else 0)
            if self.profile["device_specs"][name]["interruptible"]
        ]
        for name in candidates:
            # 每切一台重新核算，约束解除即停止；保留中的停机令不重复发。
            projections = self._projections()
            still_stressed = any(
                proj.fresh and proj.binding for proj in projections.values())
            still_blocked = any(
                r.reason.startswith(R_CAPACITY)
                for r in self.requests.values()
                if r.state in (QUEUED, DEFERRED, BLOCKED))
            if not (still_stressed or still_blocked):
                return
            dev = self.devices[name]
            spec = self.profile["device_specs"][name]
            feeder = spec["feeder"]
            if dev.state != RUNNING or not dev.link_online or self.mode[feeder] != "auto":
                continue
            rid = dev.rid
            self.emit_command(rid, "stop")
            dev.state = STOPPING
            if rid in self.requests:
                self.requests[rid].state = STOPPING
                self.requests[rid].log(self.now, "降载", R_SHED, "engine/command")
            self.notify("降载", device=name, rid=rid, detail=R_SHED)

    def _detect_base_rise(self):
        """承诺未发出时基础负荷上升：可延期，重核截止并通知档口。

        只比较同一表计相邻的新鲜读数；过期转上界是计量证据缺失，
        不是现场负荷上升，不能触发延期通知。
        """
        projections = self._projections()
        for meter_name, proj in projections.items():
            prev = self._prev_base.get(meter_name)
            self._prev_base[meter_name] = (proj.fresh, list(proj.base))
            if not proj.fresh or prev is None or not prev[0] or proj.base <= prev[1]:
                continue
            for req in self.requests.values():
                if req.state != QUEUED or req.defer_notified:
                    continue
                spec = self.profile["device_specs"][req.device]
                scope = self.profile["meters"][meter_name]["scope"]
                if scope != "entry" and spec["feeder"] != scope:
                    continue
                if not fits(proj, spec["surge"]):
                    req.state = DEFERRED
                    req.defer_notified = True
                    req.log(self.now, "延期",
                            f"基础负荷由 {prev[1]} 升至 {proj.base}，截止 {req.deadline}s 重核",
                            f"meter:{meter_name}")
                    self.notify("延期通知", rid=req.rid, device=req.device,
                                deadline=req.deadline, meter=meter_name)

    def _overlimit_alarms(self):
        """任何口径出现超限（含上界推算）都要明确告警，区分实测与推算。

        现场仍在供电是事实，不能用通用暂停状态掩盖；把受约束馈线和
        各受控设备的保留容量一起交给值班电工。
        """
        projections = self._projections()
        active = set()
        for meter_name, proj in projections.items():
            if not proj.binding:
                continue
            key = f"{meter_name}:{','.join(proj.binding)}"
            active.add(key)
            if key in self._alarm_active:
                continue
            self._alarm_active.add(key)
            scope_devices = [
                name for name, spec in self.profile["device_specs"].items()
                if proj.scope == "entry" or spec["feeder"] == proj.scope
            ]
            self.notify(
                "超限告警", meter=meter_name, scope=proj.scope,
                依据="新鲜实测" if proj.fresh else "读数过期，按非受控上界+受控占容推算",
                约束=proj.binding, 预计实际用量=proj.projected, 限额=proj.limits,
                保留容量={name: self._claims()[name] for name in scope_devices},
                处置="自动降载已安排" if self.power_on else "停电中，恢复后重核",
            )
        self._alarm_active &= active

    # ------------------------------------------------------------ 审计

    def ask(self, target: str) -> dict:
        if target in self.devices:
            return self._ask_device(target)
        if target in self.profile["topology"]["feeders"]:
            return self._ask_feeder(target)
        return {"错误": f"未知设备或馈线 {target}"}

    def _ask_device(self, name: str) -> dict:
        dev = self.devices[name]
        spec = self.profile["device_specs"][name]
        held = dev.post_outage_unknown or dev.state == PERMITTED
        claim = claim_for_state(dev.state, spec, self.now, dev.start_t, held=held)
        rid = dev.rid
        req = self.requests.get(rid) if rid else None
        return {
            "设备": name, "馈线": spec["feeder"], "相": surge_phases(spec["surge"]),
            "当前态": dev.state, "链路": "online" if dev.link_online else "offline",
            "占用上界": claim, "surge": spec["surge"], "stable": spec["stable"],
            "可中断": spec["interruptible"],
            "保护截止": dev.protected_until if dev.protected_until >= 0 else None,
            "请求号": rid, "请求状态": req.state if req else None,
            "等待原因": req.reason if req else "",
            "依据链": list(req.history) if req else [],
        }

    def _ask_feeder(self, feeder: str) -> dict:
        meter_name = self._scope_meter.get(feeder)
        projections = self._projections()
        proj = projections.get(meter_name)
        main_proj = projections.get(self._scope_meter.get("entry"))
        reqs = [
            {"rid": r.rid, "device": r.device, "state": r.state, "reason": r.reason}
            for r in self.requests.values()
            if dev_feeder(self.profile, r.device) == feeder
        ]
        controlled_by = "值班电工（人工模式）" if self.mode[feeder] == "manual" else "本服务自动控制"
        return {
            "馈线": feeder, "控制模式": self.mode[feeder], "控制方": controlled_by,
            "待对账": feeder in self.pending_reconcile,
            "恢复自动依据": (
                "需该馈线新鲜表计读数，且每台设备在线并有晚于复电的读回（或被表计明确排除）"
                if feeder in self.pending_reconcile else None),
            "限额": proj.limits,
            "表计": meter_name, "读数新鲜": proj.fresh,
            "实测": proj.measured, "非受控基础负荷": proj.base,
            "已准许未入表": proj.admitted, "预计实际用量": proj.projected,
            "剩余容量": proj.headroom, "受限约束": proj.binding,
            "总表约束剩余": main_proj.headroom if main_proj else None,
            "设备请求": reqs,
        }

    # ------------------------------------------------------------ 重启恢复

    def to_journal(self) -> str:
        return json.dumps(self.journal, ensure_ascii=False)

    @classmethod
    def restore(cls, profile: dict, frames: list[dict], journal: list[dict]) -> "Engine":
        """重放全部现场帧并重放本服务已发出的命令，重建占用事实。

        重放命令在同一时刻以 command_seen 的效力入账，保证“命令已发、
        状态暂不可见”的设备在重启后仍按 surge 上界占容。
        """
        eng = cls(profile)
        by_time: dict[int, list[dict]] = {}
        for f in frames:
            by_time.setdefault(f["received"], []).append(f)
        for entry in journal:
            by_time.setdefault(entry["t"], []).append({
                "arrival": -1, "received": entry["t"], "captured": entry["t"],
                "source": "engine-journal", "type": "command_seen",
                "args": [entry["rid"], entry["action"]],
            })
        for t in sorted(by_time):
            for frame in sorted(by_time[t], key=lambda f: f["arrival"]):
                eng.process_frame(frame)
            eng.tick(t)
        return eng


# ---------------------------------------------------------------- 辅助函数

def dev_feeder(profile: dict, device: str) -> str:
    return profile["device_specs"][device]["feeder"]


def surge_phases(draw: list[int]) -> list[str]:
    return [PHASE_NAMES[p] for p in PHASES if draw[p] > 0]


def _same_phase(a: list[int], b: list[int]) -> bool:
    return any(a[p] > 0 and b[p] > 0 for p in PHASES)

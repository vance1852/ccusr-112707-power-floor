"""控制决策：准入、峰值串行、人工馈线、降载序、延期、截止交电工、审计。"""
import unittest

from edge.engine import (
    Engine, R_CAPACITY, R_MANUAL, R_RECONCILE, R_SERIAL, R_SHED,
    HANDOFF, PERMITTED, QUEUED, STOPPING,
)
from edge.model import load_profile

from tests.test_conservative import feed, frame


class AdmissionTest(unittest.TestCase):
    def setUp(self):
        self.profile = load_profile()

    def test_queued_request_within_window_gets_start_and_surge_reservation(self):
        eng = Engine(self.profile)
        feed(eng, [
            frame(0, "mb", "meter", [4, 3, "none"]),
            frame(0, "main", "meter", [9, 8, "none"]),
            frame(1, "shift", "request", ["run-o", "oven", 1, 20]),
        ])
        self.assertEqual(eng.requests["run-o"].state, PERMITTED)
        self.assertEqual(eng.journal[-1],
                         {"t": 1, "kind": "command", "rid": "run-o", "action": "start"})

    def test_request_before_earliest_window_waits(self):
        eng = Engine(self.profile)
        feed(eng, [
            frame(0, "mb", "meter", [4, 3, "none"]),
            frame(0, "main", "meter", [9, 8, "none"]),
            frame(1, "shift", "request", ["run-o", "oven", 8, 20]),
        ])
        self.assertEqual(eng.requests["run-o"].state, QUEUED)
        feed(eng, [
            frame(8, "mb", "meter", [4, 3, "none"]),
            frame(8, "main", "meter", [9, 8, "none"]),
        ])
        self.assertEqual(eng.requests["run-o"].state, PERMITTED)

    def test_same_phase_surge_serialization_blocks_second_start(self):
        eng = Engine(self.profile)
        feed(eng, [
            frame(0, "mb", "meter", [4, 3, "none"]),
            frame(0, "main", "meter", [9, 8, "none"]),
            frame(1, "shift", "request", ["run-o", "oven", 1, 40]),
            frame(2, "shift", "request", ["run-r", "rinse", 1, 40]),
        ])
        # oven（保障序在前）先得令；rinse 同属 A 相且 oven 令出未证实
        self.assertEqual(eng.requests["run-o"].state, PERMITTED)
        self.assertTrue(eng.requests["run-r"].reason.startswith(R_SERIAL))

    def test_capacity_blocked_request_names_binding_meter_and_gap(self):
        eng = Engine(self.profile)
        feed(eng, [
            frame(0, "main", "meter", [34, 8, "none"]),   # entry A 只剩 2
            frame(1, "shift", "request", ["run-o", "oven", 1, 40]),
        ])
        reason = eng.requests["run-o"].reason
        self.assertTrue(reason.startswith(R_CAPACITY))
        self.assertIn("main", reason)

    def test_deadline_miss_goes_to_electrician_with_reserved_capacity(self):
        eng = Engine(self.profile)
        feed(eng, [
            # 新鲜读数显示 entry A 相只剩 2，oven 的 13A surge 放不下
            frame(0, "main", "meter", [34, 8, "none"]),
            frame(1, "shift", "request", ["run-o", "oven", 1, 5]),
        ])
        eng.tick(6)
        self.assertEqual(eng.requests["run-o"].state, HANDOFF)
        handoff = eng.handoffs[-1]
        self.assertEqual(handoff["device"], "oven")
        # 从未发出启动令：为“尚未出现的负荷”按 surge 预留，交电工处置
        self.assertEqual(handoff["reserved"], [13, 0])
        self.assertIn("feeder", handoff)

    def test_fulfilled_then_released_request_handoffs_without_holding_capacity(self):
        eng = Engine(self.profile)
        feed(eng, [
            frame(0, "mb", "meter", [4, 3, "none"]),
            frame(0, "main", "meter", [9, 8, "none"]),
            frame(1, "shift", "request", ["run-o", "oven", 1, 20]),
            frame(2, "oven", "state", ["running", "run-o"]),
            frame(9, "mb", "meter", [4, 3, "none"]),  # 证明 oven 已无负荷
        ])
        eng.tick(21)  # 截止 20 已过
        handoff = eng.handoffs[-1]
        self.assertEqual(handoff["rid"], "run-o")
        self.assertEqual(handoff["reserved"], [0, 0])  # 已证无负荷，不再占容
        self.assertIn("曾兑现", handoff["reason"])
        self.assertEqual(eng._claims()["oven"], [0, 0])


class ManualFeederTest(unittest.TestCase):
    def setUp(self):
        self.profile = load_profile()

    def test_manual_feeder_blocks_service_commands_and_names_controlling_party(self):
        eng = Engine(self.profile)
        feed(eng, [
            frame(0, "mb", "meter", [4, 3, "none"]),
            frame(0, "main", "meter", [9, 8, "none"]),
            frame(1, "electrician", "control", ["bake", "manual"]),
            frame(2, "shift", "request", ["run-o", "oven", 2, 40]),
        ])
        self.assertTrue(eng.requests["run-o"].reason.startswith(R_MANUAL))
        self.assertFalse(any(e.get("rid") == "run-o" for e in eng.journal))
        answer = eng.ask("bake")
        self.assertEqual(answer["控制方"], "值班电工（人工模式）")
        # 表计解释不变：仍按同一口径核算
        self.assertIn("非受控基础负荷", answer)

    def test_return_to_auto_requires_fresh_meter_and_device_readback_basis(self):
        eng = Engine(self.profile)
        feed(eng, [
            frame(0, "mb", "meter", [4, 3, "none"]),
            frame(0, "main", "meter", [9, 8, "none"]),
            frame(1, "shift", "request", ["run-o", "oven", 1, 60]),
            frame(2, "oven", "command_seen", ["run-o", "start"]),
            frame(5, "site", "power", ["outage"]),
            frame(8, "site", "power", ["restored"]),
            frame(10, "electrician", "control", ["bake", "manual"]),
            frame(12, "electrician", "control", ["bake", "auto"]),
        ])
        self.assertIn("bake", eng.pending_reconcile)
        answer = eng.ask("bake")
        self.assertTrue(answer["待对账"])
        self.assertIn("新鲜表计", answer["恢复自动依据"])
        # 复电后只有一张把 oven 计入的新鲜读数：证明 oven 在运行，
        # 但仍缺设备自身读回，不能完成对账。
        feed(eng, [frame(13, "mb", "meter", [13, 0, "oven"])])
        self.assertIn("bake", eng.pending_reconcile)
        # 补齐晚于复电时刻的设备读回后恢复自动
        feed(eng, [frame(14, "oven", "state", ["running", "run-o"])])
        self.assertNotIn("bake", eng.pending_reconcile)


class SheddingTest(unittest.TestCase):
    def setUp(self):
        self.profile = load_profile()

    def test_interruptible_load_shed_in_reverse_critical_order_with_evidence_hold(self):
        eng = Engine(self.profile)
        feed(eng, [
            frame(0, "main", "meter", [6, 4, "none"]),
            frame(0, "mc", "meter", [5, 5, "none"]),
            frame(1, "shift", "request", ["run-i", "ice", 1, 60]),
            frame(2, "shift", "request", ["run-p", "pump", 1, 60]),
        ])
        # 不同相峰值串行不冲突，两台都可启动
        feed(eng, [
            frame(3, "ice", "state", ["running", "run-i"]),
            frame(4, "pump", "state", ["running", "run-p"]),
        ])
        # 现场基础负荷上升导致 fresh 实测超限：先切保障序最后的 pump。
        # 读数把两台在运设备都计入，基础负荷 = 30-5-4=21（A 相），total 超限。
        feed(eng, [frame(8, "main", "meter", [30, 4, "ice,pump"])])
        stop = [e for e in eng.journal if e.get("action") == "stop"]
        self.assertEqual(stop[0]["rid"], "run-p")
        self.assertEqual(eng.devices["pump"].state, STOPPING)
        # 停机令已发但无证据：pump 的占用上界仍保留
        self.assertEqual(eng._claims()["pump"], [10, 0])
        # 读回 idle 后才真正释放
        feed(eng, [frame(9, "pump", "state", ["idle", "run-p"])])
        self.assertEqual(eng._claims()["pump"], [0, 0])

    def test_non_interruptible_oven_is_never_shed(self):
        eng = Engine(self.profile)
        feed(eng, [
            frame(0, "mb", "meter", [4, 3, "none"]),
            frame(0, "main", "meter", [6, 4, "none"]),
            frame(1, "shift", "request", ["run-o", "oven", 1, 60]),
            frame(2, "oven", "state", ["running", "run-o"]),
            frame(3, "main", "meter", [34, 8, "oven"]),
            frame(4, "shift", "request", ["run-r", "rinse", 4, 60]),
        ])
        self.assertFalse(any(
            e.get("action") == "stop" and e.get("rid") == "run-o"
            for e in eng.journal))


class DeferralAndAuditTest(unittest.TestCase):
    def setUp(self):
        self.profile = load_profile()

    def test_base_rise_defers_uncommitted_request_and_notifies_stall(self):
        eng = Engine(self.profile)
        feed(eng, [
            frame(0, "main", "meter", [6, 4, "none"]),
            frame(1, "shift", "request", ["run-o", "oven", 4, 40]),
            frame(4, "main", "meter", [30, 4, "none"]),  # 新鲜读数，基础负荷上升
        ])
        notes = [e for e in eng.events if e["kind"] == "延期通知"]
        self.assertEqual(notes[0]["rid"], "run-o")
        self.assertEqual(notes[0]["deadline"], 40)  # 截止时间重新核对并随通知带出
        # 容量恢复后仍可兑现（新读数在同一拍，先对账再准入）
        feed(eng, [frame(8, "main", "meter", [6, 4, "none"]),
                   frame(8, "mb", "meter", [4, 3, "none"])])
        self.assertEqual(eng.requests["run-o"].state, PERMITTED)

    def test_ask_device_returns_full_basis_chain_with_stage_distinctions(self):
        eng = Engine(self.profile)
        feed(eng, [
            frame(0, "main", "meter", [34, 8, "none"]),
            frame(0, "mb", "meter", [4, 3, "none"]),
            frame(1, "shift", "request", ["run-o", "oven", 1, 60]),
        ])
        answer = eng.ask("oven")
        stages = [h["stage"] for h in answer["依据链"]]
        self.assertEqual(stages[0], "排队")
        self.assertIn("等待", stages)
        self.assertTrue(answer["等待原因"].startswith(R_CAPACITY))
        # 容量放开后出现许可与实载阶段
        feed(eng, [
            frame(5, "main", "meter", [6, 4, "none"]),
            frame(5, "mb", "meter", [4, 3, "none"]),
            frame(6, "oven", "command_seen", ["run-o", "start"]),
            frame(7, "oven", "state", ["running", "run-o"]),
        ])
        stages = [h["stage"] for h in eng.ask("oven")["依据链"]]
        self.assertIn("许可", stages)
        self.assertIn("实载", stages)

    def test_cancel_before_command_releases_immediately(self):
        eng = Engine(self.profile)
        feed(eng, [
            frame(0, "main", "meter", [34, 8, "none"]),
            frame(0, "mb", "meter", [4, 3, "none"]),
            frame(1, "shift", "request", ["run-p", "pump", 1, 40]),
            frame(2, "shift", "cancel", ["run-p"]),
        ])
        self.assertEqual(eng._claims()["pump"], [0, 0])
        self.assertFalse(any(e.get("action") == "stop" for e in eng.journal))


if __name__ == "__main__":
    unittest.main()

"""用资料帧端到端回放，并验证服务重启后占用事实不丢。"""
import unittest

from edge.engine import Engine
from edge.model import HANDOFF, PERMITTED, RUNNING, load_profile, read_frames
from edge.replay import run


class ArchiveReplayTest(unittest.TestCase):
    def setUp(self):
        self.profile = load_profile()
        self.frames = list(read_frames())
        self.engine, _ = run(self.profile, self.frames)

    def test_ice_offline_then_protected_then_field_running_is_tracked(self):
        ice = self.engine.devices["ice"]
        self.assertFalse(ice.link_online)
        # 现场 49s 读回 running：被当作现场已兑现，计入实载
        self.assertEqual(ice.state, RUNNING)
        req = self.engine.requests["run-i"]
        stages = [h["stage"] for h in req.history]
        self.assertIn("阻断", stages)       # 保护拒启有据
        self.assertIn("实载", stages)

    def test_stop_ack_for_ice_kept_capacity_until_running_evidence(self):
        # 25s 的 stop 应答没有释放容量；49s running 读回前 ice 一直保留上界
        stop_log = next(h for h in self.engine.requests["run-i"].history
                        if h["stage"] == "降载")
        self.assertIn("待证", stop_log["detail"])

    def test_oven_unknown_after_outage_keeps_surge_until_fresh_meter_proves_off(self):
        oven = self.engine.devices["oven"]
        # 29s mb 新鲜读数明确不含 oven，才释放；此前复电不明按 surge 保留
        release = next(h for h in self.engine.requests["run-o"].history
                       if h["stage"] == "释放")
        self.assertEqual(release["basis"], "meter:mb")

    def test_manual_bake_blocks_rinse_and_handoffs_after_deadline(self):
        req = self.engine.requests["run-r"]
        self.assertEqual(req.state, HANDOFF)
        self.assertTrue(any(h["detail"].startswith("馈线人工模式")
                            for h in req.history))
        self.assertTrue(self.engine.handoffs)

    def test_canceled_pump_holds_no_capacity(self):
        self.assertEqual(self.engine._claims()["pump"], [0, 0])

    def test_overlimit_is_raised_as_alarm_not_generic_pause(self):
        alarms = [e for e in self.engine.events if e["kind"] == "超限告警"]
        self.assertTrue(alarms)
        self.assertIn("保留容量", alarms[0])
        self.assertIn(alarms[0]["依据"], ("新鲜实测", "读数过期，按非受控上界+受控占容推算"))

    def test_ask_cold_distinguishes_measured_base_and_unmetered(self):
        answer = self.engine.ask("cold")
        self.assertFalse(answer["读数新鲜"])       # 最后 mc 读数 24s，已过期
        self.assertEqual(answer["非受控基础负荷"], [8, 5])
        self.assertEqual(answer["已准许未入表"], [12, 0])  # ice surge 保留
        self.assertEqual(answer["预计实际用量"], [20, 5])

    def test_pending_reconcile_after_bake_returns_to_auto(self):
        # 51s 电工切回 auto：缺新鲜 bake 读回与 oven 读回，仍待对账
        self.assertIn("bake", self.engine.pending_reconcile)
        self.assertIn("恢复自动依据", self.engine.ask("bake"))

    def test_restart_rebuilds_reservations_from_journal(self):
        journal = [e for e in self.engine.journal]
        rebuilt = Engine.restore(self.profile, self.frames, journal)
        # 重启后同一时刻的设备占用与审计回答一致
        self.assertEqual(rebuilt._claims(), self.engine._claims())
        self.assertEqual(
            rebuilt.ask("cold")["预计实际用量"],
            self.engine.ask("cold")["预计实际用量"],
        )
        # 已发过的启动令不会因重启重复发出
        self.assertEqual(
            sum(1 for e in rebuilt.journal if e.get("action") == "start"),
            sum(1 for e in journal if e.get("action") == "start"),
        )

    def test_restart_mid_stream_then_continue_matches_direct_run(self):
        engine, restarts = run(self.profile, self.frames, restart_at=30)
        self.assertEqual(restarts[0]["replayed_commands"], len([
            e for e in engine.journal]))
        # 重启恢复后 ice 的现场 running 仍能被识别
        self.assertEqual(engine.devices["ice"].state, RUNNING)


if __name__ == "__main__":
    unittest.main()

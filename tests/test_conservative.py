"""保守占容：看不见就按上界保留，证据释放，复电不明负荷不丢。"""
import unittest

from edge.engine import Engine
from edge.model import PERMITTED, RELEASED, RUNNING, STOPPING, load_profile


def feed(engine, frames):
    """按 received 时刻逐帧送入，并在每个时刻帧处理完后决策/对账。"""
    last = -1
    for f in frames:
        if f["received"] != last:
            if last >= 0:
                engine.tick(last)
            last = f["received"]
        engine.process_frame(f)
    if last >= 0:
        engine.tick(last)


def frame(received, source, typ, args, captured=None, arrival=1):
    return {"arrival": arrival, "received": received,
            "captured": received if captured is None else captured,
            "source": source, "type": typ, "args": args}


class ConservativeCapacityTest(unittest.TestCase):
    def setUp(self):
        self.profile = load_profile()

    def test_start_command_keeps_surge_reservation_without_any_readback(self):
        eng = Engine(self.profile)
        feed(eng, [
            frame(0, "mb", "meter", [4, 3, "none"]),
            frame(0, "main", "meter", [9, 8, "none"]),
            frame(1, "shift", "request", ["run-o", "oven", 1, 20]),
            frame(2, "oven", "command_seen", ["run-o", "start"]),
        ])
        self.assertEqual(eng.devices["oven"].state, PERMITTED)
        self.assertEqual(eng._claims()["oven"], [13, 0])  # surge 全额保留
        proj = eng._projections()["mb"]
        self.assertEqual(proj.admitted, [13, 0])

    def test_stop_ack_without_evidence_does_not_release_capacity(self):
        eng = Engine(self.profile)
        feed(eng, [
            frame(0, "mb", "meter", [4, 3, "none"]),
            frame(0, "main", "meter", [9, 8, "none"]),
            frame(1, "shift", "request", ["run-o", "oven", 1, 20]),
            frame(2, "oven", "command_seen", ["run-o", "start"]),
            frame(3, "oven", "command_seen", ["run-o", "stop"]),
        ])
        self.assertEqual(eng.devices["oven"].state, STOPPING)
        # 只有控制器应答：不能把同一份余量再承诺给下一台
        self.assertEqual(eng._claims()["oven"], [13, 0])

    def test_fresh_meter_excluding_device_releases_but_stale_does_not(self):
        eng = Engine(self.profile)
        feed(eng, [
            frame(1, "shift", "request", ["run-o", "oven", 1, 40]),
            frame(2, "oven", "command_seen", ["run-o", "start"]),
            frame(9, "mb", "meter", [4, 6, "none"]),
        ])
        self.assertEqual(eng.devices["oven"].state, RELEASED)
        self.assertEqual(eng._claims()["oven"], [0, 0])
        # 读数过期后，释放结论仍然成立（没有新的发令推翻它）
        eng.tick(30)
        self.assertEqual(eng.devices["oven"].state, RELEASED)

    def test_state_idle_readback_releases_capacity(self):
        eng = Engine(self.profile)
        feed(eng, [
            frame(0, "mc", "meter", [5, 5, "none"]),
            frame(0, "main", "meter", [9, 8, "none"]),
            frame(1, "shift", "request", ["run-i", "ice", 1, 60]),
            frame(2, "ice", "command_seen", ["run-i", "start"]),
            frame(3, "ice", "state", ["idle", "run-i"]),
        ])
        # idle 读回先释放；请求仍在窗口内，释放当拍不立即重发（避免同拍
        # 矛盾命令），下一拍重新兑现。释放阶段必须留在依据链里可回查。
        stages = [h["stage"] for h in eng.requests["run-i"].history]
        self.assertIn("释放", stages)
        self.assertEqual(eng.devices["ice"].state, RELEASED)
        eng.tick(4)
        self.assertEqual(eng.devices["ice"].state, PERMITTED)
        # 若请求已过截止，释放后不再重发，容量保持为 0
        eng2 = Engine(self.profile)
        feed(eng2, [
            frame(0, "mc", "meter", [5, 5, "none"]),
            frame(0, "main", "meter", [9, 8, "none"]),
            frame(1, "shift", "request", ["run-i", "ice", 1, 2]),
            frame(2, "ice", "command_seen", ["run-i", "start"]),
            frame(3, "ice", "state", ["idle", "run-i"]),
        ])
        self.assertEqual(eng2.devices["ice"].state, RELEASED)
        self.assertEqual(eng2._claims()["ice"], [0, 0])

    def test_restored_power_treats_unseen_running_device_as_possible_load(self):
        eng = Engine(self.profile)
        feed(eng, [
            frame(1, "shift", "request", ["run-o", "oven", 1, 60]),
            frame(2, "oven", "command_seen", ["run-o", "start"]),
            frame(3, "oven", "state", ["running", "run-o"]),
            frame(10, "site", "power", ["outage"]),
            frame(13, "site", "power", ["restored"]),
        ])
        dev = eng.devices["oven"]
        # 复电后状态不明：按 surge 上界保留，启动时刻不明则持续占 surge
        self.assertEqual(dev.state, PERMITTED)
        self.assertTrue(dev.post_outage_unknown)
        self.assertEqual(eng._claims()["oven"], [13, 0])
        eng.tick(20)
        self.assertEqual(eng._claims()["oven"], [13, 0])

    def test_compressor_protection_window_blocks_start_and_recovers(self):
        eng = Engine(self.profile)
        feed(eng, [
            frame(0, "mc", "meter", [5, 5, "none"]),
            frame(0, "main", "meter", [9, 8, "none"]),
            frame(1, "shift", "request", ["run-i", "ice", 1, 80]),
            frame(10, "site", "power", ["outage"]),
            frame(13, "site", "power", ["restored"]),
        ])
        # 13 + 24 = 37s 前保护拒启
        eng.tick(20)
        self.assertEqual(eng.devices["ice"].protected_until, 37)
        self.assertTrue(eng.requests["run-i"].reason.startswith("压缩机保护"))
        # 保护结束且容量允许时自动重新兑现，不把请求丢给电工
        feed(eng, [
            frame(37, "mc", "meter", [5, 5, "none"]),
            frame(37, "main", "meter", [9, 8, "none"]),
        ])
        eng.tick(38)
        self.assertEqual(eng.devices["ice"].state, PERMITTED)

    def test_meter_inclusion_confirms_running_even_without_device_state(self):
        eng = Engine(self.profile)
        feed(eng, [
            frame(0, "mb", "meter", [4, 3, "none"]),
            frame(0, "main", "meter", [9, 8, "none"]),
            frame(1, "shift", "request", ["run-o", "oven", 1, 60]),
            frame(2, "oven", "command_seen", ["run-o", "start"]),
            frame(5, "mb", "meter", [13, 0, "oven"]),
        ])
        self.assertEqual(eng.devices["oven"].state, RUNNING)

    def test_stale_meter_reserves_full_unmetered_upper_and_keeps_admitting(self):
        eng = Engine(self.profile)
        feed(eng, [
            frame(0, "mc", "meter", [5, 5, "none"]),
            frame(1, "shift", "request", ["run-p", "pump", 1, 60]),
        ])
        # t=9 读数过期：cold 上界 [8,5] + pump surge [10,0] = [18,5] <= [21,20,32]
        eng.tick(9)
        self.assertFalse(eng._projections()["mc"].fresh)
        self.assertEqual(eng._projections()["mc"].projected, [18, 5])
        cmd = [e for e in eng.journal if e.get("rid") == "run-p" and e.get("action") == "start"]
        self.assertTrue(cmd)  # 仍能证明余量的馈线继续接单


if __name__ == "__main__":
    unittest.main()

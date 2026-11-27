"""本地模拟联调：表计/控制器持续上报下的完整控制闭环。"""
import unittest

from edge.model import PERMITTED, PROTECTED, RUNNING
from edge.simulator import Simulator
from edge.model import load_profile


class SimulatorTest(unittest.TestCase):
    def setUp(self):
        self.profile = load_profile()

    def test_full_closed_loop_admits_confirms_and_meters_running_device(self):
        sim = Simulator(self.profile)
        def scenario(s):
            if s.t == 1:
                s.request("run-o", "oven", 1, 40)
        engine = sim.run(12, scenario)
        # 命令 -> 控制器应答 -> 设备 running -> 表计包含 oven 的完整链路
        self.assertEqual(engine.devices["oven"].state, RUNNING)
        mb = engine.readings["mb"]
        self.assertIn("oven", mb.included)
        self.assertGreater(mb.power[0], 0)

    def test_compressor_refuses_during_protection_then_re_fulfills_request(self):
        sim = Simulator(self.profile)
        def scenario(s):
            if s.t == 1:
                s.request("run-i", "ice", 1, 80)
            if s.t == 10:
                s.power_event("outage")
            if s.t == 13:
                s.power_event("restored")
        engine = sim.run(45, scenario)
        states = [e["kind"] for e in engine.events]
        # 保护期内出现过拒启，请求没有被交电工
        self.assertEqual(engine.requests["run-i"].state, RUNNING)
        self.assertNotIn("交电工", states)
        self.assertGreaterEqual(engine.devices["ice"].start_t, 37)

    def test_offline_device_keeps_upper_bound_without_controller_ack(self):
        sim = Simulator(self.profile)
        def scenario(s):
            if s.t == 1:
                s.request("run-p", "pump", 1, 40)
                s.plant["pump"].offline = True
        engine = sim.run(6, scenario)
        # 服务发了令但现场无应答：占用仍按 surge 上界保留
        self.assertEqual(engine.devices["pump"].state, PERMITTED)
        self.assertEqual(engine._claims()["pump"], [10, 0])

    def test_meters_report_every_period_and_engine_uses_their_evidence(self):
        sim = Simulator(self.profile, meter_period=4)
        engine = sim.run(9)
        captured = [r.captured for r in engine.readings.values()]
        self.assertTrue(all(c % 4 == 0 for c in captured))
        self.assertTrue(all(engine.ask(f)["表计"] for f in ("bake", "cold")))


if __name__ == "__main__":
    unittest.main()

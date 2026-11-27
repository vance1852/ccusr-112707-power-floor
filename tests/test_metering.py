"""表计口径核算：新鲜/过期读数、分相不借容量、总表分表重叠范围。"""
import unittest

from edge.model import (
    Reading, fits, load_profile, project, entry_unmetered, unmetered_for,
)


class MeterProjectionTest(unittest.TestCase):
    def setUp(self):
        self.profile = load_profile()

    def test_fresh_reading_gives_measured_base_and_headroom(self):
        proj = project(self.profile, "mb", 0,
                       Reading("mb", 0, [4, 3], frozenset()), {})
        self.assertTrue(proj.fresh)
        self.assertEqual(proj.measured, [4, 3])
        self.assertEqual(proj.base, [4, 3])
        self.assertEqual(proj.projected, [4, 3])
        # bake: A 限 18，B 限 16，total 限 26
        self.assertEqual(proj.headroom, [14, 13, 19])

    def test_included_controlled_device_is_subtracted_from_base_not_double_counted(self):
        # 读数明确包含 oven（启动时刻即读数时刻，按 surge 13A 计）
        proj = project(self.profile, "mb", 10,
                       Reading("mb", 10, [13, 0], frozenset({"oven"})),
                       {"oven": [13, 0]})
        self.assertEqual(proj.base, [0, 0])          # 实测全是受控设备
        self.assertEqual(proj.admitted, [0, 0])      # 已入表，不重复加
        self.assertEqual(proj.projected, [13, 0])    # 预计用量以实测为准

    def test_admitted_but_unmetered_load_is_added(self):
        proj = project(self.profile, "mb", 0,
                       Reading("mb", 0, [4, 3], frozenset()),
                       {"oven": [13, 0]})
        self.assertEqual(proj.admitted, [13, 0])
        # 新鲜读数：实测 [4,3] + 未入表的 oven [13,0]
        self.assertEqual(proj.projected, [17, 3])
        self.assertEqual(proj.headroom, [1, 13, 6])

    def test_stale_reading_falls_back_to_unmetered_upper_bound(self):
        old = Reading("mb", 0, [4, 3], frozenset())
        proj = project(self.profile, "mb", 9, old, {"oven": [13, 0]})
        self.assertFalse(proj.fresh)
        self.assertIsNone(proj.measured)
        # 过期即不信旧测量：基础负荷取现场非受控上界 bake [9, 6]
        self.assertEqual(proj.base, unmetered_for(self.profile, "bake"))
        self.assertEqual(proj.projected, [22, 6])
        self.assertIn("A", proj.binding)  # 22 > 18

    def test_entry_unmetered_upper_is_sum_of_direct_and_feeders(self):
        # entry_direct[2,6] + bake[9,6] + cold[8,5]
        self.assertEqual(entry_unmetered(self.profile), [19, 17])

    def test_single_phase_capacity_cannot_be_borrowed_from_another_phase(self):
        # A 相只剩 1，B 相还很宽：2A 的单相设备不能借 B 相
        proj = project(self.profile, "mb", 0,
                       Reading("mb", 0, [4, 3], frozenset()),
                       {"oven": [13, 0]})
        self.assertEqual(proj.headroom[0], 1)
        self.assertFalse(fits(proj, [2, 0]))
        self.assertTrue(fits(proj, [0, 3]))

    def test_total_constraint_can_bind_even_when_each_phase_fits(self):
        # entry total 限 62，低于两相之和 72
        proj = project(self.profile, "main", 0,
                       Reading("main", 0, [30, 30], frozenset()), {})
        self.assertEqual(proj.headroom[0], 6)
        self.assertEqual(proj.headroom[1], 6)
        self.assertEqual(proj.headroom[2], 2)
        self.assertFalse(fits(proj, [3, 0]))  # 逐相够，total 不够

    def test_sub_meter_scope_excludes_other_feeder_devices(self):
        # mc 只覆盖 cold，oven（bake）的占用不得进入 mc 口径
        proj = project(self.profile, "mc", 0,
                       Reading("mc", 0, [5, 5], frozenset()),
                       {"oven": [13, 0], "ice": [12, 0]})
        self.assertEqual(proj.admitted, [12, 0])
        main = project(self.profile, "main", 0,
                       Reading("main", 0, [9, 8], frozenset()),
                       {"oven": [13, 0], "ice": [12, 0]})
        self.assertEqual(main.admitted, [25, 0])  # 总表口径两台都计
        self.assertEqual(main.projected, [34, 8])


if __name__ == "__main__":
    unittest.main()

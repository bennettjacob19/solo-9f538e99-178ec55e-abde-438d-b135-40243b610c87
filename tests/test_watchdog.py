"""看门狗计时/配置纯函数的标准库单元测试：python -m unittest discover -s tests -v"""

import unittest

from app import watchdog as wd


class UnresponsiveBaseTests(unittest.TestCase):
    """连续无响应计时起点：最近一次成功探测；尚未探测成功则试启动时刻。"""

    def test_no_probe_yet_times_from_trial_start(self):
        base = wd.unresponsive_base(None, None, trial_boot_id=5, trial_started_ts=100.0)
        self.assertEqual(base, 100.0)

    def test_matching_probe_times_from_last_ok(self):
        base = wd.unresponsive_base(5, 140.0, trial_boot_id=5, trial_started_ts=100.0)
        self.assertEqual(base, 140.0)

    def test_old_boot_probe_does_not_count(self):
        # 旧启动号的成功探测不得影响后续试启动：仍从试启动时刻计时
        base = wd.unresponsive_base(4, 140.0, trial_boot_id=5, trial_started_ts=100.0)
        self.assertEqual(base, 100.0)

    def test_missing_timestamp_falls_back_to_trial_start(self):
        base = wd.unresponsive_base(5, None, trial_boot_id=5, trial_started_ts=100.0)
        self.assertEqual(base, 100.0)


class ConfigTests(unittest.TestCase):
    def test_defaults_present(self):
        self.assertEqual(wd.CONFIG_DEFAULTS["wd_cfg_unresponsive_timeout_ms"], 5000)
        self.assertEqual(wd.CONFIG_DEFAULTS["wd_cfg_cold_start_delay_ms"], 0)

    def test_cfg_short_mapping(self):
        cfg = dict(wd.CONFIG_DEFAULTS)
        short = wd.cfg_short(cfg)
        self.assertEqual(short["unresponsive_timeout_ms"], 5000)
        self.assertEqual(short["probe_interval_ms"], 500)
        self.assertEqual(short["probe_timeout_ms"], 1000)
        self.assertEqual(short["cold_start_delay_ms"], 0)

    def test_probe_base_loopback_for_wildcard(self):
        self.assertEqual(wd.probe_base("0.0.0.0", 8000), "http://127.0.0.1:8000")
        self.assertEqual(wd.probe_base("127.0.0.1", 9000), "http://127.0.0.1:9000")


if __name__ == "__main__":
    unittest.main()

import json
import os
import tempfile
import unittest

from eve_mm.config import load_config, Config, LiveConfig, RiskConfig


class TestConfigDefaults(unittest.TestCase):
    def test_defaults_when_no_file(self):
        cfg = load_config("/nonexistent/path/config.json")
        self.assertIsInstance(cfg, Config)
        self.assertFalse(cfg.live.enabled)          # paper mode by default
        self.assertFalse(cfg.risk.kill_switch)
        self.assertEqual(cfg.regions, [10000002])   # Jita
        self.assertAlmostEqual(cfg.fees.broker_fee_pct, 0.02)

    def test_live_trading_gating(self):
        cfg = Config()
        # disabled + kill off -> not allowed
        cfg.live.enabled = False
        cfg.risk.kill_switch = False
        self.assertFalse(cfg.live_trading_allowed)
        # enabled but kill-switch ON -> not allowed
        cfg.live.enabled = True
        cfg.risk.kill_switch = True
        self.assertFalse(cfg.live_trading_allowed)
        # enabled + kill off -> allowed
        cfg.risk.kill_switch = False
        self.assertTrue(cfg.live_trading_allowed)


class TestConfigLoading(unittest.TestCase):
    def test_load_from_file(self):
        data = {
            "regions": [10000002, 10000043],
            "fees": {"broker_fee_pct": 0.05, "sales_tax_pct": 0.03},
            "risk": {"max_isk_per_item": 123},
            "live_trading": {"enabled": True},
            "strategies": {"spread_capture": {"min_spread_pct": 0.1}},
            "unknown_section": {"x": 1},
        }
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
            json.dump(data, f)
            path = f.name
        try:
            cfg = load_config(path)
            self.assertEqual(cfg.regions, [10000002, 10000043])
            self.assertAlmostEqual(cfg.fees.broker_fee_pct, 0.05)
            self.assertEqual(cfg.risk.max_isk_per_item, 123)
            self.assertTrue(cfg.live.enabled)
            self.assertEqual(cfg.strategies["spread_capture"]["min_spread_pct"], 0.1)
        finally:
            os.unlink(path)

    def test_build_ignores_unknown_keys(self):
        from eve_mm.config import _build
        obj = _build(RiskConfig, {"max_isk_per_item": 5, "bogus": 99})
        self.assertEqual(obj.max_isk_per_item, 5)
        self.assertFalse(hasattr(obj, "bogus"))


if __name__ == "__main__":
    unittest.main()
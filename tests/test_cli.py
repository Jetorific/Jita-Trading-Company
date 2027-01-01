"""Tests for the CLI entry point (parser wiring + command handlers)."""
import unittest
from unittest import mock

from eve_mm.cli import build_parser


class TestCliParser(unittest.TestCase):
    def test_web_command_exists_with_defaults(self):
        args = build_parser().parse_args(["web"])
        self.assertEqual(args.command, "web")
        self.assertEqual(args.host, "127.0.0.1")
        self.assertEqual(args.port, 8777)

    def test_web_command_options(self):
        args = build_parser().parse_args(["web", "--host", "0.0.0.0", "--port", "9000"])
        self.assertEqual(args.host, "0.0.0.0")
        self.assertEqual(args.port, 9000)

    def test_web_handler_is_registered(self):
        # Parsing "web" succeeding already proves the subcommand is registered;
        # also confirm the handler exists on the cli module.
        from eve_mm import cli
        self.assertTrue(hasattr(cli, "cmd_web"))

    def test_backtest_fill_model_includes_queue(self):
        args = build_parser().parse_args(
            ["backtest", "--strategy", "spread_capture", "--fill-model", "queue"])
        self.assertEqual(args.fill_model, "queue")

    def test_backtest_rejects_unknown_fill_model(self):
        with self.assertRaises(SystemExit):
            build_parser().parse_args(
                ["backtest", "--strategy", "x", "--fill-model", "bogus"])

    def test_backtest_order_duration_days_default_and_override(self):
        args = build_parser().parse_args(["backtest", "--strategy", "spread_capture"])
        self.assertEqual(args.order_duration_days, 90.0)
        args = build_parser().parse_args(
            ["backtest", "--strategy", "spread_capture", "--order-duration-days", "30"])
        self.assertEqual(args.order_duration_days, 30.0)

    def test_backtest_price_improvement_default_and_flag(self):
        args = build_parser().parse_args(["backtest", "--strategy", "spread_capture"])
        self.assertFalse(args.price_improvement)
        args = build_parser().parse_args(
            ["backtest", "--strategy", "spread_capture", "--price-improvement"])
        self.assertTrue(args.price_improvement)

    def test_record_price_improvement_flag(self):
        args = build_parser().parse_args(["record", "--price-improvement"])
        self.assertTrue(args.price_improvement)


class TestCmdWeb(unittest.TestCase):
    def test_cmd_web_delegates_to_run_web(self):
        from eve_mm import cli
        args = mock.Mock(config="config/config.json", host="127.0.0.1", port=8777)
        with mock.patch("eve_mm.web.server.run_web", return_value=0) as m:
            rc = cli.cmd_web(args)
        self.assertEqual(rc, 0)
        m.assert_called_once_with(config_path="config/config.json",
                                   host="127.0.0.1", port=8777)


if __name__ == "__main__":
    unittest.main()
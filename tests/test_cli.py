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
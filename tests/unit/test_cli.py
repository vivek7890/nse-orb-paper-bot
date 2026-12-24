import contextlib
import io
import os
import tempfile
import unittest
from pathlib import Path

from unittest import mock

from trading_bot.app import cli
from trading_bot.app.cli import read_env_file


class EnvFileTests(unittest.TestCase):
    def test_reads_values_and_refuses_world_readable(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / ".env"
            p.write_text("# c\nexport ANGEL_API_KEY=abc\nANGEL_PIN='1234'\n\nJUNK\n")
            os.chmod(p, 0o600)
            self.assertEqual(read_env_file(p), {"ANGEL_API_KEY": "abc", "ANGEL_PIN": "1234"})
            os.chmod(p, 0o644)
            with self.assertRaises(SystemExit):
                read_env_file(p)



class BrokerCheckTests(unittest.TestCase):
    """``check`` logs in to the configured order broker and only reads its books."""

    def adapter(self):
        a = mock.MagicMock()
        a.__enter__.return_value = a
        a.order_book.return_value = [1, 2]
        a.position_book.return_value = []
        a.unmanaged_positions = []
        a.broker_name = "fivepaisa"
        return a

    def test_read_only_and_logs_out(self):
        a = self.adapter()
        with mock.patch("trading_bot.brokers.adapter.BrokerAdapter", return_value=a) as build:
            with contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertTrue(cli._check_broker("fivepaisa", {}, []))
        self.assertIn("nothing sent", out.getvalue())
        build.assert_called_once_with("fivepaisa", {}, [])
        called = {c[0] for c in a.mock_calls}
        self.assertEqual(called, {"__enter__", "order_book", "position_book", "__exit__"})  # no place/cancel

    def test_failure_is_reported_not_raised(self):
        from trading_bot.brokers.fivepaisa.client import FivePaisaError

        with mock.patch("trading_bot.brokers.adapter.BrokerAdapter", side_effect=FivePaisaError("missing env")):
            with contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertFalse(cli._check_broker("fivepaisa", {}, []))
        self.assertIn("FAILED", out.getvalue())


if __name__ == "__main__":
    unittest.main()

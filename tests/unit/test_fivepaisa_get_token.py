"""get_token: 5paisa browser (OAuth) login -> RequestToken -> GetAccessToken -> FIVEPAISA_ACCESS_TOKEN."""

import base64
import contextlib
import io
import json
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from urllib.parse import parse_qs, urlsplit

from trading_bot.brokers.fivepaisa import get_token as gt
from trading_bot.brokers.fivepaisa.client import FivePaisaError, exchange_request_token


def _jwt(claims):
    enc = lambda d: base64.urlsafe_b64encode(json.dumps(d).encode()).decode().rstrip("=")  # noqa: E731
    return f"{enc({'alg': 'HS256'})}.{enc(claims)}.c2ln"


ACCESS = _jwt({"RedirectServer": "A", "exp": 1_900_000_000})
USER_KEY = "FAKEKEY00000000000000000000000000"  # FIVEPAISA_CLIENT_ID: the API key


class _Resp(io.BytesIO):
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class FakeFivePaisa:
    def __init__(self, reply):
        self.reply, self.calls = reply, []

    def __call__(self, req, timeout, context):
        assert context.check_hostname  # TLS verification on
        self.calls.append((req.full_url, {k.lower(): v for k, v in req.header_items()}, json.loads(req.data)))
        return _Resp(json.dumps({"head": {}, "body": self.reply}).encode())


class ExchangeTests(unittest.TestCase):
    def test_get_access_token_request_and_reply(self):
        fake = FakeFivePaisa({"Message": "Success", "AccessToken": ACCESS, "ClientCode": "5055"})
        self.assertEqual(exchange_request_token("UK", "EK", "UID", " RT1 ", urlopen=fake), (ACCESS, "5055"))
        url, headers, payload = fake.calls[0]
        self.assertEqual(url, "https://openapi.5paisa.com/VendorsAPI/Service1.svc/GetAccessToken")
        self.assertEqual(payload, {"head": {"Key": "UK"}, "body": {"RequestToken": "RT1", "EncryKey": "EK", "UserId": "UID"}})
        self.assertNotIn("authorization", headers)

    def test_refused(self):
        with self.assertRaisesRegex(FivePaisaError, "access token refused: Invalid request token"):
            exchange_request_token("UK", "EK", "UID", "RT", urlopen=FakeFivePaisa({"Message": "Invalid request token"}))
        with self.assertRaises(FivePaisaError):
            exchange_request_token("UK", "EK", "UID", "  ", urlopen=FakeFivePaisa({}))


class RedirectParsingTests(unittest.TestCase):
    def test_login_url(self):
        q = parse_qs(urlsplit(gt.login_url("UKEY", "http://127.0.0.1:8765/callback", "st8")).query)
        self.assertEqual(q, {"VendorKey": ["UKEY"], "ResponseURL": ["http://127.0.0.1:8765/callback"], "state": ["st8"]})
        self.assertTrue(gt.login_url("k", "u", "s").startswith("https://dev-openapi.5paisa.com/WebVendorLogin/VLogin/Index?"))

    def test_callback_handler(self):
        self.assertEqual(gt.handle_callback("/callback?RequestToken=RT9&state=S1", "S1"), (200, mock.ANY, "RT9"))
        self.assertEqual(gt.handle_callback("/callback?requesttoken=RT9&STATE=S1", "S1")[2], "RT9")
        for path in ("/callback?RequestToken=RT9&state=OTHER", "/callback?RequestToken=RT9",
                     "/callback?state=S1", "/elsewhere?RequestToken=RT9&state=S1"):
            with self.subTest(path):
                status, _, token = gt.handle_callback(path, "S1")
                self.assertIn(status, (400, 404))
                self.assertIsNone(token)

    def test_pasted_address_or_token(self):
        self.assertEqual(gt.token_from_redirect("https://x.example/cb?RequestToken=RT1&state=S1", "S1"), "RT1")
        self.assertEqual(gt.token_from_redirect("https://x.example/cb?RequestToken=RT1", "S1"), "RT1")  # registered URL may drop state
        self.assertEqual(gt.token_from_redirect("  RT-bare  ", "S1"), "RT-bare")
        for bad in ("", "https://x.example/cb?RequestToken=RT1&state=EVIL", "https://x.example/cb?foo=1"):
            with self.subTest(bad), self.assertRaises(ValueError):
                gt.token_from_redirect(bad, "S1")


class EnvFileTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "alice.env"

    def write(self, text, mode=0o600):
        self.path.write_text(text)
        os.chmod(self.path, mode)

    def test_replaces_existing_line_and_keeps_600(self):
        self.write("A=1\n# FIVEPAISA_ACCESS_TOKEN=commented\nFIVEPAISA_ACCESS_TOKEN=old\nB=2\nFIVEPAISA_ACCESS_TOKEN=dup\n")
        gt.write_env_value(self.path, "FIVEPAISA_ACCESS_TOKEN", "new")
        self.assertEqual(self.path.read_text(),
                         "A=1\n# FIVEPAISA_ACCESS_TOKEN=commented\nFIVEPAISA_ACCESS_TOKEN=new\nB=2\n")
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)

    def test_appends_when_absent(self):
        self.write("A=1")
        gt.write_env_value(self.path, "FIVEPAISA_ACCESS_TOKEN", "new")
        self.assertEqual(self.path.read_text(), "A=1\nFIVEPAISA_ACCESS_TOKEN=new\n")


class MainTests(unittest.TestCase):
    ENV = "FIVEPAISA_APP_NAME=NSEBOT\nFIVEPAISA_CLIENT_ID=FAKEKEY00000000000000000000000000\nFIVEPAISA_ENCRYPTION_KEY=EK\nFIVEPAISA_USER_ID=UID\nFIVEPAISA_CLIENT_CODE=5055\nFIVEPAISA_PIN=1\n"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.env_file = Path(tmp.name) / ".env"
        self.env_file.write_text(self.ENV)
        os.chmod(self.env_file, 0o600)
        self.fake = FakeFivePaisa({"Message": "Success", "AccessToken": ACCESS, "ClientCode": "5055"})
        self.opened = []

    LANDED = "http://127.0.0.1:8765/callback?RequestToken=RT1"

    def run_main(self, *argv, wait_result="RT1", pasted=LANDED):
        self.prompts = []

        def wait(port, state, timeout):
            self.state = state
            return wait_result

        def prompt(msg):
            self.prompts.append(msg)
            return pasted

        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), mock.patch.dict(os.environ, {}, clear=True):
            code = gt.main(["--env-file", str(self.env_file), *argv], open_browser=lambda u: self.opened.append(u) or True,
                           prompt=prompt, wait=wait, urlopen=self.fake)
        return code, out.getvalue(), err.getvalue()

    def test_paste_is_the_default(self):
        code, out, err = self.run_main()
        self.assertEqual(code, 0)
        self.assertEqual(out, f"FIVEPAISA_ACCESS_TOKEN={ACCESS}\n")
        self.assertEqual(self.opened, [])                      # link printed for the user to open, not opened
        link = next(line.strip() for line in err.splitlines() if line.strip().startswith("https://"))
        q = parse_qs(urlsplit(link).query)
        self.assertEqual((q["VendorKey"], q["ResponseURL"]), ([USER_KEY], ["http://127.0.0.1:8765/callback"]))
        self.assertIn("does not load", err)
        self.assertEqual(len(self.prompts), 1)
        self.assertEqual(self.fake.calls[0][2]["body"]["RequestToken"], "RT1")
        self.assertFalse(hasattr(self, "state"))               # no callback server was started

    def test_paste_checks_state_when_present(self):
        with mock.patch.object(gt.secrets, "token_urlsafe", return_value="STATE1"):
            code, _, err = self.run_main(pasted="http://127.0.0.1:8765/callback?RequestToken=RT5&state=STATE1")
            self.assertEqual(code, 0)
            self.assertIn("state=STATE1", err)
            self.assertEqual(self.fake.calls[0][2]["body"]["RequestToken"], "RT5")
            self.fake.calls.clear()
            with self.assertRaisesRegex(SystemExit, "state does not match"):
                self.run_main(pasted="http://127.0.0.1:8765/callback?RequestToken=RT6&state=WRONG")
        self.assertEqual(self.fake.calls, [])  # a foreign login response is never exchanged

    def test_open_flag_and_modes_exclusive(self):
        self.run_main("--paste", "--open")
        self.assertEqual(len(self.opened), 1)
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
            gt.main(["--env-file", str(self.env_file), "--paste", "--callback"])

    def test_callback_mode_prints_token(self):
        code, out, err = self.run_main("--callback")
        self.assertEqual(code, 0)
        self.assertEqual(out, f"FIVEPAISA_ACCESS_TOKEN={ACCESS}\n")
        q = parse_qs(urlsplit(self.opened[0]).query)
        self.assertEqual((q["VendorKey"], q["ResponseURL"]), ([USER_KEY], ["http://127.0.0.1:8765/callback"]))
        self.assertEqual(q["state"], [self.state])
        self.assertEqual(self.fake.calls[0][2]["body"]["RequestToken"], "RT1")
        self.assertIn("expires", err)

    def test_write_puts_token_in_env_file_without_printing(self):
        code, out, err = self.run_main("--write")
        self.assertEqual((code, out), (0, ""))
        self.assertNotIn(ACCESS, err)
        self.assertIn(f"FIVEPAISA_ACCESS_TOKEN={ACCESS}\n", self.env_file.read_text())
        self.assertEqual(stat.S_IMODE(self.env_file.stat().st_mode), 0o600)

    def test_explicit_paste_with_your_command(self):
        code, out, _ = self.run_main("--write", "--paste", pasted="http://127.0.0.1:8765/callback?RequestToken=RT7")
        self.assertEqual((code, out), (0, ""))
        self.assertEqual(self.fake.calls[0][2]["body"]["RequestToken"], "RT7")
        self.assertIn(f"FIVEPAISA_ACCESS_TOKEN={ACCESS}", self.env_file.read_text())

    def test_custom_redirect_url_is_paste(self):
        self.run_main("--redirect-url", "https://example.com/r", pasted="https://example.com/r?RequestToken=RT8")
        self.assertEqual(self.fake.calls[0][2]["body"]["RequestToken"], "RT8")

    def test_failures_are_clear(self):
        with self.assertRaisesRegex(SystemExit, "without --callback"):
            self.run_main("--callback", wait_result=None)
        with self.assertRaisesRegex(SystemExit, "no RequestToken"):
            self.run_main(pasted="http://127.0.0.1:8765/callback?error=declined")
        self.fake.reply = {"Message": "Invalid Request Token"}
        with self.assertRaisesRegex(SystemExit, "about 30 seconds"):
            self.run_main()
        self.env_file.write_text(f"FIVEPAISA_CLIENT_ID={USER_KEY}\n")
        with self.assertRaisesRegex(SystemExit, "FIVEPAISA_ENCRYPTION_KEY, FIVEPAISA_USER_ID"):
            self.run_main()
        self.env_file.write_text("FIVEPAISA_APP_NAME=NSEBOT\n")
        with self.assertRaisesRegex(SystemExit, r"missing FIVEPAISA_CLIENT_ID \(or FIVEPAISA_USER_KEY\)"):
            self.run_main()

    def test_app_name_as_user_key_refused_before_login(self):
        self.env_file.write_text(self.ENV.replace(USER_KEY, "NSEBOT"))
        with self.assertRaisesRegex(SystemExit, "FIVEPAISA_CLIENT_ID is 6 characters long: that looks like the app name"):
            self.run_main()
        self.assertEqual(self.prompts, [])           # stopped before printing the login link
        self.assertEqual(self.fake.calls, [])

    def test_vendor_key_is_the_client_id(self):
        _, _, err = self.run_main()
        link = next(line.strip() for line in err.splitlines() if line.strip().startswith("https://"))
        self.assertTrue(link.startswith(
            "https://dev-openapi.5paisa.com/WebVendorLogin/VLogin/Index?VendorKey=FAKEKEY00000000000000000000000000&ResponseURL="))
        self.assertNotIn("NSEBOT", link)
        self.assertEqual(self.fake.calls[0][2]["head"], {"Key": USER_KEY})   # same key for GetAccessToken

    def test_vendor_key_override_for_the_link_only(self):
        _, _, err = self.run_main("--vendor-key", "client-code")
        self.assertIn("VendorKey=5055&", err)
        self.assertEqual(self.fake.calls[0][2]["head"], {"Key": USER_KEY})  # exchange still uses the API key
        _, _, err = self.run_main("--vendor-key", "OTHERKEY")
        self.assertIn("VendorKey=OTHERKEY&", err)

    def test_client_id_wins_over_user_key_name(self):
        self.env_file.write_text(self.ENV + "FIVEPAISA_USER_KEY=NSEBOT\n")
        _, _, err = self.run_main()
        self.assertIn("VendorKey=FAKEKEY00000000000000000000000000&", err)

    def test_user_key_still_used_when_no_client_id(self):
        self.env_file.write_text(self.ENV.replace("FIVEPAISA_CLIENT_ID=", "FIVEPAISA_USER_KEY="))
        _, _, err = self.run_main()
        self.assertIn("VendorKey=FAKEKEY00000000000000000000000000&", err)

    def test_warns_when_totp_secret_would_win(self):
        self.env_file.write_text(self.ENV + "FIVEPAISA_TOTP_SECRET=GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ\n")
        _, _, err = self.run_main()
        self.assertIn("ignores this token", err)


if __name__ == "__main__":
    unittest.main()


class BotUsesClientIdTests(unittest.TestCase):
    BASE = {"FIVEPAISA_ENCRYPTION_KEY": "EK", "FIVEPAISA_USER_ID": "UID", "FIVEPAISA_CLIENT_CODE": "5055",
            "FIVEPAISA_PIN": "1234", "FIVEPAISA_ACCESS_TOKEN": ACCESS}

    def test_credentials_take_client_id_as_api_key(self):
        from trading_bot.brokers.fivepaisa.client import FivePaisaCredentials, missing_fivepaisa_env
        env = dict(self.BASE, FIVEPAISA_CLIENT_ID=USER_KEY, FIVEPAISA_USER_KEY="NSEBOT")
        self.assertEqual(missing_fivepaisa_env(env), [])
        self.assertEqual(FivePaisaCredentials.from_env(env).user_key, USER_KEY)
        env = dict(self.BASE, FIVEPAISA_USER_KEY=USER_KEY)                    # older name still works
        self.assertEqual(FivePaisaCredentials.from_env(env).user_key, USER_KEY)
        self.assertEqual(missing_fivepaisa_env(self.BASE), ["FIVEPAISA_CLIENT_ID (or FIVEPAISA_USER_KEY)"])

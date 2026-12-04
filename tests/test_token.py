import os
import subprocess
import tempfile
import unittest
from unittest import mock

from src.omarchy_toggl import token


class TokenTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.env = mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": self.dir}, clear=False)
        self.env.start()
        os.environ.pop("TOGGL_API_TOKEN", None)
        self.nokeyring = mock.patch.object(token, "_secret_tool", return_value=None)
        self.nokeyring.start()

    def tearDown(self):
        self.env.stop()
        self.nokeyring.stop()

    def test_file_fallback_is_0600(self):
        self.assertEqual(token.set_token("abc123"), "file")
        path = token.token_file()
        self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)
        self.assertEqual(token.get_token(), ("abc123", "file"))

    def test_insecure_file_rejected(self):
        token.set_token("abc123")
        os.chmod(token.token_file(), 0o644)
        with self.assertRaises(token.TokenError):
            token.get_token()

    def test_env_and_missing(self):
        with self.assertRaises(token.TokenError):
            token.get_token()
        os.environ["TOGGL_API_TOKEN"] = "envtok"
        self.assertEqual(token.get_token(), ("envtok", "env"))

    def test_invalid_token(self):
        with self.assertRaises(token.TokenError):
            token.set_token("has space")

    def test_clear(self):
        token.set_token("abc")
        token.clear_token()
        self.assertFalse(token.token_file().exists())

    def test_logout_blocks_environment_and_keyring_until_explicit_login(self):
        os.environ["TOGGL_API_TOKEN"] = "environment-token"
        token.clear_token()
        with mock.patch.object(token, "_keyring_lookup", return_value="stale-secret") as lookup:
            with self.assertRaisesRegex(token.TokenError, "signed out"):
                token.get_token()
            lookup.assert_not_called()
        token.set_token("new-token")
        self.assertEqual(token.get_token(), ("new-token", "file"))

    def test_keyring_clear_failures_are_reported_and_access_stays_blocked(self):
        for failure in (subprocess.CompletedProcess([], 1), OSError("unavailable"),
                        subprocess.TimeoutExpired([], 5)):
            with self.subTest(failure=failure):
                token.set_token("old-token")
                os.environ["TOGGL_API_TOKEN"] = "environment-token"
                result = {"side_effect": failure} if isinstance(failure, Exception) else {"return_value": failure}
                with mock.patch.object(token, "_secret_tool", return_value="stub"), \
                        mock.patch.object(token.subprocess, "run", **result):
                    with self.assertRaisesRegex(token.TokenError, "keyring token removal failed"):
                        token.clear_token()
                self.assertFalse(token.token_file().exists())
                with self.assertRaisesRegex(token.TokenError, "signed out"):
                    token.get_token()

    def test_file_cleanup_failure_is_reported_and_access_stays_blocked(self):
        token.set_token("old-token")
        with mock.patch.object(token, "_file_remove", side_effect=OSError("cannot remove token")):
            with self.assertRaisesRegex(token.TokenError, "cannot remove token"):
                token.clear_token()
        with self.assertRaisesRegex(token.TokenError, "signed out"):
            token.get_token()

    def test_fallback_supersedes_stale_keyring_token(self):
        with mock.patch.object(token, "_keyring_store", return_value=False), \
                mock.patch.object(token, "_keyring_lookup", return_value="old-token"):
            self.assertEqual(token.set_token("new-token"), "file")
            self.assertEqual(token.get_token(), ("new-token", "file"))

    def test_failed_storage_keeps_old_credentials_disabled(self):
        token.set_token("old-token")
        with mock.patch.object(token, "_file_store", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                token.set_token("new-token")
        with self.assertRaisesRegex(token.TokenError, "signed out"):
            token.get_token()

    def test_unsafe_signout_marker_fails_closed(self):
        token.set_token("old-token")
        marker = token.token_file().parent / "signed-out"
        os.mkfifo(marker, 0o600)
        with self.assertRaisesRegex(token.TokenError, "cannot verify sign-in state"):
            token.get_token()


if __name__ == "__main__":
    unittest.main()

"""Credentials, cached account data and queued writes must share one identity."""

import io
import os
import tempfile
import threading
import unittest
from unittest import mock

from src.omarchy_toggl import cli, sync, token
from src.omarchy_toggl.api import Api, AuthError, NetError
from src.omarchy_toggl.sync import Engine, UsageError
from tests.fakes import ME, FakeOpener, entry, make_engine
from tests.test_cli import run


class AccountBoundaryTests(unittest.TestCase):
    def setUp(self):
        config = tempfile.TemporaryDirectory()
        self.addCleanup(config.cleanup)
        env = mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": config.name}, clear=False)
        env.start()
        self.addCleanup(env.stop)
        no_keyring = mock.patch.object(token, "_secret_tool", return_value=None)
        no_keyring.start()
        self.addCleanup(no_keyring.stop)
        self.opener = FakeOpener().on("GET", "/me", lambda p, b: ME)
        self.opener.on("GET", "/me/time_entries", lambda p, b: [])
        self.opener.on("POST", "/workspaces/7/time_entries", lambda p, b:
                       entry(50, b["start"], b.get("stop"), desc=b["description"], pid=b.get("project_id")))
        _, self.store = make_engine(self.opener)
        # Use the production credential factory so repeated operations must
        # notice logout or a token replacement, even on an existing Engine.
        self.engine = Engine(self.store)
        api = mock.patch.object(sync, "Api", side_effect=self.api)
        api.start()
        self.addCleanup(api.stop)
        token.set_token("account-a")
        self.engine.sync(force=True)
        self.opener.requests.clear()

    def api(self, value):
        return Api(value, opener=self.opener, sleep=lambda s: None)

    def offline_create(self):
        self.opener.offline = True
        self.engine.start("private queued work")
        self.opener.offline = False
        self.opener.requests.clear()
        return self.store.load()["pending"]

    def set_identity(self, me):
        self.opener.on("GET", "/me", lambda p, b: me)
        self.opener.on("GET", "/me/time_entries", lambda p, b: [])

    def change_account(self):
        token.set_token("account-b")
        self.set_identity({**ME, "id": 202})

    def test_new_queue_has_verified_owner(self):
        pending = self.offline_create()
        self.assertEqual(pending[0]["accountId"], ME["id"])

    def test_other_account_cannot_replay_or_mutate(self):
        pending = self.offline_create()
        self.change_account()
        for operation in (lambda: self.engine.sync(force=True, meta=True),
                          lambda: self.engine.start("new work"),
                          lambda: self.engine.fetch_range("2026-09-01", "2026-09-07")):
            with self.assertRaisesRegex(UsageError, "another Toggl account"):
                operation()
            self.assertEqual(self.store.load()["pending"], pending)
        self.assertTrue(all(r[0] == "GET" and r[1] == "/me" for r in self.opener.requests))
        # Signing back into the original account makes the retained work usable.
        token.set_token("account-a")
        self.set_identity(ME)
        self.engine.sync(force=True)
        self.assertEqual(self.store.load()["pending"], [])
        self.assertEqual(sum(r[0] == "POST" for r in self.opener.requests), 1)

    def test_rotated_token_for_same_account_verifies_before_replay(self):
        self.offline_create()
        token.set_token("rotated-account-a")
        self.engine.sync(force=True)
        self.assertEqual([r[0:2] for r in self.opener.requests[:2]],
                         [("GET", "/me"), ("POST", "/workspaces/7/time_entries")])
        self.assertEqual(self.store.load()["pending"], [])

    def test_changed_credentials_offline_cannot_use_cached_identity(self):
        pending = self.offline_create()
        self.change_account()
        self.opener.offline = True
        with self.assertRaises(NetError):
            self.engine.start("new work")
        self.assertEqual(self.store.load()["pending"], pending)
        self.assertTrue(all(r[0] == "GET" for r in self.opener.requests))

    def test_legacy_unowned_queue_is_preserved_and_blocked(self):
        pending = self.offline_create()
        pending[0].pop("accountId")
        state = self.store.load()
        state["pending"] = pending
        state["auth"].pop("credentialId")
        state["auth"]["user"].pop("id")
        self.store.save(state)
        with self.assertRaisesRegex(UsageError, "no verified account owner"):
            self.engine.sync(force=True)
        self.assertEqual(self.store.load()["pending"], pending)
        self.assertEqual([r[0:2] for r in self.opener.requests], [("GET", "/me")])

    def test_mixed_owners_block_the_entire_queue_before_any_write(self):
        pending = self.offline_create()
        state = self.store.load()
        state["pending"] += [{"op": "delete", "wid": 7, "id": 999, "accountId": 202}]
        self.store.save(state)
        with self.assertRaises(UsageError):
            self.engine.sync(force=True)
        self.assertEqual(self.opener.requests, [])
        self.assertEqual(self.store.load()["pending"][0], pending[0])

    def test_missing_identity_cannot_authorize_upload(self):
        self.offline_create()
        token.set_token("rotated-account-a")
        self.set_identity({**ME, "id": None})
        with self.assertRaises(AuthError):
            self.engine.sync(force=True)
        self.assertTrue(all(r[0] == "GET" for r in self.opener.requests))

    def test_account_switch_clears_cached_entries_aliases_and_workspace(self):
        state = self.store.load()
        state.update({"running": {"id": 123}, "entries": [{"id": 456}], "idAliases": {"-1": 456},
                      "ranges": {"old": {"entries": []}}, "dropped": [{"description": "private"}]})
        state["config"]["workspaceId"] = 999
        self.store.save(state)
        self.change_account()
        # A stop/continue cannot act on an entry from the previous account.
        with self.assertRaisesRegex(UsageError, "no timer"):
            self.engine.stop()
        state = self.store.load()
        self.assertIsNone(state["running"])
        self.assertEqual(state["entries"], [])
        self.assertFalse(state.get("idAliases"))
        self.assertFalse(state.get("dropped"))
        self.assertEqual(state["ranges"], {})
        self.assertIsNone(state["config"]["workspaceId"])
        self.assertEqual(state["auth"]["user"]["id"], 202)
        self.assertTrue(all(r[0] == "GET" for r in self.opener.requests))

    def test_cli_resolves_project_after_account_switch(self):
        self.change_account()
        projects = [{**ME["projects"][2], "id": 88}]
        self.set_identity({**ME, "id": 202, "projects": projects})
        code, out = run(["start", "work", "@stonks"], self.engine)
        self.assertEqual(code, 0, out)
        self.assertEqual(self.opener.requests[-1][3]["project_id"], 88)

    def test_login_refuses_other_account_before_storing_token(self):
        pending = self.offline_create()
        self.set_identity({**ME, "id": 202})
        with mock.patch.object(cli, "Api", side_effect=self.api), mock.patch("sys.stdin", io.StringIO("account-b\n")):
            code, out = run(["auth", "login", "--stdin"], self.engine)
        self.assertEqual(code, 2, out)
        self.assertEqual(token.get_token()[0], "account-a")
        self.assertEqual(self.store.load()["pending"], pending)
        self.assertTrue(all(r[0] == "GET" for r in self.opener.requests))

    def test_logout_cleanup_failure_blocks_cached_engine_and_environment(self):
        self.engine.start("private work")
        os.environ["TOGGL_API_TOKEN"] = "environment-token"
        with mock.patch.object(token, "_keyring_clear", side_effect=token.TokenError("clear failed")):
            code, out = run(["auth", "logout"], self.engine)
        self.assertEqual(code, 3, out)
        self.assertIn("clear failed", out["error"]["message"])
        state = self.store.load()
        self.assertFalse(state["auth"]["ok"])
        self.assertIsNone(state["running"])
        self.assertEqual(state["error"]["kind"], "auth")
        self.opener.requests.clear()
        for args in (["sync", "--force"], ["start", "background"], ["auth", "status"]):
            code, out = run(args, self.engine)
            self.assertEqual(code, 3, out)
        self.assertEqual(self.opener.requests, [])

    def test_explicit_login_reenables_access_after_signout(self):
        run(["auth", "logout"], self.engine)
        with mock.patch.object(cli, "Api", side_effect=self.api), mock.patch("sys.stdin", io.StringIO("account-a\n")):
            code, out = run(["auth", "login", "--stdin"], self.engine)
        self.assertEqual(code, 0, out)
        self.assertTrue(self.store.load()["auth"]["ok"])
        self.assertEqual(token.get_token()[0], "account-a")

    def test_logout_rechecks_pending_after_waiting_for_inflight_work(self):
        locked, release = threading.Event(), threading.Event()
        errors, result = [], []

        def writer():
            try:
                with self.store.locked():
                    locked.set()
                    if not release.wait(5):
                        raise TimeoutError("test did not release writer")
                    state = self.store.load()
                    state["pending"] = [{"op": "delete", "id": 9, "wid": 7, "accountId": ME["id"]}]
                    self.store.save(state)
            except Exception as exc:
                errors.append(exc)

        writing = threading.Thread(target=writer)
        writing.start()
        self.assertTrue(locked.wait(5))
        entered = threading.Event()
        original_locked = self.store.locked

        def waiting_lock():
            entered.set()
            return original_locked()

        with mock.patch.object(self.store, "locked", side_effect=waiting_lock):
            logging_out = threading.Thread(target=lambda: result.append(run(["auth", "logout"], self.engine)))
            logging_out.start()
            self.assertTrue(entered.wait(5))
            release.set()
            writing.join(5)
            logging_out.join(5)
        self.assertFalse(writing.is_alive())
        self.assertFalse(logging_out.is_alive())
        self.assertEqual(errors, [])
        code, out = result[0]
        self.assertEqual(code, 2, out)
        self.assertEqual(len(self.store.load()["pending"]), 1)
        self.assertEqual(token.get_token()[0], "account-a")

    def test_expected_account_blocks_queued_write_after_account_switch(self):
        # Simulate a foreground write queued while Account A was active, then
        # dispatched after Account B has signed in.
        self.set_identity({**ME, "id": 202})
        with mock.patch.object(cli, "Api", side_effect=self.api), mock.patch("sys.stdin", io.StringIO("account-b\n")):
            code, out = run(["auth", "login", "--stdin"], self.engine)
        self.assertEqual(code, 0, out)
        self.opener.requests.clear()
        code, out = run(["start", "--account", str(ME["id"]), "--", "Account A task"], self.engine)
        self.assertEqual(code, 2, out)
        self.assertIn("account changed", out["error"]["message"])
        # No entry was created on Account B.
        posts = [r for r in self.opener.requests if r[0] == "POST"]
        self.assertEqual(posts, [])
        self.assertIsNone(self.store.load()["running"])

    def test_expected_account_allows_matching_account(self):
        code, out = run(["start", "--account", str(ME["id"]), "--", "Account A task"], self.engine)
        self.assertEqual(code, 0, out)
        self.assertEqual(self.store.load()["running"]["description"], "Account A task")


if __name__ == "__main__":
    unittest.main()

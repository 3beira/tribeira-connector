"""The connector's hook mapping, hash, dry run and pairing, with no network.

The fake server binds 127.0.0.1 only: these tests run in a sandbox that has no
route out, and a test that reached the real service would send another person's
session ids there.
"""

from __future__ import annotations

import hashlib
import importlib.util
import inspect
import json
import os
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "tribeira_connector.py"
SPEC = importlib.util.spec_from_file_location("tribeira_connector", SCRIPT)
assert SPEC is not None and SPEC.loader is not None
connector = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(connector)


def hook(**fields):
    return {"session_id": "session-one", "cwd": "/private/place", **fields}


WORDS = {
    "SessionStart": "session_started",
    "UserPromptSubmit": "prompt_sent",
    "PreToolUse": "tool_started",
    "PostToolUse": "tool_done",
    "PostToolUseFailure": "tool_done",
    "PermissionRequest": "waiting_for_owner",
    "Stop": "idle",
    "StopFailure": "idle",
    "SessionEnd": "session_ended",
    "PreCompact": "compacted",
    "SubagentStart": "subagent_started",
    "SubagentStop": "subagent_finished",
    "Notification": "idle",
}


class HookMappingTests(unittest.TestCase):
    def test_each_hook_gives_its_fixed_word(self):
        for name, word in WORDS.items():
            with self.subTest(name=name):
                payload = hook(hook_event_name=name)
                if name == "Notification":
                    payload["notification_type"] = "idle_prompt"
                report = connector.from_hook(payload, "salt")
                assert report is not None
                self.assertEqual(report["event"], word)
        self.assertEqual(
            connector.from_hook(
                hook(hook_event_name="PreToolUse", tool_name="AskUserQuestion"), "salt"
            )["event"], "waiting_for_owner")
        self.assertEqual(
            connector.from_hook(
                hook(hook_event_name="PreToolUse", tool_name="ExitPlanMode"), "salt"
            )["event"], "plan_posted")
        self.assertEqual(
            connector.from_hook(
                hook(hook_event_name="Notification", notification_type="idle_prompt"), "salt"
            )["event"], "idle")

    def test_every_hook_in_hooks_json_has_a_word(self):
        names = json.loads(
            (SCRIPT.parent / "hooks" / "hooks.json").read_text())["hooks"]
        for name in names:
            with self.subTest(name=name):
                self.assertIn(name, WORDS)
                payload = hook(hook_event_name=name)
                if name == "Notification":
                    payload["notification_type"] = "idle_prompt"
                self.assertTrue(connector.from_hook(payload, "salt"))

    def test_nothing_from_the_payload_reaches_the_report(self):
        sentinel = "PROMPT-PATH-COMMAND-SECRET"
        payload = hook(
            hook_event_name="PostToolUseFailure", tool_name="Bash",
            tool_input={"command": sentinel}, tool_response={"stdout": sentinel},
            prompt=sentinel, cwd=sentinel, transcript_path=sentinel,
            last_assistant_message=sentinel, message=sentinel, error=sentinel)
        report = connector.from_hook(payload, "salt", now=2.0,
                                     starts={"tool": 0.0}, streak=0)
        self.assertEqual(set(report), {"session", "event", "ago_ms", "seconds",
                                       "passed", "streak"})
        text = json.dumps(report)
        self.assertNotIn(sentinel, text)
        self.assertNotIn("Bash", text)
        self.assertNotIn("session-one", text)
        self.assertEqual(report["session"], connector.session_hash("session-one", "salt"))

    def test_a_failed_bash_with_exit_2_gives_passed_false_and_streak_1_then_2(self):
        report = connector.from_hook(
            hook(hook_event_name="PostToolUseFailure", tool_name="Bash",
                 tool_use_id="t1", tool_response={"exitCode": 2}),
            "salt", now=5.0, starts={"t1": 2.0}, streak=0)
        assert report is not None
        self.assertEqual((report["event"], report["seconds"], report["passed"],
                          report["streak"]), ("tool_done", 3, False, 1))
        report = connector.from_hook(
            hook(hook_event_name="PostToolUseFailure", tool_name="Bash",
                 tool_use_id="t2", tool_response={"exitCode": 2}),
            "salt", now=9.0, starts={"t2": 8.0}, streak=1)
        assert report is not None
        self.assertEqual((report["passed"], report["streak"]), (False, 2))
        passed = connector.from_hook(
            hook(hook_event_name="PostToolUse", tool_name="Bash",
                 tool_use_id="t3", tool_response={"exitCode": 0}),
            "salt", now=12.0, starts={"t3": 10.0}, streak=2)
        assert passed is not None
        self.assertEqual((passed["passed"], "streak" in passed), (True, False))

    def test_git_commit_gives_commit_made_with_no_command_text(self):
        secret = "git commit -m SECRET-MESSAGE"
        report = connector.from_hook(
            hook(hook_event_name="PostToolUse", tool_name="Bash",
                 tool_use_id="t1", tool_input={"command": secret},
                 tool_response={"exitCode": 0}),
            "salt", now=2.0, starts={"t1": 1.0})
        assert report is not None
        self.assertEqual(report["event"], "commit_made")
        self.assertNotIn("SECRET-MESSAGE", json.dumps(report))
        pr = connector.from_hook(
            hook(hook_event_name="PostToolUse", tool_name="Bash",
                 tool_use_id="t2", tool_input={"command": "gh pr create --fill"},
                 tool_response={"exitCode": 0}),
            "salt", now=2.0, starts={"t2": 1.0})
        assert pr is not None
        self.assertEqual(pr["event"], "pr_opened")

    def test_a_permission_request_then_a_run_is_allowed_and_a_failure_is_denied(self):
        with tempfile.TemporaryDirectory() as home:
            os.environ["TRIBEIRA_HOME"] = home
            try:
                connector.save({"token": "t", "salt": "s", "server": "http://127.0.0.1:9"})
                sent = []

                def fake_send(method, path, body, token, *, timeout=3.0):
                    sent.append(body)
                    return 200, {}

                original = connector.send
                connector.send = fake_send
                try:
                    connector.hook(hook(hook_event_name="PermissionRequest",
                                        tool_name="Bash"), 0.0)
                    connector.hook(hook(hook_event_name="PreToolUse",
                                        tool_name="Bash", tool_use_id="t1"), 0.5)
                    connector.hook(hook(hook_event_name="PostToolUse",
                                        tool_name="Bash", tool_use_id="t1",
                                        tool_response={"exitCode": 0}), 1.0)
                    connector.hook(hook(hook_event_name="Stop"), 4.0)
                    allowed = [one["event"] for batch in sent
                               for one in batch["reports"]]
                finally:
                    connector.send = original
                self.assertEqual(allowed, ["waiting_for_owner", "allowed",
                                           "tool_done", "idle"])
            finally:
                os.environ.pop("TRIBEIRA_HOME", None)

            with tempfile.TemporaryDirectory() as home:
                os.environ["TRIBEIRA_HOME"] = home
                try:
                    connector.save({"token": "t", "salt": "s",
                                    "server": "http://127.0.0.1:9"})
                    sent = []
                    connector.send = fake_send
                    try:
                        connector.hook(hook(hook_event_name="PermissionRequest",
                                            tool_name="Bash"), 10.0)
                        connector.hook(hook(hook_event_name="PostToolUseFailure",
                                            tool_name="Bash", tool_use_id="t2",
                                            tool_response={"exitCode": 1}), 11.0)
                        connector.hook(hook(hook_event_name="Stop"), 14.0)
                        denied = [one["event"] for batch in sent
                                  for one in batch["reports"]]
                    finally:
                        connector.send = original
                    self.assertEqual(denied, ["waiting_for_owner", "denied", "idle"])
                finally:
                    os.environ.pop("TRIBEIRA_HOME", None)

    def test_an_event_with_nothing_to_say_maps_to_nothing(self):
        self.assertIsNone(connector.from_hook(hook(hook_event_name="Notification"), "salt"))


class HashTests(unittest.TestCase):
    def test_the_session_hash_is_sha384_and_no_sha256_remains(self):
        digest = hashlib.sha384(("salt-a" + "session-one").encode()).hexdigest()
        expected = digest[:connector.SESSION_HASH_HEX]
        self.assertEqual(connector.session_hash("session-one", "salt-a"), expected)
        self.assertNotIn("sha256", inspect.getsource(connector.session_hash))

    def test_the_truncation_keeps_128_bits_of_the_384(self):
        self.assertEqual(len(hashlib.sha384(b"x").hexdigest()), 96)
        first = connector.session_hash("session-one", "salt-a")
        self.assertEqual(len(first), 32)
        self.assertEqual(connector.SESSION_HASH_HEX, 32)
        self.assertEqual(len(first) * 4, 128)

    def test_the_hash_is_salted_truncated_and_never_the_session_id(self):
        first = connector.session_hash("session-one", "salt-a")
        self.assertEqual(first, connector.session_hash("session-one", "salt-a"))
        self.assertNotEqual(first, connector.session_hash("session-one", "salt-b"))
        self.assertNotIn("session-one", first)

    def test_the_same_session_under_another_salt_does_not_match(self):
        self.assertNotEqual(
            connector.session_hash("same", "one"), connector.session_hash("same", "two"))


class BatchTests(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.TemporaryDirectory()
        os.environ["TRIBEIRA_HOME"] = self.home.name
        connector.save({"token": "t", "salt": "s", "server": "http://127.0.0.1:9"})
        self.sent = []
        self.original = connector.send

        def fake_send(method, path, body, token, *, timeout=3.0):
            self.sent.append(body)
            return 200, {}

        connector.send = fake_send

    def tearDown(self):
        connector.send = self.original
        os.environ.pop("TRIBEIRA_HOME", None)
        self.home.cleanup()

    def test_three_working_hooks_inside_three_seconds_make_one_post_of_three(self):
        for now in (0.0, 1.0, 2.0):
            connector.hook(hook(hook_event_name="PreToolUse", tool_name="Read",
                                tool_use_id=f"t{now}"), now)
        self.assertEqual(self.sent, [])
        connector.hook(hook(hook_event_name="PreToolUse", tool_name="Read",
                            tool_use_id="t3"), 3.0)
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(len(self.sent[0]["reports"]), 3)
        self.assertEqual(self.sent[0]["reports"][0]["ago_ms"], 3000)
        connector.hook(hook(hook_event_name="Stop"), 3.1)
        self.assertEqual(len(self.sent), 2)
        self.assertEqual([one["event"] for one in self.sent[1]["reports"]], [
            "tool_started", "idle"])

    def test_an_idle_flushes_at_once_and_a_batch_holds_fifty(self):
        connector.hook(hook(hook_event_name="Stop"), 0.0)
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.sent[0]["reports"][0]["event"], "idle")
        values = {"sessions": {}, "queue": [
            {"session": "a" * 32, "event": "prompt_sent", "ago_ms": 0} for _ in range(51)],
            "starts": {}, "last_send": 0.0}
        connector.save_state(values, 0.0)
        connector.hook(hook(hook_event_name="Stop"), 10.0)
        self.assertEqual([len(one["reports"]) for one in self.sent[1:]], [50, 1, 1])
        self.assertEqual(self.sent[-1]["reports"][0]["event"], "idle")


class DryRunTests(unittest.TestCase):
    def test_dry_run_prints_the_batch_body_with_every_field(self):
        with tempfile.TemporaryDirectory() as home:
            os.environ["TRIBEIRA_HOME"] = home
            try:
                config = {"token": "t", "salt": "s", "server": "http://127.0.0.1:9"}
                connector.save(config)
                payload = json.dumps(hook(
                    hook_event_name="PostToolUseFailure", tool_name="Bash",
                    tool_input={"command": "PROMPT"}, tool_response={"exitCode": 2}))
                old_stdin = connector.sys.stdin
                connector.sys.stdin = type("In", (), {"read": lambda self: payload})()
                old_stdout = connector.sys.stdout
                connector.sys.stdout = type("Out", (), {"write": lambda self, text: None,
                                                        "flush": lambda self: None})()
                captured = []
                connector.sys.stdout.write = lambda text: captured.append(text)
                try:
                    self.assertEqual(connector.main(["hook", "--dry-run"]), 0)
                finally:
                    connector.sys.stdin = old_stdin
                    connector.sys.stdout = old_stdout
                body = json.loads("".join(captured))
                self.assertEqual(set(body), {"reports"})
                self.assertEqual(set(body["reports"][0]), {
                    "session", "event", "ago_ms", "seconds", "passed", "streak"})
                self.assertNotIn("PROMPT", json.dumps(body))
            finally:
                os.environ.pop("TRIBEIRA_HOME", None)


class FakeServer:
    """Answer the two pairing calls on 127.0.0.1 and record the token request."""

    def __init__(self):
        seen = self.seen = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length) or b"{}")
                seen.append((self.path, body))
                if self.path == "/api/device/start":
                    answer = {"user_code": "ABCD", "device_code": "device-one"}
                elif self.path == "/api/local/pair":
                    answer = {"status": "approved", "token": "loc_token"}
                else:
                    answer = {"status": "no"}
                data = json.dumps(answer).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()

    @property
    def url(self):
        return f"http://127.0.0.1:{self.server.server_port}"


class PairingTests(unittest.TestCase):
    def test_pairing_saves_the_token_from_the_fake_server_once(self):
        with tempfile.TemporaryDirectory() as home, FakeServer() as fake:
            os.environ["TRIBEIRA_HOME"] = home
            try:
                status = connector.pair(
                    fake.url, "test machine", 1.0,
                    sleep=lambda seconds: None, clock=iter([0.0, 0.1, 0.2]).__next__)
                self.assertEqual(status, connector.DONE)
                saved = json.loads(Path(home, "connector.json").read_text())
                self.assertEqual(saved["token"], "loc_token")
                self.assertEqual(saved["server"], fake.url)
            finally:
                os.environ.pop("TRIBEIRA_HOME", None)
            modes = [entry[0] for entry in fake.seen]
            self.assertEqual(modes, ["/api/device/start", "/api/local/pair"])

    def test_pairing_saves_a_random_salt_and_hashes_with_it(self):
        salts = []
        for _ in range(2):
            with tempfile.TemporaryDirectory() as home, FakeServer() as fake:
                os.environ["TRIBEIRA_HOME"] = home
                try:
                    self.assertEqual(connector.pair(
                        fake.url, "test machine", 1.0,
                        sleep=lambda seconds: None,
                        clock=iter([0.0, 0.1, 0.2]).__next__), connector.DONE)
                    saved = json.loads(Path(home, "connector.json").read_text())
                    salts.append(saved["salt"])
                finally:
                    os.environ.pop("TRIBEIRA_HOME", None)
        self.assertEqual(len(set(salts)), 2)
        for salt in salts:
            self.assertEqual(len(salt), 32)
        self.assertNotEqual(connector.session_hash("session-one", salts[0]),
                            connector.session_hash("session-one", salts[1]))


class DocumentationTests(unittest.TestCase):
    def test_privacy_names_sha384_and_the_bits_kept(self):
        text = (SCRIPT.parent / "PRIVACY.md").read_text()
        self.assertIn("SHA-384", text)
        self.assertIn("128 bits", text)


if __name__ == "__main__":
    unittest.main()

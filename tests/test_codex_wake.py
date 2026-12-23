"""Offline regressions for delivery between the Codex watcher and prompt hooks."""
import contextlib
import importlib.util
import io
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch


SPEC = importlib.util.spec_from_file_location(
    "mmbox_codex", Path(__file__).resolve().parents[1] / "client" / "mmbox_codex.py"
)
HOOK = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(HOOK)


class CodexWakeTests(unittest.TestCase):
    THREAD = "00000000-0000-4000-8000-000000000001"
    WAKE = "00000000-0000-4000-8000-000000000002"

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        previous = HOOK.M
        self.addCleanup(setattr, HOOK, "M", previous)
        HOOK.M = SimpleNamespace(
            base_dir=lambda: Path(self.temp.name),
            iso=lambda: "2026-12-06T00:00:00Z",
            hook_box=lambda thread: None,
            print_items=lambda items, as_json: print("\n".join(i["body"] for i in items)),
        )
        for name, value in (
            ("ipc_notify", {"error": "test: IPC unavailable"}),
            ("ipc_unqueue", False),
            ("codex_binary", "test-codex"),
            ("wake_text", "test notification"),
        ):
            replacement = patch.object(HOOK, name, return_value=value)
            replacement.start()
            self.addCleanup(replacement.stop)

    def put(self, identifier, body):
        HOOK.receipt_put(self.THREAD, {"id": identifier, "box": "session", "body": body})

    def receipt(self, identifier):
        return next(r for _, r in HOOK.receipts(self.THREAD) if r["item"]["id"] == identifier)

    def pending(self):
        return HOOK.state_dir(self.THREAD) / "pending-wake.json"

    def queue_result(self):
        return subprocess.CompletedProcess([], 0, f"Queued message {self.WAKE}\n", "")

    def queue(self):
        with patch.object(HOOK.subprocess, "run", return_value=self.queue_result()):
            HOOK.deliver(self.THREAD, None, None, log=lambda text: None)

    def test_unqueued_message_is_injected_by_prompt(self):
        self.put("direct", "direct message")
        self.assertIn("direct message", HOOK.drain_text(self.THREAD))
        self.assertIsNotNone(self.receipt("direct")["read_at"])
        self.assertIsNone(HOOK.drain_text(self.THREAD))

    def test_prompt_leaves_queued_message_for_its_wake(self):
        self.put("queued", "queued message")
        self.queue()
        self.assertIsNone(HOOK.drain_text(self.THREAD))
        self.assertIsNone(self.receipt("queued")["read_at"])
        self.assertTrue(self.pending().exists())

    def test_new_message_does_not_clear_an_older_queued_wake(self):
        self.put("queued", "queued message")
        self.queue()
        self.put("new", "new message")
        text = HOOK.drain_text(self.THREAD)
        self.assertIn("new message", text)
        self.assertNotIn("queued message", text)
        self.assertIsNone(self.receipt("queued")["read_at"])
        self.assertIsNotNone(self.receipt("new")["read_at"])
        self.assertTrue(self.pending().exists())

    def test_prompt_cannot_consume_message_while_wake_is_being_queued(self):
        self.put("racing", "message during queue")
        prompt_results = []

        def queue_in_progress(*args, **kwargs):
            prompt_results.append(HOOK.drain_text(self.THREAD))
            return self.queue_result()

        with patch.object(HOOK.subprocess, "run", side_effect=queue_in_progress):
            HOOK.deliver(self.THREAD, None, None, log=lambda text: None)
        self.assertEqual([None], prompt_results)
        self.assertIsNone(self.receipt("racing")["read_at"])
        self.assertTrue(self.pending().exists())

    def test_explicit_read_consumes_queued_message(self):
        self.put("queued", "queued message")
        self.queue()
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.assertEqual(0, HOOK.cmd_read(["--thread", self.THREAD]))
        self.assertIn("queued message", output.getvalue())
        self.assertIsNotNone(self.receipt("queued")["read_at"])
        self.assertFalse(self.pending().exists())


if __name__ == "__main__":
    unittest.main()

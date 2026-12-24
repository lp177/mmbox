"""Offline checks of `hook install|uninstall antigravity`: what it writes, keeps and refuses."""
import contextlib
import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

CLIENT = Path(__file__).resolve().parents[1] / "client"
sys.path.insert(0, str(CLIENT))
import mmbox

CONV = "11111111-2222-3333-4444-555555555555"


class Install(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.home = Path(td.name)
        for p in (patch.dict(os.environ, {"MMBOX_HOME": str(self.home / "mm"), "MMBOX_CLIENT_DIR": str(CLIENT.parent)}),
                  patch.object(mmbox.Path, "home", return_value=self.home)):
            p.start()
            self.addCleanup(p.stop)
        for name in ("work", "default"):
            (self.home / "mm" / name).mkdir(parents=True)
            (self.home / "mm" / name / "identity.json").write_text("{}")
        self.sidecars = self.home / ".gemini" / "config" / "sidecars"
        self.folder = self.sidecars / "mmbox-work"

    def run_hook(self, *args, profile="work"):
        out, err = io.StringIO(), io.StringIO()
        with patch.object(sys, "argv", ["mmbox.py", "--profile", profile, "hook", *args]), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                rc = mmbox.hook_main(list(args))
            except SystemExit as exc:
                rc = exc.code
        return rc, out.getvalue() + err.getvalue()

    def state(self, **kw):
        self.folder.mkdir(parents=True, exist_ok=True)
        (self.folder / "state.json").write_text(json.dumps(kw))

    def test_install_writes_a_manifest_that_runs_the_installed_script(self):
        rc, out = self.run_hook("install", "antigravity")
        self.assertEqual(rc, 0, out)
        self.assertIn("CHECK ok", out)
        conf = json.loads((self.folder / "sidecar.json").read_text())
        args = conf["args"]
        self.assertEqual(conf["restart_policy"], "on-failure")
        self.assertIn(str(CLIENT / "mmbox_antigravity_sidecar.py"), args)
        self.assertEqual(args[args.index("--profile") + 1], "work")
        self.assertEqual(args[args.index("--state-file") + 1], str(self.folder / "state.json"))
        self.assertEqual(args[args.index("--deliveries-dir") + 1], str(self.folder / "deliveries"))
        self.assertFalse((self.folder / "state.json").exists())
        self.assertEqual([p.name for p in (self.home / ".gemini" / "config").iterdir()], ["sidecars"])
        # the script itself takes every option the manifest gives it
        r = subprocess.run([conf["command"], *[CONV if a.startswith("${") else a for a in args], "--help"],
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_a_conversation_id_goes_to_the_state_and_keeps_the_queue(self):
        self.state(conversation_id="old", profile="work", pending_deliveries=["a.txt"])
        rc, out = self.run_hook("install", "antigravity", "--conversation-id", CONV)
        self.assertEqual(rc, 0, out)
        st = json.loads((self.folder / "state.json").read_text())
        self.assertEqual((st["conversation_id"], st["pending_deliveries"]), (CONV, ["a.txt"]))
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE((self.folder / "state.json").stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(self.folder.stat().st_mode), 0o700)

    def test_refusals_write_nothing(self):
        for args, prof in ((("install", "antigravity"), "default"), (("install", "antigravity"), "nobody"),
                           (("install", "antigravity", "--conversation-id", "x; rm"), "work")):
            rc, out = self.run_hook(*args, profile=prof)
            self.assertNotEqual(rc, 0, out)
        self.assertFalse(self.sidecars.exists())

    def test_a_second_sidecar_on_the_same_box_is_refused(self):
        by_hand = self.sidecars / "mine"
        by_hand.mkdir(parents=True)
        (by_hand / "sidecar.json").write_text(json.dumps({
            "args": ["x.py", "--profile", "${mmbox_profile}"],
            "arguments": [{"key": "mmbox_profile", "string_arg": {"default_value": "work"}}]}))
        rc, out = self.run_hook("install", "antigravity")
        self.assertNotEqual(rc, 0)
        self.assertIn("already listens", out)
        self.assertFalse(self.folder.exists())

    def test_wait_under_a_sidecar_never_asks_for_another_listener(self):
        import mmbox_antigravity_sidecar as sidecar
        fake, state = self.home / "fake.py", self.home / "s" / "state.json"
        fake.write_text("import os\nprint('id 20261224T210000Z-abc123', 'env', os.environ.get('MMBOX_SIDECAR'))\n")
        api = self.home / "api.py"
        api.write_text("print('{}')")
        argv = ["x", "--profile", "work", "--conversation-id", CONV, "--mmbox-script", str(fake), "--agentapi", str(api),
                "--state-file", str(state), "--deliveries-dir", str(self.home / "d"), "--max-cycles", "1"]
        with patch.object(sys, "argv", argv), patch.object(sidecar.signal, "signal"), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(sidecar.main(), 0)
        self.assertIn("env 1", next((self.home / "d").glob("*.txt")).read_text())

    def test_install_again_then_uninstall_leaves_nothing(self):
        self.run_hook("install", "antigravity", "--conversation-id", CONV)
        rc, out = self.run_hook("install", "antigravity")
        self.assertEqual(rc, 0, out)
        self.assertEqual(json.loads((self.folder / "state.json").read_text())["conversation_id"], CONV)
        (self.folder / "deliveries").mkdir()
        (self.folder / "deliveries" / "a.txt").write_text("announced")
        rc, out = self.run_hook("uninstall", "antigravity")
        self.assertEqual(rc, 0, out)
        self.assertFalse(self.folder.exists())
        self.assertIn("nothing to remove", self.run_hook("uninstall", "antigravity")[1])

    def test_uninstall_keeps_what_was_never_announced_and_the_files_of_others(self):
        self.run_hook("install", "antigravity")
        self.state(pending_deliveries=["a.txt"], deferred_unconfirmed=["b.txt"])
        (self.folder / "deliveries").mkdir()
        for n in "ab":
            (self.folder / "deliveries" / f"{n}.txt").write_text(n)
        rc, out = self.run_hook("uninstall", "antigravity")
        self.assertIn("Kept: 2", out)
        self.assertFalse((self.folder / "sidecar.json").exists())
        self.assertTrue((self.folder / "deliveries" / "b.txt").exists())
        self.state()
        (self.folder / "notes.md").write_text("mine")
        self.run_hook("uninstall", "antigravity")
        self.assertEqual([p.name for p in self.folder.iterdir()], ["notes.md"])


if __name__ == "__main__":
    unittest.main()

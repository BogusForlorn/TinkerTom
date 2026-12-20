import json
import hashlib
import io
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr
from unittest.mock import patch

from tinkertom.config import Config
from tinkertom.compact import compact
from tinkertom.hooks import rewrite_event
from tinkertom.native_hooks import handle
from tinkertom.native_state import NativeState, bound_session_directory, session_directory, state_records
from tinkertom.native import claude_ui


class NativeStorageBoundaryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.workspace = Path(self.temp.name) / "project"
        self.workspace.mkdir()

    def test_pending_codex_reference_does_not_mutate_launch_state(self):
        state = NativeState(self.workspace / ".tinkertom/native/codex", self.workspace, "codex")
        reference = state.pending_launch_reference()
        self.assertTrue(reference)
        self.assertFalse(state.path.exists())
        self.assertEqual(state.read(), {})

    def test_provider_root_alias_is_canonicalized(self):
        alias = Path(self.temp.name) / "workspace-alias"
        alias.symlink_to(self.workspace, target_is_directory=True)
        aliased_root = alias / ".tinkertom" / "native" / "codex"
        state = NativeState(aliased_root, alias, "codex")
        expected = self.workspace.resolve() / ".tinkertom" / "native" / "codex"
        self.assertEqual(state.directory, expected)
        self.assertEqual(session_directory(alias, "codex", "thread-1", aliased_root).parent, expected / "sessions")

    def test_binding_is_durable_only_with_matching_copies(self):
        state = NativeState(self.workspace / ".tinkertom/native/codex", self.workspace, "codex")
        path, reference = state.bind("thread-1", "opaque-reference-1")
        self.assertEqual(bound_session_directory(self.workspace, "codex", reference), path)
        binding = json.loads((path / "binding.json").read_text())
        self.assertEqual(binding["session_id"], "thread-1")
        binding["provider"] = "claude"
        (path / "binding.json").write_text(json.dumps(binding))
        self.assertIsNone(bound_session_directory(self.workspace, "codex", reference))

    def test_symlinked_provider_and_session_storage_are_rejected(self):
        native = self.workspace / ".tinkertom/native"
        native.mkdir(parents=True)
        foreign = Path(self.temp.name) / "foreign"
        foreign.mkdir()
        (native / "codex").symlink_to(foreign, target_is_directory=True)
        with self.assertRaises(ValueError):
            NativeState(native / "codex", self.workspace, "codex")

        state = NativeState(self.workspace / ".tinkertom/native/claude", self.workspace, "claude")
        (state.directory / "sessions").symlink_to(foreign, target_is_directory=True)
        with self.assertRaises(ValueError):
            state.session_directory("thread-2")

    def test_existing_provider_leaf_does_not_hide_symlinked_native_parent(self):
        native = self.workspace / ".tinkertom" / "native"
        native.parent.mkdir(parents=True)
        foreign = Path(self.temp.name) / "foreign-native"
        (foreign / "codex").mkdir(parents=True)
        native.symlink_to(foreign, target_is_directory=True)
        with self.assertRaises(ValueError):
            NativeState(native / "codex", self.workspace, "codex")
        self.assertIsNone(bound_session_directory(self.workspace, "codex", "opaque-reference-1"))
        with self.assertRaises(ValueError):
            session_directory(self.workspace, "codex", "thread-2")

    def test_same_workspace_session_directory_alias_is_rejected(self):
        state = NativeState(self.workspace / ".tinkertom/native/codex", self.workspace, "codex")
        first = state.session_directory("thread-one")
        first.mkdir(parents=True, exist_ok=True)
        second = session_directory(self.workspace, "codex", "thread-two")
        second.parent.mkdir(parents=True, exist_ok=True)
        second.symlink_to(first, target_is_directory=True)
        with self.assertRaises(ValueError):
            state.session_directory("thread-two")

    def test_same_workspace_snapshot_leaf_alias_is_rejected(self):
        state = NativeState(self.workspace / ".tinkertom/native/codex", self.workspace, "codex")
        state.activate("thread-one")
        first = state.session_directory("thread-one") / "state.json"
        first.write_text(json.dumps({"session_id": "thread-one", "status": "waiting"}))
        second = state.session_directory("thread-two") / "state.json"
        second.symlink_to(first)
        with self.assertRaises(ValueError):
            state.activate("thread-two")

    def test_snapshot_identity_mismatch_is_rejected(self):
        state = NativeState(self.workspace / ".tinkertom/native/codex", self.workspace, "codex")
        snapshot = state.session_directory("thread-two") / "state.json"
        snapshot.write_text(json.dumps({"session_id": "thread-one", "status": "waiting"}))
        with self.assertRaises(ValueError):
            state.read_session("thread-two")

    def test_activate_restores_valid_legacy_snapshot(self):
        state = NativeState(self.workspace / ".tinkertom/native/codex", self.workspace, "codex")
        with state.edit() as data:
            data.update(session_id="current", status="waiting", next_run_at=123)
        legacy = state.directory / "sessions" / (hashlib.sha256(b"prior").hexdigest() + ".json")
        legacy.write_text(json.dumps({"session_id": "prior", "status": "ready", "marker": "legacy"}))
        state.activate("prior")
        self.assertEqual(state.read()["marker"], "legacy")
        self.assertEqual(state.read()["session_id"], "prior")

    def test_state_records_ignores_provider_aliases(self):
        native = self.workspace / ".tinkertom/native"
        native.mkdir(parents=True)
        foreign = Path(self.temp.name) / "foreign-records"
        foreign.mkdir()
        (foreign / "state.json").write_text(json.dumps({"session_id": "foreign"}))
        (native / "codex").symlink_to(foreign, target_is_directory=True)
        self.assertEqual(state_records(self.workspace), [])

    def test_claude_refs_are_process_local_and_verified_switch_moves_only_ref(self):
        state = NativeState(self.workspace / ".tinkertom/native/claude", self.workspace, "claude")
        event = lambda session, source="startup": {
            "hook_event_name": "SessionStart", "session_id": session,
            "cwd": str(self.workspace), "source": source,
        }
        with patch.dict("os.environ", {"TINKERTOM_SESSION_REF": state.pending_launch_reference()}, clear=False):
            first_ref = os.environ["TINKERTOM_SESSION_REF"]
            handle(event("session-one"), state, Config().validate(), self.workspace)
        with patch.dict("os.environ", {"TINKERTOM_SESSION_REF": state.pending_launch_reference()}, clear=False):
            second_ref = os.environ["TINKERTOM_SESSION_REF"]
            handle(event("session-two"), state, Config().validate(), self.workspace)
        self.assertEqual(state.read()["session_id"], "session-two")
        self.assertEqual(state.launch_binding_session(first_ref), "session-one")
        self.assertEqual(state.launch_binding_session(second_ref), "session-two")

        # A verified in-process clear is allowed to move only that child ref.
        with patch.dict("os.environ", {"TINKERTOM_SESSION_REF": second_ref}, clear=False):
            handle(event("session-three", "clear"), state, Config().validate(), self.workspace)
        self.assertEqual(state.read()["session_id"], "session-three")
        self.assertEqual(state.launch_binding_session(second_ref), "session-three")
        self.assertEqual(state.session_directory("session-two").joinpath("binding.json").read_text() != "", True)

        # The old process cannot reactivate its prior session after the switch.
        with patch.dict("os.environ", {"TINKERTOM_SESSION_REF": first_ref}, clear=False):
            denied = handle(event("session-one"), state, Config().validate(), self.workspace)
        self.assertIn("could not verify", denied["hookSpecificOutput"]["additionalContext"])
        self.assertEqual(state.read()["session_id"], "session-three")

    def test_claude_ui_ignores_legacy_guard_from_another_child(self):
        state = NativeState(self.workspace / ".tinkertom/native/claude")
        with state.edit() as data:
            data.update(session_id="old-process", status="waiting", next_run_at=999999)
        (state.directory / "session-guard.json").write_text(json.dumps({
            "session_id": "old-process", "verified": False,
            "reason": "stale child",
        }))
        class Proc:
            returncode = 0
            checks = 0

            def poll(self):
                self.checks += 1
                return None if self.checks == 1 else 0
        proc = Proc()
        with patch("tinkertom.native.subprocess.Popen", return_value=proc), \
                patch("tinkertom.native.termios.tcgetattr", return_value=[]), \
                patch("tinkertom.native.termios.tcsetattr"):
            self.assertEqual(claude_ui("claude", [], self.workspace,
                                       Config().validate(), {}, state, 0), 0)
        self.assertEqual(state.read()["session_id"], "old-process")
        self.assertFalse((state.directory / "session-guards").exists())

    def test_claude_ui_rejects_current_child_with_nonzero_diagnostic(self):
        state = NativeState(self.workspace / ".tinkertom/native/claude")
        reference = state.pending_launch_reference()
        guards = state.directory / "session-guards"
        guards.mkdir()
        (guards / reference).write_text(json.dumps({
            "session_id": "new-process", "launch_ref": reference,
            "verified": False, "reason": "unverified current child",
        }))

        class Proc:
            returncode = None

            def poll(self):
                return self.returncode

            def terminate(self):
                self.returncode = -15

            def wait(self, timeout=None):
                return self.returncode

        proc = Proc()
        stderr = io.StringIO()
        with patch.object(state, "pending_launch_reference", return_value=reference), \
                patch("tinkertom.native.subprocess.Popen", return_value=proc), \
                patch("tinkertom.native.termios.tcgetattr", return_value=[]), \
                patch("tinkertom.native.termios.tcsetattr"), redirect_stderr(stderr):
            result = claude_ui("claude", [], self.workspace, Config().validate(), {}, state, 0)
        self.assertEqual(result, 78)
        self.assertIn("unverified current child", stderr.getvalue())

    def test_bash_compression_and_helpers_follow_each_verified_conversation(self):
        state = NativeState(self.workspace / ".tinkertom/native/codex", self.workspace, "codex")
        first_dir, first_ref = state.bind("thread-one", "conversation-ref-one")
        second_dir, second_ref = state.bind("thread-two", "conversation-ref-two")
        base = {"TINKERTOM_MANAGED": "1", "TINKERTOM_PROVIDER": "codex",
                "TINKERTOM_NATIVE_WORKSPACE": str(self.workspace),
                "TINKERTOM_COMMAND_COMPRESSION": "1"}
        with patch.dict("os.environ", {**base, "TINKERTOM_SESSION_REF": first_ref}, clear=False):
            event = {"tool_name": "Bash", "session_id": "thread-one",
                     "tool_input": {"command": "ls"}}
            self.assertIsNotNone(rewrite_event(event))
            compact(["printf", "first"], self.workspace, raw=True)
        with patch.dict("os.environ", {**base, "TINKERTOM_SESSION_REF": second_ref}, clear=False):
            event = {"tool_name": "Bash", "session_id": "thread-two",
                     "tool_input": {"command": "ls"}}
            self.assertIsNotNone(rewrite_event(event))
            compact(["printf", "second"], self.workspace, raw=True)
        self.assertTrue(list((first_dir / "command-logs").glob("*/stdout.log")))
        self.assertTrue(list((second_dir / "command-logs").glob("*/stdout.log")))
        with patch.dict("os.environ", {**base, "TINKERTOM_SESSION_REF": first_ref}, clear=False):
            denied = rewrite_event({"tool_name": "Bash", "session_id": "thread-two",
                                    "tool_input": {"command": "ls"}})
            self.assertEqual(denied["hookSpecificOutput"]["permissionDecision"], "deny")
        with patch.dict("os.environ", {**base, "TINKERTOM_SESSION_REF": state.pending_launch_reference()}, clear=False):
            with self.assertRaises(ValueError):
                compact(["printf", "orphan"], self.workspace, raw=True)

    def test_codex_hook_subprocess_resolves_event_without_ambient_ref(self):
        state = NativeState(self.workspace / ".tinkertom/native/codex", self.workspace, "codex")
        first_dir, _ = state.bind("conversation-one", "conversation-ref-one")
        second_dir, _ = state.bind("conversation-two", "conversation-ref-two")
        nested = self.workspace / "nested" / "tool-dir"
        nested.mkdir(parents=True)
        environment = os.environ.copy()
        environment.update(TINKERTOM_MANAGED="1", TINKERTOM_PROVIDER="codex",
                           TINKERTOM_NATIVE_WORKSPACE=str(self.workspace),
                           TINKERTOM_COMMAND_COMPRESSION="1")
        event = {"tool_name": "Bash", "session_id": "conversation-two", "cwd": str(nested),
                 "tool_input": {"command": "ls"}}
        hook = subprocess.run([sys.executable, "-m", "tinkertom.hooks"], input=json.dumps(event), text=True,
                              capture_output=True, env={key: value for key, value in environment.items()
                                                       if key != "TINKERTOM_SESSION_REF"},
                              cwd=self.workspace, check=True)
        output = json.loads(hook.stdout)
        command = output["hookSpecificOutput"]["updatedInput"]["command"]
        self.assertIn("TINKERTOM_NATIVE_SESSION_ID=conversation-two", command)
        self.assertIn("TINKERTOM_SESSION_REF=conversation-ref-two", command)
        subprocess.run(["bash", "-c", command], cwd=nested, env=environment, check=True,
                       capture_output=True, text=True)
        self.assertTrue(list((second_dir / "command-logs").glob("*/stdout.log")))
        self.assertFalse(list((first_dir / "command-logs").glob("*/stdout.log")))

        event["session_id"] = "unverified-conversation"
        denied = subprocess.run([sys.executable, "-m", "tinkertom.hooks"], input=json.dumps(event), text=True,
                                capture_output=True, env={key: value for key, value in environment.items()
                                                         if key != "TINKERTOM_SESSION_REF"},
                                cwd=self.workspace, check=True)
        self.assertEqual(json.loads(denied.stdout)["hookSpecificOutput"]["permissionDecision"], "deny")
if __name__ == "__main__":
    unittest.main()

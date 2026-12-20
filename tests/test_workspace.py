import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from tinkertom.agents import active_config, rubber_duck_route
from tinkertom.beads import _beads_prefix, beads_environment, local_lock
from tinkertom.compact import compact
from tinkertom.config import Config
from tinkertom.mcp import bootstrap_context
from tinkertom.storage import Store, canonical_workspace


class WorkspaceRoutingTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.one = self.root / "project one"
        self.two = self.root / "project two"
        self.one.mkdir()
        self.two.mkdir()
        (self.one / "tinkertom.toml").write_text('provider = "codex"\n')
        (self.two / "tinkertom.toml").write_text('provider = "claude"\n')
        self.one_config = self.one / ".tinkertom" / "native" / "codex" / "config.json"
        self.one_config.parent.mkdir(parents=True)
        self.one_config.write_text(json.dumps(Config(provider="codex").to_dict()))
        self.two_config = self.two / ".tinkertom" / "native" / "claude" / "config.json"
        self.two_config.parent.mkdir(parents=True)
        self.two_config.write_text(json.dumps(Config(provider="claude").to_dict()))

    def test_aliases_share_canonical_store(self):
        alias = self.root / "alias one"
        alias.symlink_to(self.one, target_is_directory=True)
        self.assertEqual(canonical_workspace(alias), canonical_workspace(self.one))
        self.assertEqual(Store(alias).workspace, self.one.resolve())

    def test_explicit_bootstrap_rejects_foreign_config_and_accepts_local(self):
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(ValueError):
                bootstrap_context(self.one, self.two_config)
            config = bootstrap_context(self.one, self.one_config)
            self.assertEqual(config.provider, "codex")
            self.assertEqual(Path(os.environ["TINKERTOM_CONFIG_PATH"]), self.one_config.resolve())

    def test_foreign_inherited_paths_select_local_config(self):
        with patch.dict(os.environ, {
            "TINKERTOM_CONFIG_PATH": str(self.two_config),
            "TINKERTOM_NATIVE_DIR": str(self.two / ".tinkertom" / "native"),
            "TINKERTOM_TASK_DIR": str(self.two / ".tinkertom" / "agents"),
        }, clear=False):
            self.assertEqual(active_config(self.one).provider, "codex")
            compact(["--", "true"], self.one, headroom=False)
        self.assertFalse(list((self.two / ".tinkertom").glob("command-logs/**/stdout.log")))
        self.assertTrue(list((self.one / ".tinkertom").glob("command-logs/**/stdout.log")))

    def test_beads_environment_is_project_pinned_and_scrubbed(self):
        with patch.dict(os.environ, {
            "BEADS_DB": str(self.two / "foreign.db"),
            "BEADS_DIR": str(self.two / ".beads"),
            "BD_DB": str(self.two / "foreign.db"),
            "DOLT_HOST": "foreign-host",
        }, clear=False):
            env = beads_environment(self.one)
        self.assertEqual(env["BEADS_DIR"], str((self.one / ".beads").resolve()))
        self.assertNotIn("BEADS_DB", env)
        self.assertNotIn("BD_DB", env)
        self.assertNotIn("DOLT_HOST", env)

    def test_foreign_context_clears_inherited_routing_and_flags(self):
        with patch.dict(os.environ, {
            "TINKERTOM_CONFIG_PATH": str(self.two_config),
            "TINKERTOM_NATIVE_DIR": str(self.two / ".tinkertom" / "native"),
            "TINKERTOM_TASK_DIR": str(self.two / ".tinkertom" / "agents"),
            "TINKERTOM_PROVIDER": "claude", "TINKERTOM_PROFILE": "authorized_security",
            "TINKERTOM_HELPER": "1", "TINKERTOM_MANAGED": "1",
            "TINKERTOM_ATTEMPT": "foreign", "TINKERTOM_RTK": "0", "TINKERTOM_HEADROOM": "0",
        }, clear=False):
            config = active_config(self.one)
            self.assertEqual(config.provider, "codex")
            self.assertEqual(rubber_duck_route(self.one, config)["parent_provider"], "codex")
            for key in ("TINKERTOM_PROVIDER", "TINKERTOM_PROFILE", "TINKERTOM_HELPER",
                        "TINKERTOM_MANAGED", "TINKERTOM_ATTEMPT", "TINKERTOM_RTK",
                        "TINKERTOM_HEADROOM"):
                self.assertNotIn(key, os.environ)

    def test_local_context_and_beads_redirect_are_checked(self):
        local_dir = self.one / ".tinkertom" / "native" / "codex"
        with patch.dict(os.environ, {
            "TINKERTOM_NATIVE_DIR": str(local_dir), "TINKERTOM_PROVIDER": "claude",
        }, clear=False):
            self.assertEqual(active_config(self.one).provider, "codex")
        foreign_beads = self.two / ".beads"
        foreign_beads.mkdir()
        (self.one / ".beads").symlink_to(foreign_beads, target_is_directory=True)
        with self.assertRaises(ValueError):
            beads_environment(self.one)

    def test_local_lock_rejects_foreign_lock_symlink(self):
        foreign = self.two / "foreign.lock"
        foreign.write_text("")
        local_root = self.one / ".tinkertom"
        local_root.mkdir(exist_ok=True)
        (local_root / "runner.lock").symlink_to(foreign)
        with self.assertRaises(ValueError):
            with local_lock(self.one, "runner.lock"):
                pass

    def test_legacy_config_and_state_symlinks_fall_back_to_project_config(self):
        legacy = self.one / ".tinkertom" / "native" / "codex"
        foreign_config = self.two / "foreign-config.json"
        foreign_config.write_text(json.dumps(Config(provider="claude").to_dict()))
        (legacy / "config.json").unlink()
        (legacy / "config.json").symlink_to(foreign_config)
        with patch.dict(os.environ, {"TINKERTOM_NATIVE_DIR": str(legacy)}, clear=False):
            self.assertEqual(active_config(self.one).provider, "codex")

        (legacy / "config.json").unlink()
        foreign_state = self.two / "foreign-state.json"
        foreign_state.write_text(json.dumps({"config": Config(provider="claude").to_dict()}))
        (legacy / "state.json").symlink_to(foreign_state)
        with patch.dict(os.environ, {"TINKERTOM_NATIVE_DIR": str(legacy)}, clear=False):
            self.assertEqual(active_config(self.one).provider, "codex")

    def test_beads_redirect_to_sibling_project_is_rejected(self):
        beads = self.one / ".beads"
        beads.mkdir()
        (self.two / ".beads").mkdir()
        (beads / "redirect").write_text("../Project B/.beads\n")
        with self.assertRaises(ValueError):
            beads_environment(self.one)

    def test_beads_embedded_store_symlink_to_sibling_is_rejected(self):
        beads = self.one / ".beads"
        beads.mkdir()
        foreign_store = self.two / ".beads"
        foreign_store.mkdir()
        (beads / "embeddeddolt").symlink_to(foreign_store, target_is_directory=True)
        with self.assertRaises(ValueError):
            beads_environment(self.one)

    def test_beads_nested_dolt_symlink_to_sibling_is_rejected(self):
        beads = self.one / ".beads"
        beads.mkdir()
        foreign_dolt = self.two / ".beads/embeddeddolt/fixture/.dolt"
        foreign_dolt.mkdir(parents=True)
        local_database = beads / "embeddeddolt/fixture"
        local_database.mkdir(parents=True)
        (local_database / ".dolt").symlink_to(foreign_dolt, target_is_directory=True)
        with self.assertRaises(ValueError):
            beads_environment(self.one)

    def test_beads_metadata_symlink_to_sibling_is_rejected(self):
        beads = self.one / ".beads"
        beads.mkdir()
        foreign_metadata = self.two / "metadata.json"
        foreign_metadata.write_text("{}")
        (beads / "metadata.json").symlink_to(foreign_metadata)
        with self.assertRaises(ValueError):
            beads_environment(self.one)

    def test_beads_prefix_is_valid_and_stable_for_spaced_basename(self):
        self.assertEqual(_beads_prefix(self.one), "project-one")
        self.assertEqual(_beads_prefix(self.one), _beads_prefix(self.one))


if __name__ == "__main__":
    unittest.main()

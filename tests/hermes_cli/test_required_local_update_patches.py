"""Local update barrier contracts without starting Hermes, its gateway, or its updater.

The external local-patches engine has its own integration checks. This fixture
models that process's public exit/status contract and exercises real source
functions, including the already-loaded updater boundary and orphan recovery.
"""
from __future__ import annotations

import ast
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import types
import unittest
from unittest import mock


SOURCE_ROOT = Path(__file__).resolve().parents[2]


def load_functions(relative, names, namespace):
    source = SOURCE_ROOT / relative
    tree = ast.parse(source.read_text())
    functions = [node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name in names]
    future = ast.ImportFrom(module="__future__", names=[ast.alias(name="annotations")], level=0)
    program = ast.fix_missing_locations(ast.Module(body=[future, *functions], type_ignores=[]))
    exec(compile(program, str(source), "exec"), namespace)
    return namespace


class CompletionReached(BaseException):
    pass


class TestRequiredLocalUpdatePatches(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="required-local-update-patches-")
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.root = self.home / "hermes-agent"
        self.patches = self.home / "local-patches"
        self.root.mkdir()
        self.patches.mkdir()
        self.marker = self.patches / "hermes-required-update-order.patch"
        self.marker.write_text("enabled fixture\n")
        self.engine = self.patches / "apply-local-patches.py"
        self.engine.write_text(
            "import os, sys\nfrom pathlib import Path\n"
            "root = Path(os.environ['LOCAL_PATCHES_HERMES_HOME']) / 'hermes-agent'\n"
            "if sys.argv[1:] == ['--required-for-update']:\n"
            "    if (root / 'reject').exists(): sys.exit(7)\n"
            "    (root / 'applied').write_text('verified')\n"
            "elif sys.argv[1:] == ['--verify-required-for-update']:\n"
            "    sys.exit(0 if (root / 'applied').exists() else 1)\n"
            "else: sys.exit(9)\n"
        )
        self.resume_calls = []
        self.synced_tokens = []
        self.events = []
        resume = lambda *args: self.resume_calls.append(args)
        self.exit_handlers = [resume]
        receipt = types.SimpleNamespace(
            _current=types.SimpleNamespace(get=lambda: None),
            record_stage=lambda *args, **kw: self.events.append(("stage", args, kw)),
            record_user_action=lambda *args, **kw: self.events.append(("user_action", args, kw)),
            record_stop_reason=lambda *args, **kw: self.events.append(("stop", args, kw)),
            finalize_pending_update_receipt=lambda *args, **kw: self.events.append(("finalize", args, kw)),
        )
        package = types.ModuleType("hermes_cli")
        package.__path__ = []
        modules = {
            "hermes_cli": package,
            "hermes_cli.update_receipt": receipt,
            "hermes_cli.update_stage": types.SimpleNamespace(publish_stage=lambda *args: None),
            "hermes_cli.update_completion": types.SimpleNamespace(settle_lost_completion=lambda *args: None),
            "hermes_cli.update_cmd_windows": types.SimpleNamespace(_resume_windows_gateways_after_update=resume),
            "hermes_cli.update_pause_record": types.SimpleNamespace(
                sync=lambda token: self.synced_tokens.append(dict(token))),
            "hermes_cli._early_recovery": types.SimpleNamespace(
                interrupted_pull_marker=lambda root: root / "absent-pull-marker"),
            "atexit": types.SimpleNamespace(unregister=lambda fn: self.exit_handlers.remove(fn)
                                             if fn in self.exit_handlers else None),
        }
        patched = mock.patch.dict(sys.modules, modules)
        patched.start()
        self.addCleanup(patched.stop)
        namespace = {
            "Path": Path, "os": os, "sys": sys, "subprocess": subprocess,
            "_m": lambda: types.SimpleNamespace(_resume_windows_gateways_after_update=resume),
            "_completion_receipt": receipt, "_unrestored_autostash_notice": lambda: "",
            "_write_fleet_restart_pending_marker": lambda **kw: None,
            "_current_checkout_sha": lambda: "fixture",
            "run_completion": self.completion,
        }
        self.updater = load_functions("hermes_cli/update_cmd.py", {
            "_apply_required_local_patches_before_completion", "_complete_source_update", "_settle_windows_resume",
        }, namespace)
        self.recovery = load_functions("hermes_cli/update_pause_record.py", {"tree_is_whole"}, {
            "Path": Path, "os": os, "sys": sys, "subprocess": subprocess,
            "install_root": lambda: self.root, "_deps_hold_resume": lambda root: False,
        })
        self.request = {"source": str(self.root), "windows_resume": {
            "platform": "posix", "resume_needed": True, "pause_id": "fixture"},
            "receipt": {"update_id": "fixture"}, "expected_sha": "fixture"}

    def completion(self, request):
        self.events.append(("completion", (self.root / "applied").exists(), {}))
        raise CompletionReached()

    def invoke(self):
        self.updater["_complete_source_update"](self.request)

    def test_patch_application_precedes_fresh_completion(self):
        with self.assertRaises(CompletionReached):
            self.invoke()
        self.assertIn(("completion", True, {}), self.events)
        self.assertTrue(self.request["windows_resume"]["resume_needed"])

    def test_failed_patch_holds_both_normal_and_exit_resume_without_reverting_source(self):
        (self.root / "reject").touch()
        source = self.root / "new-source.txt"
        source.write_text("new upstream source")
        with self.assertRaises(SystemExit) as stopped:
            self.invoke()
        self.assertNotEqual(stopped.exception.code, 0)
        self.assertFalse(any(event[0] == "completion" for event in self.events))
        self.assertEqual(self.exit_handlers, [])
        self.assertEqual(self.resume_calls, [])
        self.assertFalse(self.request["windows_resume"]["resume_needed"])
        self.assertTrue(self.synced_tokens[-1]["required_local_patches_blocked"])
        self.assertIn("resume_deferred", self.synced_tokens[-1])
        self.assertTrue(any(event[0] == "user_action" for event in self.events))
        self.assertEqual(source.read_text(), "new upstream source")

    def test_orphan_stays_held_until_read_only_verification_succeeds(self):
        token = {"required_local_patches_blocked": True}
        allowed, reason = self.recovery["tree_is_whole"](token, self.root)
        self.assertFalse(allowed)
        self.assertTrue(reason)
        self.assertFalse((self.root / "applied").exists(), "orphan recovery may only verify")
        (self.root / "applied").write_text("verified repair")
        allowed, reason = self.recovery["tree_is_whole"](token, self.root)
        self.assertTrue(allowed, reason)
        self.assertNotIn("required_local_patches_blocked", token)
        self.assertEqual((self.root / "applied").read_text(), "verified repair")

    def test_unconfigured_install_keeps_existing_update_behavior(self):
        self.marker.unlink()
        self.engine.unlink()
        with self.assertRaises(CompletionReached):
            self.invoke()
        self.assertIn(("completion", False, {}), self.events)
        self.assertFalse(any(event[0] == "user_action" for event in self.events))

    def test_configured_install_with_missing_engine_is_held(self):
        self.engine.unlink()
        with self.assertRaises(SystemExit):
            self.invoke()
        self.assertEqual(self.exit_handlers, [])
        self.assertTrue(self.request["windows_resume"]["required_local_patches_blocked"])


if __name__ == "__main__":
    unittest.main(verbosity=2)

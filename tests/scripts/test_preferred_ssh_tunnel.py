"""Offline contract tests for the existing-SSH LAN route selector."""

import contextlib
import importlib.util
import io
from pathlib import Path
import subprocess
import unittest
from unittest import mock


SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "preferred_ssh_tunnel.py"
SPEC = importlib.util.spec_from_file_location("preferred_ssh_tunnel", SCRIPT)
tunnel = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(tunnel)


class PreferredSshTunnelTests(unittest.TestCase):
    FORWARD = "127.0.0.1:39803:127.0.0.1:39796"

    def run_main(self, *, probe_result=0, probe_error=None, arguments=None):
        output = io.StringIO()
        error = io.StringIO()
        with (
            mock.patch.object(tunnel.subprocess, "run") as probe,
            mock.patch.object(tunnel.os, "execv") as execute,
            contextlib.redirect_stdout(output),
            contextlib.redirect_stderr(error),
        ):
            probe.return_value = subprocess.CompletedProcess([], probe_result)
            probe.side_effect = probe_error
            result = tunnel.main(arguments or ["--local-forward", self.FORWARD])
        return result, probe, execute, output.getvalue(), error.getvalue()

    def test_authenticated_lan_success_execs_lan_and_preserves_forwards(self):
        second = "[::1]:39804:[::1]:39797"
        result, probe, execute, output, error = self.run_main(
            arguments=["--local-forward", self.FORWARD, "--local-forward", second]
        )

        self.assertEqual(result, 0)
        self.assertEqual((output, error), ("", ""))
        executable, arguments = execute.call_args.args
        self.assertEqual(executable, "/usr/bin/ssh")
        self.assertEqual(arguments[0], executable)
        self.assertEqual(arguments[-1], "alex-pc-lan")
        self.assertIn("-N", arguments)
        self.assertIn("-T", arguments)
        self.assertEqual(
            [arguments[index + 1] for index, item in enumerate(arguments) if item == "-L"],
            [self.FORWARD, second],
        )
        for option in (
            "BatchMode=yes",
            "StrictHostKeyChecking=yes",
            "ConnectTimeout=10",
            "ExitOnForwardFailure=yes",
            "ServerAliveInterval=5",
            "ServerAliveCountMax=2",
            "ControlMaster=no",
            "ControlPath=none",
        ):
            self.assertIn(option, arguments)
        self.assertEqual(probe.call_count, 1)

    def test_probe_is_bounded_authenticated_and_keeps_stderr_private(self):
        _, probe, _, _, _ = self.run_main()

        arguments = probe.call_args.args[0]
        self.assertEqual(arguments[0], "/usr/bin/ssh")
        self.assertEqual(arguments[-2:], ["alex-pc-lan", "exit"])
        self.assertIn("-T", arguments)
        self.assertNotIn("-N", arguments)
        self.assertNotIn("-L", arguments)
        for option in (
            "BatchMode=yes",
            "StrictHostKeyChecking=yes",
            "ConnectTimeout=2",
            "ConnectionAttempts=1",
            "ControlMaster=no",
            "ControlPath=none",
            "ClearAllForwardings=yes",
        ):
            self.assertIn(option, arguments)
        self.assertEqual(probe.call_args.kwargs["timeout"], 4.0)
        self.assertEqual(probe.call_args.kwargs["stdin"], subprocess.DEVNULL)
        self.assertEqual(probe.call_args.kwargs["stdout"], subprocess.DEVNULL)
        self.assertEqual(probe.call_args.kwargs["stderr"], subprocess.PIPE)

    def test_probe_failure_uses_original_alias(self):
        _, probe, execute, output, error = self.run_main(probe_result=255)

        self.assertEqual(execute.call_args.args[1][-1], "desktop-repof1h")
        self.assertEqual(probe.call_count, 1)
        self.assertEqual((output, error), ("", ""))

    def test_probe_timeout_uses_original_alias_without_leaking_diagnostics(self):
        _, probe, execute, output, error = self.run_main(
            probe_error=subprocess.TimeoutExpired(
                "private diagnostic", 4.0, stderr=b"private key diagnostic"
            )
        )

        self.assertEqual(execute.call_args.args[1][-1], "desktop-repof1h")
        self.assertEqual(probe.call_count, 1)
        self.assertEqual((output, error), ("", ""))

    def test_probe_os_error_uses_original_alias(self):
        _, _, execute, output, error = self.run_main(probe_error=OSError("unavailable"))

        self.assertEqual(execute.call_args.args[1][-1], "desktop-repof1h")
        self.assertEqual((output, error), ("", ""))

    def test_check_only_prints_chosen_alias_and_does_not_exec(self):
        for status, expected in ((0, "alex-pc-lan"), (255, "desktop-repof1h")):
            with self.subTest(status=status):
                result, probe, execute, output, error = self.run_main(
                    probe_result=status, arguments=["--check-only"]
                )
                self.assertEqual(result, 0)
                self.assertEqual(output, expected + "\n")
                self.assertEqual(error, "")
                self.assertEqual(probe.call_count, 1)
                execute.assert_not_called()

    def test_rejects_nonloopback_or_ambiguous_forward_before_network_probe(self):
        invalid_forwards = (
            "0.0.0.0:39803:127.0.0.1:39796",
            "*:39803:127.0.0.1:39796",
            "[::]:39803:127.0.0.1:39796",
            "192.168.50.10:39803:127.0.0.1:39796",
            "localhost:39803:127.0.0.1:39796",
            "39803:127.0.0.1:39796",
            "/tmp/socket:/tmp/remote-socket",
            "127.0.0.1:0:127.0.0.1:39796",
            "127.0.0.1:39803:127.0.0.1:65536",
            "127.0.0.1:39803:bad host:39796",
        )
        for forward in invalid_forwards:
            with self.subTest(forward=forward):
                with (
                    mock.patch.object(tunnel.subprocess, "run") as probe,
                    mock.patch.object(tunnel.os, "execv") as execute,
                    contextlib.redirect_stderr(io.StringIO()),
                ):
                    with self.assertRaises(SystemExit) as raised:
                        tunnel.main(["--local-forward", forward])
                self.assertEqual(raised.exception.code, 2)
                probe.assert_not_called()
                execute.assert_not_called()

    def test_tunnel_requires_a_forward_before_network_probe(self):
        with (
            mock.patch.object(tunnel.subprocess, "run") as probe,
            mock.patch.object(tunnel.os, "execv") as execute,
            contextlib.redirect_stderr(io.StringIO()),
        ):
            with self.assertRaises(SystemExit) as raised:
                tunnel.main([])
        self.assertEqual(raised.exception.code, 2)
        probe.assert_not_called()
        execute.assert_not_called()


if __name__ == "__main__":
    unittest.main()

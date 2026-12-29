import subprocess
import unittest
from pathlib import Path
from unittest import mock


class AdkRunnerTests(unittest.TestCase):
    def test_invoke_client_keeps_symlinked_venv_python_path(self) -> None:
        from tests.integration.adk.run import invoke_client

        python_path = Path("fake-venv/bin/python")
        completed = subprocess.CompletedProcess(args=[], returncode=0, stdout='{"status":"passed"}\n', stderr="")
        with (
            mock.patch.object(Path, "resolve", side_effect=AssertionError("must not resolve symlinks")),
            mock.patch("tests.integration.adk.run.subprocess.run", return_value=completed) as run_mock,
        ):
            report = invoke_client(python_path, "http://127.0.0.1:1/mcp", "http://127.0.0.1:2/mcp", "tok")
        self.assertEqual(report["status"], "passed")
        self.assertEqual(run_mock.call_args.args[0][0], str(python_path.absolute()))

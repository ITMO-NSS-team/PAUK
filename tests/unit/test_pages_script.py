"""The public publisher must refuse private data before any GitHub command."""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


class PagesPublisherTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        public = self.root / "public"
        public.mkdir()
        (public / "graph-data.json").write_text(json.dumps({"authors": [{"key": "a0", "label": "Ив… И."}]}))
        for name in ("authors", "repos", "pubs"):
            (public / f"{name}-detail.json").write_text("[]")
        (public / "private.json").write_text("MUST NOT BE UPLOADED")
        fake = self.root / "fake_gh.py"
        fake.write_text("""
import json, os, sys, tarfile
from pathlib import Path
sys.stdout.reconfigure(newline='\\n')
root = Path(os.environ['PUBLISH_TEST_ROOT'])
args = sys.argv[1:]
with (root/'calls').open('a') as stream:
    stream.write(json.dumps(args)+'\\n')
if args[:2] == ['api', 'user']:
    print('test-operator')
elif args[:2] == ['run', 'list']:
    print(42 if (root/'dispatched').exists() else 0)
elif args[:2] == ['workflow', 'run']:
    (root/'dispatched').touch()
elif args[:2] == ['release', 'upload']:
    with tarfile.open(args[3]) as archive:
        (root/'uploaded').write_text(json.dumps(archive.getnames()))
elif args[:2] == ['run', 'watch']:
    sys.exit(int(os.environ.get('PUBLISH_TEST_FAIL', '0')) if '--exit-status' in args else 0)
elif args[:2] == ['run', 'view']:
    print(json.dumps(dict(headSha='abc123',headBranch='main',conclusion='success',url='test-run')))
""")
        self.env = dict(
            PATH=os.defpath,
            TEST_PYTHON=Path(sys.executable).as_posix(),
            TMPDIR=self.root.as_posix(),
            GITHUB_TOKEN="fake-test-token",
            GH_TOKEN="fake-test-token",
            PAUK_PUBLIC_DIR=public.as_posix(),
            PAUK_REPORTS_DIR=(self.root / "reports").as_posix(),
            PAUK_PAGES_RESULT=(self.root / "result").as_posix(),
            PUBLISH_TEST_ROOT=str(self.root),
        )
        self.bash = "bash"
        if os.name == "nt":
            git = shutil.which("git")
            if not git or not (bash := Path(git).parents[1] / "bin/bash.exe").is_file():
                self.skipTest("Git Bash is required to exercise the Pages publisher on Windows")
            self.bash = str(bash)
            self.env["SYSTEMROOT"] = os.environ["SYSTEMROOT"]
        self.script = Path(__file__).parents[2] / "scripts/publish_pages.sh"

    def run_script(self):
        # Shell functions take precedence over any real gh or Python launcher on PATH.
        harness = """
PATH=/usr/bin:/bin
python3() { "$TEST_PYTHON" "$@"; }
gh() { python3 fake_gh.py "$@"; }
readonly -f gh python3
source "$1"
"""
        return subprocess.run(
            [self.bash, "-c", harness, "test", self.script.as_posix()],
            cwd=self.root, env=self.env, capture_output=True, text=True, timeout=15
        )

    def test_only_four_public_files_uploaded_and_workflow_completion_required(self):
        result = self.run_script()
        self.assertEqual(result.returncode, 0, result.stderr)
        uploaded = json.loads((self.root / "uploaded").read_text())
        self.assertNotIn("./private.json", uploaded)
        self.assertEqual(
            {Path(name).name for name in uploaded if name != "."},
            {"graph-data.json", "authors-detail.json", "repos-detail.json", "pubs-detail.json"},
        )
        self.assertEqual(json.loads((self.root / "result").read_text())["conclusion"], "success")
        self.assertIn('"watch"', (self.root / "calls").read_text())
        self.assertNotIn("fake-test-token", result.stdout + result.stderr)

    def test_personal_fields_refused_before_github_is_called(self):
        (self.root / "public/authors-detail.json").write_text('[{"key":"a0","email":"private@example.org"}]')
        result = self.run_script()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Personal author fields", result.stderr)
        self.assertFalse((self.root / "calls").exists())

    def test_real_author_identifiers_are_refused(self):
        (self.root / "public/graph-data.json").write_text('{"authors":[{"key":"A12345"}]}')
        result = self.run_script()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Public author identifiers are not anonymized", result.stderr)
        self.assertFalse((self.root / "calls").exists())

    def test_failed_deployment_has_no_success_result(self):
        self.env["PUBLISH_TEST_FAIL"] = "1"
        self.assertNotEqual(self.run_script().returncode, 0)
        self.assertIn('"watch"', (self.root / "calls").read_text())
        self.assertFalse((self.root / "result").exists())

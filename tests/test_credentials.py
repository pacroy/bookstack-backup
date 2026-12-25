"""Regression tests for MySQL container credentials."""

import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PASSWORD = "root password ' $() ; not-an-argument"

KUBECTL = r"""#!/usr/bin/env python3
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

args = sys.argv[1:]
with open(os.environ["MOCK_LOG"], "a") as log:
    log.write(json.dumps(args) + "\n")
if args[0] == "get":
    print("pod/mysql-pod" if "app=mysql" in args else "pod/bookstack-pod")
elif args[0] == "cp":
    if args[-1] == "./backup/bookstack.sql":
        shutil.copyfile(os.environ["MOCK_SQL"], args[-1])
    elif args[-2] == "./backup/bookstack.tgz":
        Path(os.environ["MOCK_SQL"]).write_text("SELECT 1;\n")
    elif args[-1].startswith("./backup/"):
        Path(args[-1]).write_text("files")
elif args[0] == "exec":
    command = args[args.index("--") + 1:]
    if command[0] == "sh":
        command = [arg.replace("/root/bookstack.sql", os.environ["MOCK_SQL"]) for arg in command]
        env = os.environ.copy()
        env.pop("MYSQL_ROOT_PASSWORD", None)
        if "MOCK_ROOT_PASSWORD" in env:
            env["MYSQL_ROOT_PASSWORD"] = env["MOCK_ROOT_PASSWORD"]
        sys.exit(subprocess.call(command, env=env))
"""

MYSQL = r"""#!/usr/bin/env python3
import json
import os
from pathlib import Path
import sys

assert os.environ.get("MYSQL_PWD") == os.environ["MOCK_ROOT_PASSWORD"]
assert "--user=root" in sys.argv
if os.environ.get("MOCK_AUTH_FAIL"):
    print("authentication failed", file=sys.stderr)
    sys.exit(1)
with open(os.environ["MOCK_EVENTS"], "a") as events:
    events.write(json.dumps([Path(sys.argv[0]).name] + sys.argv[1:]) + "\n")
if Path(sys.argv[0]).name == "mysqldump":
    Path(os.environ["MOCK_SQL"]).write_text("SELECT 1;\n")
elif "--batch" in sys.argv:
    print("information_schema\nbookstack\nmysql\nother_db\nsys")
else:
    assert "SELECT 1;" in sys.stdin.read()
"""


class CredentialTests(unittest.TestCase):
    """Exercise the scripts with a mocked Kubernetes and MySQL environment."""

    def setUp(self):
        self.work = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.work)
        self.bin = self.work / "bin"
        self.bin.mkdir()
        for name, content in (
            ("kubectl", KUBECTL),
            ("mysql", MYSQL),
            ("mysqldump", MYSQL),
        ):
            path = self.bin / name
            path.write_text(content)
            path.chmod(0o755)
        self.env = os.environ.copy()
        for name in ("MYSQL_ROOT_PASSWORD", "HOST_FROM", "HOST_TO"):
            self.env.pop(name, None)
        self.env.update(
            PATH=str(self.bin) + os.pathsep + self.env["PATH"],
            KUBE_CONTEXT="test-context",
            WIKI_NAMESPACE="test-namespace",
            MYSQL_APP_LABEL="mysql",
            BOOKSTACK_APP_LABEL="bookstack",
            MOCK_ROOT_PASSWORD=PASSWORD,
            MOCK_LOG=str(self.work / "kubectl.log"),
            MOCK_EVENTS=str(self.work / "events.log"),
            MOCK_SQL=str(self.work / "remote.sql"),
        )

    def run_script(self, name):
        """Run a script in the isolated mock environment."""
        return subprocess.run(
            ["bash", str(ROOT / name), "-y"],
            cwd=self.work,
            env=self.env,
            text=True,
            capture_output=True,
            check=False,
        )

    def test_backup_and_restore_use_container_root_password(self):
        """Both operations use the container password without exposing it in argv."""
        backup = self.run_script("backup.sh")
        self.assertEqual(backup.returncode, 0, backup.stderr)
        restore = self.run_script("restore.sh")
        self.assertEqual(restore.returncode, 0, restore.stderr)
        event_lines = (self.work / "events.log").read_text().splitlines()
        events = [json.loads(line) for line in event_lines]
        command_names = [event[0] for event in events]
        self.assertEqual(command_names, ["mysql", "mysqldump", "mysql"])
        self.assertIn("bookstack", events[1])
        self.assertIn("other_db", events[1])
        self.assertNotIn("mysql", events[1])
        log = (self.work / "kubectl.log").read_text()
        self.assertNotIn(
            PASSWORD,
            log + backup.stdout + backup.stderr + restore.stdout + restore.stderr,
        )
        self.assertNotIn("secret", log)

    def test_missing_or_empty_container_password_fails(self):
        """Missing credentials fail before MySQL or restore file operations."""
        for script in ("backup.sh", "restore.sh"):
            for value in (None, ""):
                with self.subTest(script=script, value=value):
                    if value is None:
                        self.env.pop("MOCK_ROOT_PASSWORD", None)
                    else:
                        self.env["MOCK_ROOT_PASSWORD"] = value
                    result = self.run_script(script)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn("MYSQL_ROOT_PASSWORD is not set", result.stderr)
                    self.assertFalse((self.work / "events.log").exists())
                    self.assertFalse((self.work / "remote.sql").exists())

    def test_mysql_authentication_failure_is_reported(self):
        """Authentication failures propagate to the caller."""
        self.env["MOCK_AUTH_FAIL"] = "1"
        for script in ("backup.sh", "restore.sh"):
            with self.subTest(script=script):
                result = self.run_script(script)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("authentication failed", result.stderr)
                self.assertFalse((self.work / "events.log").exists())


if __name__ == "__main__":
    unittest.main()

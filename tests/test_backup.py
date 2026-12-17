"""Offline tests for the backup command using a fake restic executable."""

import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch


BACKUP = Path(os.environ.get("RESTIC_BACKUP_SCRIPT", Path(__file__).resolve().parents[1] / "backup.py"))

spec = importlib.util.spec_from_file_location("backup", BACKUP)
backup = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = backup
spec.loader.exec_module(backup)

FAKE_RESTIC = """\
import json
import os
from pathlib import Path
import sys

record = {
    "args": sys.argv[1:],
    "repository": os.getenv("RESTIC_REPOSITORY"),
    "password_file": os.getenv("RESTIC_PASSWORD_FILE"),
}
with Path(os.environ["FAKE_RESTIC_CALLS"]).open("a", encoding="utf-8") as f:
    f.write(json.dumps(record) + "\\n")
if "version" in record["args"] or "--version" in record["args"]:
    print("restic 0.20.0 compiled with go1.25.0 on linux/amd64")
    sys.exit(0)
if "backup" in record["args"]:
    print(json.dumps({"message_type": "summary", "snapshot_id": "c0ffee12"}))
sys.exit(int(os.environ.get("FAKE_RESTIC_EXIT", "0")))
"""


@unittest.skipUnless(sys.platform.startswith("linux"), "Requires a Linux executable stub")
class BackupCliTests(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory(prefix="snapshot backup tests ")
        self.addCleanup(work.cleanup)
        self.root = Path(work.name)
        first = self.root / "first source"
        second = self.root / "second source"
        first.mkdir()
        second.mkdir()
        password = self.root / "repository password"
        password.write_text("fake-password-for-test\n", encoding="utf-8")
        restic = self.root / "fake restic"
        restic.write_text("#!" + sys.executable + "\n" + FAKE_RESTIC, encoding="utf-8")
        restic.chmod(0o700)
        self.calls_path = self.root / "restic calls.jsonl"
        self.config_path = self.root / "backup profile.json"
        self.config = {
            "repository": "rclone:test:backup repository/host",
            "password_file": str(password),
            "restic": str(restic),
            "sources": [str(first), str(second)],
            "snapshot": "none",
            "log_directory": str(self.root / "log files"),
        }

    def run_cli(self, *arguments, native_exit=0):
        self.config_path.write_text(json.dumps(self.config), encoding="utf-8")
        env = {key: value for key, value in os.environ.items() if not key.startswith("RESTIC_")}
        env["FAKE_RESTIC_CALLS"] = str(self.calls_path)
        env["FAKE_RESTIC_EXIT"] = str(native_exit)
        return subprocess.run(
            [sys.executable, str(BACKUP), "--config", str(self.config_path), *arguments],
            env=env,
            cwd=self.root,
            capture_output=True,
            text=True,
            timeout=30,
        )

    def calls(self):
        if not self.calls_path.exists():
            return []
        return [json.loads(line) for line in self.calls_path.read_text(encoding="utf-8").splitlines()]

    def assert_success(self, result):
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def one_backup_call(self):
        calls = self.calls()
        self.assertFalse(
            any(set(call["args"]) & {"init", "prune", "forget"} for call in calls),
            calls,
        )
        backups = [call for call in calls if "backup" in call["args"]]
        self.assertEqual(len(backups), 1, calls)
        return backups[0]

    def assert_value(self, args, switches, expected):
        self.assertTrue(
            any(
                arg == f"{switch}={expected}"
                or (arg == switch and args[index + 1:index + 2] == [expected])
                for switch in switches
                for index, arg in enumerate(args)
            ),
            args,
        )

    def test_live_backup_passes_arguments_without_splitting_paths(self):
        self.config.update(host="lab workbench", tags=["weekly", "research data"], excludes=["*.tmp"])
        result = self.run_cli()
        self.assert_success(result)
        call = self.one_backup_call()
        args = call["args"]
        for source in self.config["sources"]:
            self.assertIn(source, args)
        self.assertNotIn("--use-fs-snapshot", args)
        self.assertNotIn("--dry-run", args)
        self.assert_value(args, ["--host"], self.config["host"])
        for tag in self.config["tags"]:
            self.assert_value(args, ["--tag"], tag)
        self.assert_value(args, ["--exclude", "-e"], "*.tmp")
        if call["repository"] != self.config["repository"]:
            self.assert_value(args, ["--repo", "--repository", "-r"], self.config["repository"])
        if call["password_file"] != self.config["password_file"]:
            self.assert_value(args, ["--password-file", "-p"], self.config["password_file"])
        self.assertNotIn("fake-password-for-test", result.stdout + result.stderr)

    def test_dry_run_uses_restic_dry_run(self):
        result = self.run_cli("--dry-run")
        self.assert_success(result)
        self.assertIn("--dry-run", self.one_backup_call()["args"])

    def test_forever_never_invokes_forget(self):
        self.assert_success(self.run_cli("--retention"))
        self.config["retention"] = {"mode": "forever"}
        self.assert_success(self.run_cli("--retention", "--apply"))
        self.assertEqual(self.calls(), [])

    def test_policy_previews_and_scopes_to_configured_host_and_tag(self):
        self.config.update(
            host="test-host",
            retention={
                "mode": "policy",
                "scope_tag": "project",
                "keep_last": 3,
                "keep_monthly": 12,
                "keep_yearly": "unlimited",
                "keep_tags": ["archive"],
            },
        )
        self.assert_success(self.run_cli("--retention"))
        (call,) = self.calls()
        args = call["args"]
        self.assertIn("forget", args)
        self.assertIn("--dry-run", args)
        self.assertNotIn("--prune", args)
        for switch, value in (
            ("--host", "test-host"), ("--tag", "project"), ("--keep-last", "3"),
            ("--keep-monthly", "12"), ("--keep-yearly", "unlimited"), ("--keep-tag", "archive"),
        ):
            self.assert_value(args, [switch], value)

    def test_policy_requires_scope_and_positive_counts(self):
        base = {"mode": "policy", "scope_tag": "project", "keep_last": 3}
        for changes in ({"scope_tag": ""}, {"keep_last": True}, {"keep_last": 0},
                        {"keep_last": "unlimited"}, {"keep_yearly": "unlimitted"},
                        {"scope_tag": "project,unrelated"},
                        {"auto_apply": "true"}, {"prune": 1}):
            with self.subTest(changes=changes):
                self.config["retention"] = base | changes
                self.assertNotEqual(self.run_cli("--retention", "--apply").returncode, 0)
        for key in ("auto_apply", "prune"):
            with self.subTest(forever_key=key):
                self.config["retention"] = {"mode": "forever", key: False}
                self.assertNotEqual(self.run_cli().returncode, 0)
        self.assertEqual(self.calls(), [])

    def test_policy_auto_applies_and_prunes_after_successful_backup(self):
        self.config.update(
            host="test-host",
            retention={"mode": "policy", "scope_tag": "project", "keep_daily": 14},
        )
        self.assert_success(self.run_cli())
        backup_call, forget_call = self.calls()
        self.assertIn("backup", backup_call["args"])
        self.assertIn("forget", forget_call["args"])
        self.assertIn("--prune", forget_call["args"])
        self.assertNotIn("--dry-run", forget_call["args"])
        self.assert_value(forget_call["args"], ["--keep-daily"], "14")
        self.assert_value(forget_call["args"], ["--tag"], "project")

    def test_policy_can_disable_prune_or_auto_apply(self):
        self.config.update(
            host="test-host",
            retention={"mode": "policy", "scope_tag": "project", "keep_daily": 14, "prune": False},
        )
        self.assert_success(self.run_cli())
        backup_call, forget_call = self.calls()
        self.assertIn("backup", backup_call["args"])
        self.assertIn("forget", forget_call["args"])
        self.assertNotIn("--prune", forget_call["args"])

        self.calls_path.unlink()
        self.config["retention"]["auto_apply"] = False
        self.assert_success(self.run_cli())
        self.one_backup_call()

    def test_policy_skips_auto_apply_on_dry_run_and_incomplete_backup(self):
        self.config.update(
            host="test-host",
            retention={"mode": "policy", "scope_tag": "project", "keep_daily": 14},
        )
        self.assert_success(self.run_cli("--dry-run"))
        self.assertIn("--dry-run", self.one_backup_call()["args"])

        self.calls_path.unlink()
        result = self.run_cli(native_exit=3)
        self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
        self.one_backup_call()

    def test_retention_apply_respects_prune_setting(self):
        self.config.update(
            host="test-host",
            retention={"mode": "policy", "scope_tag": "project", "keep_daily": 14},
        )
        self.assert_success(self.run_cli("--retention", "--apply"))
        (call,) = self.calls()
        self.assertIn("forget", call["args"])
        self.assertIn("--prune", call["args"])
        self.assertNotIn("--dry-run", call["args"])

        self.calls_path.unlink()
        self.config["retention"]["prune"] = False
        self.assert_success(self.run_cli("--retention", "--apply"))
        (call,) = self.calls()
        self.assertIn("forget", call["args"])
        self.assertNotIn("--prune", call["args"])

    def test_partial_backup_is_reported_as_exit_code_three(self):
        result = self.run_cli(native_exit=3)
        self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
        self.one_backup_call()

    def test_unknown_snapshot_strategy_fails_without_running_restic(self):
        self.config["snapshot"] = "typo"
        result = self.run_cli()
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.calls(), [], result.stdout + result.stderr)

    def test_linux_does_not_accept_vss(self):
        self.config["snapshot"] = "vss"
        result = self.run_cli()
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.calls(), [], result.stdout + result.stderr)

    def test_missing_snapshot_setting_cannot_silently_use_live_data(self):
        del self.config["snapshot"]
        result = self.run_cli()
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.calls(), [], result.stdout + result.stderr)

    @unittest.skipUnless(sys.platform.startswith("linux"), "log_group is for Linux")
    def test_log_group_may_read_the_logs(self):
        import grp
        self.config["log_group"] = grp.getgrgid(os.getgid()).gr_name
        self.assert_success(self.run_cli())
        directory = self.root / "log files"
        logs = list(directory.glob("*.log"))
        self.assertEqual(len(logs), 1)
        self.assertEqual(directory.stat().st_mode & 0o777, 0o750)
        self.assertEqual(logs[0].stat().st_mode & 0o777, 0o640)
        self.assertEqual(logs[0].stat().st_gid, os.getgid())

    def test_logs_are_private_without_log_group(self):
        self.assert_success(self.run_cli())
        logs = list((self.root / "log files").glob("*.log"))
        self.assertEqual(logs[0].stat().st_mode & 0o777, 0o600)

    def test_unknown_log_group_fails_without_running_restic(self):
        self.config["log_group"] = "no-such-group-for-test"
        result = self.run_cli()
        self.assertEqual(result.returncode, 1)
        self.assertIn("log_group", result.stderr)
        self.assertEqual(self.calls(), [])

    def test_options_go_to_every_restic_command_before_it(self):
        command = "sftp.command=C:/Windows/System32/OpenSSH/ssh.exe -F C:/ssh config/config backup-host -s sftp"
        self.config["options"] = [command, "sftp.connections=2"]
        self.config["retention"] = {"mode": "policy", "scope_tag": "scope", "keep_daily": 7}
        self.assert_success(self.run_cli())
        calls = self.calls()
        self.assertEqual(len(calls), 2, calls)   # backup, then forget
        for call in calls:
            args = call["args"]
            verb = next(i for i, a in enumerate(args) if a in ("backup", "forget"))
            options = [args[i + 1] for i, a in enumerate(args[:verb]) if a == "-o"]
            self.assertEqual(options, self.config["options"], args)

    def test_malformed_option_fails_without_running_restic(self):
        self.config["options"] = ["sftp.args"]
        result = self.run_cli()
        self.assertEqual(result.returncode, 1)
        self.assertIn("options", result.stderr)
        self.assertEqual(self.calls(), [])

    def test_missing_source_stops_before_running_restic(self):
        self.config["sources"].append(str(self.root / "missing source"))
        result = self.run_cli()
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.calls(), [], result.stdout + result.stderr)


class VssReportTests(unittest.TestCase):
    def test_requires_confirmation_for_every_source_volume(self):
        report = backup.VssReport()
        report.observe(r"successfully created snapshot for [C:\]")
        with self.assertRaisesRegex(backup.BackupError, "Missing confirmation"):
            report.verify({"c:\\", "d:\\"})
        report.observe(r"successfully created snapshot for [D:\]")
        report.verify({"c:\\", "d:\\"})

    def test_reports_vss_failure_despite_a_success_confirmation(self):
        report = backup.VssReport()
        report.observe(r"successfully created snapshot for [C:\]")
        report.observe(r"VSS error: snapshot failed")
        with self.assertRaisesRegex(backup.BackupError, "live reads"):
            report.verify({"c:\\"})

    def test_ignores_unrelated_mountpoints_but_rejects_overlapping_ones(self):
        report = backup.VssReport([r"D:\labscript"])
        report.observe(r"successfully created snapshot for [d:\]")
        report.observe(r" - d:\googledrive\ (not snapshotted)")
        report.observe(r" - d:\labscript2\ (not snapshotted)")
        report.verify({"d:\\"})

        nested = backup.VssReport([r"D:\labscript"])
        nested.observe(r"successfully created snapshot for [d:\]")
        nested.observe(r" - d:\labscript\submount\ (not snapshotted)")
        with self.assertRaisesRegex(backup.BackupError, "live reads"):
            nested.verify({"d:\\"})


@unittest.skipUnless(sys.platform.startswith("linux"), "Tests the Linux snapshot workflow")
class BtrfsTests(unittest.TestCase):
    def test_removes_temporary_snapshot_if_restic_cannot_start(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source, stage = root / "source subvolume", root / "snapshots"
            source.mkdir()
            stage.mkdir()
            profile = SimpleNamespace(sources=[source], snapshot="btrfs", btrfs_snapshot_directory=stage)

            original_stat = Path.stat

            def stat_path(path, *args, **kwargs):
                if path == source:
                    return SimpleNamespace(st_ino=256)
                return original_stat(path, *args, **kwargs)

            commands = []

            def run_btrfs(args, **kwargs):
                commands.append(args)
                if args[2] == "snapshot":
                    self.assertEqual(args[3:5], ["-r", str(source)])
                    Path(args[-1]).mkdir()
                elif args[2] == "delete":
                    Path(args[-1]).rmdir()

            with (
                patch.object(Path, "stat", stat_path),
                patch.object(backup, "nested_mount", return_value=None),
                patch.object(backup.shutil, "which", return_value="/usr/sbin/btrfs"),
                patch.object(backup.subprocess, "run", side_effect=run_btrfs),
                patch.object(backup, "invoke_restic", side_effect=OSError("restic unavailable")) as restic,
            ):
                with self.assertRaisesRegex(OSError, "restic unavailable"):
                    backup.run_backup(profile, lambda _: None)
                self.assertEqual(restic.call_args.args[1], ["."])
                self.assertEqual(restic.call_args.kwargs["cwd"], Path(commands[1][-1]))

            self.assertEqual([args[2] for args in commands], ["show", "snapshot", "delete"])
            self.assertEqual(commands[1][-1], commands[2][-1])
            self.assertEqual(list(stage.iterdir()), [])

    def test_nested_subvolume_stub_fails_snapshot_validation(self):
        with tempfile.TemporaryDirectory() as directory:
            snapshot = Path(directory)
            stub = snapshot / "nested subvolume"
            stub.mkdir()
            original_lstat = Path.lstat

            def lstat(path):
                if path == stub:
                    return SimpleNamespace(st_ino=2)
                return original_lstat(path)

            with patch.object(Path, "lstat", lstat):
                with self.assertRaisesRegex(backup.BackupError, "Nested Btrfs subvolume"):
                    backup.scan_nested_subvolumes(snapshot)


if __name__ == "__main__":
    unittest.main()

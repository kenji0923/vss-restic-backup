#!/usr/bin/env python3
"""Run a restic backup from a JSON profile on Windows or Linux."""

import argparse
from contextlib import contextmanager
import ctypes
from dataclasses import dataclass, field
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path, PureWindowsPath
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
from typing import Optional


class BackupError(Exception):
    pass


KEEP_PERIODS = ("last", "hourly", "daily", "weekly", "monthly", "yearly")


@dataclass
class Retention:
    mode: str
    scope_tag: Optional[str]
    keep_counts: dict[str, int | str]
    keep_tags: list[str]
    auto_apply: bool = False
    prune: bool = False


@dataclass
class Profile:
    repository: str
    password_file: Path
    sources: list[Path]
    snapshot: str
    restic: str
    log_directory: Path
    host: Optional[str]
    tags: list[str]
    excludes: list[str]
    btrfs_snapshot_directory: Optional[Path]
    retention: Retention
    log_group: Optional[int] = None
    options: list[str] = field(default_factory=list)


def absolute_path(value, name):
    path = Path(value).expanduser()
    if not path.is_absolute():
        raise BackupError(f"{name} must be an absolute path: {value}")
    return path.resolve()


def is_inside(path, sources):
    return any(path.is_relative_to(source) for source in sources)


def load_retention(data):
    if not isinstance(data, dict):
        raise BackupError("retention must be a JSON object.")
    keep_keys = {f"keep_{period}" for period in KEEP_PERIODS}
    unknown = data.keys() - keep_keys - {"mode", "scope_tag", "keep_tags", "auto_apply", "prune"}
    if unknown:
        raise BackupError("Unknown retention keys: " + ", ".join(sorted(unknown)))
    mode = data.get("mode", "forever")
    if mode not in ("forever", "policy"):
        raise BackupError("retention.mode must be forever or policy.")
    scope = data.get("scope_tag")
    if "scope_tag" in data and (
        not isinstance(scope, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", scope)
    ):
        raise BackupError("retention.scope_tag must be a nonempty tag using letters, digits, ., _, or -.")
    configured_counts = data.keys() & keep_keys
    if mode == "forever":
        if configured_counts or (data.keys() & {"keep_tags", "auto_apply", "prune"}):
            raise BackupError("Remove keep_*, keep_tags, auto_apply, and prune fields for forever retention.")
        return Retention(mode, scope, {}, [], False, False)
    if not scope or not configured_counts:
        raise BackupError("Policy retention requires a scope_tag and at least one keep count.")
    counts = {}
    for period in KEEP_PERIODS:
        key = f"keep_{period}"
        if key in data:
            count = data[key]
            unlimited = period != "last" and count == "unlimited"
            if not unlimited and (type(count) is not int or count < 1):
                allowed = "a positive integer" if period == "last" else "a positive integer or 'unlimited'"
                raise BackupError(f"retention.{key} must be {allowed}.")
            counts[period] = count
    tags = data.get("keep_tags", [])
    if not isinstance(tags, list) or any(
        not isinstance(tag, str) or not tag.strip() or tag != tag.strip()
        or "," in tag or "\0" in tag or tag == scope
        for tag in tags
    ):
        raise BackupError("retention.keep_tags must list individual protection tags other than the scope tag.")
    auto_apply = data.get("auto_apply", True)
    if type(auto_apply) is not bool:
        raise BackupError("retention.auto_apply must be a boolean.")
    prune = data.get("prune", True)
    if type(prune) is not bool:
        raise BackupError("retention.prune must be a boolean.")
    return Retention(mode, scope, counts, tags, auto_apply, prune)


def load_profile(config):
    with config.open(encoding="utf-8-sig") as stream:
        data = json.load(stream)
    if not isinstance(data, dict):
        raise BackupError("Profile must be a JSON object.")

    unknown = data.keys() - Profile.__annotations__.keys()
    if unknown:
        raise BackupError("Unknown profile keys: " + ", ".join(sorted(unknown)))

    def string(name, default=None):
        value = data.get(name, default)
        if not isinstance(value, str) or not value.strip() or "\0" in value:
            raise BackupError(f"{name} must be a nonempty string.")
        return value

    def strings(name):
        value = data.get(name, [])
        if not isinstance(value, list) or any(
            not isinstance(item, str) or not item.strip() or "\0" in item for item in value
        ):
            raise BackupError(f"{name} must be an array of nonempty strings.")
        return value

    windows = sys.platform == "win32"
    linux = sys.platform.startswith("linux")
    if not (windows or linux):
        raise BackupError("Only Windows and Linux are supported.")
    snapshot = string("snapshot", "vss" if windows else None)
    if snapshot not in ({"vss", "none"} if windows else {"btrfs", "none"}):
        raise BackupError(f"Snapshot mode {snapshot!r} is unavailable on this operating system.")

    sources = [absolute_path(item, "source") for item in strings("sources")]
    if not sources or len(sources) != len(set(sources)):
        raise BackupError("Provide at least one source and list each source only once.")
    for path in sources:
        if not path.is_dir():
            raise BackupError(f"Source directory unavailable: {path}")

    repository = string("repository")
    password_file = absolute_path(string("password_file"), "password_file")
    if not password_file.is_file():
        raise BackupError(f"Password file unavailable: {password_file}")
    log_directory = absolute_path(
        string("log_directory", str(config.parent / "logs")), "log_directory"
    )
    for path in (password_file, log_directory):
        if is_inside(path, sources):
            raise BackupError(f"Keep the password file and log directory outside the sources: {path}")

    # A local repository must also stay out of the backup, including with local: syntax.
    local_repository = repository.removeprefix("local:")
    if repository.startswith("local:") or Path(repository).is_absolute() or ":" not in repository:
        repo_path = absolute_path(local_repository, "local repository")
        if is_inside(repo_path, sources):
            raise BackupError(f"Keep the local repository outside the sources: {repo_path}")
        repository = f"local:{repo_path}" if repository.startswith("local:") else str(repo_path)

    stage = None
    if snapshot == "btrfs":
        if len(sources) != 1:
            raise BackupError("Btrfs mode takes exactly one source subvolume per profile.")
        stage = absolute_path(string("btrfs_snapshot_directory"), "btrfs_snapshot_directory")
        if not stage.is_dir() or is_inside(stage, sources):
            raise BackupError("Use an existing snapshot directory outside the source subvolume.")
    elif "btrfs_snapshot_directory" in data:
        raise BackupError("btrfs_snapshot_directory requires snapshot mode btrfs.")

    tags = strings("tags")
    if any("," in tag for tag in tags):
        raise BackupError("List each tag separately without commas.")
    log_group = None
    if "log_group" in data:
        if not linux:
            raise BackupError("log_group is available on Linux only.")
        import grp
        try:
            log_group = grp.getgrnam(string("log_group")).gr_gid
        except KeyError:
            raise BackupError(f"log_group: no group {data['log_group']!r}.") from None
    # restic's extended options (-o key=value), for every restic command,
    # such as sftp.command or rclone.args for a configuration of the
    # backup's own.
    options = strings("options")
    if any(not re.fullmatch(r"[A-Za-z0-9_.-]+=.*", option, re.S) for option in options):
        raise BackupError("options must be restic options of the form key=value, such as sftp.args=-F /path.")
    restic = shutil.which(string("restic", "restic"))
    if restic is None:
        raise BackupError("restic executable was not found. Set restic to its absolute path.")
    return Profile(
        repository, password_file, sources, snapshot, os.path.abspath(restic),
        log_directory, string("host") if "host" in data else None, tags, strings("excludes"), stage,
        load_retention(data.get("retention", {})), log_group, options,
    )


def windows_source_volumes(sources):
    if not ctypes.windll.shell32.IsUserAnAdmin():
        raise BackupError("Run VSS backups in an elevated administrator session.")
    volumes = set()
    for path in sources:
        drive = path.anchor
        volume_path = ctypes.create_unicode_buffer(32768)
        fixed_drive = bool(re.fullmatch(r"[A-Za-z]:\\", drive)) and (
            ctypes.windll.kernel32.GetDriveTypeW(ctypes.c_wchar_p(drive)) == 3
        )
        if not fixed_drive or not ctypes.windll.kernel32.GetVolumePathNameW(
            ctypes.c_wchar_p(str(path)), volume_path, len(volume_path)
        ) or volume_path.value.casefold() != drive.casefold():
            raise BackupError(f"VSS requires a source on a local fixed drive root: {path}")
        volumes.add(drive.casefold())
    return volumes


def windows_paths_overlap(first, second):
    a = PureWindowsPath(str(first).casefold()).parts
    b = PureWindowsPath(str(second).casefold()).parts
    n = min(len(a), len(b))
    return n > 0 and a[:n] == b[:n]


class VssReport:
    def __init__(self, sources=()):
        self.sources = list(sources)
        self.volumes = set()
        self.failed = False
        self.cleanup_failed = False

    def observe(self, line):
        result = re.fullmatch(r"successfully created snapshot for \[([a-z]:[\\/])\]", line.strip(), re.I)
        if result:
            self.volumes.add(result[1].replace("/", "\\").casefold())
        mountpoint = re.fullmatch(r"\s*-\s+(.+?)\s+\(not snapshotted\)\s*", line, re.I)
        if mountpoint:
            if not self.sources or any(windows_paths_overlap(source, mountpoint[1]) for source in self.sources):
                self.failed = True
        elif re.search(r"\bvss error\b|failed to create snapshot|\(not snapshotted\)", line, re.I):
            self.failed = True
        if "failed to delete vss snapshot" in line.casefold():
            self.cleanup_failed = True

    def verify(self, expected):
        missing = expected - self.volumes
        if self.failed or missing:
            message = "VSS could not be confirmed. restic can fall back to live reads."
            if missing:
                message += " Missing confirmation for " + ", ".join(sorted(missing))
            raise BackupError(message)
        if self.cleanup_failed:
            raise BackupError("restic reported a VSS snapshot cleanup failure. See the run log.")


def nested_mount(source):
    # Spaces, tabs, newlines and backslashes in mountinfo paths are octal-escaped.
    with open("/proc/self/mountinfo", encoding="utf-8", errors="surrogateescape") as stream:
        for line in stream:
            encoded = line.split(" ", 5)[4]
            mount = Path(re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), encoded))
            if mount != source and mount.is_relative_to(source):
                return mount
    return None


def scan_nested_subvolumes(snapshot):
    def fail(error):
        raise error

    for directory, subdirectories, _ in os.walk(snapshot, onerror=fail):
        for name in subdirectories:
            path = Path(directory) / name
            if path.lstat().st_ino == 2:
                raise BackupError(f"Nested Btrfs subvolume omitted by the snapshot: {path.relative_to(snapshot)}")


@contextmanager
def btrfs_snapshot(profile, log):
    source = profile.sources[0]
    btrfs = shutil.which("btrfs")
    if btrfs is None:
        raise BackupError("Btrfs mode requires btrfs-progs.")
    if source.stat().st_ino != 256:
        raise BackupError(f"Btrfs mode requires a subvolume root: {source}")

    subprocess.run([btrfs, "subvolume", "show", str(source)], stdout=subprocess.DEVNULL, check=True)
    mount = nested_mount(source)
    if mount is not None:
        raise BackupError(f"Unmount or back up the nested mount in a separate profile: {mount}")

    work = Path(tempfile.mkdtemp(prefix="restic-btrfs-", dir=profile.btrfs_snapshot_directory))
    snapshot = work / "snapshot"
    try:
        log(f"Creating read-only Btrfs snapshot: {snapshot}")
        subprocess.run([btrfs, "subvolume", "snapshot", "-r", str(source), str(snapshot)], check=True)
        scan_nested_subvolumes(snapshot)
        yield snapshot
    finally:
        try:
            if snapshot.exists():
                subprocess.run([btrfs, "subvolume", "delete", str(snapshot)], check=True)
            work.rmdir()
        except (OSError, subprocess.CalledProcessError) as error:
            raise BackupError(f"Could not clean up the temporary snapshot at {work}: {error}") from error


def call_restic(profile, command, log, *, cwd=None, observe=None):
    args = [profile.restic, "-r", profile.repository, "--password-file", str(profile.password_file)]
    for option in profile.options:
        args.extend(["-o", option])
    args.extend(command)
    # The profile specifies both the repository and the password source.
    env = os.environ.copy()
    env.pop("RESTIC_REPOSITORY_FILE", None)
    env.pop("RESTIC_PASSWORD", None)
    env.pop("RESTIC_PASSWORD_COMMAND", None)

    with subprocess.Popen(
        args, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace",
    ) as process:
        try:
            for line in process.stdout:
                log(line.rstrip("\r\n"))
                if observe is not None:
                    observe(line)
        except BaseException:
            process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
            raise
        result = process.wait()
    return result if result >= 0 else 128 - result


def btrfs_source_tag(profile):
    key = hashlib.sha256(os.fsencode(profile.sources[0])).hexdigest()
    return f"btrfs-source-{key}"


def snapshot_host(profile):
    return profile.host or os.getenv("RESTIC_HOST") or socket.gethostname()


def invoke_restic(profile, sources, log, *, dry_run=False, cwd=None, vss=None):
    args = ["backup", "--verbose=1"]
    if dry_run:
        args.append("--dry-run")
    tags = list(profile.tags)
    if profile.retention.scope_tag:
        tags.append(profile.retention.scope_tag)
        args.extend(["--host", snapshot_host(profile)])
    elif profile.host:
        args.extend(["--host", profile.host])
    if vss is not None:
        args.append("--use-fs-snapshot")
    if cwd is not None:
        # The temporary Btrfs path changes each run.
        tags.append(btrfs_source_tag(profile))
        args.extend(["--group-by", "host,tags"])
    for tag in dict.fromkeys(tags):
        args.extend(["--tag", tag])
    for pattern in profile.excludes:
        args.extend(["--exclude", pattern])
    args.extend(["--", *map(str, sources)])
    return call_restic(profile, args, log, cwd=cwd, observe=vss.observe if vss is not None else None)


def run_backup(profile, log, *, dry_run=False):
    if profile.snapshot == "btrfs":
        with btrfs_snapshot(profile, log) as snapshot:
            return invoke_restic(profile, ["."], log, dry_run=dry_run, cwd=snapshot)
    if profile.snapshot == "vss":
        volumes = windows_source_volumes(profile.sources)
        report = VssReport(profile.sources)
        result = invoke_restic(profile, profile.sources, log, dry_run=dry_run, vss=report)
        if result == 0:
            report.verify(volumes)
        return result
    return invoke_restic(profile, profile.sources, log, dry_run=dry_run)


def run_retention(profile, log, *, apply=False):
    retention = profile.retention
    if retention.mode == "forever":
        log("Forever retention is enabled. All snapshots are kept.")
        return 0
    tags = [retention.scope_tag]
    group = "host,paths"
    if profile.snapshot == "btrfs":
        tags.append(btrfs_source_tag(profile))
        group = "host"
    args = ["forget", "--host", snapshot_host(profile), "--tag", ",".join(tags), "--group-by", group]
    if not apply:
        args.append("--dry-run")
    elif retention.prune:
        args.append("--prune")
    for period, count in retention.keep_counts.items():
        args.extend([f"--keep-{period}", str(count)])
    for tag in retention.keep_tags:
        args.extend(["--keep-tag", tag])
    return call_restic(profile, args, log)


def stop(_signal, _frame):
    raise KeyboardInterrupt


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True, help="Path to a JSON backup profile")
    parser.add_argument("--retention", action="store_true", help="Preview the configured retention policy")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="Pass --dry-run to restic backup")
    mode.add_argument("--apply", action="store_true", help="Apply retention and remove expired snapshots")
    args = parser.parse_args()
    if args.apply and not args.retention:
        parser.error("--apply requires --retention")
    config = args.config.resolve()
    try:
        profile = load_profile(config)
        # The logs are private unless log_group may read them, for a
        # monitor that runs as another user than the backup.
        group = profile.log_group
        profile.log_directory.mkdir(mode=0o700 if group is None else 0o750,
                                    parents=True, exist_ok=True)
        if group is not None:
            os.chown(profile.log_directory, -1, group)
            profile.log_directory.chmod(0o750)
        timestamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
        log_path = profile.log_directory / f"{config.stem}-{timestamp}-{os.getpid()}.log"
        def private_log(path, flags):
            descriptor = os.open(path, flags, 0o600 if group is None else 0o640)
            if group is not None:
                os.fchown(descriptor, -1, group)
                os.fchmod(descriptor, 0o640)
            return descriptor

        with open(log_path, "x", encoding="utf-8", errors="backslashreplace",
                  buffering=1, opener=private_log) as handle:
            def log(message):
                handle.write(message + "\n")
                print(message, flush=True)

            operation = "retention" if args.retention else "backup"
            preview = not args.apply if args.retention else args.dry_run
            log(f"{datetime.now().astimezone().isoformat()} config={config} operation={operation} "
                f"snapshot={profile.snapshot} dry_run={preview}")
            log(f"Log: {log_path}")
            try:
                if args.retention:
                    code = run_retention(profile, log, apply=args.apply)
                else:
                    code = run_backup(profile, log, dry_run=args.dry_run)
                    if (
                        code == 0
                        and not args.dry_run
                        and profile.retention.mode == "policy"
                        and profile.retention.auto_apply
                    ):
                        log("Applying retention policy after backup...")
                        code = run_retention(profile, log, apply=True)
            except (BackupError, OSError, subprocess.CalledProcessError) as error:
                log(f"ERROR: {error}")
                return 1
            except KeyboardInterrupt:
                log(f"ERROR: {operation.capitalize()} interrupted.")
                return 130
            log(f"{operation.capitalize()} exit code: {code}")
            return code
    except (BackupError, OSError, ValueError) as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="backslashreplace")
    if os.name == "posix":
        signal.signal(signal.SIGTERM, stop)
    sys.exit(main())

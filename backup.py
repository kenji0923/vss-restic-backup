#!/usr/bin/env python3
"""Run a restic backup from a JSON profile on Windows or Linux."""

import argparse
from contextlib import contextmanager
import ctypes
from dataclasses import dataclass
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import tempfile
from typing import Optional


class BackupError(Exception):
    pass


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


def absolute_path(value, name):
    path = Path(value).expanduser()
    if not path.is_absolute():
        raise BackupError(f"{name} must be an absolute path: {value}")
    return path.resolve()


def is_inside(path, sources):
    return any(path.is_relative_to(source) for source in sources)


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
    restic = shutil.which(string("restic", "restic"))
    if restic is None:
        raise BackupError("restic executable was not found. Set restic to its absolute path.")
    return Profile(
        repository, password_file, sources, snapshot, os.path.abspath(restic),
        log_directory, string("host") if "host" in data else None, tags, strings("excludes"), stage,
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


class VssReport:
    def __init__(self):
        self.volumes = set()
        self.failed = False
        self.cleanup_failed = False

    def observe(self, line):
        result = re.fullmatch(r"successfully created snapshot for \[([a-z]:[\\/])\]", line.strip(), re.I)
        if result:
            self.volumes.add(result[1].replace("/", "\\").casefold())
        if re.search(r"\bvss error\b|failed to create snapshot|\(not snapshotted\)", line, re.I):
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


def invoke_restic(profile, sources, log, *, dry_run=False, cwd=None, vss=None):
    args = [profile.restic, "-r", profile.repository, "--password-file", str(profile.password_file),
            "backup", "--verbose=1"]
    if dry_run:
        args.append("--dry-run")
    if profile.host:
        args.extend(["--host", profile.host])
    tags = list(profile.tags)
    if vss is not None:
        args.append("--use-fs-snapshot")
    if cwd is not None:
        # The on-disk staging pathname changes. Stable tree paths and a stable tag
        # let restic find the parent without using the staging path as a group key.
        key = hashlib.sha256(os.fsencode(profile.sources[0])).hexdigest()
        tags.append(f"btrfs-source-{key}")
        args.extend(["--group-by", "host,tags"])
    for tag in tags:
        args.extend(["--tag", tag])
    for pattern in profile.excludes:
        args.extend(["--exclude", pattern])
    args.extend(["--", *map(str, sources)])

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
                if vss is not None:
                    vss.observe(line)
        except BaseException:
            process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
            raise
        result = process.wait()
    return result if result >= 0 else 128 - result


def run_backup(profile, log, *, dry_run=False):
    if profile.snapshot == "btrfs":
        with btrfs_snapshot(profile, log) as snapshot:
            return invoke_restic(profile, ["."], log, dry_run=dry_run, cwd=snapshot)
    if profile.snapshot == "vss":
        volumes = windows_source_volumes(profile.sources)
        report = VssReport()
        result = invoke_restic(profile, profile.sources, log, dry_run=dry_run, vss=report)
        if result == 0:
            report.verify(volumes)
        return result
    return invoke_restic(profile, profile.sources, log, dry_run=dry_run)


def stop(_signal, _frame):
    raise KeyboardInterrupt


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True, help="Path to a JSON backup profile")
    parser.add_argument("--dry-run", action="store_true", help="Pass --dry-run to restic backup")
    args = parser.parse_args()
    config = args.config.resolve()
    try:
        profile = load_profile(config)
        profile.log_directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        timestamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
        log_path = profile.log_directory / f"{config.stem}-{timestamp}-{os.getpid()}.log"
        def private_log(path, flags):
            return os.open(path, flags, 0o600)

        with open(log_path, "x", encoding="utf-8", errors="backslashreplace",
                  buffering=1, opener=private_log) as handle:
            def log(message):
                handle.write(message + "\n")
                print(message, flush=True)

            log(f"{datetime.now().astimezone().isoformat()} config={config} mode={profile.snapshot} dry_run={args.dry_run}")
            log(f"Log: {log_path}")
            try:
                code = run_backup(profile, log, dry_run=args.dry_run)
            except (BackupError, OSError, subprocess.CalledProcessError) as error:
                log(f"ERROR: {error}")
                return 1
            except KeyboardInterrupt:
                log("ERROR: Backup interrupted.")
                return 130
            log(f"restic exit code: {code}")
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

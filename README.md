# VSS and Btrfs backups with restic

`backup.py` runs restic from a JSON profile on Windows or Linux. A profile contains
the source directories, repository, password-file path, and snapshot mode. The
same runner works with a local repository or a restic backend such as rclone or
SFTP.

| Mode | Platform | Source that restic reads |
| --- | --- | --- |
| `vss` | Windows | Local fixed volumes using restic's VSS integration |
| `btrfs` | Linux | A temporary read-only snapshot of one Btrfs subvolume |
| `none` | Windows or Linux | The configured paths. Use for closed datasets or for a snapshot already mounted by another tool. |

Windows defaults to `vss`. Linux requires a mode in the profile. The runner writes
one log per run and propagates restic's exit code, including exit 3 for an
incomplete backup. It operates on an existing repository. Repository initialization
and retention are explicit restic operations. A filesystem snapshot provides a
point-in-time view. Applications that are mid-write can require recovery when
restored. Schedule snapshots of active databases or similar files according to
the application's backup requirements.

## Initial setup

1. Install Python 3.10 or newer and restic. Windows VSS output is checked against
   restic 0.20.0. On Linux, restic 0.18.1 and 0.20.0 support the flags used here.
   Install and configure any backend helper under the account that runs the job.
   For `rclone:`, this includes rclone on that account's PATH and its remote
   configuration. Use an SFTP configuration that works without an interactive
   password or host-key prompt.
2. Copy the applicable profile from `examples/` to a private configuration
   directory and edit the repository, sources, and password-file path. Store the
   restic password as a single line in a separate file. Restrict access to that
   file and retain a copy of the password where it remains accessible if this
   system fails. Use separate repositories when machines should have independent
   retention and recovery.
3. For a new repository, run `restic -r REPOSITORY --password-file PASSWORD_FILE init`
   as the backup account. Substitute the values from the profile. For an existing
   repository, use `snapshots` in place of `init` to verify access.
4. Run the profile with `--dry-run`, then run it again without that flag. Dry runs
   exercise source access and snapshot creation where enabled. Confirm the real
   run exited 0 and the output includes the saved restic snapshot ID.

```text
python backup.py --config /absolute/path/to/profile.json --dry-run
python backup.py --config /absolute/path/to/profile.json
```

## Windows

Install the repo and profile in local directories writable only by trusted
administrators and the backup account. Run the first backup from an elevated
PowerShell as the same account that will run the task.

```powershell
$profile = 'C:\ProgramData\restic-backup\workstation.json'
python.exe .\backup.py --config $profile --dry-run
python.exe .\backup.py --config $profile
```

Each configured source in VSS mode must be on a local fixed drive, such as
`D:\Research Data`. Configure subdirectories on separate drives as separate
source paths. Use ordinary data folders without nested volume mount points.
VSS is built into Windows. The runner checks the restic log for successful
snapshot creation for each source drive and reports an error if it sees a VSS
failure or lacks confirmation. restic may already have read the live files
or saved a snapshot when it reports a VSS error. Investigate such a run before
relying on its snapshot. [restic VSS source](https://github.com/restic/restic/blob/v0.20.0/internal/fs/fs_local_vss.go)

Use the task helper from an elevated PowerShell. Specify a Python executable
visible to the task account. The task runs daily at the supplied local time with
highest privileges and skips a second instance while it is already running.

```powershell
.\Register-BackupTask.ps1 -TaskName 'Restic-Workstation' -Config $profile `
  -PythonPath 'C:\Path\To\python.exe' -DailyAt '02:45'
Start-ScheduledTask -TaskName 'Restic-Workstation'
Get-ScheduledTaskInfo -TaskName 'Restic-Workstation'
```

The default task runs while the account is signed in. Add `-RunWhenLoggedOff`
for Task Scheduler password logon. The prompt asks for the Windows account
password. For cloud storage use a restic backend or rclone remote available to
that account. Drive letters created by a desktop sync app can be unavailable
in a scheduled session. After the test task finishes, inspect its last result
and the runner's log.

## Linux

Choose the mode for the source filesystem and the consistency requirement.

- **Btrfs.** Install `btrfs-progs`. Set `sources` to one subvolume root and
  `btrfs_snapshot_directory` to an existing directory outside the source on
  the same Btrfs filesystem. Restrict the staging directory to the backup
  account. The account needs permission to create and delete subvolumes.
  Give nested mounts or subvolumes their own profiles. The runner rejects
  them in Btrfs mode because a parent snapshot omits their contents.
  Snapshots created by this runner are deleted after each run. If the process
  is forcibly killed or the machine loses power, inspect any remaining
  `restic-btrfs-*/snapshot` under the configured staging directory.
  [Btrfs subvolume documentation](https://btrfs.readthedocs.io/en/stable/btrfs-subvolume.html)
- **ext4 or XFS.** Set `snapshot` to `none` and select completed datasets, or
  configure a separately managed snapshot and use its read-only mount path
  as the source. LVM snapshots require an LVM logical volume. ZFS snapshots
  apply to ZFS datasets. This runner automates Btrfs snapshot creation.
  [LVM snapshot documentation](https://man7.org/linux/man-pages/man8/lvcreate.8.html)

For periodic runs, set the systemd service's `ExecStart=` to the following
command with your installed paths and connect the service to a timer. Run it
as the account with source, repository and snapshot permissions.

```ini
ExecStart=/usr/bin/python3 /opt/vss-restic-backup/backup.py --config /etc/restic-backup/profile.json
```

## Profile keys

- `sources` sets absolute directory paths. The password file, log directory
  and any local repository must be outside the sources.
- `repository` follows restic's repository syntax. Use an absolute path for
  a local repository. Keep credentials in the backend configuration and the
  password file.
- `password_file` sets the absolute path to the restic password file.
- `snapshot` is `vss`, `btrfs` or `none`.
- `restic` defaults to `restic` on PATH. Use an absolute executable path for
  scheduled deployments.
- `host` optionally sets the host name in restic snapshots. It defaults to
  restic's host selection.
- `tags` and `excludes` are optional arrays of strings. Excludes use restic
  patterns. In Btrfs mode, prefer name-based patterns because restic reads from
  a temporary directory.
- `log_directory` defaults to a `logs` subdirectory beside the profile.
- `btrfs_snapshot_directory` applies to Btrfs mode only.

## Verify a restore

Use `restic -r REPOSITORY --password-file PASSWORD_FILE snapshots` to get a
snapshot ID and `restic ... ls SNAPSHOT_ID` to see its paths. Then restore a
known file to a fresh scratch directory. Use an exact snapshot ID when several
profiles share one repository.

```text
restic -r REPOSITORY --password-file PASSWORD_FILE restore SNAPSHOT_ID --target SCRATCH_DIR --include PATH_FROM_LS --verify
```

In Btrfs mode the restore tree begins at the contents of the source subvolume.
The snapshot metadata records the temporary path. A stable source tag lets
restic select the previous run from the same source even when that path changes.
Use the same host and tags for consecutive runs. [restic backup paths and parent selection](https://restic.readthedocs.io/en/stable/040_backup.html)

Run the offline tests on Linux with `python3 -m unittest discover -s tests -v`.

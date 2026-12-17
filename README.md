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
incomplete backup. It operates on an existing repository and keeps all restic
snapshots by default. A filesystem snapshot provides a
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
  -PythonPath 'C:\Path\To\python.exe' -DailyAt '02:45','14:45'
Start-ScheduledTask -TaskName 'Restic-Workstation'
Get-ScheduledTaskInfo -TaskName 'Restic-Workstation'
```

Pass one local time for a daily backup or multiple times for more frequent
backups. To change an existing task, edit its triggers in Task Scheduler.
By default, the task uses Task Scheduler password logon so it runs even when
the account is logged off; the prompt asks for the Windows account password.
Add `-RunOnlyWhenLoggedOn` to run only while the account is signed in
(interactive logon, no password prompt). For cloud storage use a restic backend
or rclone remote available to that account. Drive letters created by a desktop
sync app can be unavailable in a scheduled session. After the test task
finishes, inspect its last result and the runner's log.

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
as the account with source, repository and snapshot permissions: a system
service run by root reads every file, including other users' private ones.
Logs are readable only by the account that runs the backup. To let a monitor
that runs as another user read them, set `log_group` to a group of that
user: the log directory becomes `750` and the logs `640`, owned by that
group.

```ini
ExecStart=/usr/bin/python3 /opt/vss-restic-backup/backup.py --config /etc/restic-backup/profile.json
```

Set the frequency in the timer's `[Timer]` section. This example runs twice a day
in local time.

```ini
[Timer]
OnCalendar=*-*-* 02:45:00
OnCalendar=*-*-* 14:45:00
Persistent=true
```

## Retention

To keep all restore points indefinitely, use this profile setting. Omitting
`retention` has the same effect.

```json
"retention": {"mode": "forever"}
```

A successful backup captures the files present at that time. A file removed from
the source remains available through any retained snapshot that captured it.
Choose the backup frequency to capture the data you need, and keep a separately
managed copy plus the repository password for long-term recovery.

For selective retention, give the profile a stable `scope_tag` that is unique
within the repository. The runner adds it to new backups. In `policy` mode,
after a clean backup (exit code 0, not `--dry-run`), the runner automatically
applies retention and prunes unreferenced data (`restic forget --prune`) by
default. Set `"auto_apply": false` to skip automatic retention after backups,
or `"prune": false` to run `restic forget` without `--prune`. This example keeps
7 daily, 4 weekly and 12 monthly restore points, the latest snapshot from every
year with a backup, and every snapshot with the `archive` protection tag.

```json
"retention": {
  "mode": "policy",
  "scope_tag": "workstation-project",
  "keep_daily": 7,
  "keep_weekly": 4,
  "keep_monthly": 12,
  "keep_yearly": "unlimited",
  "keep_tags": ["archive"],
  "auto_apply": true,
  "prune": true
}
```

Use the same `scope_tag` and `host` across runs. You can set a `scope_tag` in
`forever` mode to identify those backups before changing policy later. When a
scope tag is first introduced, existing snapshots without that tag stay outside
the policy. Use a positive integer for any count. Calendar rules from
`keep_hourly` through `keep_yearly` also accept `"unlimited"` to keep the
latest snapshot in every period that has a backup. A snapshot is retained
if it satisfies any configured rule. Use `forever` for every backup time, or
pin selected snapshots to keep files that may be absent from later restore
points. To pin an existing snapshot in this scope, run
`restic -r REPOSITORY --password-file PASSWORD_FILE tag --add archive SNAPSHOT_ID`.
Use the new ID shown by `restic snapshots` for later restores.

```text
python backup.py --config /absolute/path/to/profile.json --retention
python backup.py --config /absolute/path/to/profile.json --retention --apply
```

The first command previews changes (`--dry-run`, without pruning). Review the
candidates and verify the backups you plan to retain before using `--apply` or
enabling `auto_apply`. restic can save an incomplete snapshot before a backup
reports a failure (exit code 3 skips automatic retention). Both commands leave
snapshots alone in `forever` mode. Applying a policy removes snapshot records
for its scope and, unless `"prune": false`, reclaims unreferenced storage on the
repository as a whole. [restic retention and pruning](https://restic.readthedocs.io/en/stable/060_forget.html)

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
- `log_group` (Linux) optionally sets a group that may read the logs.
- `options` is an optional array of restic extended options, `key=value`,
  passed as `-o key=value` to every restic command of the profile, such as
  `sftp.command` on Linux. On Windows, restic 0.20 hangs when it runs
  Windows' OpenSSH for an `sftp:` repository; reach an ssh server there
  through rclone's own sftp client instead, with an `rclone:REMOTE:/path`
  repository and an rclone configuration of the task's own:
  `"rclone.args=serve restic --stdio --config C:/ProgramData/restic-backup/ssh/rclone.conf"`.
  Write paths in an option with forward slashes and without spaces: restic
  splits the value at spaces and treats a backslash as an escape character.
- `tags` and `excludes` are optional arrays of strings. Excludes use restic
  patterns. In Btrfs mode, prefer name-based patterns because restic reads from
  a temporary directory.
- `log_directory` defaults to a `logs` subdirectory beside the profile.
- `btrfs_snapshot_directory` applies to Btrfs mode only.
- `retention` sets the optional policy. The default is `forever`.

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

## Monitor

`monitor/backup_monitor.py` checks the backups of several Windows machines
from a Linux host and posts the result to a Microsoft Teams channel. It logs
in to each machine over ssh, reads every profile in
`C:\ProgramData\restic-backup`, the scheduled task that runs it and the log of
its last real backup. With the repository password and rclone configuration,
it also asks each repository for its latest snapshot, which confirms
independently that the data arrived. A profile is ok when its last backup
ended with exit code 0 and, where checked, the repository has a snapshot,
both within `max_age_hours` (default 26); a warning with exit code 3 (a
snapshot saved without some unreadable files); otherwise failed. The Teams
message lists every profile and the changes since the previous run.

Backups of Linux machines, run by systemd system or user timers, are checked
from their profiles, logs and timers in the same way: the monitoring machine
itself without ssh (`local` in the configuration), others over ssh
(`linux_hosts`). The profiles are looked for in `/etc/restic-backup` and
`~/.config/restic-backup` of the ssh user. For a backup run by root, the
logs must be readable by that user (`log_group`).

It also lists the folders at the top of each local drive, in `C:\Users` and
in the backed-up user folders, and marks each as backed up, partly backed
up, excluded, ignored or not backed up. Folders not backed up give the host
a warning (`<host>-folders`); list the ones that need no backup under
`ignore` in the configuration (see `config.example.json`; Windows system
folders are ignored already). Each run writes a dashboard,
`~/.local/state/backup-monitor/www/index.html`, with every profile, its
recent history, the schedule, settings and sizes of each profile, the
space at each destination and the folder lists; `install.sh -w` serves it
on port 8780 without authentication, for the lab network
(`dashboard_server.py`). A Google shared drive does not report its free
space: the monitor counts its use with `rclone size`, and its storage limit
is entered on the dashboard (stored in `~/.config/backup-monitor/limits.json`).
For an `sftp:` repository the monitor runs a short script on the host over
ssh: `df` of the repository's file system by default, or, with
`"destination_space": {"<ssh host>": "vast-quota"}`, the group quota of
FASRC lab storage such as `/n/holylabs` (where `df` shows the whole file
system), or `df` where FASRC's VAST quota file has no quota for the path.
Less than 10% free gives a warning.

The monitor reads the repository of each profile from the profile itself,
so it follows a repository that moves once the profiles are deployed again.
A Windows profile's `rclone:<ssh host>:/<path>` repository whose ssh host is
listed in `destination_space` is opened as `sftp:<ssh host>:/<path>`.
It runs restic with its own settings, not with the profile's `options`: an
`sftp:` repository must be reachable under the same ssh host name from the
monitoring account (its `~/.ssh/config`), with a key that the server
accepts.

Teams is set up on the dashboard too: the webhook URL (stored, never shown
again), how often the report with every check goes out (every day, on
weekdays, on Mondays or never), and alerts, sent at the morning run only
when a check of a chosen kind is new: a failed backup, little space at a
destination, unreadable files or folders not backed up (optionally every day
while it lasts). A button sends a test message. `monitor/backup-dashboard.xml`
is a firewalld service for that port; its comment says how to enable it.

`monitor/install.sh` installs it as a systemd user service with a timer at
08:00. Run it as the account that will run the monitor. That account needs
ssh keys without passphrase for the Windows machines, and lingering so that
the timer runs while it is logged out.

```text
monitor/install.sh -s gen0 -t -w     # secrets from gen0, Teams URL, dashboard
systemctl --user start backup-monitor.service
journalctl --user -u backup-monitor -e
python3 ~/.local/share/backup-monitor/backup_monitor.py --no-teams   # check by hand
```

For the Teams URL, add the workflow "Post to a channel when a webhook
request is received" to the channel (Workflows app) and copy its URL. The
URL, the password and rclone.conf are stored in `~/.config/backup-monitor`
with mode 600; keep them out of the repository.


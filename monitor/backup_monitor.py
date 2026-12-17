#!/usr/bin/env python3
"""Checks the backups made by backup.py on Windows machines and reports to
the terminal and, if configured, to a Microsoft Teams channel.

For each host in the configuration it logs in over ssh (key-based, as the
user running this), reads every profile in C:\\ProgramData\\restic-backup,
the scheduled task that runs it and the log of its last real backup. If a
repository password file is configured, it also asks each repository, with
restic from this machine, for the time of the latest snapshot of the
profile. A profile is
  ok       its last backup ended with exit code 0 and, where checked, the
           repository has a snapshot, both within max_age_hours;
  warning  the same, but the backup ended with exit code 3: a snapshot was
           saved but some files could not be read;
  failed   anything else: no task or log, the task disabled, another exit
           code, nothing recent, or the host or repository unreachable.

It also lists the folders at the top of each local drive, in C:\\Users and
in the backed-up user folders, and marks each as backed up, partly backed
up, excluded, ignored (system folders and the configuration's "ignore") or
not backed up. A host with folders not backed up gets a warning,
<host>-folders.

Teams: the settings are made on the dashboard (teams.json and the webhook
URL file in ~/.config/backup-monitor). A report with every check goes out
every day, on weekdays, on Mondays or never; an alert goes out when a check
of a chosen kind (failed backup, little space, unreadable files, folders not
backed up) is new since the previous run, or every day while it lasts. The state, the history and a dashboard
(www/index.html: profiles with their history, and the folders of every
host) are kept in ~/.local/state/backup-monitor. Exit code: 0 when every
profile is ok, 1 with warnings, 2 with failures, 3 if Teams could not be
reached.

Configuration, JSON (default ~/.config/backup-monitor/config.json):
  hosts            ssh names of the Windows machines
  max_age_hours    default 26
  teams_webhook_url_file  file holding the URL of a Teams Workflows webhook
                   ("Post to a channel when a webhook request is received"),
                   default ~/.config/backup-monitor/teams-webhook-url; set
                   on the dashboard or with install.sh -t
  password_file    restic password of the repositories; the repository
                   check is skipped when this is omitted or the file missing
  rclone_config    rclone.conf for rclone: repositories (RCLONE_CONFIG)
  destination_limits  storage limit in bytes per rclone remote whose free
                   space rclone about cannot tell, such as a Google shared
                   drive, whose use is counted with rclone size:
                   {"GoogleDrive": 1099511627776}. Limits set on the
                   dashboard (~/.config/backup-monitor/limits.json) take
                   precedence. Less than 10% free gives a warning,
                   <remote>-space.
  restic           restic executable, default restic
  dashboard_url    address of the dashboard for a button in Teams messages,
                   such as http://192.168.1.5:8780/
  local            backups of this machine, run by systemd system or user
                   timers: {"host": "linux0"}; "profiles" sets the
                   pattern of the profile files, one or a list, default
                   /etc/restic-backup/*.json and
                   ~/.config/restic-backup/*.json. A profile's timer is
                   the one whose service names the profile file. Logs of
                   root's backups are read with log_group in the profile.
  linux_hosts      ssh names of other Linux machines, checked like local
  destination_space  how to tell the space of an sftp: destination, per ssh
                   host name: "df" (default: df on the repository's file
                   system) or "vast-quota" (FASRC lab storage such as
                   /n/holylabs: the quota of the group that owns the
                   repository, from FASRC's VAST quota file, which is
                   updated every few minutes, and df where that file has
                   no quota for the path, such as /n/lab_storage):
                   {"restic-fasrc": "vast-quota"}. A Windows profile's
                   rclone:<ssh host>:/<path> repository with one of these
                   ssh hosts is opened as sftp:<ssh host>:/<path>.
  ignore           folders that need no backup, per host name or "*" for
                   all: {"gen1": ["C:\\Xilinx"], "*": ["GoogleDriveFS"]};
                   a pattern without \\ matches the folder name, * and **
                   as in restic

Usage: backup_monitor.py [--config FILE] [--no-teams] [--host HOST]...
"""

import argparse
import base64
import datetime
import json
import shlex
import glob
import html
import inspect
import os
import re
import shutil
import subprocess
import sys
import urllib.parse
import urllib.request

kMark = {'ok': '✅', 'warning': '⚠️', 'failed': '❌'}

# Runs on the Windows machine; prints one line of JSON, a list of profiles.
kProbe = r'''
$ErrorActionPreference = 'SilentlyContinue'
$dir = 'C:\ProgramData\restic-backup'
function Iso($t) { if ($t -and $t.Year -gt 2000) { $t.ToString('o') } else { $null } }
$tasks = @(Get-ScheduledTask | Where-Object { ($_.Actions | ForEach-Object { $_.Arguments }) -match 'backup\.py' })
$out = @()
foreach ($f in @(Get-ChildItem $dir -Filter *.json -File)) {
  $p = Get-Content $f.FullName -Raw | ConvertFrom-Json
  $item = [ordered]@{ profile = $f.BaseName; repository = $p.repository; host = $p.host;
                      tags = @($p.tags) + @($p.retention.scope_tag | Where-Object { $_ });
                      sources = @($p.sources); excludes = @($p.excludes);
                      snapshot = $p.snapshot; retention = $p.retention;
                      task = $null; log = $null; running = $false }
  $t = $tasks | Where-Object { ($_.Actions | ForEach-Object { $_.Arguments }) -match [regex]::Escape($f.FullName) } | Select-Object -First 1
  if ($t) {
    $i = $t | Get-ScheduledTaskInfo
    $item.task = [ordered]@{ name = $t.TaskName; state = "$($t.State)"; last_run = Iso $i.LastRunTime;
                             last_result = $i.LastTaskResult; next_run = Iso $i.NextRunTime;
                             schedule = @($t.Triggers | Where-Object { $_.Enabled } | ForEach-Object {
                               $at = ([datetime]$_.StartBoundary).ToString('HH:mm')
                               switch -regex ($_.CimClass.CimClassName) { 'Daily' { "daily $at" } 'Weekly' { "weekly $at" } default { $at } } }) }
  }
  $logs = if ($p.log_directory) { $p.log_directory } else { Join-Path $dir 'logs' }
  foreach ($l in @(Get-ChildItem $logs -Filter "$($f.BaseName)-*.log" | Sort-Object LastWriteTime -Descending)) {
    $lines = @(Get-Content $l.FullName)
    if ($lines.Count -eq 0 -or $lines[0] -notmatch 'operation=backup' -or $lines[0] -match 'dry_run=True') { continue }
    $exit = ($lines | Select-String 'exit code: (\d+)' | Select-Object -Last 1)
    if (-not $exit -and $item.task -and $item.task.state -eq 'Running') { $item.running = $true; continue }
    $snap = ($lines | Select-String '^snapshot (\w+) saved' | Select-Object -Last 1)
    $added = ($lines | Select-String '^Added to the repository: (.*)' | Select-Object -Last 1)
    $errors = @($lines | Where-Object { $_ -match '^(error|Fatal)' })
    $item.log = [ordered]@{ file = $l.Name; started = ($lines[0] -split ' ')[0]; finished = Iso $l.LastWriteTime;
      exit_code = if ($exit) { [int]$exit.Matches[0].Groups[1].Value } else { $null };
      snapshot = if ($snap) { $snap.Matches[0].Groups[1].Value } else { $null };
      added = if ($added) { $added.Matches[0].Groups[1].Value.Trim() } else { $null };
      error_count = $errors.Count; errors = @($errors | Select-Object -First 3) }
    break
  }
  $out += [pscustomobject]$item
}
# Folders at the top of each local drive, in C:\Users and in each source
# there, without those that Windows hides as system folders.
$sys = [IO.FileAttributes]::Hidden -bor [IO.FileAttributes]::System
$drives = @(Get-CimInstance Win32_LogicalDisk -Filter 'DriveType=3')
$parents = @($drives | ForEach-Object { "$($_.DeviceID)\" }) + @('C:\Users') +
           @($out | ForEach-Object { $_.sources } | Where-Object { $_ -like 'C:\Users\*' } | Sort-Object -Unique)
$folders = @(foreach ($parent in $parents) {
  Get-ChildItem $parent -Directory -Force | Where-Object { ($_.Attributes -band $sys) -ne $sys } |
    ForEach-Object { [ordered]@{ path = $_.FullName; parent = $parent; modified = Iso $_.LastWriteTime } }
})
$disks = @($drives | ForEach-Object { [ordered]@{ drive = $_.DeviceID; size = $_.Size; free = $_.FreeSpace } })
ConvertTo-Json -InputObject ([ordered]@{ profiles = @($out); folders = $folders; drives = $disks }) -Depth 6 -Compress
'''

# Reads the probe as one base64 line on stdin: a long -EncodedCommand would
# pass cmd's limit of 8191 characters, and waiting for the end of stdin can
# hang with OpenSSH on Windows.
kBootstrap = (
    '$ProgressPreference = "SilentlyContinue"\n'
    '$s = [Console]::In.ReadLine()\n'
    '& ([ScriptBlock]::Create([Text.Encoding]::UTF8.GetString('
    '[Convert]::FromBase64String($s))))')


def Now():
  return datetime.datetime.now(datetime.timezone.utc)


def ParseTime(text):
  if not text:
    return None
  try:
    value = datetime.datetime.fromisoformat(text.replace('Z', '+00:00'))
  except ValueError:
    # PowerShell writes 7 decimal places; Python before 3.11 takes 6.
    head, _, tail = text.partition('.')
    digits = ''.join(c for c in tail if c.isdigit())[:6]
    zone = tail[len(''.join(c for c in tail if c.isdigit())):]
    value = datetime.datetime.fromisoformat(f'{head}.{digits}{zone}')
  if value.tzinfo is None:
    value = value.astimezone()
  return value


def Local(value):
  return value.astimezone().strftime('%m-%d %H:%M') if value else '-'


def Probe(host):
  bootstrap = base64.b64encode(kBootstrap.encode('utf-16-le')).decode()
  run = subprocess.run(
      ['ssh', '-T', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=10', host,
       f'powershell -NoProfile -NonInteractive -EncodedCommand {bootstrap}'],
      input=base64.b64encode(kProbe.encode()).decode() + '\n',
      capture_output=True, text=True, timeout=300)
  if run.returncode != 0:
    raise RuntimeError(run.stderr.strip().splitlines()[-1] if run.stderr
                       else f'ssh exit code {run.returncode}')
  lines = [line for line in run.stdout.splitlines() if line.startswith('{')]
  if not lines:
    raise RuntimeError('no answer from the probe')
  return json.loads(lines[-1])


def LatestSnapshots(repository, config):
  """Returns the snapshots of a repository, newest last."""
  run = subprocess.run(
      [config.get('restic', 'restic'), '-r', repository, '--password-file',
       os.path.expanduser(config['password_file']), '--no-lock', 'snapshots',
       '--json'], capture_output=True, text=True,
      env=ResticEnvironment(config),
      timeout=600)
  if run.returncode != 0:
    raise RuntimeError(run.stderr.strip().splitlines()[-1] if run.stderr
                       else f'restic exit code {run.returncode}')
  return sorted(json.loads(run.stdout) or [], key=lambda s: s['time'])


# Folders that need no backup, matched against the whole path or its last
# part, case ignored; the configuration adds more under "ignore".
kIgnore = [
    '$*', 'PerfLogs', 'Program Files', 'Program Files (x86)', 'ProgramData',
    'Windows', 'Recovery', 'inetpub', 'OneDriveTemp', 'Intel', 'AMD',
    'NVIDIA', 'Drivers', 'Driver', 'dell', 'Apps', 'e-logo', 'MSOCache',
    'System Volume Information', 'Config.Msi', 'Documents and Settings',
    r'C:\Users\Default', r'C:\Users\Default User', r'C:\Users\All Users',
    r'C:\Users\Public', r'C:\Users\defaultuser*', r'C:\Users\TEMP*',
    r'C:\Users\UMFD-*', r'C:\Users\DWM-*',
]
kFolderStatus = {
    'included': ('✅', 'backed up'),
    'partial': ('◐', 'partly backed up'),
    'excluded': ('⊘', 'excluded'),
    'ignored': ('–', 'ignored'),
    'unprotected': ('⚠️', 'not backed up'),
}


def Norm(path):
  return path.rstrip('\\').lower()


def Under(path, parent):
  """True if path is parent or inside it."""
  path, parent = Norm(path), Norm(parent)
  return path == parent or path.startswith(parent + '\\')


def PatternRegex(pattern):
  """Turns a restic pattern into a regular expression for a Windows path."""
  out = ''
  i = 0
  while i < len(pattern):
    if pattern.startswith('**', i):
      out += '.*'
      i += 2
    elif pattern[i] == '*':
      out += r'[^\\]*'
      i += 1
    elif pattern[i] == '?':
      out += r'[^\\]'
      i += 1
    else:
      out += re.escape(pattern[i])
      i += 1
  return re.compile(out, re.I)


def Matches(pattern, path):
  """True if a restic pattern matches path or one of its parents."""
  regex = PatternRegex(pattern.rstrip('\\'))
  parts = path.rstrip('\\').split('\\')
  if '\\' not in pattern:
    return any(regex.fullmatch(part) for part in parts)
  return any(regex.fullmatch('\\'.join(parts[:n]))
             for n in range(1, len(parts) + 1))


def Excluded(path, excludes):
  """Whether restic skips path, following the order of the patterns."""
  excluded = False
  for pattern in excludes:
    if pattern.startswith('!'):
      wanted = pattern[1:]
      # Taking back a path inside this folder means descending into it.
      if Matches(wanted, path) or Norm(wanted).startswith(Norm(path) + '\\'):
        excluded = False
    elif Matches(pattern, path):
      excluded = True
  return excluded


def ClassifyFolder(path, profiles, ignore):
  """Returns (status, profile names) of a folder."""
  names = []
  status = None
  for item in profiles:
    for source in [x for x in item.get('sources') or [] if x]:
      excludes = [x for x in item.get('excludes') or [] if x]
      if Under(path, source):
        if Excluded(path, excludes):
          state = 'excluded'
        elif any(not e.startswith('!') and '\\' in e
                 and Norm(e).startswith(Norm(path) + '\\')
                 for e in excludes):
          state = 'partial'
        else:
          state = 'included'
      elif Under(source, path):
        state = 'partial'
      else:
        continue
      names.append(item['profile'])
      rank = ['excluded', 'partial', 'included']
      if status is None or rank.index(state) > rank.index(status):
        status = state
  if status:
    return status, sorted(set(names))
  name = path.rstrip('\\').rsplit('\\', 1)[-1]
  for pattern in ignore:
    regex = PatternRegex(pattern)
    if regex.fullmatch(path.rstrip('\\')) or (
        '\\' not in pattern and regex.fullmatch(name)):
      return 'ignored', []
  return 'unprotected', []


def Folders(host, answer, config):
  """Classifies the folders the probe listed."""
  ignore = kIgnore + (config.get('ignore', {}).get('*') or []) + (
      config.get('ignore', {}).get(host) or [])
  folders = []
  for folder in answer.get('folders') or []:
    status, names = ClassifyFolder(folder['path'], answer['profiles'], ignore)
    folders.append(dict(folder, status=status, profiles=names))
  return folders


def ResticEnvironment(config):
  environment = dict(os.environ)
  if config.get('rclone_config'):
    environment['RCLONE_CONFIG'] = os.path.expanduser(config['rclone_config'])
  return environment


def RepositorySize(repository, config):
  """Returns the bytes the repository stores (compressed), or None."""
  run = subprocess.run(
      [config.get('restic', 'restic'), '-r', repository, '--password-file',
       os.path.expanduser(config['password_file']), '--no-lock', 'stats',
       '--mode', 'raw-data', '--json'], capture_output=True, text=True,
      env=ResticEnvironment(config), timeout=1800)
  if run.returncode != 0:
    return None
  return json.loads(run.stdout.strip().splitlines()[-1]).get('total_size')


kLimitsFile = os.path.expanduser('~/.config/backup-monitor/limits.json')


def Limits(config):
  """Storage limits per rclone remote: destination_limits of the
  configuration, overridden by those set on the dashboard (kLimitsFile)."""
  limits = dict(config.get('destination_limits') or {})
  if os.path.exists(kLimitsFile):
    with open(kLimitsFile) as f:
      limits.update(json.load(f))
  return {k: v for k, v in limits.items() if v}


def DestinationSpace(remote, config):
  """Returns {used, limit, free, counted} in bytes for an rclone remote;
  a value is None if unknown. rclone about tells them for most remotes. A
  Google shared drive has no quota in the API: its use is counted with
  rclone size (counted true) and its limit comes from Limits()."""
  environment = ResticEnvironment(config)
  run = subprocess.run(['rclone', 'about', f'{remote}:', '--json'],
                       capture_output=True, text=True, env=environment,
                       timeout=120)
  about = json.loads(run.stdout or '{}') if run.returncode == 0 else {}
  if about.get('free') is not None:
    return {'used': about.get('used'), 'limit': about.get('total'),
            'free': about['free'], 'counted': False}
  run = subprocess.run(['rclone', 'size', f'{remote}:', '--fast-list',
                        '--json'], capture_output=True, text=True,
                       env=environment, timeout=3600)
  used = json.loads(run.stdout)['bytes'] if run.returncode == 0 else None
  return {'used': used, 'limit': None, 'free': None, 'counted': True}


# Runs on the sftp host with the repository path as argv[1]; prints
# {"used", "total"} in bytes.
kSpaceScripts = {
    'df': r"""
import json, os, sys
s = os.statvfs(sys.argv[1])
print(json.dumps({'used': (s.f_blocks - s.f_bfree) * s.f_frsize,
                  'total': s.f_blocks * s.f_frsize}))
""",
    'vast-quota': r"""
import grp, json, os, sys
path = sys.argv[1]
gid = os.stat(path).st_gid
name = grp.getgrgid(gid).gr_name
try:
  with open('/n/holylabs/rc_admin/vast_quota_data/vast-quotas.json') as f:
    quotas = json.load(f)
except (OSError, ValueError):
  quotas = []
for q in quotas:
  entity = q.get('entity') or {}
  if (q.get('path') and path.startswith('/n' + q['path'] + '/')
      and entity.get('identifier') in (name, str(gid))):
    print(json.dumps({'used': q['used_capacity'], 'total': q['hard_limit']}))
    break
else:
  # No VAST quota for the path (lab storage of another kind, possibly
  # /n/lab_storage): the size of its file system, as df tells.
  s = os.statvfs(path)
  print(json.dumps({'used': (s.f_blocks - s.f_bfree) * s.f_frsize,
                    'total': s.f_blocks * s.f_frsize}))
""",
}


def SftpSpace(host, path, config):
  """Returns {used, limit, free, counted} in bytes for the file system of an
  sftp: repository, by running a short Python script on the host over ssh
  (destination_space chooses which)."""
  method = (config.get('destination_space') or {}).get(host, 'df')
  run = subprocess.run(
      ['ssh', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=10', host,
       'python3 -c ' + shlex.quote(kSpaceScripts[method]) + ' '
       + shlex.quote(path)],
      capture_output=True, text=True, timeout=120)
  if run.returncode != 0:
    raise ValueError(run.stderr.strip())
  space = json.loads(run.stdout.strip().splitlines()[-1])
  return {'used': space['used'], 'limit': space['total'],
          'free': space['total'] - space['used'], 'counted': False}


def ApplyLimits(destinations, limits):
  """Sets the limit and free space of the counted destinations."""
  for remote, space in destinations.items():
    if space.get('counted'):
      space['limit'] = limits.get(remote)
      space['free'] = (space['limit'] - space['used']
                       if space['limit'] and space['used'] is not None
                       else None)


def SpaceResults(destinations):
  """A check per destination with a known limit: a warning below 10% free."""
  results = []
  for remote, space in destinations.items():
    if space.get('limit') and space.get('free') is not None:
      low = space['free'] < 0.1 * space['limit']
      results.append({
          'host': '', 'profile': f'{remote}-space',
          'status': 'warning' if low else 'ok',
          'summary': f'{Size(space["free"])} free of {Size(space["limit"])} '
                     f'({Size(space["used"])} used)',
          'problems': ['less than 10% free'] if low else []})
  return results


def Size(value):
  if value is None:
    return 'n/a'
  for unit in ('B', 'KiB', 'MiB', 'GiB', 'TiB'):
    if value < 1024 or unit == 'TiB':
      return f'{value:,.0f} {unit}' if unit == 'B' else f'{value:,.1f} {unit}'
    value /= 1024


def RetentionText(retention):
  if not retention:
    return 'keep everything'
  keep = [f'{k[5:]} {"∞" if v == "unlimited" else v}'
          for k, v in retention.items() if k.startswith('keep_') and v]
  text = 'keep ' + ', '.join(keep) if keep else retention.get('mode', '')
  if retention.get('prune'):
    text += ', prune'
  return text


def Details(item, latest, config, destinations):
  """The schedule, settings and sizes of a profile, for the dashboard."""
  task = item.get('task') or {}
  summary = (latest or {}).get('summary') or {}
  details = {
      'schedule': ', '.join(task.get('schedule') or []) or '-',
      'next_run': task.get('next_run'),
      'snapshot': item.get('snapshot') or 'none',
      'retention': RetentionText(item.get('retention')),
      'sources': [x for x in item.get('sources') or [] if x],
      'source_size': summary.get('total_bytes_processed'),
      'repository': item.get('repository'),
      'repository_size': None,
      'destination': None,
  }
  if config.get('password_file') and os.path.exists(
      os.path.expanduser(config['password_file'])):
    try:
      details['repository_size'] = RepositorySize(item['repository'], config)
    except (subprocess.TimeoutExpired, ValueError):
      pass
    repository = item['repository']
    kind = repository.split(':')[0]
    remote = repository.split(':')[1] if kind in ('rclone', 'sftp') else None
    if remote and remote not in destinations:
      try:
        if kind == 'sftp':
          destinations[remote] = SftpSpace(
              remote, repository.split(':', 2)[2], config)
        else:
          destinations[remote] = DestinationSpace(remote, config)
      except (subprocess.TimeoutExpired, ValueError, KeyError,
              FileNotFoundError):
        destinations[remote] = {'used': None, 'limit': None, 'free': None,
                                'counted': False}
    details['destination'] = remote
  return details


def ParseLog(path):
  """Reads a log of backup.py as the Windows probe does; None for a dry run
  or another operation."""
  with open(path, errors='replace') as f:
    lines = f.read().splitlines()
  if not lines or 'operation=backup' not in lines[0] or \
      'dry_run=True' in lines[0]:
    return None

  def Last(pattern):
    found = [m for m in (re.search(pattern, line) for line in lines) if m]
    return found[-1][1] if found else None

  errors = [line for line in lines if re.match(r'(error|Fatal)', line)]
  exit_code = Last(r'exit code: (\d+)')
  added = Last(r'^Added to the repository: (.*)')
  return {
      'file': os.path.basename(path), 'started': lines[0].split(' ')[0],
      'finished': datetime.datetime.fromtimestamp(
          os.path.getmtime(path)).astimezone().isoformat(),
      'exit_code': int(exit_code) if exit_code else None,
      'snapshot': Last(r'^snapshot (\w+) saved'),
      'added': added.strip() if added else None,
      'error_count': len(errors), 'errors': errors[:3]}


# Where the profiles of a Linux machine are: run by root with system
# timers, or by a user with user timers.
kLinuxProfiles = ['/etc/restic-backup/*.json', '~/.config/restic-backup/*.json']
kUnitDirectories = (('/etc/systemd/system', False),
                    ('~/.config/systemd/user', True))


def Systemctl(*args, user=True):
  run = subprocess.run(['systemctl', *(['--user'] if user else []), *args],
                       capture_output=True, text=True, timeout=60)
  return run.stdout


def LocalProbe(patterns):
  """The profiles of this machine, run by systemd system or user timers: the
  answer of Probe() for them, without the folder list. patterns: glob
  patterns of the profile files, one or a list."""
  if isinstance(patterns, str):
    patterns = [patterns]
  timers = {}
  for _, user in kUnitDirectories:
    timers[user] = {t['activates']: t for t in json.loads(
        Systemctl('list-timers', '--all', '--output=json', user=user) or
        '[]')}
  paths = sorted({path for pattern in patterns
                  for path in glob.glob(os.path.expanduser(pattern))})
  profiles = []
  sources = []
  for path in paths:
    with open(path) as f:
      p = json.load(f)
    name = os.path.splitext(os.path.basename(path))[0]
    retention = p.get('retention') or {}
    item = {'profile': name, 'repository': p.get('repository'),
            'host': p.get('host'),
            'tags': list(p.get('tags') or []) + (
                [retention['scope_tag']] if retention.get('scope_tag')
                else []),
            'sources': p.get('sources') or [],
            'excludes': p.get('excludes') or [],
            'snapshot': p.get('snapshot'), 'retention': retention,
            'task': None, 'log': None, 'running': False}
    sources += item['sources']
    candidates = [(os.path.expanduser(directory), unit, user)
                  for directory, user in kUnitDirectories
                  for unit in sorted(glob.glob(os.path.join(
                      os.path.expanduser(directory), '*.service')))]
    for units, unit, user in candidates:
      try:
        with open(unit) as f:
          text = f.read()
      except OSError:
        continue
      if path not in text.replace('%h', os.path.expanduser('~')):
        continue
      service = os.path.basename(unit)
      timer = timers[user].get(service) or {}
      state = dict(line.split('=', 1) for line in Systemctl(
          'show', service, '-p', 'ActiveState', '-p', 'ExecMainStatus',
          '-p', 'ExecMainExitTimestampMonotonic', user=user).splitlines()
          if '=' in line)
      timer_name = service[:-len('.service')] + '.timer'
      enabled = Systemctl('is-enabled', timer_name,
                          user=user).strip() == 'enabled'
      schedule = []
      if os.path.exists(os.path.join(units, timer_name)):
        with open(os.path.join(units, timer_name)) as f:
          schedule = ['daily ' + m[1] for m in re.finditer(
              r'^OnCalendar=\*-\*-\* (\d\d:\d\d)', f.read(), re.M)]
      Stamp = lambda us: datetime.datetime.fromtimestamp(
          us / 1e6).astimezone().isoformat() if us else None
      item['task'] = {
          'name': timer_name,
          'state': 'Running' if state.get('ActiveState') in (
              'activating', 'active', 'deactivating') else
          'Ready' if enabled else 'Disabled',
          'last_run': Stamp(timer.get('last')),
          'last_result': int(state.get('ExecMainStatus') or 0),
          'next_run': Stamp(timer.get('next')),
          'schedule': schedule}
      break
    logs = sorted(glob.glob(os.path.join(
        p.get('log_directory') or os.path.join(os.path.dirname(path), 'logs'),
        f'{name}-*.log')), key=os.path.getmtime, reverse=True)
    for log in logs:
      parsed = ParseLog(log)
      if not parsed:
        continue
      if parsed['exit_code'] is None and item['task'] and \
          item['task']['state'] == 'Running':
        item['running'] = True
        continue
      item['log'] = parsed
      break
    profiles.append(item)
  drives = {}
  for source in sources:
    if os.path.exists(source):
      mount = subprocess.run(['findmnt', '-no', 'TARGET', '-T', source],
                             capture_output=True, text=True).stdout.strip()
      usage = shutil.disk_usage(source)
      drives[mount or source] = {'drive': mount or source,
                                 'size': usage.total, 'free': usage.free}
  return {'profiles': profiles, 'drives': list(drives.values())}


def LinuxProbe(host):
  """LocalProbe() run on another Linux machine over ssh, as the ssh user."""
  source = '\n'.join([
      'import datetime, glob, json, os, re, shutil, subprocess',
      f'kLinuxProfiles = {kLinuxProfiles!r}',
      f'kUnitDirectories = {kUnitDirectories!r}',
      inspect.getsource(ParseLog), inspect.getsource(Systemctl),
      inspect.getsource(LocalProbe),
      'print(json.dumps(LocalProbe(kLinuxProfiles)))'])
  boot = 'import sys,base64;exec(base64.b64decode(sys.stdin.readline()))'
  run = subprocess.run(
      ['ssh', '-T', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=10', host,
       f'python3 -c "{boot}"'],
      input=base64.b64encode(source.encode()).decode() + '\n',
      capture_output=True, text=True, timeout=300)
  if run.returncode != 0:
    raise RuntimeError(run.stderr.strip().splitlines()[-1] if run.stderr
                       else f'ssh exit code {run.returncode}')
  lines = [line for line in run.stdout.splitlines() if line.startswith('{')]
  if not lines:
    raise RuntimeError('no answer from the probe')
  return json.loads(lines[-1])


def SshRepository(repository, config):
  """A Windows profile reaches an ssh server as rclone:<ssh host>:/<path>
  (restic hangs running Windows' OpenSSH; linux-setup's render_backup.py);
  this machine opens it as sftp:<ssh host>:/<path> with its own ssh. The
  ssh hosts are those of destination_space."""
  match = re.fullmatch(r'rclone:([^:/@\s]+):(/\S*)', repository or '')
  if match and match[1] in (config.get('destination_space') or {}):
    return f'sftp:{match[1]}:{match[2]}'
  return repository


def Judge(host, item, snapshots, max_age):
  """Returns (status, summary, details) for one profile."""
  limit = Now() - datetime.timedelta(hours=max_age)
  problems = []
  task, log = item.get('task'), item.get('log')
  if not task:
    problems.append('no scheduled task')
  elif task['state'] == 'Disabled':
    problems.append(f'task {task["name"]} disabled')
  finished = ParseTime(log['finished']) if log else None
  code = log.get('exit_code') if log else None
  first_run = item.get('running') and not log
  if first_run:
    pass
  elif not log:
    problems.append('no backup log')
  elif finished < limit:
    problems.append(f'last backup {Local(finished)}, older than {max_age} h')
  elif code not in (0, 3):
    problems.append(f'exit code {code}' + (
        f': {log["errors"][0]}' if log.get('errors') else ''))
  latest = None
  if snapshots is not None:
    tags = set(item.get('tags') or [])
    name = item.get('host') or host
    mine = [s for s in snapshots
            if s.get('hostname', '').lower() == name.lower()
            and tags <= set(s.get('tags') or [])]
    latest = mine[-1] if mine else None
    if not latest and not first_run:
      problems.append('no snapshot in the repository')
    elif latest and ParseTime(latest['time']) < limit:
      problems.append(
          f'latest snapshot {Local(ParseTime(latest["time"]))} in the '
          'repository')
  elif 'repository_error' in item:
    problems.append(f'repository: {item["repository_error"]}')
  if problems:
    status = 'failed'
  elif first_run:
    status = 'warning'
    problems.append('the first backup is running')
  elif code == 3:
    status = 'warning'
    problems.append(f'{log["error_count"]} files unreadable')
  else:
    status = 'ok'
  if item.get('running'):
    parts = ['running now'] + ([f'last {Local(finished)}'] if finished else [])
  else:
    parts = [f'{Local(finished)}' if finished else 'never']
  if log and log.get('added'):
    parts.append('+' + ' '.join(log['added'].split()))
  if log and log.get('snapshot'):
    parts.append(f'snapshot {log["snapshot"]}')
  if latest:
    parts.append(f'repository {latest["short_id"]} '
                 f'{Local(ParseTime(latest["time"]))}')
  summary = ', '.join(parts)
  return status, summary, problems, latest


def Check(config, hosts, only=None):
  max_age = config.get('max_age_hours', 26)
  results = []
  inventory = {}
  cache = {}
  destinations = {}
  probes = [(host, lambda host=host: Probe(host)) for host in hosts]
  probes += [(host, lambda host=host: LinuxProbe(host))
             for host in config.get('linux_hosts', [])
             if only is None or host in only]
  local = config.get('local')
  if local and (only is None or local['host'] in only):
    probes.append((local['host'], lambda: LocalProbe(
        local.get('profiles', kLinuxProfiles))))
  for host, probe in probes:
    try:
      answer = probe()
      items = answer['profiles']
    except (RuntimeError, subprocess.TimeoutExpired, ValueError) as error:
      results.append({'host': host, 'profile': f'{host} (all)',
                       'status': 'failed', 'summary': 'unreachable',
                       'problems': [str(error)]})
      continue
    if not items:
      results.append({'host': host, 'profile': f'{host} (none)',
                      'status': 'failed', 'summary': 'no profiles',
                      'problems': ['no backup profile found']})
    for item in items:
      item['repository'] = SshRepository(item.get('repository'), config)
      snapshots = None
      if config.get('password_file') and os.path.exists(
          os.path.expanduser(config['password_file'])):
        repository = item['repository']
        if repository not in cache:
          try:
            cache[repository] = LatestSnapshots(repository, config)
          except (RuntimeError, subprocess.TimeoutExpired,
                  ValueError) as error:
            cache[repository] = error
        if isinstance(cache[repository], Exception):
          item['repository_error'] = str(cache[repository])
        else:
          snapshots = cache[repository]
      status, summary, problems, latest = Judge(host, item, snapshots,
                                                max_age)
      results.append({'host': host, 'profile': item['profile'],
                      'status': status, 'summary': summary,
                      'problems': problems,
                      'details': Details(item, latest, config, destinations)})
    inventory[host] = {'folders': [], 'drives': answer.get('drives')}
    if 'folders' not in answer:  # a local Linux host: no folder check
      continue
    folders = Folders(host, answer, config)
    inventory[host]['folders'] = folders
    missing = [f['path'] for f in folders if f['status'] == 'unprotected']
    results.append({
        'host': host, 'profile': f'{host}-folders',
        'status': 'warning' if missing else 'ok',
        'summary': (f'{len(missing)} folder{"s" * (len(missing) > 1)} '
                    'not backed up') if missing
                   else 'all folders backed up or ignored',
        'problems': [f'not backed up: {", ".join(missing)}'] if missing
                    else []})
  ApplyLimits(destinations, Limits(config))
  results += SpaceResults(destinations)
  return results, inventory, destinations


def Changes(results, previous):
  before = {r['profile']: r['status'] for r in previous}
  changes = []
  for r in results:
    old = before.get(r['profile'])
    if old and old != r['status']:
      changes.append(f'{r["profile"]}: {old} → {r["status"]}')
  return changes


def Title(results):
  counts = {s: sum(r['status'] == s for r in results) for s in kMark}
  worst = 'failed' if counts['failed'] else (
      'warning' if counts['warning'] else 'ok')
  text = ', '.join(f'{n} {s}' for s, n in counts.items() if n)
  return worst, f'{kMark[worst]} Backups {Now().astimezone():%Y-%m-%d}: {text}'


kTeamsFile = os.path.expanduser('~/.config/backup-monitor/teams.json')
kUrlFile = '~/.config/backup-monitor/teams-webhook-url'
kTeamsDefaults = {
    'report': 'daily',  # daily, weekdays, weekly (Mondays) or off
    'alerts': {'failed': True, 'space': True, 'warning': False,
               'folders': False},
    'remind': False,    # repeat alerts every day while unresolved
}
kReports = {'daily': 'every day', 'weekdays': 'Monday to Friday',
            'weekly': 'Mondays', 'off': 'off'}
kAlerts = {'failed': 'a backup failed',
           'space': 'little space at a destination (under 10%)',
           'warning': 'a backup could not read some files',
           'folders': 'folders not backed up'}
# Hosts of Teams webhooks: Workflows (Power Automate) and old connectors.
kTeamsHosts = ('.logic.azure.com', '.powerplatform.com',
               '.webhook.office.com')


def TeamsSettings():
  settings = json.loads(json.dumps(kTeamsDefaults))
  if os.path.exists(kTeamsFile):
    with open(kTeamsFile) as f:
      saved = json.load(f)
    settings['report'] = saved.get('report', settings['report'])
    settings['alerts'].update(saved.get('alerts') or {})
    settings['remind'] = bool(saved.get('remind'))
  return settings


def TeamsUrlFile(config):
  return os.path.expanduser(config.get('teams_webhook_url_file') or kUrlFile)


def TeamsUrl(config):
  path = TeamsUrlFile(config)
  if not os.path.exists(path):
    return None
  with open(path) as f:
    return f.read().strip() or None


def ValidTeamsUrl(url):
  parsed = urllib.parse.urlparse(url)
  return parsed.scheme == 'https' and (parsed.hostname or '').endswith(
      kTeamsHosts)


def AlertKind(r):
  """The kind of alert a check raises, or None."""
  if r['status'] == 'ok':
    return None
  if r['profile'].endswith('-space'):
    return 'space'
  if r['profile'].endswith('-folders'):
    return 'folders'
  return 'failed' if r['status'] == 'failed' else 'warning'


def Alerts(results, previous, settings):
  """The checks to alert about: those of a kind switched on that are new
  since the previous run (or all of them with remind)."""
  before = {r['profile']: r['status'] for r in previous}
  return [r for r in results
          if AlertKind(r) and settings['alerts'].get(AlertKind(r))
          and (settings['remind'] or before.get(r['profile']) != r['status'])]


def ReportDue(settings, now=None):
  weekday = (now or Now()).astimezone().weekday()
  return {'daily': True, 'weekdays': weekday < 5,
          'weekly': weekday == 0}.get(settings['report'], False)


def MakeCard(title, color, texts, facts, link=None):
  """An Adaptive Card for a Teams Workflows webhook; link adds a button that
  opens the dashboard."""
  body = [{'type': 'TextBlock', 'size': 'Medium', 'weight': 'Bolder',
           'text': title, 'wrap': True, 'color': color}]
  body += [{'type': 'TextBlock', 'wrap': True, 'text': t} for t in texts]
  if facts:
    body.append({'type': 'FactSet', 'facts': facts})
  content = {'$schema': 'http://adaptivecards.io/schemas/adaptive-card.json',
             'type': 'AdaptiveCard', 'version': '1.4', 'body': body,
             'msteams': {'width': 'Full'}}
  if link:
    content['actions'] = [{'type': 'Action.OpenUrl',
                           'title': 'Open the dashboard', 'url': link}]
  return {'type': 'message', 'attachments': [{
      'contentType': 'application/vnd.microsoft.card.adaptive',
      'content': content}]}


def Facts(results):
  facts = []
  for r in results:
    value = r['summary']
    if r['problems']:
      value += ' — ' + '; '.join(r['problems'])
    facts.append({'title': f'{kMark[r["status"]]} {r["profile"]}',
                  'value': value})
  return facts


kColor = {'ok': 'Good', 'warning': 'Warning', 'failed': 'Attention'}


def Card(results, changes, alerts=(), link=None, test=False):
  """The report: every check, with the changes and alerts on top."""
  worst, title = Title(results)
  texts = []
  if test:
    title = '[Test] ' + title
    texts.append('A test from the dashboard: the report as it would look '
                 'for the last check.')
  if alerts:
    texts.append('Alerts: ' + ', '.join(r['profile'] for r in alerts))
  if changes:
    texts.append('Changed: ' + '; '.join(changes))
  return MakeCard(title, kColor[worst], texts, Facts(results), link)


def AlertCard(alerts, link=None, test=False):
  worst = 'failed' if any(r['status'] == 'failed' for r in alerts) \
      else 'warning'
  title = f'{kMark[worst]} Backup alert {Now().astimezone():%Y-%m-%d}'
  texts = []
  if test:
    title = '[Test] ' + title
    texts.append('A test from the dashboard: an alert as it would look for '
                 'the problems of the last check.')
  return MakeCard(title, kColor[worst], texts, Facts(alerts), link)


def TestCard(state, kind, link=None):
  """A report or an alert built from the last check, marked as a test."""
  with open(os.path.join(state, 'last.json')) as f:
    results = json.load(f)['results']
  if kind == 'alert':
    settings = TeamsSettings()
    alerts = [r for r in results if AlertKind(r)
              and settings['alerts'].get(AlertKind(r))] or \
        [r for r in results if AlertKind(r)]
    if alerts:
      return AlertCard(alerts, link, test=True)
    return MakeCard('[Test] Backup alert', 'Good',
                    ['The last check found nothing to alert about.'], [],
                    link)
  return Card(results, [], link=link, test=True)


def SaveTeamsStatus(state, kind, error=None):
  """Records the last message sent, for the dashboard."""
  status = {'time': Now().isoformat(), 'kind': kind, 'ok': error is None,
            'error': str(error) if error else None}
  os.makedirs(state, exist_ok=True)
  with open(os.path.join(state, 'teams-status.json'), 'w') as f:
    json.dump(status, f)


def TeamsView(config, state):
  """What the dashboard shows about Teams; never the URL itself."""
  view = TeamsSettings()
  view['url_set'] = bool(TeamsUrl(config))
  path = os.path.join(state, 'teams-status.json')
  view['status'] = None
  if os.path.exists(path):
    with open(path) as f:
      view['status'] = json.load(f)
  return view


kStyle = """
:root { --surface: #ffffff; --surface-2: #f6f6f6; --text: #191919;
  --text-2: #666666; --line: #e7e7e7; --ok: #0aac23; --warning: #fbb315;
  --failed: #dc3c3d; --partial: #257de0; --muted: #c2c2c2; }
@media (prefers-color-scheme: dark) {
  :root { --surface: #191919; --surface-2: #222222; --text: #efefef;
    --text-2: #9c9c9c; --line: #303030; --partial: #338ced;
    --muted: #474747; } }
body { margin: 0; padding: 24px; background: var(--surface); color: var(--text);
  font: 14px/1.45 system-ui, sans-serif; }
h1 { font-size: 20px; margin: 0 0 4px; }
h2 { font-size: 16px; margin: 32px 0 8px; }
h3 { font-size: 14px; margin: 16px 0 6px; color: var(--text-2); font-weight: 600; }
.sub { color: var(--text-2); margin-bottom: 16px; }
table { border-collapse: collapse; width: 100%; max-width: 1200px; }
th, td { text-align: left; padding: 5px 10px 5px 0; border-bottom: 1px solid var(--line);
  vertical-align: top; }
th { color: var(--text-2); font-weight: 600; font-size: 12px; }
td.num, th.num { text-align: right; font-variant-numeric: tabular-nums; }
.dot { display: inline-block; width: 10px; height: 10px; border-radius: 50%;
  margin-right: 6px; vertical-align: -1px; }
.ok { background: var(--ok); } .warning { background: var(--warning); }
.failed, .unprotected { background: var(--failed); }
.included { background: var(--ok); } .partial { background: var(--partial); }
.excluded, .ignored, .none { background: var(--muted); }
.strip { display: flex; gap: 2px; }
.strip span { width: 8px; height: 14px; border-radius: 2px; }
.problem { color: var(--text-2); font-size: 12px; }
.path { font-family: ui-monospace, monospace; font-size: 13px; }
.dim td { color: var(--text-2); }
summary { cursor: pointer; list-style-position: outside; margin-left: 16px; }
summary h2, summary h3 { display: inline-block; }
details.host { border-top: 1px solid var(--line); margin-top: 16px; padding-top: 4px; }
details.host > summary h2 { margin: 12px 0 4px; }
details.host > details { margin-left: 16px; }

form.limit { display: flex; gap: 6px; }
form.teams .row { display: flex; gap: 12px; align-items: center; flex-wrap: wrap;
  margin: 6px 0; }
form.teams .label { width: 110px; color: var(--text-2); font-size: 12px; font-weight: 600; }
form.teams + form.teams { margin-top: 0; }
form.teams .problem { margin-left: 122px; }
form.teams .row .problem { margin-left: 0; }
form.teams input, form.teams select, form.teams button, form.limit input { font: inherit; padding: 2px 6px; background: var(--surface);
  color: var(--text); border: 1px solid var(--muted); border-radius: 4px; }
form.teams button, form.limit button { font: inherit; padding: 2px 10px; border-radius: 4px;
  border: 1px solid var(--muted); background: var(--surface-2); color: var(--text);
  cursor: pointer; }
a { color: inherit; text-decoration: underline; text-decoration-color: var(--muted);
  text-underline-offset: 3px; }
a:hover { text-decoration-color: currentColor; }
.counts { display: flex; gap: 16px; flex-wrap: wrap; margin: 4px 0 8px; color: var(--text-2); }
"""
kHistoryDays = 30


def HostLink(r, inventory):
  """The profile name, linked to its host's section when there is one."""
  name = html.escape(r['profile'])
  if r.get('host') in inventory:
    return f'<a href="#host-{html.escape(r["host"])}">{name}</a>'
  return name


# Opens the collapsed sections on the way to a linked one.
kScript = """
function openTarget() {
  var target = location.hash && document.getElementById(location.hash.slice(1));
  for (var node = target; node; node = node.parentElement) {
    if (node.tagName === 'DETAILS') node.open = true;
  }
  if (target) target.scrollIntoView();
}
window.addEventListener('hashchange', openTarget);
window.addEventListener('DOMContentLoaded', openTarget);
"""


def TeamsSection(teams):
  e = html.escape
  status = teams.get('status')
  if status:
    when = Local(ParseTime(status['time']))
    last = (f'Last message: {e(status["kind"])} at {e(when)}, '
            + ('sent.' if status['ok'] else f'failed: {e(status["error"] or "")}'))
  else:
    last = 'No message sent yet.'
  options = ''.join(
      f'<option value="{k}"{" selected" * (teams["report"] == k)}>{e(v)}</option>'
      for k, v in kReports.items())
  boxes = ''.join(
      f'<label><input type="checkbox" name="alert" value="{k}"'
      f'{" checked" * bool(teams["alerts"].get(k))}> {e(v)}</label>'
      for k, v in kAlerts.items())
  return (
      '<h2>Teams</h2><form method="post" action="teams" class="teams">'
      '<div class="row"><span class="label">Webhook URL</span>'
      '<input type="password" name="url" size="40" autocomplete="off" '
      f'placeholder="{"set; enter a new URL to replace it" if teams["url_set"] else "not set"}">'
      '<label><input type="checkbox" name="clear_url"> remove</label></div>'
      '<div class="problem">A Teams Workflows URL ("Post to a channel when a '
      'webhook request is received"). It is not shown here once saved.</div>'
      f'<div class="row"><span class="label">Report</span><select name="report">'
      f'{options}</select><span class="problem">every check, at the morning '
      'run</span></div>'
      f'<div class="row"><span class="label">Alerts</span>{boxes}</div>'
      '<div class="row"><span class="label"></span><label><input type="checkbox" '
      f'name="remind"{" checked" * bool(teams["remind"])}> repeat every day '
      'while unresolved</label></div>'
      '<div class="problem">An alert goes out at the morning run when one of '
      'these is new, also on days without a report; with a report, it is '
      'named at the top of the report instead.</div>'
      '<div class="row"><span class="label"></span><button>Save</button></div>'
      '</form><form method="post" action="teams/test" class="teams">'
      '<div class="row"><span class="label">Test</span>'
      '<button name="kind" value="report">Send the report</button>'
      '<button name="kind" value="alert">Send an alert</button>'
      f'<span class="problem">{last} Both are built from the last check and '
      'marked [Test].</span></div></form>')


def Dashboard(results, inventory, history, destinations, path, checked=None,
              teams=None):
  """Writes the dashboard: the checks with their recent history, the
  profiles, the destinations (with a form for their limits, handled by
  dashboard_server.py) and per host the folders and whether they are
  backed up."""
  e = html.escape
  worst, title = Title(results)
  by_profile = {}
  for record in history[-kHistoryDays:]:
    day = ParseTime(record['time'])
    for r in record['results']:
      by_profile.setdefault(r['profile'], []).append((day, r['status']))
  rows = []
  for r in results:
    strip = ''.join(
        f'<span class="{st}" title="{e(Local(day))}: {st}"></span>'
        for day, st in by_profile.get(r['profile'], []))
    problems = ''.join(f'<div class="problem">{e(p)}</div>'
                       for p in r['problems'])
    rows.append(
        f'<tr><td><span class="dot {r["status"]}"></span>{e(r["status"])}</td>'
        f'<td>{HostLink(r, inventory)}</td><td>{e(r["summary"])}{problems}</td>'
        f'<td><div class="strip">{strip}</div></td></tr>')
  parts = [
      '<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">'
      '<meta name="viewport" content="width=device-width, initial-scale=1">'
      f'<title>Backups</title><style>{kStyle}</style>'
      f'<script>{kScript}</script></head><body>',
      f'<h1>{e(title)}</h1>',
      f'<div class="sub">Checked {(checked or Now()).astimezone():%Y-%m-%d %H:%M}. '
      f'History: the last {kHistoryDays} checks, oldest first.</div>',
      '<table><tr><th>Status</th><th>Profile</th><th>Last backup</th>'
      '<th>History</th></tr>', *rows, '</table>']
  profiles = [r for r in results if r.get('details')]
  if profiles:
    parts.append(
        '<h2>Profiles</h2><table class="profiles"><tr><th>Profile</th><th>Schedule</th>'
        '<th>Next run</th><th>Snapshot</th><th>Retention</th>'
        '<th class="num">Source</th><th class="num">Repository</th>'
        '<th class="num">Free at destination</th></tr>')
    for r in profiles:
      d = r['details']
      next_run = ParseTime(d['next_run'])
      space = destinations.get(d.get('destination')) or {}
      free = (f'{Size(space["free"])} of {Size(space["limit"])}'
              if space.get('free') is not None and space.get('limit')
              else Size(space.get('free')))
      sources = '<br>'.join(e(x) for x in d['sources'])
      parts.append(
          f'<tr><td><span class="dot {r["status"]}"></span>{HostLink(r, inventory)}'
          f'<div class="problem path">{sources}</div></td>'
          f'<td>{e(d["schedule"])}</td>'
          f'<td>{f"{next_run.astimezone():%m-%d %H:%M}" if next_run else "-"}</td>'
          f'<td>{e(d["snapshot"])}</td><td>{e(d["retention"])}</td>'
          f'<td class="num">{Size(d["source_size"])}</td>'
          f'<td class="num" title="{e(d["repository"] or "")}">'
          f'{Size(d["repository_size"])}</td>'
          f'<td class="num">{e(free)}</td></tr>')
    total = lambda key: sum(r['details'][key] or 0 for r in profiles)
    parts.append(
        '<tr><th colspan="5">Total</th>'
        f'<th class="num">{Size(total("source_size"))}</th>'
        f'<th class="num">{Size(total("repository_size"))}</th><th></th></tr>')
    parts.append('</table>')
  if destinations:
    parts.append(
        '<h2>Destinations</h2><table><tr><th>Remote</th>'
        '<th class="num">Used</th><th class="num">Free</th><th>Limit</th></tr>')
    for remote, space in destinations.items():
      if space.get('counted'):
        value = Size(space['limit']) if space.get('limit') else ''
        limit = (
            '<form method="post" action="limits" class="limit">'
            f'<input type="hidden" name="remote" value="{e(remote)}">'
            f'<input name="limit" value="{e(value)}" placeholder="e.g. 1 TB" '
            'size="12"><button>Save</button></form>'
            '<div class="problem">Set by hand: the storage limit of a shared '
            'drive is not in the API. TB, GB as on Google Drive (1024-based); '
            'empty to remove.</div>')
      else:
        limit = e(Size(space.get('limit')))
      parts.append(
          f'<tr><td>{e(remote)}</td><td class="num">{Size(space.get("used"))}</td>'
          f'<td class="num">{Size(space.get("free"))}</td><td>{limit}</td></tr>')
    parts.append('</table>')
  if teams is not None:
    parts.append(TeamsSection(teams))
  order = ['unprotected', 'partial', 'included', 'excluded', 'ignored']
  for host, data in inventory.items():
    # A machine opens when one of its checks is not ok.
    mine = [r['status'] for r in results if r['host'] == host]
    host_counts = {st: mine.count(st) for st in kMark}
    opened = '' if set(mine) <= {'ok'} else ' open'
    drives = ', '.join(
        f'{d["drive"]} {d["free"] / 2**30:,.0f} of {d["size"] / 2**30:,.0f} GiB free'
        for d in data.get('drives') or [] if d.get('size'))
    parts.append(
        f'<details class="host" id="host-{e(host)}"{opened}><summary><h2>{e(host)}</h2>'
        '<div class="counts">' + ''.join(
            f'<span><span class="dot {st}"></span>{n} {st}</span>'
            for st, n in host_counts.items() if n) +
        (f'<span>{e(drives)}</span>' if drives else '') + '</div></summary>')
    groups = {}
    for f in data['folders']:
      groups.setdefault(f['parent'], []).append(f)
    for parent, folders in groups.items():
      counts = {st: sum(f['status'] == st for f in folders) for st in order}
      opened = ' open' if counts['unprotected'] else ''
      parts.append(f'<details{opened}><summary><h3 class="path">{e(parent)}</h3>'
                   '<div class="counts">' + ''.join(
          f'<span><span class="dot {st}"></span>{n} {kFolderStatus[st][1]}</span>'
          for st, n in counts.items() if n) + '</div></summary>')
      parts.append('<table><tr><th>Folder</th><th>Status</th><th>Profile</th>'
                   '<th class="num">Modified</th></tr>')
      for f in sorted(folders, key=lambda f: (order.index(f['status']),
                                              f['path'].lower())):
        dim = ' class="dim"' if f['status'] in ('excluded', 'ignored') else ''
        modified = ParseTime(f.get('modified'))
        parts.append(
            f'<tr{dim}><td class="path">{e(f["path"])}</td>'
            f'<td><span class="dot {f["status"]}"></span>'
            f'{kFolderStatus[f["status"]][1]}</td>'
            f'<td>{e(", ".join(f["profiles"]))}</td>'
            f'<td class="num">{f"{modified.astimezone():%Y-%m-%d}" if modified else ""}'
            '</td></tr>')
      parts.append('</table></details>')
    parts.append('</details>')
  parts.append('</body></html>\n')
  os.makedirs(os.path.dirname(path), exist_ok=True)
  with open(path + '.new', 'w') as out:
    out.write('\n'.join(parts))
  os.replace(path + '.new', path)


def Rerender(state, config):
  """Writes the dashboard again from the saved state, with the current
  limits; for dashboard_server.py after a limit has changed."""
  with open(os.path.join(state, 'last.json')) as f:
    record = json.load(f)
  with open(os.path.join(state, 'inventory.json')) as f:
    inventory = json.load(f)
  with open(os.path.join(state, 'history.jsonl')) as f:
    history = [json.loads(line) for line in f if line.strip()]
  destinations = record.get('destinations') or {}
  ApplyLimits(destinations, Limits(config))
  record['results'] = [r for r in record['results']
                       if not r['profile'].endswith('-space')]
  record['results'] += SpaceResults(destinations)
  with open(os.path.join(state, 'last.json'), 'w') as f:
    json.dump(record, f, indent=1, ensure_ascii=False)
  Dashboard(record['results'], inventory, history, destinations,
            os.path.join(state, 'www', 'index.html'),
            ParseTime(record['time']), TeamsView(config, state))


def PostTeams(url, card):
  request = urllib.request.Request(
      url, data=json.dumps(card).encode(),
      headers={'Content-Type': 'application/json'}, method='POST')
  with urllib.request.urlopen(request, timeout=30) as response:
    if response.status >= 300:
      raise RuntimeError(f'Teams answered {response.status}')


def main():
  parser = argparse.ArgumentParser(
      description=__doc__.split('\n\n')[0],
      formatter_class=argparse.RawDescriptionHelpFormatter)
  parser.add_argument('--config', default=os.path.expanduser(
      '~/.config/backup-monitor/config.json'))
  parser.add_argument('--no-teams', action='store_true',
                      help='print only, do not post to Teams')
  parser.add_argument('--host', action='append',
                      help='check only this host (repeatable); keeps no '
                      'state and writes no dashboard')
  parser.add_argument('--state', default=os.path.expanduser(
      '~/.local/state/backup-monitor'),
      help='directory of the state and the dashboard, www/index.html')
  args = parser.parse_args()
  with open(args.config) as f:
    config = json.load(f)
  hosts = [h for h in config['hosts'] if not args.host or h in args.host]
  results, inventory, destinations = Check(config, hosts, args.host)
  kState = args.state

  state_file = os.path.join(kState, 'last.json')
  previous = []
  if os.path.exists(state_file):
    with open(state_file) as f:
      previous = json.load(f)['results']
  changes = Changes(results, previous)

  _, title = Title(results)
  print(title)
  for change in changes:
    print(f'  changed: {change}')
  for r in results:
    print(f'{kMark[r["status"]]} {r["profile"]:24} {r["summary"]}')
    for problem in r['problems']:
      print(f'    {problem}')

  if not args.host:
    os.makedirs(kState, exist_ok=True)
    record = {'time': Now().isoformat(), 'results': results,
              'destinations': destinations}
    with open(state_file, 'w') as f:
      json.dump(record, f, indent=1, ensure_ascii=False)
    history_file = os.path.join(kState, 'history.jsonl')
    with open(history_file, 'a') as f:
      f.write(json.dumps({'time': record['time'], 'results': results},
                         ensure_ascii=False) + '\n')
    with open(history_file) as f:
      history = [json.loads(line) for line in f if line.strip()]
    with open(os.path.join(kState, 'inventory.json'), 'w') as f:
      json.dump(inventory, f, indent=1, ensure_ascii=False)
    Dashboard(results, inventory, history, destinations,
              os.path.join(kState, 'www', 'index.html'),
              teams=TeamsView(config, kState))

  teams_error = False
  url = TeamsUrl(config)
  settings = TeamsSettings()
  alerts = Alerts(results, previous, settings)
  due = ReportDue(settings)
  if args.no_teams or args.host:
    pass
  elif not url:
    print(f'Not posted to Teams: no webhook URL in {TeamsUrlFile(config)}.')
  elif due or alerts:
    kind = 'report' if due else 'alert'
    try:
      link = config.get('dashboard_url')
      PostTeams(url, Card(results, changes, alerts, link) if due
                else AlertCard(alerts, link))
      print(f'Posted the {kind} to Teams.')
      SaveTeamsStatus(kState, kind)
    except (OSError, RuntimeError) as error:
      print(f'Could not post to Teams: {error}', file=sys.stderr)
      SaveTeamsStatus(kState, kind, error)
      teams_error = True
    Rerender(kState, config)
  else:
    print('Nothing to post to Teams today.')

  statuses = {r['status'] for r in results}
  if teams_error:
    sys.exit(3)  # fails the service, unlike 1 and 2
  sys.exit(2 if 'failed' in statuses else 1 if 'warning' in statuses else 0)


if __name__ == '__main__':
  main()

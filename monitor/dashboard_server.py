#!/usr/bin/env python3
"""Serves the backup dashboard that backup_monitor.py writes, and takes the
storage limits of the destinations entered on it.

GET serves ~/.local/state/backup-monitor/www. The forms on the dashboard
post to
  /limits      remote, limit (such as "1 TB"; empty removes it): the storage
               limit of a destination found by the last check, stored in
               ~/.config/backup-monitor/limits.json;
  /teams       url (a Teams webhook; empty keeps the saved one), clear_url,
               report, alert (repeated), remind: the Teams settings, stored
               in ~/.config/backup-monitor/teams.json and the URL file;
  /teams/test  kind (report or alert): sends the report or an alert built
               from the last check, marked [Test], to the saved URL.
Each writes the dashboard again. The URL is never shown. There is no
authentication: serve it on the lab network only.

Usage: dashboard_server.py [--port 8780] [--config FILE] [--state DIR]
"""

import argparse
import functools
import http.server
import json
import os
import re
import sys
import urllib.parse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import backup_monitor  # noqa: E402

# Units as Google Drive shows them: 1 TB there is 1024 GB.
kUnits = {'': 1, 'B': 1, 'K': 2**10, 'M': 2**20, 'G': 2**30, 'T': 2**40,
          'P': 2**50}


def ParseSize(text):
  """Returns the bytes of a size such as "1 TB", "1024 GiB" or "5e11", or
  None for an empty text. Raises ValueError if it is not a size."""
  text = text.strip()
  if not text:
    return None
  match = re.fullmatch(r'([\d.,]+(?:e\d+)?)\s*([KMGTP]?)(?:i?B)?', text, re.I)
  if not match:
    raise ValueError(f'not a size: {text}')
  value = float(match[1].replace(',', '')) * kUnits[match[2].upper()]
  if not 0 < value < 2**60:
    raise ValueError(f'out of range: {text}')
  return int(value)


def WritePrivate(path, text):
  """Replaces a file with text, readable by its owner only."""
  os.makedirs(os.path.dirname(path), exist_ok=True)
  new = path + '.new'
  with open(os.open(new, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600),
            'w') as f:
    f.write(text)
  os.replace(new, path)


class Handler(http.server.SimpleHTTPRequestHandler):

  def __init__(self, *args, config=None, state=None, **kwargs):
    self.config, self.state = config, state
    super().__init__(*args, directory=os.path.join(state, 'www'), **kwargs)

  def do_POST(self):
    path = urllib.parse.urlparse(self.path).path.rstrip('/')
    handlers = {'/limits': self.SetLimit, '/teams': self.SetTeams,
                '/teams/test': self.TestTeams}
    if path not in handlers:
      self.send_error(404)
      return
    length = int(self.headers.get('Content-Length') or 0)
    if length > 4096:
      self.send_error(413)
      return
    form = urllib.parse.parse_qs(self.rfile.read(length).decode(),
                                 keep_blank_values=True)
    handlers[path](form)

  def Done(self):
    backup_monitor.Rerender(self.state, self.config)
    self.send_response(303)
    # Relative to /teams/test as well as to /limits and /teams.
    self.send_header('Location', '/')
    self.end_headers()

  def SetTeams(self, form):
    url = (form.get('url') or [''])[0].strip()
    if url and not backup_monitor.ValidTeamsUrl(url):
      self.send_error(400, 'Not a Teams webhook URL (https, '
                      + ', '.join(backup_monitor.kTeamsHosts) + ')')
      return
    report = (form.get('report') or [''])[0]
    if report not in backup_monitor.kReports:
      self.send_error(400, f'Unknown report frequency: {report}')
      return
    url_file = backup_monitor.TeamsUrlFile(self.config)
    if url:
      WritePrivate(url_file, url + '\n')
    elif form.get('clear_url') and os.path.exists(url_file):
      os.remove(url_file)
    chosen = set(form.get('alert') or [])
    WritePrivate(backup_monitor.kTeamsFile, json.dumps({
        'report': report,
        'alerts': {k: k in chosen for k in backup_monitor.kAlerts},
        'remind': bool(form.get('remind')),
    }, indent=1))
    self.log_message('Teams settings saved (report %s, alerts %s)', report,
                     ','.join(sorted(chosen)))
    self.Done()

  def TestTeams(self, form):
    url = backup_monitor.TeamsUrl(self.config)
    if not url:
      self.send_error(400, 'No webhook URL saved')
      return
    try:
      kind = 'alert' if (form.get('kind') or [''])[0] == 'alert' \
          else 'report'
      backup_monitor.PostTeams(url, backup_monitor.TestCard(
          self.state, kind, self.config.get('dashboard_url')))
      backup_monitor.SaveTeamsStatus(self.state, f'test {kind}')
    except (OSError, RuntimeError, ValueError) as error:
      backup_monitor.SaveTeamsStatus(self.state, 'test', error)
    self.Done()

  def SetLimit(self, form):
    remote = (form.get('remote') or [''])[0]
    with open(os.path.join(self.state, 'last.json')) as f:
      known = json.load(f).get('destinations') or {}
    if not known.get(remote, {}).get('counted'):
      self.send_error(400, f'Unknown destination: {remote}')
      return
    try:
      limit = ParseSize((form.get('limit') or [''])[0])
    except ValueError as error:
      self.send_error(400, str(error))
      return
    limits = {}
    if os.path.exists(backup_monitor.kLimitsFile):
      with open(backup_monitor.kLimitsFile) as f:
        limits = json.load(f)
    if limit:
      limits[remote] = limit
    else:
      limits.pop(remote, None)
    WritePrivate(backup_monitor.kLimitsFile, json.dumps(limits, indent=1))
    self.log_message('limit of %s set to %s', remote, limit)
    self.Done()


def main():
  parser = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
  parser.add_argument('--port', type=int, default=8780)
  parser.add_argument('--config', default=os.path.expanduser(
      '~/.config/backup-monitor/config.json'))
  parser.add_argument('--state', default=os.path.expanduser(
      '~/.local/state/backup-monitor'))
  args = parser.parse_args()
  with open(args.config) as f:
    config = json.load(f)
  os.makedirs(os.path.join(args.state, 'www'), exist_ok=True)
  handler = functools.partial(Handler, config=config, state=args.state)
  # One request at a time, so that two saves cannot interleave.
  http.server.HTTPServer(('', args.port), handler).serve_forever()


if __name__ == '__main__':
  main()

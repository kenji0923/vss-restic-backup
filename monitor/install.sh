#!/usr/bin/env bash
# Install the backup monitor as a systemd user service of the current user,
# run every morning at 08:00. Run it as the account that will run the
# monitor; it needs ssh keys without passphrase for the Windows machines,
# and lingering (loginctl enable-linger, by an administrator) to run while
# that user is logged out.
#
# Usage: install.sh [-s host] [-t] [-w]
#   -s  Copy the restic password file and the rclone remote of the
#       repositories from this Windows machine over ssh, for the repository
#       check. Run again to update them.
#   -t  Ask for the URL of the Teams Workflows webhook and store it.
#   -w  Also serve the dashboard on port 8780 (backup-monitor-web.service).
#
# Files: ~/.local/share/backup-monitor (program), ~/.config/backup-monitor
# (config.json, created from config.example.json if missing, and the secret
# files, mode 600), ~/.config/systemd/user/backup-monitor.{service,timer}.

set -euo pipefail

readonly kSource="$(cd "$(dirname "$0")" && pwd)"
readonly kProgram="${HOME}/.local/share/backup-monitor"
readonly kConfig="${HOME}/.config/backup-monitor"
readonly kUnits="${XDG_CONFIG_HOME:-${HOME}/.config}/systemd/user"
readonly kPasswordFile='C:\ProgramData\restic-backup\repository.pw'

secrets=""
teams=0
web=0
while getopts "s:tw" option; do
  case "${option}" in
    s) secrets="${OPTARG}" ;;
    t) teams=1 ;;
    w) web=1 ;;
    *) exit 1 ;;
  esac
done

mkdir -p "${kProgram}" "${kUnits}"
mkdir -p -m 700 "${kConfig}"
install -m 644 "${kSource}/backup_monitor.py" "${kSource}/dashboard_server.py" \
  "${kProgram}/"
install -m 644 "${kSource}/backup-monitor.service" \
  "${kSource}/backup-monitor.timer" "${kSource}/backup-monitor-web.service" \
  "${kUnits}/"
if [[ ! -e "${kConfig}/config.json" ]]; then
  install -m 600 "${kSource}/config.example.json" "${kConfig}/config.json"
  echo "Created ${kConfig}/config.json; edit the hosts there."
fi

umask 077
if [[ -n "${secrets}" ]]; then
  ssh_() { ssh -T -o ConnectTimeout=10 "${secrets}" "$@" < /dev/null; }
  ssh_ "type \"${kPasswordFile}\"" > "${kConfig}/repository.pw.new"
  rclone_file="$(ssh_ 'rclone config file' | tr -d '\r' | tail -n 1)"
  ssh_ "type \"${rclone_file}\"" | tr -d '\r' > "${kConfig}/rclone.conf.new"
  [[ -s "${kConfig}/repository.pw.new" && -s "${kConfig}/rclone.conf.new" ]]
  mv "${kConfig}/repository.pw.new" "${kConfig}/repository.pw"
  mv "${kConfig}/rclone.conf.new" "${kConfig}/rclone.conf"
  echo "Copied the repository password and rclone.conf from ${secrets}."
fi
if [[ "${teams}" == 1 ]]; then
  read -rsp 'URL of the Teams Workflows webhook (not shown): ' url
  echo
  printf '%s\n' "${url}" > "${kConfig}/teams-webhook-url"
  unset url
  echo "Stored ${kConfig}/teams-webhook-url."
fi

systemctl --user daemon-reload
systemctl --user enable --now backup-monitor.timer
if [[ "${web}" == 1 ]]; then
  mkdir -p "${HOME}/.local/state/backup-monitor/www"
  systemctl --user enable backup-monitor-web.service
  systemctl --user restart backup-monitor-web.service
  echo "Dashboard: http://$(hostname -f):8780/ (open port 8780/tcp in the" \
       "firewall for the lab network)"
fi
if [[ "$(loginctl show-user "$(id -un)" -p Linger --value)" != yes ]]; then
  echo "Lingering is off: the timer runs only while $(id -un) is logged in." \
       "Fix: sudo loginctl enable-linger $(id -un)" >&2
fi
echo "Installed. Test now: systemctl --user start backup-monitor.service;" \
     "journalctl --user -u backup-monitor -e"

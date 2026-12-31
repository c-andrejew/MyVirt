#!/usr/bin/env bash
# Update an installed MyVirt to the version in this folder.
#
#   sudo bash update.sh             update (shows both versions, asks once)
#   sudo bash update.sh --yes       update without asking
#   sudo bash update.sh --rollback  go back to the version installed before the last update
#
# VMs, disks, ISO images, users, passwords and settings are kept. Running VMs keep
# running – only the web interface restarts (a few seconds). Before anything is
# changed, the current program files and the database are backed up to
# /var/lib/myvirt-backups (the last 5 updates are kept).
set -euo pipefail

PREFIX=/opt/myvirt
APP_DIR=$PREFIX/app
VENV=$PREFIX/venv
ENV_FILE=/etc/myvirt/myvirt.env
DB=/var/lib/myvirt/myvirt.db
BACKUP_DIR=/var/lib/myvirt-backups
KEEP=5
SRC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# files that belong to an installed version (restored by --rollback)
VERSION_FILES=(opt/myvirt/app etc/systemd/system/myvirt.service etc/systemd/system/myvirt-netcfg.service
               etc/systemd/system/myvirt-netcfg.path etc/systemd/system/myvirt-vpnroutes.service
               etc/systemd/system/myvirt-agent.socket etc/systemd/system/myvirt-agent@.service
               etc/systemd/system/myvirt-firewall.service
               usr/local/bin/myvirt-admin)

if [[ -t 1 ]]; then
  B=$'\033[1m'; RED=$'\033[1;31m'; GRN=$'\033[1;32m'; YEL=$'\033[1;33m'; RST=$'\033[0m'
else
  B=; RED=; GRN=; YEL=; RST=
fi
ok()   { printf '  %s✔%s %s\n' "$GRN" "$RST" "$*"; }
note() { printf '  %s!%s %s\n' "$YEL" "$RST" "$*"; }
die()  { printf '\n%sError:%s %s\n' "$RED" "$RST" "$*" >&2; exit 1; }

version_of() { sed -n 's/^__version__ = "\(.*\)"/\1/p' "$1/myvirt/__init__.py" 2>/dev/null || true; }

ask_yes() {
  (( ASSUME_YES )) && return 0
  [[ -t 0 ]] || return 0
  local a
  read -r -p "  $1 [Y/n]: " a || a=y
  [[ -z $a || ${a,,} == y || ${a,,} == yes || ${a,,} == j || ${a,,} == ja ]]
}

missing_in() {   # what a complete MyVirt folder has, whatever it is called
  local f
  for f in install.sh update.sh requirements.txt myvirt/main.py helpers/myvirt-agent.py packaging/myvirt.service web/index.html; do
    [[ -f "$1/$f" ]] || printf '    %s\n' "$f"
  done
}

find_source() {
  local missing d ip found=()
  missing=$(missing_in "$SRC_DIR")
  [[ -z $missing ]] && return 0
  # "scp -r" into a folder that already exists puts everything one level deeper
  for d in "$SRC_DIR"/*/; do
    [[ -d $d && -z $(missing_in "${d%/}") ]] && found+=("${d%/}")
  done
  if (( ${#found[@]} == 1 )); then
    note "Using the MyVirt files in ${found[0]}"
    if (( ASSUME_YES )); then exec bash "${found[0]}/update.sh" --yes; else exec bash "${found[0]}/update.sh"; fi
  fi
  ip=$(hostname -I 2>/dev/null | awk '{print $1}') || true
  die "The copy of MyVirt in $SRC_DIR is not complete. Missing:
$missing

  Nothing was changed. Copy the whole folder again, including its subfolders. In PowerShell on your PC
  (the folder may have any name, but should not exist yet):

    scp -r E:\\myvirt ${SUDO_USER:-yourname}@${ip:-<server>}:myvirt-$(date +%Y%m%d)"
}

require_installed() {
  [[ -f $ENV_FILE && -d $APP_DIR/myvirt ]] || die "MyVirt is not installed on this server yet – run: sudo bash install.sh"
}

network_change_running() {
  local st=/var/lib/myvirt-netcfg/state.json
  [[ -f $st ]] && grep -Eq '"state": "(working|waiting_confirm)"' "$st"
}

agent_busy() {   # a backup, restore or VM transfer is running
  [[ -n $(systemctl list-units --no-legend --state=running 'myvirt-agent@*' 2>/dev/null) ]]
}

# ----------------------------------------------------------------------- backup
backup() {
  local ts=$1 ver=$2 files=() f
  install -d -m 700 "$BACKUP_DIR"
  for f in "${VERSION_FILES[@]}"; do [[ -e /$f ]] && files+=("$f"); done
  tar -czf "$BACKUP_DIR/app-$ts-v$ver.tgz" -C / "${files[@]}"
  if [[ -f $DB ]]; then
    # consistent copy even while MyVirt is running (SQLite online backup)
    "$VENV/bin/python" - "$DB" "$BACKUP_DIR/db-$ts-v$ver.sqlite" <<'EOF'
import sqlite3, sys
src = sqlite3.connect(sys.argv[1])
dst = sqlite3.connect(sys.argv[2])
src.backup(dst)
dst.close()
src.close()
EOF
    chmod 600 "$BACKUP_DIR/db-$ts-v$ver.sqlite"
  fi
  cp "$ENV_FILE" "$BACKUP_DIR/env-$ts-v$ver"
  # keep only the newest $KEEP of each kind (names start with the date, so they sort)
  local kind list n i
  for kind in app db env; do
    list=("$BACKUP_DIR"/"$kind"-*)
    [[ -e ${list[0]} ]] || continue
    n=${#list[@]}
    for (( i = 0; i < n - KEEP; i++ )); do rm -f "${list[$i]}"; done
  done
}

# ----------------------------------------------------------------------- update
do_update() {
  find_source
  require_installed
  local old new ts
  old=$(version_of "$APP_DIR"); old=${old:-unknown}
  new=$(version_of "$SRC_DIR"); new=${new:-unknown}
  echo
  printf '%sMyVirt update%s\n' "$B" "$RST"
  printf '  %-12s %s\n' "Installed:" "$old" "New:" "$new"
  [[ $old == "$new" ]] && note "Same version – the files are installed again (repairs a broken installation)."
  if network_change_running; then
    die "A network change (bridge or WireGuard) is running right now (Network page). Wait until it has finished, then update."
  fi

  if agent_busy; then
    die "A backup, restore or VM transfer is running (Tasks page). Wait until it has finished, then update."
  fi

  # Files copied from Windows can get Windows line endings, which break bash scripts.
  local f fixed=0
  for f in "$SRC_DIR"/*.sh "$SRC_DIR"/helpers/*.py "$SRC_DIR"/packaging/*; do
    if [[ -f $f ]] && grep -q $'\r' "$f"; then sed -i 's/\r$//' "$f"; fixed=1; fi
  done
  (( fixed )) && note "Converted Windows line endings in the copied files."

  echo
  echo "  VMs keep running. The web interface restarts; reload the browser page afterwards."
  ask_yes "Update now?" || { echo "  Nothing was changed."; exit 0; }

  ts=$(date +%Y%m%d-%H%M%S)
  backup "$ts" "$old"
  ok "Backup saved in $BACKUP_DIR"

  # The installer keeps port, storage, users and settings when MyVirt is already installed.
  if ! bash "$SRC_DIR/install.sh" --yes; then
    echo
    printf '%sThe update did not finish.%s Your VMs are not affected.\n' "$RED" "$RST"
    echo "  Details: /var/log/myvirt-install.log"
    echo "  To go back to version $old:  sudo bash update.sh --rollback"
    exit 1
  fi
  echo
  ok "MyVirt updated: $old → $(version_of "$APP_DIR")"
  echo "  Reload the MyVirt page in your browser (Ctrl+F5)."
  echo "  If something is wrong:  sudo bash update.sh --rollback"
}

# ----------------------------------------------------------------------- rollback
python_works() { "$VENV/bin/python" -c 'import fastapi, uvicorn, psutil, websockets, libvirt' >/dev/null 2>&1; }

do_rollback() {
  require_installed
  local list last ver ts u
  list=("$BACKUP_DIR"/app-*.tgz)
  [[ -e ${list[0]} ]] || die "No backup found in $BACKUP_DIR – nothing to roll back to."
  last=${list[-1]}
  ver=$(basename "$last" .tgz); ver=${ver##*-v}
  echo
  printf '%sMyVirt rollback%s\n' "$B" "$RST"
  printf '  %-12s %s\n' "Installed:" "$(version_of "$APP_DIR")" "Back to:" "$ver  ($(basename "$last"))"
  echo "  VMs, disks and settings are not touched. The database stays as it is"
  echo "  (database backups are in $BACKUP_DIR if you ever need one)."
  ask_yes "Roll back now?" || { echo "  Nothing was changed."; exit 0; }

  ts=$(date +%Y%m%d-%H%M%S)
  systemctl stop myvirt.service || true
  # versions before 2.0 do not know MyVirt's firewall table: give the networks back to libvirt
  if ! tar -tzf "$last" "etc/systemd/system/myvirt-firewall.service" >/dev/null 2>&1 \
      && [[ -f $APP_DIR/helpers/myvirt-agent.py ]]; then
    python3 "$APP_DIR/helpers/myvirt-agent.py" legacy || true
    note "Virtual networks are plain libvirt networks again (port forwards and firewall rules are off)."
  fi
  # helper units that did not exist in the old version are removed
  for u in myvirt-netcfg.path myvirt-netcfg.service myvirt-vpnroutes.service \
           myvirt-agent.socket myvirt-agent@.service myvirt-firewall.service; do
    if ! tar -tzf "$last" "etc/systemd/system/$u" >/dev/null 2>&1; then
      systemctl disable --now "$u" 2>/dev/null || true
      rm -f "/etc/systemd/system/$u"
    fi
  done
  mv "$APP_DIR" "$APP_DIR.rolled-back-$ts"
  tar -xzf "$last" -C /
  # after an Ubuntu upgrade the Python environment must be built again
  if ! python_works; then
    echo "  Building the Python environment for this Ubuntu version again …"
    ( source "$SRC_DIR/install.sh" && step_python ) >>/var/log/myvirt-install.log 2>&1 || true
    python_works || die "The Python environment could not be built. See /var/log/myvirt-install.log"
  fi
  "$VENV/bin/python" -m compileall -q "$APP_DIR/myvirt" >/dev/null 2>&1 || true
  # an older version may run as root and expect root-owned data – root can read everything,
  # so no ownership change is needed in that direction
  systemctl daemon-reload
  systemctl start myvirt.service
  local port i
  port=$(sed -n 's/^MYVIRT_PORT=//p' "$ENV_FILE" | tail -n1); port=${port:-8006}
  for i in $(seq 1 30); do
    if curl -fsk -o /dev/null "https://127.0.0.1:$port/"; then
      ok "Rolled back to version $ver – the web interface is running again."
      echo "  The replaced files are in $APP_DIR.rolled-back-$ts (delete them when all is well)."
      return 0
    fi
    sleep 1
  done
  journalctl -u myvirt -n 30 --no-pager || true
  die "Rolled back, but the web interface does not answer. See the log above."
}

main() {
  ASSUME_YES=0
  local mode=update arg
  for arg in "$@"; do
    case $arg in
      -y|--yes) ASSUME_YES=1 ;;
      --rollback) mode=rollback ;;
      -h|--help) sed -n '2,11p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; exit 0 ;;
      *) die "Unknown option: $arg (use --help)" ;;
    esac
  done
  [[ $EUID -eq 0 ]] || die "Please run as root: sudo bash update.sh"
  if [[ $mode == rollback ]]; then do_rollback; else do_update; fi
}

main "$@"

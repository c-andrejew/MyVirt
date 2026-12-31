#!/usr/bin/env bash
# MyVirt installer for Ubuntu Server (22.04 / 24.04 LTS and newer).
#
#   sudo bash install.sh         guided setup: asks for port, admin login + password
#                                and storage folder, shows a summary, then installs
#   sudo bash install.sh --yes   unattended install with defaults. Override them with
#                                environment variables:
#                                  MYVIRT_PORT, MYVIRT_ADMIN_USER, MYVIRT_ADMIN_PASSWORD,
#                                  MYVIRT_STORAGE_DIR
#
# Re-running the installer upgrades MyVirt in place and keeps VMs, disks, users
# and settings. Everything it does is logged to /var/log/myvirt-install.log.
set -euo pipefail

PREFIX=/opt/myvirt
APP_DIR=$PREFIX/app
VENV=$PREFIX/venv
NOVNC_DIR=$PREFIX/novnc
NOVNC_VERSION=1.5.0
# sha256 of https://github.com/novnc/noVNC/archive/refs/tags/v1.5.0.tar.gz
NOVNC_SHA256=6a73e41f98388a5348b7902f54b02d177cb73b7e5eb0a7a0dcf688cc2c79b42a
XTERM_DIR=$PREFIX/xterm
XTERM_VERSION=6.0.0
XTERM_FIT_VERSION=0.11.0
# sha256 of the packages on registry.npmjs.org (same content as the registry's sha512 "integrity")
XTERM_SHA256=908e66e04af6c8dc6b00dd3b54de088e2e81e5ed866284fd6c2fb3c2d1c7a3f6
XTERM_FIT_SHA256=26003b4517a132b64e4ff228fd88a5fda3fff5e606c76093f6dcff772e9ecec0
SERVICE_USER=myvirt
CONF_DIR=/etc/myvirt
ENV_FILE=$CONF_DIR/myvirt.env
DATA_DIR=/var/lib/myvirt
ADMIN_CLI=/usr/local/bin/myvirt-admin
PW_FILE=/root/myvirt-initial-password.txt
LOG=/var/log/myvirt-install.log
NO_LXC=/run/myvirt-no-lxc   # exists after a step noticed that containers could not be set up
SRC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

if [[ -t 1 ]]; then
  B=$'\033[1m'; DIM=$'\033[2m'; RED=$'\033[1;31m'; GRN=$'\033[1;32m'; YEL=$'\033[1;33m'; BLU=$'\033[1;34m'; RST=$'\033[0m'
else
  B=; DIM=; RED=; GRN=; YEL=; BLU=; RST=
fi

ok()   { printf '  %s✔%s %s\n' "$GRN" "$RST" "$*"; }
note() { printf '  %s!%s %s\n' "$YEL" "$RST" "$*"; }
die()  { printf '\n%sError:%s %s\n' "$RED" "$RST" "$*" >&2; exit 1; }
hr()   { printf '%s%s%s\n' "$DIM" "────────────────────────────────────────────────────────────" "$RST"; }
title(){ echo; printf '%s%s%s\n' "$B" "$*" "$RST"; hr; }

# ======================================================================= prompts
# ask VAR "Question" "default"
ask() {
  local __var=$1 q=$2 def=${3:-} ans=""
  read -r -p "  $q${def:+ [$def]}: " ans || true
  printf -v "$__var" '%s' "${ans:-$def}"
}

# ask_yn "Question" Y|N   -> exit status 0 = yes
ask_yn() {
  local q=$1 def=$2 ans="" hint="y/N"
  [[ $def == Y ]] && hint="Y/n"
  while true; do
    read -r -p "  $q [$hint]: " ans || ans=$def
    ans=${ans:-$def}
    case ${ans,,} in
      y|yes|j|ja) return 0 ;;
      n|no|nein)  return 1 ;;
    esac
    echo "    Please answer y or n."
  done
}

# ask_password VAR username   (empty answer -> VAR empty = generate one)
ask_password() {
  local __var=$1 user=$2 p1="" p2="" err
  while true; do
    read -r -s -p "  Password for '$user' (min. 8 characters, Enter = generate one): " p1 || p1=""
    echo
    if [[ -z $p1 ]]; then printf -v "$__var" '%s' ""; return 0; fi
    if err=$(password_problem "$p1" "$user"); then
      printf '    %s%s%s\n' "$YEL" "$err" "$RST"; continue
    fi
    read -r -s -p "  Repeat the password: " p2 || p2=""
    echo
    if [[ $p1 != "$p2" ]]; then printf '    %sThe passwords do not match – please try again.%s\n' "$YEL" "$RST"; continue; fi
    printf -v "$__var" '%s' "$p1"
    return 0
  done
}

# ======================================================================= validation
# Each *_problem function prints a reason and returns 0 if the value is NOT ok.
password_problem() {
  local pw=$1 user=$2
  if (( ${#pw} < 8 )); then echo "Too short – use at least 8 characters."; return 0; fi
  if [[ $pw == "$user" ]]; then echo "The password must not be the user name."; return 0; fi
  if [[ $pw == *$'\n'* ]]; then echo "The password must be a single line."; return 0; fi
  return 1
}

user_problem() {
  [[ $1 =~ ^[A-Za-z0-9][A-Za-z0-9._@-]{0,63}$ ]] && return 1
  echo "Use letters, digits and . _ @ - (max. 64 characters)."
  return 0
}

port_problem() {
  local p=$1
  if ! [[ $p =~ ^[0-9]+$ ]] || (( p < 1 || p > 65535 )); then echo "Enter a number between 1 and 65535."; return 0; fi
  if [[ $p == "${CURRENT_PORT:-}" ]]; then return 1; fi   # our own running service
  if command -v ss >/dev/null && ss -Hltn "sport = :$p" 2>/dev/null | grep -q .; then
    echo "Port $p is already used by another program."; return 0
  fi
  return 1
}

storage_problem() {
  local d=$1
  if ! [[ $d =~ ^/[A-Za-z0-9._/-]*$ ]]; then echo "Use an absolute path without spaces, e.g. /mnt/data/myvirt."; return 0; fi
  case "$d/" in
    /tmp/*|/run/*|/proc/*|/sys/*|/dev/*|/boot/*|/var/tmp/*) echo "$d is not suitable for permanent VM storage."; return 0 ;;
  esac
  [[ $d == / ]] && { echo "Do not use the root directory itself."; return 0; }
  return 1
}

existing_parent() { local p=$1; while [[ ! -d $p ]]; do p=$(dirname "$p"); done; echo "$p"; }
free_gib() { df -Pk "$(existing_parent "$1")" 2>/dev/null | awk 'NR==2 {printf "%d", $4/1048576}'; }
random_password() { head -c 48 /dev/urandom | base64 | tr -dc 'A-Za-z0-9' | cut -c1-16; }
env_value() { [[ -f $ENV_FILE ]] && grep -E "^$1=" "$ENV_FILE" | tail -n1 | cut -d= -f2- || true; }
# IPv4 addresses reachable from the LAN (not libvirt's internal VM networks, containers, taps)
lan_ipv4s() { ip -4 -o addr show scope global 2>/dev/null | awk '$2 !~ /^(virbr|mvn|mvlink|docker|lxcbr|incusbr|vnet|veth|tap)/ { split($4, a, "/"); print a[1] }'; }
first_ipv4() { local ip; ip=$(lan_ipv4s | head -n1); echo "${ip:-<server-ip>}"; }

# ask_valid VAR "Question" "default" problem_fn [extra args for problem_fn]
ask_valid() {
  local __var=$1 q=$2 def=$3 fn=$4 val err
  shift 4
  while true; do
    ask val "$q" "$def"
    if err=$("$fn" "$val" "$@"); then printf '    %s%s%s\n' "$YEL" "$err" "$RST"; continue; fi
    printf -v "$__var" '%s' "$val"
    return 0
  done
}

# ======================================================================= phases
existing_users() {   # also after an uninstall that kept the data
  python3 - "$DATA_DIR/myvirt.db" 2>/dev/null <<'EOF' || true
import os, sqlite3, sys
# "immutable" creates no files next to a database that is not in use
mode = "mode=ro" if os.path.exists(sys.argv[1] + "-wal") else "immutable=1"
for (name,) in sqlite3.connect(f"file:{sys.argv[1]}?{mode}", uri=True).execute("SELECT username FROM users ORDER BY username"):
    print(name)
EOF
}

preflight() {
  title "1. System check"
  # shellcheck disable=SC1091
  . /etc/os-release
  if [[ ${ID:-} == ubuntu && ${VERSION_ID%%.*} -lt 22 ]]; then
    die "MyVirt needs Ubuntu 22.04 or newer; this server runs ${PRETTY_NAME}."
  fi
  if [[ ${ID:-} == ubuntu ]]; then ok "${PRETTY_NAME}"; else note "Detected '${PRETTY_NAME:-unknown}' – MyVirt is made for Ubuntu Server."; fi
  local cores mem_gib
  cores=$(nproc 2>/dev/null || echo "?")
  mem_gib=$(awk '/MemTotal/ {printf "%.1f", $2/1048576}' /proc/meminfo 2>/dev/null || echo "?")
  ok "$cores CPU threads, $mem_gib GiB RAM"
  if grep -Eq '(vmx|svm)' /proc/cpuinfo; then
    ok "Hardware virtualization (Intel VT-x / AMD-V) available"
  else
    note "Hardware virtualization (VT-x / AMD-V) is NOT visible."
    note "Enable it in the BIOS/UEFI (or enable nested virtualization if this server is itself a VM)."
    note "MyVirt installs anyway, but VMs cannot start until this is fixed."
    if (( INTERACTIVE )) && ! ask_yn "Continue anyway?" N; then exit 1; fi
  fi
  HAVE_ENV=0; HAVE_USERS=0
  [[ -f $ENV_FILE ]] && HAVE_ENV=1
  USERS=$(existing_users)
  [[ -n $USERS ]] && HAVE_USERS=1
  CURRENT_PORT=$(env_value MYVIRT_PORT)
  if (( HAVE_ENV )); then ok "Existing MyVirt installation found – it will be upgraded (VMs, users and settings are kept)"; fi
}

configure() {
  PORT=${MYVIRT_PORT:-${CURRENT_PORT:-8006}}
  ADMIN_USER=${MYVIRT_ADMIN_USER:-admin}
  ADMIN_PW=${MYVIRT_ADMIN_PASSWORD:-}
  SET_PW=0; PW_GENERATED=0
  OPEN_UFW=0
  if (( HAVE_ENV )); then
    ISO_DIR=$(env_value MYVIRT_ISO_DIR); IMAGE_DIR=$(env_value MYVIRT_IMAGE_DIR)
    ISO_DIR=${ISO_DIR:-$DATA_DIR/isos}; IMAGE_DIR=${IMAGE_DIR:-$DATA_DIR/images}
    STORAGE=""
  else
    STORAGE=${MYVIRT_STORAGE_DIR:-$DATA_DIR}
  fi
  (( HAVE_USERS )) || SET_PW=1
  [[ -n $ADMIN_PW ]] && SET_PW=1

  if (( INTERACTIVE )); then
    title "2. Settings"
    echo "  Press Enter to accept the value in [brackets]."
    echo
    echo "  ${B}Web interface${RST}"
    ask_valid PORT "HTTPS port of the web interface" "$PORT" port_problem
    echo
    echo "  ${B}Login${RST}"
    if (( HAVE_USERS )); then
      echo "  Users already exist: ${USERS//$'\n'/, }"
      if ask_yn "Set a new password for a login?" N; then SET_PW=1; fi
    else
      echo "  This account logs in to the web interface."
    fi
    if (( SET_PW )); then
      ask_valid ADMIN_USER "User name" "$ADMIN_USER" user_problem
      ask_password ADMIN_PW "$ADMIN_USER"
    fi
    if (( ! HAVE_ENV )); then
      echo
      echo "  ${B}Storage${RST}"
      echo "  VM disks and ISO images are stored below this folder. Pick a large disk,"
      echo "  e.g. a mounted data drive. You can add more storage later in the web UI."
      while true; do
        ask_valid STORAGE "Storage folder" "$STORAGE" storage_problem
        local free; free=$(free_gib "$STORAGE")
        echo "    Free space there: ${free:-?} GiB"
        if [[ -n $free ]] && (( free < 20 )); then
          note "That is very little space for VMs."
          ask_yn "Use it anyway?" N || continue
        fi
        break
      done
    fi
    if command -v ufw >/dev/null && ufw status 2>/dev/null | grep -q 'Status: active'; then
      echo
      echo "  ${B}Firewall${RST}"
      if ask_yn "The ufw firewall is active. Open port $PORT/tcp for the web interface?" Y; then OPEN_UFW=1; fi
    fi
  else
    if err=$(port_problem "$PORT"); then die "MYVIRT_PORT: $err"; fi
    if err=$(user_problem "$ADMIN_USER"); then die "MYVIRT_ADMIN_USER: $err"; fi
    if [[ -n $ADMIN_PW ]] && err=$(password_problem "$ADMIN_PW" "$ADMIN_USER"); then die "MYVIRT_ADMIN_PASSWORD: $err"; fi
    if [[ -n $STORAGE ]] && err=$(storage_problem "$STORAGE"); then die "MYVIRT_STORAGE_DIR: $err"; fi
    command -v ufw >/dev/null && ufw status 2>/dev/null | grep -q 'Status: active' && OPEN_UFW=1
  fi

  if (( SET_PW )) && [[ -z $ADMIN_PW ]]; then ADMIN_PW=$(random_password); PW_GENERATED=1; fi
  if [[ -n $STORAGE ]]; then STORAGE=${STORAGE%/}; ISO_DIR=$STORAGE/isos; IMAGE_DIR=$STORAGE/images; fi
}

summary() {
  title "3. Summary"
  printf '  %-15s https://%s:%s\n' "Web interface" "$(first_ipv4)" "$PORT"
  if (( SET_PW )); then
    printf '  %-15s %s  (password: %s)\n' "Login" "$ADMIN_USER" "$([[ $PW_GENERATED == 1 ]] && echo "generated, shown at the end" || echo "as entered")"
  else
    printf '  %-15s %s\n' "Login" "unchanged"
  fi
  printf '  %-15s %s\n' "VM disks" "$IMAGE_DIR"
  printf '  %-15s %s\n' "ISO images" "$ISO_DIR"
  (( OPEN_UFW )) && printf '  %-15s %s\n' "Firewall" "open $PORT/tcp in ufw"
  local lxc=" Incus (LXC),"
  [[ ${VERSION_ID:-} == 22.* ]] && lxc=   # needs Ubuntu 24.04 or newer
  printf '  %-15s %s\n' "Installs" "QEMU/KVM, libvirt, OVMF (UEFI), swtpm (TPM),$lxc Python, noVNC $NOVNC_VERSION, xterm.js $XTERM_VERSION"
  printf '  %-15s %s\n' "Autostart" "systemd service 'myvirt' (starts at every boot)"
  printf '  %-15s %s\n' "Log file" "$LOG"
  echo
  if (( INTERACTIVE )); then
    ask_yn "Start the installation now?" Y || { echo "  Nothing was changed."; exit 0; }
  fi
}

# ======================================================================= install steps
STEP=0
TOTAL=10
run_step() {
  local label=$1 rc
  shift
  STEP=$((STEP + 1))
  printf '  [%d/%d] %s … ' "$STEP" "$TOTAL" "$label"
  printf '\n===== [%d/%d] %s (%s)\n' "$STEP" "$TOTAL" "$label" "$(date -Is)" >>"$LOG"
  set +e
  ( set -e; "$@" ) >>"$LOG" 2>&1
  rc=$?
  set -e
  if (( rc == 0 )); then
    printf '%sdone%s\n' "$GRN" "$RST"
  else
    printf '%sfailed%s\n\n' "$RED" "$RST"
    tail -n 20 "$LOG" | sed 's/^/    /'
    die "Step '$label' failed. Full log: $LOG"
  fi
}

# "apt-cache show" also succeeds for packages that only exist by name (Ubuntu 22.04)
# (no "| grep -q": with pipefail that fails when grep stops reading early)
has_incus() { [[ $(LC_ALL=C apt-cache policy incus 2>/dev/null) == *"Candidate: "[0-9]* ]]; }

step_packages() {
  export DEBIAN_FRONTEND=noninteractive
  apt-get update
  apt-get install -y \
    qemu-system-x86 qemu-utils ipxe-qemu libvirt-daemon-system libvirt-clients \
    ovmf swtpm swtpm-tools dnsmasq-base \
    python3 python3-venv python3-pip python3-libvirt python3-yaml netplan.io iproute2 wireguard-tools \
    openssl ca-certificates curl tar usbutils pciutils \
    nftables cifs-utils btrfs-progs
  # LXC containers (Ubuntu 24.04 and newer). Without the package MyVirt manages only VMs.
  if has_incus; then
    apt-get install -y --no-install-recommends incus || : > "$NO_LXC"
  else
    echo "Ubuntu $(. /etc/os-release; echo "$VERSION_ID") has no 'incus' package - LXC containers are not available"
  fi
}

# Containers live in one thin btrfs image: disk limits per container and instant snapshots.
# Containers are an extra: whatever goes wrong here, VMs and everything else are still installed.
step_containers() {
  command -v incus >/dev/null || { echo "incus is not installed - skipped"; return 0; }
  setup_incus || { echo "LXC containers could not be set up"; : > "$NO_LXC"; }
}
setup_incus() {   # runs without "set -e" (see above), so every important line has its own check
  systemctl enable --now incus.socket || return 1
  systemctl enable incus-startup.service 2>/dev/null || true
  local i
  for i in $(seq 1 30); do incus admin waitready --timeout=5 >/dev/null 2>&1 && break; sleep 1; done
  usermod -aG incus-admin "$SERVICE_USER" || return 1
  if incus storage show myvirt >/dev/null 2>&1; then echo "container storage exists"; return 0; fi
  # thin: takes space only as containers grow
  local size; size=$(( $(free_gib /var/lib/incus) * 6 / 10 ))
  (( size < 20 )) && size=20
  incus storage create myvirt btrfs size="${size}GiB" || incus storage create myvirt dir
}

step_libvirt() {
  ensure_service_user
  systemctl enable --now libvirtd.service || systemctl enable --now libvirtd
  local i
  for i in $(seq 1 20); do virsh -c qemu:///system version >/dev/null 2>&1 && break; sleep 1; done
  if ! virsh net-info default >/dev/null 2>&1 && [[ -f /usr/share/libvirt/networks/default.xml ]]; then
    virsh net-define /usr/share/libvirt/networks/default.xml
  fi
  # MyVirt 2.0.0 could create this folder too strict; then no VM with a TPM (Windows 11) starts
  if [[ $(stat -c %a /var/lib/libvirt/swtpm 2>/dev/null) == 700 ]]; then chmod 711 /var/lib/libvirt/swtpm; fi
  virsh net-autostart default || true
  virsh net-start default || true
  # Shut guests down cleanly with the host; on boot only VMs with
  # "Start at boot" are started (libvirt's per-VM autostart flag).
  local guests=/etc/default/libvirt-guests
  if [[ -f $guests ]] && ! grep -q 'Managed by MyVirt' $guests; then
    cat >> $guests <<'EOF'

# --- Managed by MyVirt ---------------------------------------------------
# Shut VMs down cleanly when the host shuts down; on boot only VMs with
# "Start at boot" enabled are started (libvirt autostart flag).
ON_BOOT=ignore
ON_SHUTDOWN=shutdown
SHUTDOWN_TIMEOUT=180
PARALLEL_SHUTDOWN=4
EOF
  fi
  systemctl enable libvirt-guests.service || true
}

step_app() {
  install -d -m 755 "$PREFIX" "$APP_DIR"
  rm -rf "$APP_DIR/myvirt" "$APP_DIR/web" "$APP_DIR/helpers"
  cp -r "$SRC_DIR/myvirt" "$SRC_DIR/web" "$SRC_DIR/helpers" "$APP_DIR/"
  # the network helper runs as root: it must only be writable by root
  chown -R root:root "$APP_DIR"
  chmod 755 "$APP_DIR/helpers/myvirt-netcfg.py" "$APP_DIR/helpers/myvirt-agent.py"
  cp "$SRC_DIR/requirements.txt" "$APP_DIR/"
  cp "$SRC_DIR/README.md" "$SRC_DIR/THIRD_PARTY_LICENSES.md" "$APP_DIR/" 2>/dev/null || true
  find "$APP_DIR" -name '__pycache__' -prune -exec rm -rf {} +
}

# Does the Python environment belong to the Python of this Ubuntu? After an Ubuntu upgrade it does
# not: its packages lie in lib/python<old version> and only those of Ubuntu itself are still found.
venv_fits() {
  "$VENV/bin/python" - "$VENV" >/dev/null 2>&1 <<'EOF'
import sys, libvirt, pip
sys.exit(not pip.__file__.startswith(sys.argv[1] + "/lib/python%d.%d/" % sys.version_info[:2]))
EOF
}

step_python() {
  if ! venv_fits; then
    echo "creating the Python environment for $(python3 -V)"
    rm -rf "$VENV"
    python3 -m venv --system-site-packages "$VENV"
  fi
  "$VENV/bin/python" -m pip install --upgrade pip
  "$VENV/bin/python" -m pip install --upgrade -r "$APP_DIR/requirements.txt"
  "$VENV/bin/python" -c 'import libvirt, fastapi, uvicorn, psutil'
  # the service user cannot write __pycache__ below /opt – compile once here
  "$VENV/bin/python" -m compileall -q "$APP_DIR/myvirt"
}

step_novnc() {
  if [[ -f "$NOVNC_DIR/core/rfb.js" && "$(cat "$NOVNC_DIR/.version" 2>/dev/null)" == "$NOVNC_VERSION" ]]; then
    echo "noVNC $NOVNC_VERSION already installed"; return 0
  fi
  local tmp ok=0
  tmp=$(mktemp -d)
  if curl -fsSL "https://github.com/novnc/noVNC/archive/refs/tags/v${NOVNC_VERSION}.tar.gz" -o "$tmp/novnc.tgz"; then
    if echo "$NOVNC_SHA256  $tmp/novnc.tgz" | sha256sum -c --status -; then
      tar -xzf "$tmp/novnc.tgz" -C "$tmp" && ok=1
    else
      echo "noVNC download does not match the expected checksum – not using it"
    fi
  fi
  if (( ok )); then
    rm -rf "$NOVNC_DIR"; install -d -m 755 "$NOVNC_DIR"
    cp -r "$tmp/noVNC-${NOVNC_VERSION}/core" "$tmp/noVNC-${NOVNC_VERSION}/vendor" "$NOVNC_DIR/"
    cp "$tmp/noVNC-${NOVNC_VERSION}/LICENSE.txt" "$NOVNC_DIR/" 2>/dev/null || true
    echo "$NOVNC_VERSION" > "$NOVNC_DIR/.version"
  else
    echo "GitHub download failed or was not verified – falling back to Ubuntu's novnc package"
    apt-get install -y novnc
    rm -rf "$NOVNC_DIR"; install -d -m 755 "$NOVNC_DIR"
    cp -rL /usr/share/novnc/. "$NOVNC_DIR/"
    echo "apt" > "$NOVNC_DIR/.version"
  fi
  rm -rf "$tmp"
}

# Terminal for containers in the browser. Everything else works without it, so a failed
# download does not stop the installation.
step_xterm() {
  local want="$XTERM_VERSION+$XTERM_FIT_VERSION" tmp
  if [[ -f "$XTERM_DIR/xterm.js" && "$(cat "$XTERM_DIR/.version" 2>/dev/null)" == "$want" ]]; then
    echo "xterm.js $XTERM_VERSION already installed"; return 0
  fi
  tmp=$(mktemp -d)
  if curl -fsSL "https://registry.npmjs.org/@xterm/xterm/-/xterm-$XTERM_VERSION.tgz" -o "$tmp/xterm.tgz" \
      && curl -fsSL "https://registry.npmjs.org/@xterm/addon-fit/-/addon-fit-$XTERM_FIT_VERSION.tgz" -o "$tmp/fit.tgz" \
      && printf '%s  %s\n' "$XTERM_SHA256" "$tmp/xterm.tgz" "$XTERM_FIT_SHA256" "$tmp/fit.tgz" | sha256sum -c --status -; then
    install -d "$tmp/x" "$tmp/f"
    tar -xzf "$tmp/xterm.tgz" -C "$tmp/x" --no-same-owner
    tar -xzf "$tmp/fit.tgz" -C "$tmp/f" --no-same-owner
    rm -rf "$XTERM_DIR"; install -d -m 755 "$XTERM_DIR"
    install -m 644 "$tmp/x/package/lib/xterm.js" "$tmp/x/package/css/xterm.css" "$tmp/x/package/LICENSE" "$tmp/f/package/lib/addon-fit.js" "$XTERM_DIR/"
    echo "$want" > "$XTERM_DIR/.version"
  else
    echo "WARNING: xterm.js could not be downloaded or did not match its checksum. The terminal of containers"
    echo "         is missing until the installer or update.sh runs again with an internet connection."
    : > /run/myvirt-no-xterm   # steps run in a subshell: this is how install_all() learns about it
  fi
  rm -rf "$tmp"
}

# The web service runs as an unprivileged user that may talk to libvirt
# (group 'libvirt') – a bug in the web app then does not hand out root.
ensure_service_user() {
  if ! id "$SERVICE_USER" >/dev/null 2>&1; then
    useradd --system --user-group --home-dir "$DATA_DIR" --no-create-home \
            --shell /usr/sbin/nologin "$SERVICE_USER"
  fi
  usermod -aG libvirt "$SERVICE_USER"
}

# Files the service writes: its data folder + database, and the ISO library.
fix_ownership() {
  chown "$SERVICE_USER:$SERVICE_USER" "$DATA_DIR"
  chmod 711 "$DATA_DIR"
  local f
  for f in "$DATA_DIR"/myvirt.db "$DATA_DIR"/myvirt.db-wal "$DATA_DIR"/myvirt.db-shm; do
    [[ -e $f ]] && chown "$SERVICE_USER:$SERVICE_USER" "$f"
  done
  chown "$SERVICE_USER:$SERVICE_USER" "$ISO_DIR"
  chmod 755 "$ISO_DIR"
  # bridge requests: the web service writes here, the root helper reads
  install -d -m 700 -o "$SERVICE_USER" -g "$SERVICE_USER" "$DATA_DIR/netcfg"
  chown "$SERVICE_USER:$SERVICE_USER" "$DATA_DIR/netcfg"
  # helper state (readable status) and netplan backups (root only)
  install -d -m 755 /var/lib/myvirt-netcfg
  install -d -m 700 /var/lib/myvirt-netcfg/backups
  chown root:"$SERVICE_USER" "$CONF_DIR/tls" "$CONF_DIR/tls/key.pem" "$CONF_DIR/tls/cert.pem"
  chmod 750 "$CONF_DIR/tls"
  chmod 640 "$CONF_DIR/tls/key.pem"
  chmod 644 "$CONF_DIR/tls/cert.pem"
}

step_config() {
  ensure_service_user
  install -d -m 755 "$CONF_DIR"
  install -d -m 750 "$CONF_DIR/tls"
  if [[ ! -f $ENV_FILE ]]; then
    sed -e "s|^MYVIRT_PORT=.*|MYVIRT_PORT=$PORT|" \
        -e "s|^MYVIRT_ISO_DIR=.*|MYVIRT_ISO_DIR=$ISO_DIR|" \
        -e "s|^MYVIRT_IMAGE_DIR=.*|MYVIRT_IMAGE_DIR=$IMAGE_DIR|" \
        "$SRC_DIR/packaging/myvirt.env" > "$ENV_FILE"
    chmod 644 "$ENV_FILE"
  elif grep -q '^MYVIRT_PORT=' "$ENV_FILE"; then
    sed -i "s|^MYVIRT_PORT=.*|MYVIRT_PORT=$PORT|" "$ENV_FILE"
  else
    echo "MYVIRT_PORT=$PORT" >> "$ENV_FILE"
  fi

  install -d -m 711 "$DATA_DIR"
  local d
  for d in "$(dirname "$IMAGE_DIR")" "$(dirname "$ISO_DIR")"; do
    if [[ -d $d ]]; then chmod o+x "$d"; else install -d -m 711 "$d"; fi
  done
  [[ -d $ISO_DIR ]] || install -d -m 755 "$ISO_DIR"
  [[ -d $IMAGE_DIR ]] || install -d -m 711 "$IMAGE_DIR"

  if [[ ! -f "$CONF_DIR/tls/cert.pem" ]]; then
    local hn san ip
    hn=$(hostname -f 2>/dev/null || hostname)
    san="DNS:$hn,DNS:$(hostname),DNS:localhost,IP:127.0.0.1"
    for ip in $(hostname -I 2>/dev/null); do san="$san,IP:$ip"; done
    openssl req -x509 -newkey rsa:3072 -sha256 -nodes -days 3650 -subj "/CN=$hn" \
      -addext "subjectAltName=$san" -keyout "$CONF_DIR/tls/key.pem" -out "$CONF_DIR/tls/cert.pem"
    chmod 600 "$CONF_DIR/tls/key.pem"
  fi

  cat > "$ADMIN_CLI" <<EOF
#!/bin/sh
# MyVirt user management, e.g.:  sudo myvirt-admin set-password admin
# Runs as the service user so the database keeps the right owner.
set -a; [ -f $ENV_FILE ] && . $ENV_FILE; set +a
cd $APP_DIR || exit 1
if [ "\$(id -u)" = 0 ]; then
  exec runuser -u $SERVICE_USER -- $VENV/bin/python -m myvirt.cli "\$@"
fi
if [ "\$(id -un)" != "$SERVICE_USER" ]; then
  echo "Run with sudo: sudo myvirt-admin \$*" >&2; exit 1
fi
exec $VENV/bin/python -m myvirt.cli "\$@"
EOF
  chmod 755 "$ADMIN_CLI"
  fix_ownership
}

step_login() {
  if (( ! SET_PW )); then echo "login unchanged"; return 0; fi
  # password goes through stdin, never on a command line or into the log
  printf '%s\n' "$ADMIN_PW" | "$ADMIN_CLI" set-password "$ADMIN_USER" --stdin
  if (( PW_GENERATED )); then
    ( umask 077; printf 'MyVirt login\nuser: %s\npassword: %s\n' "$ADMIN_USER" "$ADMIN_PW" > "$PW_FILE" )
  else
    rm -f "$PW_FILE"   # an old generated password would only confuse
  fi
}

step_service() {
  install -m 644 "$SRC_DIR/packaging/myvirt.service" /etc/systemd/system/myvirt.service
  install -m 644 "$SRC_DIR/packaging/myvirt-netcfg.service" /etc/systemd/system/myvirt-netcfg.service
  install -m 644 "$SRC_DIR/packaging/myvirt-netcfg.path" /etc/systemd/system/myvirt-netcfg.path
  install -m 644 "$SRC_DIR/packaging/myvirt-vpnroutes.service" /etc/systemd/system/myvirt-vpnroutes.service
  install -m 644 "$SRC_DIR/packaging/myvirt-agent.socket" /etc/systemd/system/myvirt-agent.socket
  install -m 644 "$SRC_DIR/packaging/myvirt-agent@.service" /etc/systemd/system/myvirt-agent@.service
  install -m 644 "$SRC_DIR/packaging/myvirt-firewall.service" /etc/systemd/system/myvirt-firewall.service
  systemctl daemon-reload
  systemctl enable myvirt.service myvirt-netcfg.service myvirt-vpnroutes.service myvirt-firewall.service
  systemctl restart myvirt-firewall.service || true
  systemctl enable myvirt-agent.socket
  systemctl restart myvirt-agent.socket
  # normally runs at boot (before libvirt); run it now too, so its state is visible and current
  systemctl restart myvirt-vpnroutes.service || true
  systemctl enable --now myvirt-netcfg.path
  # first run creates the helper's status file (and rolls back an unconfirmed change, if any)
  systemctl start myvirt-netcfg.service || true
  # an older version ran as root – stop it before handing its files over
  systemctl stop myvirt.service || true
  fix_ownership
  systemctl start myvirt.service
  if (( OPEN_UFW )); then ufw allow "$PORT/tcp"; fi
  local i
  for i in $(seq 1 40); do
    if curl -fsk -o /dev/null "https://127.0.0.1:$PORT/"; then echo "web interface answers on port $PORT"; return 0; fi
    sleep 1
  done
  journalctl -u myvirt -n 30 --no-pager || true
  echo "The web interface did not answer within 40 seconds."
  return 1
}

install_all() {
  title "4. Installation"
  rm -f "$NO_LXC"
  printf '%s  Details are written to %s%s\n\n' "$DIM" "$LOG" "$RST"
  run_step "Installing system packages (takes a few minutes)" step_packages
  run_step "Configuring libvirt"                              step_libvirt
  local lxc="Setting up LXC containers"
  command -v incus >/dev/null || [[ -e $NO_LXC ]] || lxc="LXC containers: skipped, they need Ubuntu 24.04 or newer"
  run_step "$lxc"                                             step_containers
  if [[ -e $NO_LXC ]]; then rm -f "$NO_LXC"; note "LXC containers could not be set up. VMs are not affected. Run update.sh again later, details are in $LOG"; fi
  run_step "Copying MyVirt to $PREFIX"                        step_app
  run_step "Setting up Python environment"                    step_python
  run_step "Installing browser console (noVNC)"               step_novnc
  run_step "Installing container terminal (xterm.js)"         step_xterm
  if [[ -e /run/myvirt-no-xterm ]]; then rm -f /run/myvirt-no-xterm; note "The terminal for containers could not be downloaded. Run update.sh again later to add it."; fi
  run_step "Writing configuration and TLS certificate"        step_config
  run_step "Setting up the login"                             step_login
  run_step "Starting the MyVirt service"                      step_service
}

finish() {
  title "Done – MyVirt is installed and running"
  echo "  Open in your browser:"
  local ip any=0
  for ip in $(lan_ipv4s); do
    printf '    %shttps://%s:%s%s\n' "$B" "$ip" "$PORT" "$RST"; any=1
  done
  (( any )) || printf '    https://<server-ip>:%s\n' "$PORT"
  echo "  (self-signed certificate – confirm the browser warning once)"
  echo
  if (( SET_PW )); then
    printf '  %-10s %s\n' "User:" "$ADMIN_USER"
    if (( PW_GENERATED )); then
      printf '  %-10s %s%s%s\n' "Password:" "$B" "$ADMIN_PW" "$RST"
      echo "             (saved to $PW_FILE – change it under Settings)"
    else
      printf '  %-10s %s\n' "Password:" "the one you entered"
    fi
  else
    echo "  Logins are unchanged. Reset a password with: sudo myvirt-admin set-password <user>"
  fi
  if id libvirt-qemu >/dev/null 2>&1 && ! runuser -u libvirt-qemu -- test -x "$IMAGE_DIR" 2>/dev/null; then
    echo
    note "QEMU cannot access $IMAGE_DIR (a parent folder is not traversable)."
    note "Fix with: sudo chmod o+x <each parent folder>, otherwise VMs on it will not start."
  fi
  if ! runuser -u "$SERVICE_USER" -- test -w "$ISO_DIR" 2>/dev/null; then
    echo
    note "The MyVirt service cannot write to $ISO_DIR (a parent folder is not traversable)."
    note "Fix with: sudo chmod o+x <each parent folder>, otherwise ISO uploads fail."
  fi
  echo
  echo "  MyVirt starts automatically after every reboot."
  echo "  Next: upload an ISO under 'ISO images', then click 'Create'."
  echo
}

main() {
  ASSUME_YES=0
  for arg in "$@"; do
    case $arg in
      -y|--yes) ASSUME_YES=1 ;;
      -h|--help) sed -n '2,12p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; exit 0 ;;
      *) die "Unknown option: $arg (use --help)" ;;
    esac
  done
  [[ $EUID -eq 0 ]] || die "Please run as root: sudo bash install.sh"
  local f
  for f in requirements.txt myvirt/main.py helpers/myvirt-agent.py packaging/myvirt.service web/index.html; do
    [[ -f "$SRC_DIR/$f" ]] || die "The copy of MyVirt in $SRC_DIR is not complete ($f is missing). Copy the whole folder again, including its subfolders."
  done
  INTERACTIVE=1
  if (( ASSUME_YES )) || [[ ! -t 0 ]]; then INTERACTIVE=0; fi
  # restore terminal echo if the user aborts (Ctrl+C) during a hidden password prompt
  if (( INTERACTIVE )); then trap 'stty echo 2>/dev/null || true' EXIT; fi
  printf '\n===== MyVirt installer started %s (interactive=%s)\n' "$(date -Is)" "$INTERACTIVE" >>"$LOG"

  echo
  printf '%s%s  MyVirt installer%s\n' "$BLU" "$B" "$RST"
  echo "  Web management for KVM virtual machines on Ubuntu Server"
  preflight
  configure
  summary
  install_all
  finish
}

# Allow sourcing for tests without running the installer.
if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
  main "$@"
fi

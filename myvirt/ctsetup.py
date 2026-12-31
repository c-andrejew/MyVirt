"""Programs that can be installed while a container is created, with the package manager of its system."""

PROGRAMS = {"openssh": "OpenSSH server", "wireguard": "WireGuard", "htop": "htop", "nano": "nano"}
# no package manager, or one that this script does not know
UNSUPPORTED = {"alt", "busybox", "nixos", "openwrt", "plamo", "slackware"}
ENV = {"PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin", "HOME": "/root"}
LOG = "/var/log/myvirt-setup.log"

# Runs in the container: sh -c SCRIPT sh prepare|<program>|root-login
SCRIPT = r"""
exec >>/var/log/myvirt-setup.log 2>&1 </dev/null
echo "=== $1 ($(date))"
export DEBIAN_FRONTEND=noninteractive
has() { command -v "$1" >/dev/null 2>&1; }
pm=
for p in apt-get dnf zypper pacman apk xbps-install; do
  if has $p; then pm=$p; break; fi
done
update() {
  case $pm in
    apt-get) apt-get -o APT::Update::Error-Mode=any update ;;
    dnf) dnf -y makecache ;;
    zypper) zypper -n --gpg-auto-import-keys refresh ;;
    pacman) pacman -Sy --noconfirm ;;
    apk) apk update ;;
    xbps-install) xbps-install -S ;;
  esac
}
add() {
  case $pm in
    apt-get) apt-get -o DPkg::Lock::Timeout=180 install -y --no-install-recommends "$@" ;;
    dnf) dnf -y --setopt=install_weak_deps=False install "$@" ;;
    zypper) zypper -n install --no-recommends "$@" ;;
    pacman) pacman -S --noconfirm --needed "$@" ;;
    apk) apk add "$@" ;;
    xbps-install) xbps-install -y "$@" ;;
  esac
}
# Red Hat and its relatives keep some programs in the extra repository EPEL
extra() {
  add "$@" && return 0
  [ "$pm" = dnf ] || return 1
  add epel-release || add "oracle-epel-release-el$(rpm -E %rhel)" || return 1
  add "$@"
}
case $1 in
  prepare)  # the container has just started: its network may need a moment
    [ -n "$pm" ] || exit 2
    end=$(($(date +%s) + 90))
    until update; do
      [ "$(date +%s)" -lt $end ] || exit 1
      sleep 3
    done ;;
  openssh)
    case $pm in
      apt-get | dnf) add openssh-server ;;
      zypper) add openssh-server || add openssh ;;
      *) add openssh ;;
    esac || exit 1
    if has systemctl; then
      systemctl -q is-active ssh.socket || systemctl enable --now ssh || systemctl enable --now sshd
    elif has rc-update; then
      rc-update add sshd default && rc-service sshd start
    elif [ -d /etc/sv/sshd ]; then
      ln -sf /etc/sv/sshd /etc/runit/runsvdir/default/
    fi ;;
  wireguard)  # without recommended packages (they may build a kernel module); wg-quick needs nftables
    if [ "$pm" = apt-get ]; then add wireguard-tools nftables; else extra wireguard-tools; fi ;;
  htop | nano) extra "$1" ;;
  root-login)  # with the password; only if that was chosen
    sshd=$(command -v sshd) || exit 1
    conf='PermitRootLogin yes
PasswordAuthentication yes'
    allowed() {
      now=$("$sshd" -T) && echo "$now" | grep -qi '^permitrootlogin yes' && echo "$now" | grep -qi '^passwordauthentication yes'
    }
    mkdir -p /run/sshd /etc/ssh/sshd_config.d
    ssh-keygen -A  # sshd shows its settings only if it has host keys
    echo "$conf" > /etc/ssh/sshd_config.d/00-myvirt-root.conf
    if ! allowed; then  # older systems do not read that folder; in the main file the first value counts
      old=$(cat /etc/ssh/sshd_config) && printf '%s\n' "$conf" "$old" > /etc/ssh/sshd_config
      allowed || exit 1
    fi
    if has systemctl; then systemctl try-restart ssh; systemctl try-restart sshd
    elif has rc-service; then rc-service sshd restart
    elif has sv; then sv restart sshd
    elif has service; then service ssh restart
    fi
    true ;;
  *) exit 2 ;;
esac
"""


def offered(alias: str) -> list[str] | None:
    """What can be installed in containers of this image."""
    return None if alias.split("/")[0].lower() in UNSUPPORTED else list(PROGRAMS)

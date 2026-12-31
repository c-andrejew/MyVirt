"""Programs that can be installed while a container is created, with the package manager of its system."""

PROGRAMS = {"openssh": "OpenSSH server", "wireguard": "WireGuard", "htop": "htop"}
# no package manager, or one that this script does not know
UNSUPPORTED = {"alt", "busybox", "nixos", "openwrt", "plamo", "slackware"}
ENV = {"PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin", "HOME": "/root"}
LOG = "/var/log/myvirt-setup.log"

# Runs in the container: sh -c SCRIPT sh prepare|<program>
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
  htop) extra htop ;;
  *) exit 2 ;;
esac
"""


def supported(alias: str) -> bool:
    return alias.split("/")[0].lower() not in UNSUPPORTED

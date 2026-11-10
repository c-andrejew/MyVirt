#!/usr/bin/env bash
# Removes the MyVirt service and application. VMs, disk images, ISOs and
# libvirt itself are left untouched unless --purge is given (which deletes
# MyVirt's config, database and /var/lib/myvirt including ISOs and disks!).
set -euo pipefail
[[ $EUID -eq 0 ]] || { echo "Run as root" >&2; exit 1; }

systemctl disable --now myvirt.service myvirt-netcfg.path myvirt-netcfg.service 2>/dev/null || true
systemctl disable myvirt-vpnroutes.service 2>/dev/null || true
rm -f /etc/systemd/system/myvirt.service /etc/systemd/system/myvirt-netcfg.service \
      /etc/systemd/system/myvirt-netcfg.path /etc/systemd/system/myvirt-vpnroutes.service \
      /usr/local/bin/myvirt-admin
systemctl daemon-reload
rm -rf /opt/myvirt
echo "MyVirt service removed. VMs remain defined in libvirt (see: virsh list --all)."
echo "Host bridges created with MyVirt stay configured (/etc/netplan/50-myvirt.yaml)."
if compgen -G "/etc/wireguard/*.conf" >/dev/null; then
  echo "WARNING: WireGuard VPN networks for VMs (vpn-*) stay configured, but without MyVirt their"
  echo "  routing rules (and kill switch) are no longer restored at boot. Remove them on MyVirt's"
  echo "  Network page before uninstalling, or by hand: virsh net-undefine vpn-<name>;"
  echo "  systemctl disable wg-quick@<name>; rm /etc/wireguard/<name>.conf"
fi

if [[ "${1:-}" == "--purge" ]]; then
  read -r -p "Delete /etc/myvirt and /var/lib/myvirt (ALL ISOs and VM disks stored there)? Type YES: " a
  if [[ $a == "YES" ]]; then
    for p in myvirt-isos myvirt-images; do
      virsh pool-destroy "$p" >/dev/null 2>&1 || true
      virsh pool-undefine "$p" >/dev/null 2>&1 || true
    done
    rm -rf /etc/myvirt /var/lib/myvirt /var/lib/myvirt-netcfg
    if id myvirt >/dev/null 2>&1; then userdel myvirt 2>/dev/null || true; fi
    echo "Purged."
  fi
fi

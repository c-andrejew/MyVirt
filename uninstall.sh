#!/usr/bin/env bash
# Removes the MyVirt service and application. VMs, disk images, ISOs and
# libvirt itself are left untouched unless --purge is given (which deletes
# MyVirt's config, database and /var/lib/myvirt including ISOs and disks!).
set -euo pipefail
[[ $EUID -eq 0 ]] || { echo "Run as root" >&2; exit 1; }
if [[ -n $(systemctl list-units --no-legend --state=running 'myvirt-agent@*' 2>/dev/null) ]]; then
  echo "A backup, restore or VM transfer is running (Tasks page). Wait until it has finished, then uninstall." >&2
  exit 1
fi

systemctl disable --now myvirt.service myvirt-netcfg.path myvirt-netcfg.service 2>/dev/null || true
# without MyVirt nobody loads its firewall table: turn its networks into plain libvirt networks
[[ -f /opt/myvirt/app/helpers/myvirt-agent.py ]] && python3 /opt/myvirt/app/helpers/myvirt-agent.py legacy || true
systemctl disable --now myvirt-agent.socket myvirt-firewall.service 2>/dev/null || true
systemctl disable myvirt-vpnroutes.service 2>/dev/null || true
rm -f /etc/systemd/system/myvirt.service /etc/systemd/system/myvirt-netcfg.service \
      /etc/systemd/system/myvirt-netcfg.path /etc/systemd/system/myvirt-vpnroutes.service \
      /etc/systemd/system/myvirt-agent.socket /etc/systemd/system/myvirt-agent@.service \
      /etc/systemd/system/myvirt-firewall.service \
      /usr/local/bin/myvirt-admin
systemctl daemon-reload
rm -rf /opt/myvirt /var/lib/myvirt-update
echo "MyVirt service removed. VMs remain defined in libvirt (see: virsh list --all)."
if command -v incus >/dev/null 2>&1 && incus storage show myvirt >/dev/null 2>&1; then
  echo "LXC containers stay in Incus and keep running (see: sudo incus list)."
fi
echo "Host bridges created with MyVirt stay configured (/etc/netplan/50-myvirt.yaml)."
if compgen -G "/etc/wireguard/*.conf" >/dev/null; then
  echo "WARNING: WireGuard VPN networks for VMs (vpn-*) stay configured, but without MyVirt their"
  echo "  routing rules (and kill switch) are no longer restored at boot. Remove them on MyVirt's"
  echo "  Network page before uninstalling, or by hand: virsh net-undefine vpn-<name>;"
  echo "  systemctl disable wg-quick@<name>; rm /etc/wireguard/<name>.conf"
fi

if [[ "${1:-}" == "--purge" ]]; then
  read -r -p "Delete /etc/myvirt and /var/lib/myvirt (ALL ISOs, VM disks and backups stored there)? Type YES: " a
  if [[ $a == "YES" ]]; then
    for p in myvirt-isos myvirt-images; do
      virsh pool-destroy "$p" >/dev/null 2>&1 || true
      virsh pool-undefine "$p" >/dev/null 2>&1 || true
    done
    # drives and shares mounted inside these folders are left alone
    rm -rf --one-file-system /etc/myvirt /var/lib/myvirt /var/lib/myvirt-netcfg || true
    if id myvirt >/dev/null 2>&1; then userdel myvirt 2>/dev/null || true; fi
    echo "Purged."
  fi
  if command -v incus >/dev/null 2>&1 && incus storage show myvirt >/dev/null 2>&1; then
    # what lies in MyVirt's container storage: "in <container>" and "im <image>"
    used=$(incus query "/1.0/storage-pools/myvirt" 2>/dev/null | python3 -c '
import json, sys
for u in json.load(sys.stdin).get("used_by") or []:
    p = u.split("?")[0].split("/")
    if len(p) == 4 and p[2] in ("instances", "images"):
        print(p[2][:2], p[3])' || true)
    echo "LXC containers in MyVirt's container storage: $(sed -n 's/^in //p' <<<"$used" | paste -sd' ')"
    read -r -p "Delete these containers with all their data and the container storage? Type YES: " a
    if [[ $a == "YES" ]]; then
      for c in $(sed -n 's/^in //p' <<<"$used"); do incus delete --force "$c" || true; done
      for c in $(sed -n 's/^im //p' <<<"$used"); do incus image delete "$c" || true; done
      if incus storage delete myvirt; then echo "Containers deleted."; fi
    fi
  fi
fi

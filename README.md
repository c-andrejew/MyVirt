# MyVirt

A small Proxmox-style virtualization manager. It installs on top of a normal
**Ubuntu Server** and gives you a web interface for KVM/QEMU virtual machines.

- **ISO library**: upload ISOs from the browser (streamed, multi-GB), or let the server download them from a URL.
- **Create VMs** with a wizard: Linux, Windows 10/Server, or Windows 11 (UEFI + Secure Boot + TPM 2.0); BIOS or UEFI; VirtIO/SATA/SCSI disks; NAT or bridged network.
- **Browser console** (noVNC) for the VM's desktop, including Ctrl+Alt+Del, special keys, "type text", fullscreen, auto-reconnect.
- **USB passthrough** (hot-plug, matched by vendor:product ID) and **PCI passthrough** (with IOMMU group info).
- **Manage resources**: vCPUs, RAM, add/resize/detach disks, CD/DVD change/eject, NICs, boot order, rename, clone, delete.
- **Storage**: libvirt directory pools, volumes, usage bars, host filesystems.
- **Dashboard**: host CPU/RAM/network/disk graphs (1h–30d history), VM list with live CPU/RAM, events log.
- **Uptime report**: status-page style availability bars for the host and each VM (24h / 7d / 30d).
- **Starts at boot**: the `myvirt` systemd service is enabled. VMs with *Start at boot* come back after a host reboot, and running VMs are shut down cleanly when the host shuts down.

All building blocks are free for commercial use. See [THIRD_PARTY_LICENSES.md](THIRD_PARTY_LICENSES.md).

## Requirements

- Ubuntu Server 22.04 LTS or 24.04 LTS (newer releases should work), x86-64
- CPU virtualization enabled in BIOS/UEFI (Intel VT-x / AMD-V)
- Internet access during installation (apt + PyPI + noVNC from GitHub)

## Install

Copy this folder to the server (e.g. `scp -r myvirt user@server:`), then:

```bash
cd myvirt
sudo bash install.sh
```

The installer guides you through the setup:

1. **System check**: Ubuntu version, CPU/RAM, hardware virtualization (VT-x / AMD-V).
2. **Settings**: press Enter to accept each default.
   - Web interface port (default `8006`)
   - Admin user name (default `admin`) and **password**. The password is typed twice and hidden; press Enter to have one generated instead.
   - Storage folder for VM disks and ISO images (default `/var/lib/myvirt`). Free space is shown.
   - Whether to open the port in the ufw firewall (asked only if ufw is active).
3. **Summary**: confirm with Enter, or answer `n` to quit without changing anything.
4. **Installation**: 8 steps with progress. Details go to `/var/log/myvirt-install.log`, and if a step fails, its last log lines are shown.

At the end it prints the URL to open, e.g. `https://192.168.1.20:8006`. Your browser will warn once about the self-signed certificate.

**Re-running** `install.sh` upgrades MyVirt in place and keeps VMs, disks, users and settings.
It asks for the port again and offers to reset a login's password.

**Unattended install** (scripts, automation): `sudo bash install.sh --yes`. It uses the defaults,
or these environment variables: `MYVIRT_PORT`, `MYVIRT_ADMIN_USER`, `MYVIRT_ADMIN_PASSWORD`,
`MYVIRT_STORAGE_DIR`. Without a password, one is generated, printed and saved to
`/root/myvirt-initial-password.txt`.

## Using it

1. **ISO images** → upload an installer ISO, or *Download from URL*.
2. **Create VM** (top right) → pick the OS type. Defaults are adjusted for it.
3. The VM starts and its **Console** opens in the browser. Install the OS.
4. Afterwards: **Hardware** → *Eject* the ISO (or reorder in **Options → Boot order**).
5. **Options** → tick *Start at boot* for VMs that should always run.
6. Inside Linux guests, install `qemu-guest-agent` so the UI can show IP addresses:
   `sudo apt install qemu-guest-agent`.

**Windows guests**: the defaults (SATA disk + e1000e NIC) work without extra drivers.
For best performance choose VirtIO and also attach
[virtio-win.iso](https://fedorapeople.org/groups/virt/virtio-win/direct-downloads/stable-virtio/virtio-win.iso)
as the second CD in the wizard. Load the driver from it during Windows setup.

**Bridged networking** (VMs get an IP from your LAN): **Network → Create bridge…** picks a
network card and creates `br0` with netplan. A root helper (`myvirt-netcfg.service`, started by
`myvirt-netcfg.path` when the web service drops a request into `/var/lib/myvirt/netcfg`) applies it
like `netplan try`: if the browser cannot reach the server again within 2 minutes (or the server
restarts in between), the previous netplan files are restored. Backups live in
`/var/lib/myvirt-netcfg/backups`; **Remove** on the Network page restores them.
The bridge reuses the network card's DHCP identity (IAID, via a networkd drop-in
`/etc/systemd/network/10-netplan-br0.network.d/50-myvirt-dhcp-identity.conf`) and requests its
address, so routers keep the same IP. Bridges made with MyVirt 1.1.0 lacked this and could get a
new address (possibly one already in use): repair them once with
`sudo python3 /opt/myvirt/app/helpers/myvirt-netcfg.py adopt-identity` (the address may change once,
back to the card's own lease). Wi-Fi,
NetworkManager, VLANs and pattern-matched netplan entries are refused – set those up by hand
(example on the Network page).

**VPN for VMs (WireGuard)**: **Network → VPN for VMs → Add VPN…** takes a WireGuard client
`.conf` (VPN provider, router VPN such as FRITZ!Box/OPNsense, wg-easy) as upload or paste and
creates the VM network **`vpn-<name>`**. VMs whose network card uses that network go through the
VPN; all other VMs, the server itself and MyVirt keep the normal connection.
- How: the network helper writes `/etc/wireguard/<name>.conf` (root only, `Table = off`, no host
  routes or DNS changes) and runs it with `wg-quick@<name>`. The VM network is a libvirt NAT
  network (`10.250.x.0/24`, bridge `mvpn<n>`); a policy routing rule sends only traffic **from
  that subnet** to its own routing table, where the AllowedIPs point into the tunnel.
- Kill switch: the same table holds blackhole routes for the AllowedIPs, so with
  `AllowedIPs = 0.0.0.0/0` the VMs are offline while the tunnel is down instead of using the normal
  connection. `myvirt-vpnroutes.service` installs the rules at boot **before libvirt starts any
  VM**, and `/etc/systemd/networkd.conf.d/50-myvirt-vpn.conf` keeps systemd-networkd from deleting
  them. With a split tunnel (e.g. `AllowedIPs = 10.0.0.0/8`) only those ranges use the VPN.
- The VMs get the VPN's `DNS =` server (and search domains) by DHCP. VM networks are IPv4 only.
- For security, only the standard keys are accepted – lines that run commands
  (`PreUp`/`PostUp`/`PreDown`/`PostDown`) are refused. Connections set up by hand in
  `/etc/wireguard` are shown but not changed. A VPN can only be removed when no VM uses its network.

**PCI passthrough**: enable VT-d/AMD-Vi in the BIOS and add `intel_iommu=on iommu=pt`
(or `amd_iommu=on iommu=pt`) to `GRUB_CMDLINE_LINUX_DEFAULT`, then run `sudo update-grub` and reboot.
Devices the host itself uses (the NIC with the server's IP, the controller of a mounted disk,
the console GPU) are marked and need an extra confirmation: passing them through can make
the server unreachable.

**USB passthrough**: a VM whose USB device is unplugged still starts, just without the device.

**Storage full**: VM disks are thin-provisioned. When their storage runs full, QEMU pauses the
VMs; the VM page then says so. Free up space and click *Resume*.

## Administration

| Task | Command |
|---|---|
| Update to a newer version | copy the new folder to the server, then `sudo bash update.sh` (see INSTALLATION.md) |
| Go back to the previous version | `sudo bash update.sh --rollback` |
| Service status / restart | `systemctl status myvirt` / `sudo systemctl restart myvirt` |
| Network helper log | `journalctl -u myvirt-netcfg` (WireGuard itself: `journalctl -u wg-quick@wg0`) |
| Logs | `journalctl -u myvirt -f` |
| Reset a password / add a user | `sudo myvirt-admin set-password <user>` |
| List / delete users | `sudo myvirt-admin list-users` / `sudo myvirt-admin delete-user <user>` |
| Configuration (port, paths, retention) | `/etc/myvirt/myvirt.env` (don't change the ISO/image paths after installing – the dashboard reports a mismatch) |
| Own TLS certificate | replace `/etc/myvirt/tls/cert.pem` and `key.pem`, then restart |
| VMs from the shell | `virsh list --all` (MyVirt uses plain libvirt, so the two coexist) |

### Paths

| Path | Content |
|---|---|
| `/opt/myvirt/app` | application code |
| `/opt/myvirt/venv` | Python virtual environment |
| `/opt/myvirt/novnc` | noVNC |
| `/etc/myvirt/` | config and TLS certificate |
| `/var/lib/myvirt/isos` | ISO library (libvirt pool `myvirt-isos`) |
| `/var/lib/myvirt/images` | VM disks (libvirt pool `myvirt-images`) |
| `/var/lib/myvirt/myvirt.db` | users, sessions, metrics history, event log (SQLite), owned by user `myvirt` |
| `/var/lib/myvirt/netcfg` | bridge / WireGuard requests from the web service to the root network helper |
| `/etc/wireguard` | WireGuard connections for VM networks (`<name>.conf`, root only) |
| `/var/lib/myvirt-netcfg` | network helper status + netplan backups (root) |
| `/var/lib/myvirt-backups` | program + database backups made by `update.sh` (last 5) |

## Architecture

```
Browser ──HTTPS :8006──► uvicorn + FastAPI (python -m myvirt, systemd: myvirt.service, user myvirt)
   │                         │  REST API  /api/...
   │  WebSocket /api/vms/<id>/vnc ──► 127.0.0.1:59xx (QEMU VNC, never exposed)
   │                         ▼
   │                    libvirt (qemu:///system) ──► QEMU/KVM processes
   └── static UI (web/), noVNC (/novnc)
```

- `myvirt/vms.py`: VM lifecycle, hardware, passthrough, clone. `myvirt/xmlgen.py` builds the libvirt domain XML (q35, host-passthrough CPU, guest agent channel, VirtIO RNG, balloon, spare PCIe ports for hot-plug).
- `myvirt/metrics.py`: background sampler (every 10 s) → SQLite; history and uptime queries.
- `myvirt/console.py`: authenticated WebSocket ⇄ VNC bridge.
- `myvirt/auth.py`: local users (scrypt), HttpOnly/Secure/SameSite=Strict session cookies, CSRF header check, login rate limiting.
- `web/`: dependency-free single-page app (no build step).

## Security notes

- The service runs as the unprivileged system user **myvirt** (member of the `libvirt` group), with systemd sandboxing. Note that libvirt access is still powerful – whoever can log in to MyVirt controls the VMs and can attach host devices – so expose port 8006 only to trusted networks, or put it behind a VPN.
- ISOs can only come from the ISO library or a storage pool; storage pools cannot be created on system folders.
- The noVNC download is verified against a pinned SHA-256 checksum.
- VNC servers listen only on `127.0.0.1`. The browser reaches them through the authenticated WebSocket proxy.
- After 10 failed logins from an IP within 5 minutes, that IP is temporarily blocked.

## Uninstall

```bash
sudo bash uninstall.sh          # removes the service and app; VMs and disks stay
sudo bash uninstall.sh --purge  # also deletes /etc/myvirt and /var/lib/myvirt (ISOs + disks!)
```
## Update
myvirt-new

sudo bash update.sh

cd ~ && rm -rf myvirt && mv myvirt-new myvirt # cleanup
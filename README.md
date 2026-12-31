# MyVirt

A small Proxmox-style virtualization manager. It installs on top of a normal
**Ubuntu Server** and gives you a web interface for KVM/QEMU virtual machines and
LXC containers – on one server or on several linked ones.

## Quick start

Log in to your Ubuntu server (22.04, 24.04 or 26.04), then:

**Install**

```bash
git clone https://github.com/c-andrejew/MyVirt.git
sudo bash MyVirt/install.sh
```

Answer the questions (Enter accepts the suggestions), then open `https://<server-ip>:8006`.

**Update** – in the browser under *Settings → Updates* (from version 2.1), or:

```bash
git -C MyVirt pull
sudo bash MyVirt/update.sh
```

Machines keep running. If there is no `MyVirt` folder from `git clone` yet, run the `git clone` line instead of the `git pull` line.

**Go back to the previous version**

```bash
sudo bash MyVirt/update.sh --rollback
```

If `git` is missing: `sudo apt install git`. Without git, or step by step from a Windows PC: see [INSTALLATION.md](INSTALLATION.md).

## Features

- **ISO library**: upload ISOs from the browser (streamed, multi-GB), or let the server download them from a URL.
- **Virtual machine or LXC container**: the *Create* dialog asks which one. Containers share the server's kernel, start in seconds and get a terminal in the browser.
- **VMs** with a wizard: Linux, Windows 10/Server, or Windows 11 (UEFI + Secure Boot + TPM 2.0); BIOS or UEFI; VirtIO/SATA/SCSI disks; NAT or bridged network.
- **Browser console** (noVNC) for the VM's desktop, including Ctrl+Alt+Del, special keys, "type text", fullscreen, auto-reconnect.
- **Passthrough**: whole **disks and SSDs** (NVMe, SATA, SAS, USB), **USB devices** (hot-plug, matched by vendor:product ID) and **PCI(e) devices** (with IOMMU group info).
- **Snapshots** of VMs (with their running state) and containers.
- **Backups** by schedule or by hand to a network drive (SMB), a connected drive or a folder; keeps as many days, weeks and months as you like; restores next to or in place of the original.
- **Virtual networks**: create, change and delete NAT, routed and isolated networks; port forwards, extra routes, fixed addresses, and an optional firewall per network and per machine.
- **Linked servers**: manage the machines of several MyVirt servers from one page with one login, move or copy machines between them, and let their networks talk to each other through the home network or WireGuard.
- **VPN per VM network** (WireGuard).
- **Manage resources**: vCPUs, RAM, add/resize/detach disks, CD/DVD change/eject, NICs, boot order, rename, clone, delete.
- **Storage**: libvirt directory pools, volumes, usage bars, host filesystems.
- **Dashboard**: host CPU/RAM/network/disk graphs (1h–30d history), VM list with live CPU/RAM, events log.
- **Uptime report**: status-page style availability bars for the host and each VM (24h / 7d / 30d).
- **Updates on request**: *Settings → Updates* looks for a new version on GitHub and installs it with one click. Never automatic.
- **Starts at boot**: the `myvirt` systemd service is enabled. VMs with *Start at boot* come back after a host reboot, and running VMs are shut down cleanly when the host shuts down.

All building blocks are free for commercial use. See [THIRD_PARTY_LICENSES.md](THIRD_PARTY_LICENSES.md).

## Requirements

- Ubuntu Server 22.04, 24.04 or 26.04 LTS, x86-64. The installer adapts to the version; older ones lack a few features:

  | | 22.04 | 24.04 | 26.04 |
  |---|---|---|---|
  | VMs, networks, firewall, VPN, backups, linked servers, physical disks | yes | yes | yes |
  | Containers (LXC) | no | yes | yes |
  | Snapshots of running VMs with UEFI firmware (shut down: always possible) | no | no | yes |

- CPU virtualization enabled in BIOS/UEFI (Intel VT-x / AMD-V)
- Internet access during installation (apt, PyPI, noVNC from GitHub, xterm.js from npmjs.org)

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
4. **Installation**: 10 steps with progress. Details go to `/var/log/myvirt-install.log`, and if a step fails, its last log lines are shown.

At the end it prints the URL to open, e.g. `https://192.168.1.20:8006`. Your browser will warn once about the self-signed certificate.

**Re-running** `install.sh` upgrades MyVirt in place and keeps VMs, disks, users and settings.
It asks for the port again and offers to reset a login's password.

**After upgrading Ubuntu** (e.g. 22.04 → 24.04), run `sudo bash update.sh` once from the MyVirt folder, even if MyVirt
itself is not newer: Ubuntu then has another Python version, and MyVirt's Python environment must be built again.

**Unattended install** (scripts, automation): `sudo bash install.sh --yes`. It uses the defaults,
or these environment variables: `MYVIRT_PORT`, `MYVIRT_ADMIN_USER`, `MYVIRT_ADMIN_PASSWORD`,
`MYVIRT_STORAGE_DIR`. Without a password, one is generated, printed and saved to
`/root/myvirt-initial-password.txt`.

## Using it

1. **ISO images** → upload an installer ISO, or *Download from URL*.
2. **Create** (top right) → *Virtual machine* → pick the OS type. Defaults are adjusted for it.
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

**Containers (LXC)**: **Create → Container** offers the official images of the LXC project (Ubuntu,
Debian, Alpine, Fedora, …). They run unprivileged through [Incus](https://linuxcontainers.org/incus/) and live
in the storage pool `myvirt`, one thin btrfs image below `/var/lib/incus`. CPU, memory and disk limits can be
changed while a container runs. They always apply, even though `lscpu` and `df` inside a container show the CPUs and
the storage of the whole server (`nproc` shows the real number). New containers with systemd (Ubuntu, Debian, Fedora, …) get *nesting*, because their
network may not start without it; they stay unprivileged. For others (e.g. Alpine) allow it to run Docker or Podman
inside. OpenSSH server, WireGuard, htop and nano can be installed while the container is created (log in the container:
`/var/log/myvirt-setup.log`). SSH accepts root with a key; *Allow root login with password* also allows the password
(`/etc/ssh/sshd_config.d/00-myvirt-root.conf`). Containers need the `incus` package of Ubuntu 24.04 or newer.

**Virtual networks**: **Network → Create network**. *NAT* machines share the server's address, *routed*
ones keep their own (your router then needs a route to that subnet), *isolated* ones only see each other.
Per network you choose whether machines may reach the internet, your home network, the services of the server
and other virtual networks. **Port forwards** make a service of a machine reachable at the server's address.
- MyVirt keeps the rules in its own nftables tables (`inet myvirt`, `bridge myvirt`) and restores them at boot
  (`myvirt-firewall.service`) and when another program removes them. It works next to ufw and Docker.
- The network `default` stays as libvirt made it until you change its settings; then MyVirt takes it over.
- The optional firewall of a machine works outside of it, on its network cards, also against machines in the same network.

**Physical disks**: *Hardware → Physical disk* gives a VM a whole NVMe, SATA, SAS or USB disk. Disks the server
uses itself (mounted, swap, LVM, RAID, ZFS, btrfs, backup target) are refused. This needs no IOMMU. An NVMe SSD can also be
passed as a PCIe device. Snapshots and backups do not include physical disks.

**Snapshots** live inside the machine's own disk: good before an update, no protection against a broken disk.
A running VM's memory is saved too. Running VMs with UEFI firmware need libvirt 10.10 or newer (Ubuntu 26.04);
on 22.04 and 24.04, shut such a VM down first.

**Backups**: first add a target under **Backups** (SMB share, drive with a file system, or folder), then a job:
which machines (or all, also future ones), when, and how many to keep. A backup stays as long as one rule wants it
(last backup of each of the last *n* days / weeks / months, the newest *n*, everything of the last *n* days);
the newest one and protected ones always stay. Running machines are backed up without stopping them.
- Every backup is a full one and complete in itself: a folder `MyVirt-Backups/<name>_<id>/<date>` with a manifest, the VM
  definition and compressed qcow2 disks that also work without MyVirt (containers: one tar file). Another MyVirt server can restore it after adding the same target.
- *Check after writing* reads everything again and compares it. Problems of the last run are shown on the dashboard.
- Passwords of SMB shares are stored in `/etc/myvirt/targets.json`, readable for root only.

**Linked servers**: on one server open **Linked servers → Link a server**, enter the other one's address, compare the
certificate fingerprint and log in there once. After that the servers recognise each other by a random key; the
password is not stored, and *Remove link* revokes the key at once.
- **Managed through**: which address (home network or a WireGuard connection) is used for managing and moving machines.
- **Machines on both servers**: whether the virtual networks can talk to each other: not at all, through the home network, or
  through a WireGuard tunnel between the two servers (UDP port 51821). Only networks marked *Reachable from linked
  servers* take part, and nothing else changes its route. The networks need different subnets.
- **Move or copy** (menu ⋯ of a machine): the data goes directly from server to server, encrypted. A running machine is shut down
  for a move and started again on the other server; the original is deleted only after the other server confirmed
  that everything arrived. Snapshots, physical disks and passed-through devices are not transferred.
- All linked servers should run the same MyVirt version (2.0 or newer). Different Ubuntu versions are fine, with two
  limits: containers need Ubuntu 24.04 or newer, and a VM with a TPM (Windows 11) that ran on a newer Ubuntu usually cannot
  move to an older one, because the older TPM software cannot read its data. MyVirt checks both before it touches the machine.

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
| Update to a newer version | *Settings → Updates*, or copy the new folder to the server, then `sudo bash update.sh` (see INSTALLATION.md) |
| Go back to the previous version | `sudo bash update.sh --rollback` (after an update from the web page: in `/var/lib/myvirt-update/MyVirt`) |
| Log of an update from the web page | `journalctl -u myvirt-update`, details in `/var/log/myvirt-install.log` |
| Service status / restart | `systemctl status myvirt` / `sudo systemctl restart myvirt` |
| Log of the root agent (networks, backups, transfers) | `journalctl -u 'myvirt-agent@*'` |
| Network helper log | `journalctl -u myvirt-netcfg` (WireGuard itself: `journalctl -u wg-quick@wg0`) |
| Logs | `journalctl -u myvirt -f` |
| Reset a password / add a user | `sudo myvirt-admin set-password <user>` |
| List / delete users | `sudo myvirt-admin list-users` / `sudo myvirt-admin delete-user <user>` |
| Configuration (port, paths, retention) | `/etc/myvirt/myvirt.env` (don't change the ISO/image paths after installing – the dashboard reports a mismatch) |
| Own TLS certificate | replace `/etc/myvirt/tls/cert.pem` and `key.pem`, then restart |
| VMs from the shell | `virsh list --all` (MyVirt uses plain libvirt, so the two coexist) |
| Containers from the shell | `sudo incus list`, `sudo incus exec <name> -- bash` |

### Paths

| Path | Content |
|---|---|
| `/opt/myvirt/app` | application code |
| `/opt/myvirt/venv` | Python virtual environment |
| `/opt/myvirt/novnc`, `/opt/myvirt/xterm` | noVNC (VM console), xterm.js (container terminal) |
| `/etc/myvirt/` | config, TLS certificate, backup targets with their passwords (`targets.json`, root only) |
| `/var/lib/myvirt/isos` | ISO library (libvirt pool `myvirt-isos`) |
| `/var/lib/myvirt/images` | VM disks (libvirt pool `myvirt-images`) |
| `/var/lib/myvirt/myvirt.db` | users, sessions, metrics history, event log (SQLite), owned by user `myvirt` |
| `/var/lib/myvirt/netcfg` | bridge / WireGuard requests from the web service to the root network helper |
| `/etc/wireguard` | WireGuard connections for VM networks (`<name>.conf`, root only) |
| `/var/lib/myvirt-netcfg` | network helper status, netplan backups, state of networks, firewall and server tunnel (root) |
| `/var/lib/incus` | LXC containers (storage pool `myvirt`) |
| `/var/lib/myvirt-backups` | program + database backups made by `update.sh` (last 5) |
| `/var/lib/myvirt-update` | files of the last update from the web page |

## Architecture

```
Browser ──HTTPS :8006──► uvicorn + FastAPI (python -m myvirt, systemd: myvirt.service, user myvirt)
   │                         │  REST API  /api/...
   │  WebSocket /api/vms/<id>/vnc ──► 127.0.0.1:59xx (QEMU VNC, never exposed)
   │  WebSocket /api/containers/<id>/terminal ──► shell in the container
   │                         ├──► libvirt (qemu:///system) ──► QEMU/KVM processes
   │                         ├──► Incus (local socket) ──► LXC containers
   │                         ├──► root agent (/run/myvirt/agent.sock): firewall, networks, backups, transfers
   │                         └──► linked MyVirt servers (HTTPS, pinned certificate + key)
   └── static UI (web/), noVNC (/novnc), xterm.js (/xterm)
```

- `myvirt/vms.py`: VM lifecycle, hardware, passthrough, clone. `myvirt/xmlgen.py` builds the libvirt domain XML (q35, host-passthrough CPU, guest agent channel, VirtIO RNG, balloon, spare PCIe ports for hot-plug).
- `myvirt/metrics.py`: background sampler (every 10 s) → SQLite; history and uptime queries.
- `myvirt/containers.py`: LXC containers through the Incus API. `myvirt/snapshots.py`: snapshots of VMs.
- `myvirt/network.py`: virtual networks, forwards, firewall. `myvirt/backups.py`: targets, jobs, schedule, restore.
- `myvirt/nodes.py`: linked servers and the proxy to them. `myvirt/transfer.py`: moving and copying machines.
- `helpers/myvirt-agent.py` + `agent_*.py`: the root agent. systemd starts one process per request; it accepts a fixed list of operations and checks every value again.
- `myvirt/updates.py`, `helpers/release.py`, `helpers/agent_update.py`: look for a new version on GitHub (branch `main`; the version number in `myvirt/__init__.py` counts) and install it with `update.sh`.
- `myvirt/console.py`: authenticated WebSocket ⇄ VNC bridge.
- `myvirt/auth.py`: local users (scrypt), HttpOnly/Secure/SameSite=Strict session cookies, CSRF header check, login rate limiting.
- `web/`: dependency-free single-page app (no build step).

## Security notes

- The service runs as the unprivileged system user **myvirt** (member of the groups `libvirt` and `incus-admin`), with systemd sandboxing. Note that access to libvirt and Incus is still powerful – whoever can log in to MyVirt controls the VMs and can attach host devices – so expose port 8006 only to trusted networks, or put it behind a VPN.
- ISOs can only come from the ISO library or a storage pool; storage pools cannot be created on system folders.
- Updates from the web page come only from the `main` branch of github.com/c-andrejew/MyVirt over HTTPS and only if its version is newer; the root agent checks that itself. Whoever can change that branch can therefore change the program on servers whose administrator clicks *Install*, so protect the GitHub account with two-factor login. Linked servers cannot start updates.
- The noVNC and xterm.js downloads are verified against pinned SHA-256 checksums.
- Whoever can log in to one of two linked servers can also manage the other one (unless you linked them one way only). A linked server cannot change logins or links of the other one, and cannot redirect networks that exist there.
- VNC servers listen only on `127.0.0.1`. The browser reaches them through the authenticated WebSocket proxy.
- After 10 failed logins from an IP within 5 minutes, that IP is temporarily blocked.

## Uninstall

```bash
sudo bash uninstall.sh          # removes the service and app; VMs, containers and disks stay
sudo bash uninstall.sh --purge  # also deletes /etc/myvirt and /var/lib/myvirt (ISOs + disks!), asks about containers
```

Without `--purge`, users, settings and networks are kept: installing MyVirt again finds them. Drives and shares mounted below these folders are never deleted.

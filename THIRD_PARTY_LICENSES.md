# Third-party software used by MyVirt

Every component MyVirt builds on is open source and may be used commercially
free of charge. None requires a paid subscription or a per-node/per-CPU license.

| Component | Used for | License | Commercial use | Notes |
|---|---|---|---|---|
| Ubuntu Server | host OS | various OSS (mostly GPL) | yes, free | |
| QEMU / KVM | the hypervisor | GPL-2.0 | yes, free | Run as a separate program; MyVirt does not link to it. |
| libvirt | VM/storage/network management daemon | LGPL-2.1+ | yes, free | Used via its public API. |
| libvirt-python (`python3-libvirt`) | Python bindings for libvirt | LGPL-2.1+ | yes, free | Imported dynamically (no static linking). |
| OVMF / EDK II | UEFI firmware for VMs | BSD-2-Clause-Patent | yes, free | |
| swtpm | emulated TPM 2.0 (Windows 11) | BSD-3-Clause | yes, free | |
| dnsmasq | DHCP/DNS for the virtual networks (started by libvirt) | GPL-2.0/3.0 | yes, free | Separate program. |
| netplan (`netplan.io`) | host network configuration (bridges) | GPL-3.0 | yes, free | Run as a separate program by the network helper; not linked. |
| iproute2 | `ip` command (network helper) | GPL-2.0 | yes, free | Separate program. |
| WireGuard (kernel module) + wireguard-tools (`wg`, `wg-quick`) | VPN connections for VM networks | GPL-2.0 | yes, free | The module ships with the Ubuntu kernel; the tools run as separate programs; not linked. |
| nftables (`nft`) | firewall, port forwards and routing of the virtual networks | GPL-2.0 | yes, free | Separate program; not linked. |
| Incus | LXC containers | Apache-2.0 | yes, free | Separate service, used through its local API. |
| LXC / liblxc, LXCFS (installed with Incus) | container runtime | LGPL-2.1+ / Apache-2.0 | yes, free | Used by Incus. |
| Container images (images.linuxcontainers.org) | operating systems for containers | various OSS, depending on the distribution | yes, free | Downloaded only when you create a container. |
| btrfs-progs | storage of the containers | GPL-2.0 | yes, free | Separate program. |
| cifs-utils | connecting SMB shares for backups | GPL-3.0 | yes, free | Separate program. |
| Python 3 | runtime | PSF License | yes, free | |
| PyYAML (`python3-yaml`) | reading/writing netplan files in the network helper | MIT | yes, free | |
| FastAPI | web API framework | MIT | yes, free | |
| Starlette | ASGI toolkit (FastAPI dependency) | BSD-3-Clause | yes, free | |
| Pydantic | data validation (FastAPI dependency) | MIT | yes, free | |
| Uvicorn | ASGI web server | BSD-3-Clause | yes, free | |
| websockets | WebSocket protocol for console, terminal and linked servers | BSD-3-Clause | yes, free | |
| h11 | HTTP connections to linked servers | MIT | yes, free | |
| psutil | host metrics | BSD-3-Clause | yes, free | |
| noVNC | in-browser VNC console | MPL-2.0 | yes, free | If you **modify noVNC's own files** and distribute them, publish those file changes (file-level copyleft). Using it unmodified, as MyVirt does, has no extra obligations beyond keeping its license file. |
| pako (bundled in noVNC) | zlib decompression | MIT | yes, free | |
| xterm.js + addon-fit | in-browser terminal for containers | MIT | yes, free | Used unmodified. |

The web UI (HTML/CSS/JS, including icons and charts) is written from scratch
for MyVirt. Apart from noVNC (VM console) and xterm.js (container terminal) it uses no
third-party frontend libraries.

## What the GPL/LGPL parts mean for you

- **Using** GPL/LGPL software (running QEMU, libvirt, Ubuntu) in a business,
  including selling services on top of it, is allowed and free.
- Obligations only apply if you **distribute modified versions** of those
  components themselves. MyVirt uses them unmodified, through their normal
  interfaces (separate processes, a dynamically loaded library API). MyVirt's
  own code may therefore be licensed however you choose, including proprietary.

This is a summary, not legal advice.

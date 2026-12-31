# Installing MyVirt – step by step

## What you need

- **A server computer** with **Ubuntu Server 22.04, 24.04 or 26.04** installed and connected to your network.
  For a new server take 26.04; older versions lack a few features, for example containers on 22.04 (list in README.md).
  If it isn't installed yet: download it from ubuntu.com/download/server, put it on a USB
  stick (for example with *balenaEtcher*) and install it. During setup, tick **"Install OpenSSH server"**.
- **Virtualization switched on** in the server's BIOS. It is often called *Intel VT-x*,
  *AMD-V* or *SVM*. It is usually on already.
- **A second computer** (Windows works) on the same network, with a web browser.
- The **myvirt** folder on that computer.

## 1. Find the server's address

On the server, log in and type:

```
hostname -I
```

Write down the first number, for example `192.168.1.20`.

## 2. Copy MyVirt to the server

On your Windows computer, open **PowerShell** (Start menu → type "PowerShell").
Type this, replacing the folder, your Ubuntu user name and the address:

```
scp -r E:\myvirt yourname@192.168.1.20:
```

Answer `yes` if asked, then enter your Ubuntu password.
**While you type a password, nothing appears on screen. That is normal.**

## 3. Connect to the server

Still in PowerShell:

```
ssh yourname@192.168.1.20
```

You can also type the next commands directly on the server's own keyboard instead.

## 4. Start the installer

```
cd myvirt
sudo bash install.sh
```

Enter your Ubuntu password again.

## 5. Answer the questions

- **Press Enter** to accept a suggestion shown in [brackets]. The suggestions are fine for most people.
- When asked for a **password**, choose one for the web interface (at least 8 characters) and type it twice.
- At the summary, press **Enter** to start.

The installation takes about **5–10 minutes**. At the end you see a green **"Done"**
and the address to open.

## 6. Open MyVirt in your browser

Type the address shown at the end into your browser, for example `https://192.168.1.20:8006`.

The browser warns that the connection is "not private". This happens only because the
certificate was made by your own server. Click **Advanced → Continue/Proceed**.

Log in with user **admin** and your password.

## 7. Create your first virtual machine

1. Click **ISO images → Upload** and choose an installer file (.iso), for example Ubuntu or Windows.
2. Click **Create** (top right), choose **Virtual machine** and follow the steps.
3. The VM's screen opens in your browser. Install the operating system as usual.

For small Linux services you can choose **Container (LXC)** instead: no installer file is needed, it starts in
seconds, and its terminal opens in the browser. In the step *Image* you can tick OpenSSH server, WireGuard, htop and nano to
have them installed right away. To log in by SSH with the root password, also tick **Allow root login with password**.

MyVirt starts automatically whenever the server is switched on.

## 8. Optional: give VMs an address on your own network (bridge)

Normally VMs sit behind the server in a private network: they reach the internet, but other
computers on your network cannot reach them. With a **bridge**, each VM is a normal device on
your network and gets its own address from your router.

1. Click **Network** in the left menu.
2. Under **Host bridges**, click **Create bridge…**.
3. Choose the network card that is plugged into your network (usually the one marked
   *"carries this server's connection"*) and keep the name **br0**. Click **Next**.
4. Read the summary and click **Create bridge**. Keep the page open.

The server's connection drops for a few seconds while it switches over. MyVirt then checks
that your browser can still reach it. **If it can't – for example because your router handed
the server a new address – the old settings come back automatically after 2 minutes.**
Nothing is lost; you can try again.

Tip: to be safe, first give the server a fixed address in your router ("DHCP reservation").
The dialog shows the MAC address to use.

Afterwards, choose **Host bridge: br0** as the network when you create a VM (or add a network
card on the VM's **Hardware** tab). To undo it, click **Remove** next to the bridge; this
restores the original network settings.

The automatic setup refuses when it cannot do it safely (Wi-Fi, NetworkManager instead of
netplan, VLANs, unusual netplan files). The Network page then explains how to do it by hand.

## 9. Optional: put VMs behind a VPN (WireGuard)

You choose for each VM whether it goes through a VPN – for example a VPN provider, or your
office/router VPN. The server itself and MyVirt are not affected.

1. Get a WireGuard configuration file (ends in **.conf**) from your VPN provider or VPN server.
2. In MyVirt, click **Network**, then under **VPN for VMs (WireGuard)** click **Add VPN…**.
3. Choose the .conf file (or paste its text), give it a name (e.g. `office`), click **Next**,
   check the summary, then **Save and connect**. This creates the VM network **vpn-office**.
4. Put a VM behind the VPN: when creating it, choose **VPN – through WireGuard connection
   "office"** as its network – or for an existing VM: **Hardware → network card** and pick that
   network.

The status shows **connected** once the VPN server answers. If the VPN sends all traffic through
the tunnel, those VMs have **no internet while the VPN is disconnected** – they never use your
normal connection by mistake.

If MyVirt says that PostUp or PreDown lines are not allowed, delete those lines from the file
and try again.

## 10. Optional, but recommended: automatic backups

1. Click **Backups**, then **Add backup target**. Choose where backups go:
   - **Network drive (SMB)**: a share of your NAS or Windows computer, e.g. `//192.168.1.5/backups`, with its user name and password.
   - **Connected drive**: a USB or built-in drive that already has a file system. Nothing on it is deleted.
2. Click **Create job**. The suggestion backs up all machines every night at 02:00 and keeps the last
   7 days and 4 weeks. Change it as you like and click **Create**.
3. Click **Run now** once, and look at **Stored backups** to see that it works.

To get a machine back, click **Restore…** next to a backup. "As a new machine" leaves the present one untouched.

**Snapshots** (on each machine's page) are something else: a quick way back before an update. They are
stored on the same disk, so they do not replace backups.

## 11. Optional: several servers in one interface

1. Install MyVirt 2.0 or newer on every server.
2. On one of them, click **Linked servers → Link a server** and enter the other server's address.
3. Compare the fingerprint with the one shown under **Linked servers** on the other server, then log in there once.

From now on, the left menu shows the machines of all servers. In a machine's menu **⋯** you find
**Move or copy to a server…**. If the machines on both servers should reach each other, click **Change** next to
*Machines on both servers* – through your home network or through an encrypted WireGuard tunnel.

## Updating MyVirt to a newer version

Your VMs keep running during the update; only the web page restarts for a few seconds.
VMs, disks, ISO images, users, passwords and settings are kept.

**In the browser (from version 2.1):** open **Settings**, click **Check for updates** and, if there is a new version,
**Install**. The page reloads by itself at the end. If the update fails, the old version comes back by itself.
MyVirt never updates on its own. With several linked servers, do this on each server's own page.

**By hand** (from older versions, or without internet access):

1. **Copy the new myvirt folder to the server** (from Windows PowerShell, as in step 2).
   Copy it to a new name, so the old copy is not mixed with the new one:

   ```
   scp -r E:\myvirt yourname@192.168.1.20:myvirt-new
   ```

   The name does not matter, but `-r` does (it copies the subfolders). If files are missing, `update.sh` lists them
   and changes nothing.

2. **Connect to the server** and start the update:

   ```
   ssh yourname@192.168.1.20
   cd myvirt-new
   sudo bash update.sh
   ```

   It shows the installed and the new version and asks once – press **Enter**.

3. When it says **"MyVirt updated"**, reload the MyVirt page in your browser (**Ctrl+F5**).

4. Clean up: `cd ~ && rm -rf myvirt && mv myvirt-new myvirt`

**If the new version has a problem**, go back to the previous one:

```
sudo bash update.sh --rollback
```

After an update from the browser, first type `cd /var/lib/myvirt-update/MyVirt`.

Going back from 2.0 to 1.x keeps all VMs and virtual networks. Port forwards, firewall rules, containers, backup jobs and
links to other servers are not known to 1.x and rest until you update again.

Before every update, `update.sh` saves the program files and the database to
`/var/lib/myvirt-backups` (the last 5 are kept). The full log is in
`/var/log/myvirt-install.log`.

## If something goes wrong

| Problem | Solution |
|---|---|
| Forgot the password | On the server: `sudo myvirt-admin set-password admin` |
| Page does not open | Check that the server is on and on the same network, and that the address starts with **https://** |
| Page does not open after upgrading Ubuntu to a newer version | Copy the current myvirt folder to the server and run `sudo bash update.sh` once (see *Updating MyVirt*). Your VMs are not affected |
| A container has no IP address | Wait a few seconds after the start. If it still has none: **Resources → Edit**, tick **Allow nesting**, then restart the container (new containers get this by themselves since 2.0.3) |
| Installer warns about virtualization | Switch on VT-x / AMD-V / SVM in the server's BIOS and run the installer again |
| Any other error | The installer shows what failed. Send the file `/var/log/myvirt-install.log` to your IT contact |
| Server unreachable after creating a bridge | Wait 2 minutes – the old network settings come back by themselves. Then open MyVirt at the old address |
| Update broke something | `sudo bash update.sh --rollback` |
| "update.sh: $'\r': command not found" | The files got Windows line endings. Run `sed -i 's/\r$//' update.sh` once, then `sudo bash update.sh` (it fixes the other files itself) |

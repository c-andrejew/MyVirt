# Installing MyVirt – step by step

## What you need

- **A server computer** with **Ubuntu Server 24.04** installed and connected to your network.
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
2. Click **Create VM** (top right) and follow the steps.
3. The VM's screen opens in your browser. Install the operating system as usual.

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

## Updating MyVirt to a newer version

Your VMs keep running during the update; only the web page restarts for a few seconds.
VMs, disks, ISO images, users, passwords and settings are kept.

1. **Copy the new myvirt folder to the server** (from Windows PowerShell, as in step 2).
   Copy it to a new name, so the old copy is not mixed with the new one:

   ```
   scp -r E:\myvirt yourname@192.168.1.20:myvirt-new
   ```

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

Before every update, `update.sh` saves the program files and the database to
`/var/lib/myvirt-backups` (the last 5 are kept). The full log is in
`/var/log/myvirt-install.log`.

## If something goes wrong

| Problem | Solution |
|---|---|
| Forgot the password | On the server: `sudo myvirt-admin set-password admin` |
| Page does not open | Check that the server is on and on the same network, and that the address starts with **https://** |
| Installer warns about virtualization | Switch on VT-x / AMD-V / SVM in the server's BIOS and run the installer again |
| Any other error | The installer shows what failed. Send the file `/var/log/myvirt-install.log` to your IT contact |
| Server unreachable after creating a bridge | Wait 2 minutes – the old network settings come back by themselves. Then open MyVirt at the old address |
| Update broke something | `sudo bash update.sh --rollback` |
| "update.sh: $'\r': command not found" | The files got Windows line endings. Run `sed -i 's/\r$//' update.sh` once, then `sudo bash update.sh` (it fixes the other files itself) |

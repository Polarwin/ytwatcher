# Lexar recovery on 192.168.0.103

This systemd service handles the Lexar SL260 USB disk being replugged while
Samba, NFS, or a terminal still holds the old mount at `/media/Lexar`.
It targets only ext4 UUID `743c3e41-781e-47db-b408-81a5a041d4a6`.

Copy `lexar_recovery.py` to `.103`, then install there:

```sh
sudo python3 /home/justin/lexar-recovery/lexar_recovery.py install
```

Installation copies the worker into `/usr/local/lib/lexar-recovery/`, creates
root systemd units, and enables `lexar-recover.timer`. The timer checks every
30 seconds and starts after boot. It leaves healthy mounted filesystems alone
and restores Samba/NFS if either stopped. The existing fstab and share settings
are preserved.

When a connected Lexar disk has a missing, stale, or unreadable mount, recovery:

1. Verifies the connected drive UUID, filesystem, and exact mount point.
2. Closes only the `Lexar` Samba share and stops NFS. This host has only that
   NFS export; if other NFS exports are active, it refuses to interrupt them.
3. Uses `fuser -mM` to identify processes holding that filesystem, including
   a tmux shell whose current directory is on Lexar. Sends TERM, waits four
   seconds, then sends KILL to remaining holders and waits two more seconds.
4. Unmounts the old filesystem. Lazy detach is allowed only if its old block
   device no longer exists and differs from the currently connected device.
5. Restricts the unmounted directory to root, preventing writes into the
   underlying system disk, then mounts Lexar by UUID and checks readability.
6. Restores Samba, NFS, and the exports.

**Processes using a broken Lexar mount can be terminated and lose unsaved work.**
Other terminals, tmux panes, SSH connections, and services that do not hold
this filesystem are not selected for termination. Recovery never formats the
disk or runs filesystem repairs. A failure is logged and further recovery
attempts back off for five minutes. It cannot repair a failing cable or disk.
No recovery runs while the disk is physically absent.

Manual recovery and logs:

```sh
sudo systemctl start lexar-recover.service
systemctl status lexar-recover.timer lexar-recover.service
journalctl -u lexar-recover.service --since today
```

NFS clients may need to remount after a USB disconnect. A server recovery cannot
replace stale file handles already held by a client.

Disable automatic recovery:

```sh
sudo systemctl disable --now lexar-recover.timer
```

The earlier `/home/justin/recover-lexar.sh` is a manual recovery script that
stops on busy mounts. Use the systemd service for termination and automatic
recovery instead.

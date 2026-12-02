#!/usr/bin/env python3
"""Recover only the Lexar USB filesystem on the .103 file server.

sudo python3 lexar_recovery.py install
sudo systemctl start lexar-recover.service
"""
import fcntl
import json
import logging
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import time

UUID = '743c3e41-781e-47db-b408-81a5a041d4a6'
TARGET = '/media/Lexar'
INSTALLED = Path('/usr/local/lib/lexar-recovery/recover.py')
STATE = Path('/run/lexar-recovery')
log = logging.getLogger('lexar-recovery')


def command(*args, timeout=12, check=True, quiet=False):
    process = subprocess.Popen(args, text=True, stdout=(subprocess.DEVNULL if quiet else subprocess.PIPE),
                               stderr=subprocess.PIPE, start_new_session=True)
    try:
        out, err = process.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        os.killpg(process.pid, signal.SIGKILL)
        try:
            process.communicate(timeout=1)
        except subprocess.TimeoutExpired:
            pass  # A disconnected device can leave an uninterruptible kernel wait.
        raise RuntimeError(f'{args[0]} timed out')
    if check and process.returncode:
        raise RuntimeError(f'{args[0]} failed: {err.strip()}')
    return process.returncode, out or '', err or ''


def active(unit):
    return command('systemctl', 'is-active', '--quiet', unit, check=False)[0] == 0


def mounted():
    code, out, _ = command('findmnt', '-rn', '-M', TARGET, '-o', 'SOURCE,MAJ:MIN,FSTYPE', check=False)
    if code == 1:
        return None
    if code or len(out.split()) != 3:
        raise RuntimeError('Cannot identify the exact Lexar mount')
    source, devno, kind = out.split()
    if kind != 'ext4' or not source.startswith('/dev/'):
        raise RuntimeError('Unexpected filesystem/source at Lexar; refusing recovery')
    root = os.stat('/').st_dev
    if devno == f'{os.major(root)}:{os.minor(root)}':
        raise RuntimeError('Refusing to operate on the root filesystem')
    return source, devno


def readable():
    try:
        return command('ls', '-A', '--', TARGET, timeout=4, quiet=True, check=False)[0] == 0
    except RuntimeError:
        return False


def token(pid):
    try:
        return Path(f'/proc/{pid}/stat').read_text().rsplit(')', 1)[1].split()[19]
    except (OSError, IndexError):
        return None


def holders(expected):
    if mounted() != expected:
        raise RuntimeError('Mount changed during recovery; refusing to kill processes')
    # -M requires an actual mount point, preventing a typo from matching /.
    code, out, err = command('fuser', '-mM', TARGET, check=False)
    if code not in (0, 1):
        raise RuntimeError(f'Cannot identify mount holders: {err.strip()}')
    pids = {int(value) for value in out.split() if value.isdigit()}
    if 1 in pids or os.getpid() in pids:
        raise RuntimeError('Protected process holds this filesystem; refusing to kill')
    return {pid: token(pid) for pid in pids}


def release_holders(expected):
    for sig, delay in ((signal.SIGTERM, 4), (signal.SIGKILL, 2)):
        processes = holders(expected)
        if not processes:
            return
        log.warning('Sending %s to Lexar holders: %s', sig.name, sorted(processes))
        for pid, original in processes.items():
            if original is not None and token(pid) == original:
                try:
                    os.kill(pid, sig)
                except ProcessLookupError:
                    pass
        time.sleep(delay)


def recover():
    os.chdir('/')
    device_link = Path('/dev/disk/by-uuid') / UUID
    if not device_link.exists():
        return  # Do not stop services or kill users while the disk is unplugged.
    device = device_link.resolve()
    if command('blkid', '-s', 'UUID', '-o', 'value', str(device))[1].strip() != UUID:
        raise RuntimeError('Connected drive UUID does not match Lexar')
    if command('blkid', '-s', 'TYPE', '-o', 'value', str(device))[1].strip() != 'ext4':
        raise RuntimeError('Connected Lexar filesystem is not ext4')
    stat = device.stat()
    devno = f'{os.major(stat.st_rdev)}:{os.minor(stat.st_rdev)}'
    mount = mounted()
    if mount and mount[1] == devno and readable():
        # NFS may have stopped as a dependency of the disconnected mount.
        for unit in ('smbd.service', 'nfs-server.service'):
            if not active(unit):
                log.info('Restoring %s for the healthy Lexar mount', unit)
                command('systemctl', 'start', unit, timeout=25)
        (STATE / 'failed.json').unlink(missing_ok=True)
        return

    # Avoid repeated kills/mount attempts against an unstable USB connection.
    failure_file = STATE / 'failed.json'
    try:
        previous = json.loads(failure_file.read_text())
    except (OSError, ValueError):
        previous = {}
    if time.time() - previous.get('time', 0) < 300:
        return
    log.warning('Recovering Lexar: mounted=%s, connected=%s (%s)', mount, device, devno)
    try:
        if mount:
            old_source = Path(mount[0])
            if old_source.exists() and mount[1] != devno:
                old_uuid = command('blkid', '-s', 'UUID', '-o', 'value', str(old_source), check=False)[1].strip()
                if old_uuid and old_uuid != UUID:
                    raise RuntimeError('Old source now identifies another disk; inspect manually')
            # This host exports only Lexar. Refuse to stop unrelated NFS exports.
            exports = Path('/var/lib/nfs/etab')
            if exports.exists() and any(line.split()[0] != TARGET for line in exports.read_text().splitlines() if line.strip()):
                raise RuntimeError('Other NFS exports are active; refusing to interrupt them')
            command('smbcontrol', 'smbd', 'close-share', 'Lexar', check=False)
            if active('nfs-server.service'):
                command('systemctl', 'stop', 'nfs-server.service', timeout=25)
            # Only processes with cwd, root, mapped files or fds on this mount.
            release_holders(mount)
            if mounted() != mount:
                raise RuntimeError('Mount changed during recovery; refusing to unmount')
            code, _, err = command('umount', '--', TARGET, timeout=10, check=False)
            if code:
                # Lazy detach is reserved for an old, disconnected block device.
                major, minor = mount[1].split(':')
                if mount[1] == devno or Path(f'/sys/dev/block/{major}:{minor}').exists():
                    raise RuntimeError(f'Unmount failed on a connected device: {err.strip()}')
                log.warning('Detaching dead Lexar mount after terminating its holders')
                command('umount', '-l', '--', TARGET)
        if mounted():
            raise RuntimeError('Old mount still present; refusing to mount over it')
        # Prevent SMB clients from writing into the underlying system disk.
        Path(TARGET).mkdir(exist_ok=True)
        os.chown(TARGET, 0, 0)
        os.chmod(TARGET, 0o700)
        command('mount', '-t', 'ext4', '-o', 'defaults', f'UUID={UUID}', TARGET, timeout=25)
        new_mount = mounted()
        if not new_mount or new_mount[1] != devno or not readable():
            raise RuntimeError('Remounted Lexar is not readable; no filesystem repair attempted')
        command('systemctl', 'reset-failed', 'media-Lexar.mount', check=False)
        command('systemctl', 'start', 'smbd.service', 'nfs-server.service', timeout=25)
        command('exportfs', '-ra')
        failure_file.unlink(missing_ok=True)
        log.info('Lexar recovered at %s; Samba and NFS restored', TARGET)
    except Exception:
        failure_file.write_text(json.dumps({'time': time.time()}))
        raise


def install():
    if not (Path('/dev/disk/by-uuid') / UUID).exists():
        raise RuntimeError('Connect the expected Lexar disk before installation')
    fstab = Path('/etc/fstab').read_text()
    if not re.search(r'^UUID=' + UUID + r'\s+/media/Lexar\s+ext4\s', fstab, re.M):
        raise RuntimeError('Expected UUID-based Lexar fstab entry was not found')
    for name in ('fuser', 'smbcontrol', 'exportfs', 'findmnt', 'blkid'):
        if not shutil.which(name):
            raise RuntimeError(f'Missing command: {name}')
    units = Path('/etc/systemd/system')
    if (units / 'lexar-recover.service').exists():
        command('systemctl', 'stop', 'lexar-recover.timer')
        if active('lexar-recover.service'):
            raise RuntimeError('Recovery is currently running; wait before updating')
    INSTALLED.parent.mkdir(parents=True, mode=0o755, exist_ok=True)
    os.chown(INSTALLED.parent, 0, 0)
    INSTALLED.parent.chmod(0o755)
    if Path(__file__).resolve() != INSTALLED:
        shutil.copyfile(__file__, INSTALLED)
    os.chown(INSTALLED, 0, 0)
    INSTALLED.chmod(0o644)
    contents = {
        'lexar-recover.service': f'''[Unit]
Description=Recover Lexar USB share and terminate stale mount holders
After=network.target
ConditionPathExists=/dev/disk/by-uuid/{UUID}
[Service]
Type=oneshot
WorkingDirectory=/
ExecStart=/usr/bin/python3 {INSTALLED} recover
TimeoutStartSec=120
RuntimeDirectory=lexar-recovery
RuntimeDirectoryPreserve=yes
UMask=0077
''',
        'lexar-recover.timer': '''[Unit]
Description=Check Lexar USB share every 30 seconds
[Timer]
OnBootSec=45s
OnUnitInactiveSec=30s
AccuracySec=3s
Unit=lexar-recover.service
[Install]
WantedBy=timers.target
'''}
    backup = Path('/var/backups') / ('lexar-recovery-' + str(time.time_ns()))
    backup.mkdir(mode=0o700)
    for name, text in contents.items():
        path = units / name
        if path.exists():
            shutil.copy2(path, backup / name)
        path.write_text(text)
        path.chmod(0o644)
    command('systemd-analyze', 'verify', str(units / 'lexar-recover.service'), str(units / 'lexar-recover.timer'))
    command('systemctl', 'daemon-reload')
    command('systemctl', 'enable', '--now', 'lexar-recover.timer')
    command('systemctl', 'start', 'lexar-recover.service', timeout=125)
    print('Installed. Lexar recovery runs every 30 seconds and after boot.')
    print('Manual recovery: sudo systemctl start lexar-recover.service')
    print('Logs: journalctl -u lexar-recover.service')
    print('Disable: sudo systemctl disable --now lexar-recover.timer')


def main():
    if os.geteuid() != 0:
        raise SystemExit('Administrator access required; run with sudo.')
    logging.basicConfig(level=logging.INFO, format='%(levelname)s %(message)s')
    action = sys.argv[1:] or ['recover']
    if action == ['install']:
        install()
    elif action == ['recover']:
        STATE.mkdir(mode=0o700, exist_ok=True)
        with (STATE / 'lock').open('w') as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return
            recover()
    else:
        raise SystemExit('Usage: lexar_recovery.py [install|recover]')


if __name__ == '__main__':
    try:
        main()
    except Exception as error:
        log.error('%s', error)
        sys.exit(1)

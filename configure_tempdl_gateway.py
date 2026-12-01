#!/usr/bin/env python3
"""Reuse the existing web10081 FRP tunnel until a fixed local expiry.

Run with sudo and the project's virtualenv Python. Does not change FRP,
the main nginx configuration, or the home ytwatcher service.
"""
import datetime as dt
import getpass
import os
from pathlib import Path
import pwd
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from zoneinfo import ZoneInfo

import bcrypt


PROJECT = Path(__file__).resolve().parent
CONFIG = Path('/etc/ytwatcher-temp-gateway')
EXPIRY = dt.datetime(2026, 12, 7, tzinfo=ZoneInfo('Europe/Madrid'))
PUBLIC_IP = '39.100.154.38'
APP = 'yt-temp-downloader.service'
GATEWAY = 'yt-temp-gateway.service'
TIMER = 'yt-temp-gateway-expire.timer'


def run(*args, **kwargs):
    return subprocess.run(args, check=True, **kwargs)


def write(path, text, mode=0o644):
    path.write_text(text)
    path.chmod(mode)


def copy_home_certificate():
    """Use the LAN certificate only when it covers the public gateway IP."""
    cert = PROJECT / '192.168.0.9+tailscale.pem'
    key = PROJECT / '192.168.0.9+tailscale-key.pem'
    san = subprocess.check_output(['openssl', 'x509', '-in', str(cert),
                                   '-noout', '-ext', 'subjectAltName'], text=True)
    names = {name.strip() for line in san.splitlines()[1:] for name in line.split(',')}
    if f'IP Address:{PUBLIC_IP}' not in names:
        raise RuntimeError(f'Home certificate must include IP address {PUBLIC_IP}.')
    public = subprocess.check_output(['openssl', 'x509', '-in', str(cert), '-pubkey', '-noout'])
    private_public = subprocess.check_output(['openssl', 'pkey', '-in', str(key), '-pubout'])
    if public != private_public:
        raise RuntimeError('Home certificate and private key do not match.')
    shutil.copyfile(cert, CONFIG / 'server.crt')
    shutil.copyfile(key, CONFIG / 'server.key')
    (CONFIG / 'server.crt').chmod(0o644)
    (CONFIG / 'server.key').chmod(0o600)


def refresh_certificate():
    if not (CONFIG / 'nginx.conf').is_file():
        raise SystemExit('Install the temporary gateway first.')
    backup = CONFIG / ('certificate-backup-' + str(time.time_ns()))
    backup.mkdir(mode=0o700)
    for name in ('server.crt', 'server.key'):
        shutil.copy2(CONFIG / name, backup / name)
    try:
        copy_home_certificate()
        run('nginx', '-t', '-p', str(CONFIG) + '/', '-c', str(CONFIG / 'nginx.conf'))
        run('systemctl', 'kill', '--kill-whom=main', '--signal=HUP', GATEWAY)
    except Exception:
        for name in ('server.crt', 'server.key'):
            shutil.copy2(backup / name, CONFIG / name)
        raise
    print('Gateway certificate reloaded. Downloader jobs were not restarted.')


def main():
    if os.geteuid() != 0:
        raise SystemExit('Run using sudo and .venv/bin/python (see README).')
    if sys.argv[1:] == ['--refresh-certificate']:
        refresh_certificate()
        return
    if sys.argv[1:]:
        raise SystemExit('Only supported option: --refresh-certificate')
    if time.time() >= EXPIRY.timestamp():
        raise SystemExit('The temporary access period has already ended.')
    account = pwd.getpwnam('justin')
    # Keep unit paths straightforward; refuse rather than misquote a shell/unit.
    for path in (PROJECT, Path(account.pw_dir)):
        if any(c.isspace() or c in '%"\\' for c in str(path)):
            raise SystemExit('Unsupported whitespace or unit escape in installation path.')
    for command in ('nginx', 'openssl', 'systemctl'):
        if not shutil.which(command):
            raise SystemExit(f'Missing command: {command}')
    python = PROJECT / '.venv/bin/python'
    if not python.is_file():
        raise SystemExit('Project virtualenv is missing.')
    # No new FRP route: verify the existing port is still the expected tunnel.
    import tomllib
    frp = tomllib.loads(Path('/etc/frp/frpc.toml').read_text())
    if not (frp.get('serverAddr') == PUBLIC_IP and any(
        p.get('name') == 'web10081' and p.get('type') == 'tcp'
        and p.get('localIP', '127.0.0.1') == '127.0.0.1'
        and p.get('localPort') == p.get('remotePort') == 10081
        for p in frp.get('proxies', [])
    )):
        raise SystemExit('Existing web10081 tunnel has changed; inspect it first.')
    with socket.socket() as sock:
        try:
            sock.bind(('127.0.0.1', 8792))
        except OSError:
            raise SystemExit('Port 8792 is already occupied; no services changed.')

    state = Path(account.pw_dir) / '.local/share/ytwatcher-temp-gateway'
    state.mkdir(parents=True, mode=0o700, exist_ok=True)
    state.chmod(0o700)
    os.chown(state, account.pw_uid, account.pw_gid)
    users = state / '.web-users'
    existing = users.read_text() if users.exists() else ''
    names = {line.split()[0] for line in existing.splitlines()
             if line.strip() and not line.lstrip().startswith('#')}
    if 'justin' not in names:
        print('Create the temporary justin login. Existing Frankfurt accounts are unchanged.')
        password = getpass.getpass('New downloader password (8–72 UTF-8 bytes): ')
        confirmation = getpass.getpass('Confirm password: ')
        if password != confirmation or len(password) < 8 or len(password.encode()) > 72:
            raise SystemExit('Passwords must match and satisfy the length requirement.')
        hashed = bcrypt.hashpw(password.encode(), bcrypt.gensalt()).decode()
        write(users, existing.rstrip() + ('\n' if existing.strip() else '')
              + f'justin {hashed}\n', 0o600)
        os.chown(users, account.pw_uid, account.pw_gid)
    if not users.read_text().strip():
        raise SystemExit('Account file is empty; no services changed.')
    marker = state / '.account-management-enabled'
    write(marker, '', 0o600)
    os.chown(marker, account.pw_uid, account.pw_gid)
    CONFIG.mkdir(mode=0o700, exist_ok=True)
    write(CONFIG / 'before-expiry', '#!/bin/sh\n'
          f'test "$(date +%s)" -lt {int(EXPIRY.timestamp())}\n', 0o755)
    if not (CONFIG / 'server.key').exists():
        copy_home_certificate()
    logs = Path('/var/log/ytwatcher-temp-gateway')
    logs.mkdir(mode=0o750, exist_ok=True)
    write(CONFIG / 'nginx.conf', f'''user www-data;
worker_processes 1;
pid /run/yt-temp-gateway/nginx.pid;
error_log {logs}/error.log warn;
events {{ worker_connections 256; }}
http {{
    log_format minimal '$time_iso8601 $request_method $status $body_bytes_sent';
    access_log {logs}/access.log minimal;
    client_body_temp_path /run/yt-temp-gateway/body;
    proxy_temp_path /run/yt-temp-gateway/proxy;
    server {{
        listen 10081 ssl;
        server_name _;
        ssl_certificate {CONFIG}/server.crt;
        ssl_certificate_key {CONFIG}/server.key;
        ssl_protocols TLSv1.2 TLSv1.3;
        client_max_body_size 1m;
        location / {{
            proxy_pass http://127.0.0.1:8792;
            proxy_set_header Host $http_host;
            proxy_set_header X-Forwarded-Proto https;
            proxy_set_header X-Forwarded-For $remote_addr;
            proxy_read_timeout 3600s;
            proxy_buffering off;
        }}
    }}
}}
''')
    # Validate the isolated configuration before stopping Xray.
    Path('/run/yt-temp-gateway').mkdir(exist_ok=True)
    run('nginx', '-t', '-p', str(CONFIG) + '/', '-c', str(CONFIG / 'nginx.conf'))
    units = Path('/etc/systemd/system')
    common = f'ExecCondition={CONFIG}/before-expiry\n'
    write(units / APP, f'''[Unit]
Description=Temporary private YouTube downloader (expires December 6)
Wants=network-online.target
After=network-online.target
[Service]
Type=simple
User=justin
WorkingDirectory={PROJECT}
{common}Environment=PYTHONUNBUFFERED=1
Environment=PATH={account.pw_dir}/.local/bin:/usr/local/bin:/usr/bin:/bin
Environment=YT_TEMP_BIND=127.0.0.1
Environment=YT_TEMP_PORT=8792
Environment=YT_TEMP_DIR={state}/downloads
Environment=YT_TEMP_USERS_FILE={users}
Environment=YT_TEMP_ACCOUNT_MANAGEMENT_FILE={marker}
Environment=YT_TEMP_TTL=3600
Environment=YT_TEMP_ACCESS={state}/access.json
Environment=YT_TEMP_SETTINGS={state}/settings.json
ExecStart={python} {PROJECT}/yt_dl_temp.py
Restart=on-failure
RestartSec=10
UMask=0077
NoNewPrivileges=true
PrivateTmp=true
[Install]
WantedBy=multi-user.target
''')
    # Allow execution of the expiry check; the TLS private key stays mode 600.
    CONFIG.chmod(0o711)
    write(units / GATEWAY, f'''[Unit]
Description=Temporary HTTPS gateway on existing FRP port 10081
Requires={APP}
After={APP}
[Service]
Type=simple
{common}RuntimeDirectory=yt-temp-gateway
ExecStart=/usr/sbin/nginx -p {CONFIG}/ -c {CONFIG}/nginx.conf -g "daemon off;"
ExecStop=/bin/kill -QUIT $MAINPID
TimeoutStopSec=15
Restart=on-failure
RestartSec=10
[Install]
WantedBy=multi-user.target
''')
    write(units / 'yt-temp-gateway-expire.service', f'''[Unit]
Description=End temporary downloader access; leave Xray disabled
[Service]
Type=oneshot
ExecStart=/usr/bin/systemctl disable --now {GATEWAY} {APP}
''')
    write(units / TIMER, '''[Unit]
Description=End temporary downloader after Sunday December 6 (Spain time)
[Timer]
OnCalendar=2026-12-07 00:00:00 Europe/Madrid
AccuracySec=1s
Persistent=true
Unit=yt-temp-gateway-expire.service
[Install]
WantedBy=timers.target
''')
    write(Path('/etc/logrotate.d/ytwatcher-temp-gateway'), f'''{logs}/*.log {{
    daily
    rotate 7
    maxsize 10M
    missingok
    notifempty
    compress
    copytruncate
}}
''')
    run('systemctl', 'daemon-reload')
    # Establish the expiry timer and authenticated backend before touching Xray.
    run('systemctl', 'enable', '--now', TIMER, APP)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    ready = False
    for _ in range(30):
        try:
            opener.open('http://127.0.0.1:8792/', timeout=1).close()
        except urllib.error.HTTPError as error:
            if error.code == 401:
                ready = True
                break
        except (OSError, urllib.error.URLError):
            pass
        time.sleep(1)
    if not ready:
        run('systemctl', 'disable', '--now', APP)
        raise SystemExit('Backend did not become ready; Xray was left unchanged. Check the journal.')
    was_active = subprocess.run(['systemctl', 'is-active', '--quiet', 'xray.service']).returncode == 0
    was_enabled = subprocess.run(['systemctl', 'is-enabled', '--quiet', 'xray.service']).returncode == 0
    run('systemctl', 'disable', '--now', 'xray.service')
    try:
        run('systemctl', 'enable', '--now', GATEWAY)
        import ssl
        secure = urllib.request.build_opener(urllib.request.ProxyHandler({}),
            urllib.request.HTTPSHandler(context=ssl._create_unverified_context()))
        secured = False
        for _ in range(10):
            try:
                secure.open('https://127.0.0.1:10081/', timeout=2).close()
            except urllib.error.HTTPError as error:
                if error.code != 401:
                    raise
                secured = True
                break
            except (OSError, urllib.error.URLError):
                time.sleep(1)
            else:
                raise RuntimeError('Gateway did not require a login.')
        if not secured:
            raise RuntimeError('HTTPS gateway did not become ready.')
    except Exception:
        run('systemctl', 'disable', '--now', GATEWAY, APP)
        if was_enabled:
            run('systemctl', 'enable', 'xray.service')
        if was_active:
            run('systemctl', 'start', 'xray.service')
        raise
    print(f'Available: https://{PUBLIC_IP}:10081/ (accept the local certificate).')
    print(f'Login: justin. Stops at {EXPIRY.isoformat()}; Xray stays disabled.')
    print(f'Access log: {logs}/access.log (timestamps, method and status only).')
    print('Existing FRP tunnel, home ytwatcher and Frankfurt files were not changed.')


if __name__ == '__main__':
    main()

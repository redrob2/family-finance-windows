"""Runs the app as a Windows program: web server and sync loop in the
background, the page in its own window. Closing the window stops everything.

    pythonw windows\\launch.py --home C:\\Users\\you\\finance-sandbox
    pythonw windows\\launch.py --installed        (what the installer's shortcuts run)

Everything it keeps is under --home (data, backups, wegmans-inbox, logs). It
listens on this PC only (127.0.0.1) and never talks to another installation.
Settings can be changed in <home>\\settings.ini.
"""
import argparse
import configparser
import ctypes
import json
import logging
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
import traceback
import urllib.error
import urllib.request
import webbrowser

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULTS = {'name': 'Finance Sandbox', 'port': '8125', 'actual_url': 'auto', 'sync_hours': '4'}
INSTALLED = {'name': 'Family Finance', 'port': '8135', 'actual_url': 'auto', 'sync_hours': '4'}
MUTEX = 'FamilyFinanceWindowsApp'  # the installer waits for this to be gone before updating


def settings(home, defaults=DEFAULTS):
    """<home>/settings.ini, written with the defaults the first time."""
    path = os.path.join(home, 'settings.ini')
    ini = configparser.ConfigParser()
    ini['app'] = dict(defaults)
    if os.path.exists(path):
        ini.read(path, encoding='utf-8')
    else:
        with open(path, 'w', encoding='utf-8') as f:
            ini.write(f)
    return ini['app']


def get(url, timeout=1.5):
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            return r.read(2222).decode('utf-8', 'replace') if r.status == 200 else ''
    except (OSError, ValueError):
        return ''


def find_actual(url='auto'):
    """The address of Actual's local server. 'auto' asks the ports around its
    default one on this PC; without an answer (Actual isn't open) the default.
    An address saved in the app's own settings wins over this."""
    if url != 'auto':
        return url
    for port in (5007, 5006, 5005, 5008, 5009):
        if not running(port):
            continue
        try:
            if 'actual' in json.loads(get(f'http://127.0.0.1:{port}/info'))['build']['name']:
                return f'http://localhost:{port}'
        except (ValueError, KeyError, TypeError):
            pass
    return 'http://localhost:5007'


def free_port(port):
    """`port`, or the next one nothing else on this PC is using."""
    for p in range(port, port + 50):
        if not running(p):
            return p
    raise SystemExit(f'No free port from {port} to {port + 49}.')


def environment(home, cfg):
    """The container's settings, as Windows folders. Set outright rather than
    inherited, so nothing from this PC's environment can point elsewhere."""
    folders = {'DATA_PATH': 'data', 'BACKUP_DIR': 'backups', 'WEGMANS_INBOX_DIR': 'wegmans-inbox'}
    for key, name in folders.items():
        os.environ[key] = os.path.join(home, name)
        os.makedirs(os.environ[key], exist_ok=True)
    for key in ('MASTER_KEY', 'SECRET_KEY', 'ACTUAL_HELPER', 'TRUST_PROXY', 'SESSION_COOKIE_SECURE'):
        os.environ.pop(key, None)
    os.environ.update(
        DESKTOP_APP='1', FLASK_CONFIG='production', APP_NAME=cfg['name'], PUBLIC_URL=f"http://localhost:{cfg['port']}",
        ACTUAL_SERVER_URL=find_actual(cfg['actual_url']), SYNC_INTERVAL_HOURS=cfg['sync_hours'],
        ALLOWED_NETWORKS='127.0.0.0/8,::1/128')
    node = os.path.join(os.path.dirname(REPO), 'node', 'node.exe')  # the installed app brings its own
    os.environ['NODE_BINARY'] = node if os.path.exists(node) else 'node'


def running(port):
    with socket.socket() as s:
        s.settimeout(.5)
        return s.connect_ex(('127.0.0.1', port)) == 0


STARTING = """<!doctype html><html lang="en"><head><meta charset="utf-8"><meta http-equiv="refresh" content="1">
<title>Starting…</title><style>:root{color-scheme:light dark}body{font:16px system-ui,sans-serif;display:grid;
place-items:center;min-height:100vh;margin:0;text-align:center;background:light-dark(#f6f6f4,#121211);
color:light-dark(#0b0b0b,#f0efec)}p{opacity:.7}</style></head><body><div><h1>Starting…</h1>
<p>The first time after installing or updating can take a minute or two.</p></div></body></html>"""


class Front:
    """Answers from the first second: a "Starting…" page that reloads itself,
    until the app has loaded and takes over."""
    app = None

    def __call__(self, environ, start_response):
        if self.app is not None:
            return self.app(environ, start_response)
        if environ.get('PATH_INFO') == '/healthz':
            body, kind = b'starting', 'text/plain'
        else:
            body, kind = STARTING.encode(), 'text/html; charset=utf-8'
        start_response('503 Service Unavailable', [('Content-Type', kind), ('Content-Length', str(len(body))),
                                                   ('Cache-Control', 'no-store'), ('Retry-After', '1')])
        return [body]


def ours(port):
    """Whether the program on this port is this app (running, or still starting)."""
    try:
        with urllib.request.urlopen(f'http://127.0.0.1:{port}/healthz', timeout=3) as r:
            return r.read(20) == b'ok'
    except urllib.error.HTTPError as e:
        return e.read(20) == b'starting'
    except (OSError, ValueError):
        return False


def edge():
    for base in ('ProgramFiles(x86)', 'ProgramFiles', 'LOCALAPPDATA'):
        path = os.path.join(os.environ.get(base, ''), r'Microsoft\Edge\Application\msedge.exe')
        if os.path.exists(path):
            return path
    return shutil.which('msedge')


def open_window(home, url):
    """Edge without its tabs and address bar, with a browser profile of its
    own (so sign-ins here stay apart from your normal browser). Returns the
    process, which ends when the window is closed; None without Edge."""
    exe = edge()
    if not exe:
        webbrowser.open(url)
        return None
    return subprocess.Popen([exe, f'--app={url}', f"--user-data-dir={os.path.join(home, 'window')}",
                             '--disable-background-mode', '--no-first-run', '--no-default-browser-check', '--disable-sync',
                             '--window-size=1360,900'])


def restore(home, cfg, path):
    """Unpack a backup in place of the current data, which is kept beside it."""
    import getpass
    if running(int(cfg['port'])):
        raise SystemExit('Close the app first, then run this again.')
    environment(home, cfg)
    sys.path.insert(0, REPO)
    from app import backup
    data, fresh = os.path.join(home, 'data'), os.path.join(home, 'data.restoring')
    shutil.rmtree(fresh, ignore_errors=True)
    try:
        backup.restore(path, getpass.getpass('Backup passphrase: '), fresh)
    except (backup.BackupError, OSError) as e:
        shutil.rmtree(fresh, ignore_errors=True)
        raise SystemExit(f'Not restored; nothing was changed. {e}')
    kept = os.path.join(home, 'data.before-restore')
    n = 2
    while os.path.exists(kept):
        kept, n = os.path.join(home, f'data.before-restore-{n}'), n + 1
    os.rename(data, kept)
    os.rename(fresh, data)
    print(f'Restored. Open the app to use it. The data from before is in {kept}')


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--home', help='where the data goes (default: the folder above the code)')
    ap.add_argument('--installed', action='store_true', help='installed copy: data in AppData')
    ap.add_argument('--no-window', action='store_true', help='only the server, until stopped')
    ap.add_argument('--restore', metavar='FILE', help='put back a backup (.ffbk), then stop')
    args = ap.parse_args()
    standard = os.path.join(os.environ['LOCALAPPDATA'], 'Family Finance') if args.installed else os.path.dirname(REPO)
    home = os.path.abspath(args.home or standard)
    os.makedirs(os.path.join(home, 'logs'), exist_ok=True)
    if args.restore:
        restore(home, settings(home, INSTALLED if args.installed else DEFAULTS), args.restore)
        return
    # pythonw has no console: everything printed goes to the log
    log = open(os.path.join(home, 'logs', 'app.log'), 'a', encoding='utf-8', buffering=1)
    if sys.stdout is None or not args.no_window:
        sys.stdout = sys.stderr = log

    cfg = settings(home, INSTALLED if args.installed else DEFAULTS)
    port = int(cfg['port'])
    if running(port):
        if ours(port):  # already open: just show another window
            open_window(home, f'http://localhost:{port}')
            return
        port = free_port(port)  # another program has it
        cfg['port'] = str(port)
    url = f'http://localhost:{port}'
    if args.installed:  # held until the program ends
        ctypes.windll.kernel32.CreateMutexW(None, False, MUTEX)

    from waitress import create_server
    logging.getLogger('waitress').setLevel(logging.ERROR)
    front = Front()
    # Both local addresses: Windows tries IPv6 first for "localhost" and is slow to
    # fall back when nothing answers there
    server = create_server(front, listen=f'127.0.0.1:{port} [::1]:{port}', threads=8)
    threading.Thread(target=server.run, daemon=True).start()
    window = None if args.no_window else open_window(home, url)

    try:
        environment(home, cfg)
        os.chdir(REPO)
        sys.path.insert(0, REPO)
        from app import create_app
        app = create_app('production')
    except BaseException:
        if window is not None:
            window.terminate()
        raise
    front.app = app

    def sync_loop():
        with app.app_context():  # the command itself, so its messages reach the log
            app.cli.commands['sync-scheduler'].main(args=[], standalone_mode=False)
    threading.Thread(target=sync_loop, daemon=True).start()
    print(f'[start] {cfg["name"]} on {url}, data in {home}')

    try:
        if window is not None:
            window.wait()
        else:
            while True:
                time.sleep(3600)
    except KeyboardInterrupt:
        pass
    server.close()


if __name__ == '__main__':
    try:
        main()
    except Exception as e:  # noqa: BLE001 - there's no console to show it on
        traceback.print_exc()
        if '--no-window' in sys.argv or '--restore' in sys.argv:
            raise
        ctypes.windll.user32.MessageBoxW(
            None, f'{e}\n\nDetails are in logs\\app.log in the app\'s data folder.', "The finance app couldn't start", 0x10)
        sys.exit(1)

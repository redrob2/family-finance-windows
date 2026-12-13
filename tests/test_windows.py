"""Running as a Windows program (windows/launch.py)."""
import os
import sys

from app.models import User
from conftest import PASSWORD

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'windows'))
import launch  # noqa: E402

FORM = {'username': 'jordan', 'password': PASSWORD, 'confirm': PASSWORD}


def test_no_setup_code_on_windows_only(app, client):
    assert 'setup_code' in client.get('/setup').data.decode()
    assert b"setup code isn" in client.post('/setup', data=FORM).data and User.query.count() == 0
    app.config['DESKTOP_APP'] = True
    assert 'setup_code' not in client.get('/setup').data.decode()
    resp = client.post('/setup', data=FORM)
    assert resp.headers['Location'].endswith('/login/enroll') and User.query.count() == 1
    client.post('/logout')
    assert client.get('/setup').status_code == 302  # only ever for the first account


def test_everything_stays_in_the_home_folder(tmp_path, monkeypatch):
    for key in ('DATA_PATH', 'BACKUP_DIR', 'WEGMANS_INBOX_DIR', 'ACTUAL_SERVER_URL', 'ALLOWED_NETWORKS',
                'PUBLIC_URL', 'DESKTOP_APP', 'FLASK_CONFIG', 'APP_NAME', 'SYNC_INTERVAL_HOURS'):
        monkeypatch.setenv(key, 'http://192.168.1.50:4444')  # whatever this PC had set is replaced
    monkeypatch.setenv('MASTER_KEY', 'from elsewhere')
    home = str(tmp_path)
    cfg = launch.settings(home)
    assert os.path.exists(os.path.join(home, 'settings.ini'))
    launch.environment(home, cfg)
    for key in ('DATA_PATH', 'BACKUP_DIR', 'WEGMANS_INBOX_DIR'):
        assert os.environ[key].startswith(home) and os.path.isdir(os.environ[key])
    assert os.environ['ACTUAL_SERVER_URL'].startswith('http://localhost:')
    assert os.environ['ALLOWED_NETWORKS'] == '127.0.0.0/8,::1/128' and 'MASTER_KEY' not in os.environ


def test_finds_actual_on_whatever_port_it_uses(monkeypatch):
    info = '{"build": {"name": "@actual-app/sync-server", "version": "26.12.0"}}'
    monkeypatch.setattr(launch, 'running', lambda port: port in (5006, 5005))
    monkeypatch.setattr(launch, 'get', lambda url, timeout=0: info if ':5005/' in url else '<html>something else')
    assert launch.find_actual() == 'http://localhost:5005'
    monkeypatch.setattr(launch, 'running', lambda port: False)  # not open: its usual address
    assert launch.find_actual() == 'http://localhost:5007'
    assert launch.find_actual('http://localhost:9') == 'http://localhost:9'


def test_moves_to_another_port_when_taken(monkeypatch):
    monkeypatch.setattr(launch, 'running', lambda port: port in (8135, 8136))
    assert launch.free_port(8135) == 8137


def test_starting_page_until_the_app_is_ready():
    def ask(path):
        got = {}
        body = b''.join(front({'PATH_INFO': path}, lambda status, headers: got.update(status=status)))
        return got['status'], body
    front = launch.Front()
    status, body = ask('/')
    assert status.startswith('503') and b'http-equiv="refresh"' in body
    assert ask('/healthz')[1] == b'starting'

    def real(environ, start_response):
        start_response('200 OK', [])
        return [b'the app']
    front.app = real
    assert ask('/') == ('200 OK', b'the app')


def test_restore_puts_the_backup_in_place_and_keeps_the_old_data(app, tmp_path, monkeypatch):
    import sqlite3

    import pytest
    from app import backup
    from app.crypto import set_setting
    home, out = tmp_path / 'home', tmp_path / 'out'
    (home / 'data' / 'keys').mkdir(parents=True)
    out.mkdir()
    (home / 'data' / 'keys' / 'master.key').write_bytes(b'k' * 44)

    def database(text):
        con = sqlite3.connect(home / 'data' / 'finance.db')
        con.execute('create table if not exists t (x)')
        con.execute('delete from t')
        con.execute('insert into t values (?)', (text,))
        con.commit()
        con.close()
    database('backed up')
    app.config.update(DATA_PATH=str(home / 'data'), DESKTOP_APP=True,
                      SQLALCHEMY_DATABASE_URI=f"sqlite:///{home / 'data' / 'finance.db'}")
    backup.set_passphrase('correct horse battery')
    set_setting('backup_dir', str(out))
    path = backup.run()
    database('newer')
    for key in ('DATA_PATH', 'BACKUP_DIR', 'WEGMANS_INBOX_DIR', 'DESKTOP_APP', 'FLASK_CONFIG', 'APP_NAME',
                'PUBLIC_URL', 'ACTUAL_SERVER_URL', 'SYNC_INTERVAL_HOURS', 'ALLOWED_NETWORKS', 'NODE_BINARY'):
        monkeypatch.setenv(key, '')
    monkeypatch.setattr(launch, 'running', lambda port: False)
    cfg = dict(launch.INSTALLED)
    monkeypatch.setattr('getpass.getpass', lambda prompt: 'wrong')
    with pytest.raises(SystemExit, match='nothing was changed'):
        launch.restore(str(home), cfg, path)
    monkeypatch.setattr('getpass.getpass', lambda prompt: 'correct horse battery')
    launch.restore(str(home), cfg, path)

    def content(folder):
        con = sqlite3.connect(home / folder / 'finance.db')
        try:
            return con.execute('select x from t').fetchone()[0]
        finally:
            con.close()
    assert content('data') == 'backed up' and content('data.before-restore') == 'newer'
    monkeypatch.setattr(launch, 'running', lambda port: True)
    with pytest.raises(SystemExit, match='Close the app first'):
        launch.restore(str(home), cfg, path)

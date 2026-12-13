"""Collects everything the installer ships into build/payload:

    app/            the code, with the Actual connector
    x64/, arm64/    Python, its packages and Node for each kind of processor

Run with Python 3.14 on any Windows PC; needs npm. Then: iscc windows/installer.iss
Downloads are pinned and checked against their published SHA-256.
"""
import compileall
import hashlib
import io
import os
import py_compile
import shutil
import subprocess
import sys
import urllib.request
import zipfile

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = os.path.join(REPO, 'build', 'payload')
PY, NODE = '3.14.11', '24.24.0'
PYTHON = {
    'x64': (f'https://www.python.org/ftp/python/{PY}/python-{PY}-embeddable-amd64.zip',
            '516a66eb4ac3e0ae7d3ec16ae637f7857b4e7e50bfd7655a66a3c483cfbc8c47', 'win_amd64'),
    'arm64': (f'https://www.python.org/ftp/python/{PY}/python-{PY}-embeddable-arm64.zip',
              '1ee103a939207ca6a08889709bdb9b671cad97e15b41a67100794fcdac8cf915', 'win_arm64'),
}
NODEJS = {
    'x64': '97cde0e6f2bfc44422cdb37ea507ca06f257b8bd70852ee532d44684e46561fc',
    'arm64': 'e182bd1026a6811c5ef22d8380dcc0bbb78006f752ee911f830f9b418e0da22f',
}
SKIP = ('.github/', 'tests/', 'share/', 'docker/', 'unraid/', 'Dockerfile', 'docker-compose.yml', 'requirements.txt',
        'windows/build.py', 'windows/installer.iss', 'windows/smoke_test.ps1', '.gitignore', '.dockerignore')


def fetch(url, sha256):
    print('  ', url)
    with urllib.request.urlopen(url, timeout=120) as r:
        data = r.read()
    got = hashlib.sha256(data).hexdigest()
    if got != sha256:
        raise SystemExit(f'{url}\nexpected {sha256}\ngot      {got}')
    return zipfile.ZipFile(io.BytesIO(data))


def code():
    target = os.path.join(OUT, 'app')
    files = subprocess.run(['git', 'ls-files'], cwd=REPO, capture_output=True, text=True, check=True).stdout.splitlines()
    for f in files:
        if not f.startswith(SKIP):
            os.makedirs(os.path.dirname(os.path.join(target, f)), exist_ok=True)
            shutil.copy2(os.path.join(REPO, f), os.path.join(target, f))
    connector = os.path.join(target, 'actual')
    # Its database module carries ready-made builds for every system: no install scripts needed
    subprocess.run(['npm', 'ci', '--omit=dev', '--ignore-scripts', '--no-audit', '--no-fund'],
                   cwd=connector, check=True, shell=True)
    modules = os.path.join(connector, 'node_modules')
    for folder, _, names in os.walk(modules):
        for n in names:
            other_system = n.endswith('.node') and not n.startswith('win32-')
            if other_system or n.endswith(('.map', '.d.ts', '.d.mts', '.d.cts')):
                os.remove(os.path.join(folder, n))
    for arch in ('x64', 'arm64'):
        assert os.path.exists(os.path.join(modules, 'better-sqlite3', 'prebuilds', f'win32-{arch}.node')), arch


def runtime(arch):
    target = os.path.join(OUT, arch)
    python = os.path.join(target, 'python')
    url, sha, platform = PYTHON[arch]
    fetch(url, sha).extractall(python)
    packages = os.path.join(python, 'Lib', 'site-packages')
    subprocess.run([sys.executable, '-m', 'pip', 'install', '-q', '--target', packages, '--only-binary=:all:',
                    '--platform', platform, '--python-version', '3.14', '--implementation', 'cp',
                    '-r', os.path.join(REPO, 'requirements-windows.txt')], check=True)
    shutil.rmtree(os.path.join(packages, 'bin'), ignore_errors=True)
    # Where the bundled Python looks for modules: only its own folder
    with open(os.path.join(python, 'python314._pth'), 'w', encoding='ascii') as f:
        f.write('python314.zip\n.\nLib\\site-packages\n')
    name = f'node-v{NODE}-win-{arch}'
    z = fetch(f'https://nodejs.org/dist/v{NODE}/{name}.zip', NODEJS[arch])
    os.makedirs(os.path.join(target, 'node'))
    for f in ('node.exe', 'LICENSE'):
        with z.open(f'{name}/{f}') as src, open(os.path.join(target, 'node', f), 'wb') as dst:
            shutil.copyfileobj(src, dst)


def main():
    if sys.version_info[:2] != (3, 14):
        raise SystemExit('Run this with Python 3.14, the version it bundles.')
    shutil.rmtree(os.path.join(REPO, 'build'), ignore_errors=True)
    print('Code and Actual connector')
    code()
    for arch in PYTHON:
        print(f'Python and Node for {arch}')
        runtime(arch)
    # Compiled now, so the first start is quick; valid whatever the file dates are
    compileall.compile_dir(OUT, quiet=2, invalidation_mode=py_compile.PycInvalidationMode.UNCHECKED_HASH)
    size = sum(os.path.getsize(os.path.join(d, f)) for d, _, fs in os.walk(OUT) for f in fs)
    print(f'{size / 1048576:.0f} MB in {OUT}')


if __name__ == '__main__':
    main()

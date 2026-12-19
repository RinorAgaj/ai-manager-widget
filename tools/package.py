"""Compile the per-user installer with a pinned portable NSIS distribution."""
import hashlib
import io
from pathlib import Path
import subprocess
import urllib.request
import zipfile

ROOT = Path(__file__).resolve().parents[1]
NSIS_URL = 'https://downloads.sourceforge.net/project/nsis/NSIS%203/3.11/nsis-3.11.zip'
DIGEST = 'c7d27f780ddb6cffb4730138cd1591e841f4b7edb155856901cdf5f214394fa1'


def compile_setup():
    qa = ROOT / '.qa'
    qa.mkdir(exist_ok=True)
    (ROOT / 'release').mkdir(exist_ok=True)
    archive = qa/'nsis.zip'
    if not archive.exists():
        archive.write_bytes(urllib.request.urlopen(NSIS_URL,timeout=90).read())
    data = archive.read_bytes()
    if hashlib.sha256(data).hexdigest() != DIGEST:
        raise ValueError('NSIS archive failed verification')
    zipfile.ZipFile(io.BytesIO(data)).extractall(qa)
    (ROOT/'build').mkdir(exist_ok=True)
    files = [Path('main.py'), Path('assets/icon.ico'), Path('assets/icon-256.png')]
    for pattern in ('core/*.py', 'ui/*.py', 'helpers/*.ps1', 'helpers/*.sh', 'helpers/*.ahk'):
        files.extend(p.relative_to(ROOT) for p in ROOT.glob(pattern))
    for line in (ROOT/'installer/runtime.lock').read_text().splitlines():
        digest, url = line.split()
        wheel = qa / url.split('/')[-1]
        if not wheel.exists():
            wheel.write_bytes(urllib.request.urlopen(url, timeout=120).read())
        if hashlib.sha256(wheel.read_bytes()).hexdigest() != digest:
            raise ValueError(f'Invalid download: {wheel.name}')
        with zipfile.ZipFile(wheel) as package:
            files.extend(Path('runtime') / entry.filename for entry in package.infolist()
                         if not entry.is_dir())
    files.extend(p.relative_to(ROOT) for p in (ROOT/'licenses').iterdir() if p.is_file())
    files.extend(map(Path,['LICENSE','README.md','NOTICE.md']))
    dirs = {d for p in files for d in p.parents if d != Path('.')}
    lines = [f'Delete "$INSTDIR\\{p}"' for p in sorted(files)]
    lines.extend(f'RMDir "$INSTDIR\\{p}"' for p in sorted(dirs,reverse=True))
    (ROOT/'build/remove.nsh').write_text('\n'.join(lines)+'\n',encoding='utf8')
    subprocess.run([qa/'nsis-3.11/makensis.exe','/V2',ROOT/'installer/setup.nsi'],cwd=ROOT,check=True)
    setup = ROOT/'release/AI-Manager-Widget-Setup.exe'
    checksum = hashlib.sha256(setup.read_bytes()).hexdigest()
    setup.with_suffix('.exe.sha256').write_text(f'{checksum}  {setup.name}\n',encoding='ascii')
    print(setup.name,checksum)


if __name__ == '__main__':
    compile_setup()

"""Small durable-file helpers shared by AI Manager's own state files."""
import os
import uuid
from pathlib import Path


def atomic_write_bytes(path, data: bytes) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + '.' + uuid.uuid4().hex + '.tmp')
    try:
        with temp.open('xb') as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
    finally:
        if temp.exists():
            temp.unlink()


def atomic_write_text(path, text: str) -> None:
    atomic_write_bytes(path, text.encode('utf-8'))


def private_dir(path) -> Path:
    """Create a directory readable only by the current user (best effort).

    %LOCALAPPDATA% already inherits a per-user ACL on Windows; this removes
    inheritance so launch specs that contain prompts stay private even if the
    parent ACL was widened.
    """
    path = Path(path)
    path.mkdir(parents=True, exist_ok=True)
    if os.name == 'nt' and not (path / '.acl-set').exists():
        import subprocess
        user = os.environ.get('USERNAME')
        if user:
            try:
                subprocess.run(['icacls', str(path), '/inheritance:r', '/grant:r', f'{user}:(OI)(CI)F'],
                               capture_output=True, timeout=10, creationflags=0x08000000, check=True)
                (path / '.acl-set').write_text('1', encoding='utf-8')
            except (OSError, subprocess.SubprocessError):
                pass
    return path

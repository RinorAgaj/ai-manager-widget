"""Ordinary text files are the Notes source of truth; metadata is expendable."""
from __future__ import annotations

import hashlib
import json
import os
import stat
import time
import unicodedata
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path

from core import app_paths
from core.fs_util import atomic_write_bytes, atomic_write_text

EXTENSIONS = {'.md', '.markdown', '.txt'}
INTERNAL = {'.archive', '.trash'}
WINDOWS_RESERVED = {'CON', 'PRN', 'AUX', 'NUL', *(f'COM{i}' for i in range(1, 10)),
                    *(f'LPT{i}' for i in range(1, 10))}


class NoteConflict(Exception):
    """A disk revision no longer matches the version opened in the editor."""


@dataclass
class Note:
    key: str
    path: Path
    text: str
    revision: str
    encoding: str
    newline: str
    size: int
    modified: float
    created: float
    pinned: bool = False

    @property
    def title(self) -> str:
        return self.path.stem

    @cached_property
    def haystack(self) -> str:
        # A saved or renamed note is a new Note object, so this never goes stale.
        return (self.path.stem + '\n' + self.text).casefold()

    @property
    def kind(self) -> str:
        return 'Markdown' if self.path.suffix.lower() in {'.md', '.markdown'} else 'Text'

    @property
    def collection(self) -> str:
        return 'archive' if self.key.startswith('.archive/') else ('trash' if self.key.startswith('.trash/') else 'active')

    @property
    def group(self) -> str:
        parts = self.key.split('/')
        if parts[0] in INTERNAL:
            parts = parts[1:]
        return parts[0] if len(parts) > 1 else 'Other'


def valid_name(value: str) -> str:
    value = unicodedata.normalize('NFC', value.strip())
    if not value or value[-1] in '. ' or any(c in value for c in '<>:"/\\|?*'):
        raise ValueError('Use a nonempty name without Windows path characters or trailing dots/spaces.')
    if any(ord(c) < 32 for c in value) or value.split('.')[0].upper() in WINDOWS_RESERVED:
        raise ValueError('This name is reserved by Windows.')
    if value.lower() in INTERNAL:
        raise ValueError('This name is reserved for Notes storage.')
    return value


def _digest(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _decode(raw: bytes) -> tuple[str, str, str]:
    if raw.startswith(b'\xff\xfe'):
        encoding = 'utf-16-le-bom'
        text = raw[2:].decode('utf-16-le', errors='strict')
    elif raw.startswith(b'\xfe\xff'):
        encoding = 'utf-16-be-bom'
        text = raw[2:].decode('utf-16-be', errors='strict')
    elif b'\x00' in raw:
        raise ValueError('Binary file')
    elif raw.startswith(b'\xef\xbb\xbf'):
        encoding = 'utf-8-sig'
        text = raw.decode(encoding, errors='strict')
    else:
        try:
            raw.decode('utf-8')
            encoding = 'utf-8'
        except UnicodeDecodeError:
            encoding = 'cp1252'
        text = raw.decode(encoding, errors='strict')
    if sum(ord(c) < 32 and c not in '\r\n\t' for c in text) > max(1, len(text) // 100):
        raise ValueError('Non-text file')
    newline = '\r\n' if '\r\n' in text else ('\r' if '\r' in text and '\n' not in text else '\n')
    return text, encoding, newline


class NotesStore:
    def __init__(self, root: Path | None = None, metadata_path: Path | None = None):
        self.root = Path(root or app_paths.notes_dir()).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.metadata_path = Path(metadata_path or os.environ.get('AIM_PUBLIC_NOTES_METADATA')
                                  or app_paths.data_dir() / 'notes_metadata.json')
        try:
            self.meta = json.loads(self.metadata_path.read_text(encoding='utf-8'))
            if not isinstance(self.meta, dict):
                raise ValueError('Invalid metadata')
        except (OSError, ValueError):
            self.meta = {}
        for field in ('pinned', 'origin', 'created', 'view_mode'):
            if not isinstance(self.meta.get(field), dict):
                self.meta[field] = {}
        self._meta_dirty = False
        self.notes: dict[str, Note] = {}
        self.groups: list[str] = []
        self.scan()

    def _path(self, key: str) -> Path:
        if not key or Path(key).is_absolute() or '\\' in key or any(p in {'', '.', '..'} for p in key.split('/')):
            raise ValueError('Unsafe note path.')
        path = self.root.joinpath(*key.split('/'))
        if not path.resolve().is_relative_to(self.root):
            raise ValueError('Note path escapes the Notes directory.')
        return path

    def _key(self, path: Path) -> str:
        path = Path(path)
        if not path.resolve().is_relative_to(self.root):
            raise ValueError('Note path escapes the Notes directory.')
        return path.relative_to(self.root).as_posix()

    def _metadata(self):
        self.metadata_path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(self.metadata_path, json.dumps(self.meta, indent=2, ensure_ascii=False))
        self._meta_dirty = False

    def _read(self, path: Path, st=None, key: str | None = None) -> Note:
        st = st or path.stat()
        raw = path.read_bytes()
        text, encoding, newline = _decode(raw)
        key = key or self._key(path)
        if not isinstance(self.meta['created'].get(key), (int, float)):
            self.meta['created'][key] = st.st_ctime
            self._meta_dirty = True
        return Note(key, path, text, _digest(raw), encoding, newline, len(raw), st.st_mtime,
                    self.meta['created'][key], bool(self.meta['pinned'].get(key)))

    def scan(self) -> set[str]:
        """Refresh changed files; unchanged files retain cached text."""
        found: dict[str, Note] = {}
        groups = []
        try:
            entries = list(self.root.iterdir())
        except OSError:
            # A temporarily unavailable folder is not a deletion.
            return set()
        for entry in entries:
            try:
                if entry.is_dir() and not entry.is_symlink() and entry.name not in INTERNAL:
                    if entry.resolve().is_relative_to(self.root) and not entry.name.startswith('.'):
                        groups.append(entry.name)
            except OSError:
                continue  # e.g. an unreadable file; the next scan retries it
        # Walk with DirEntry data only: links and junctions are skipped, so
        # nothing below the (resolved) root can point outside it and no path
        # needs resolve().
        pending = [(self.root, '')]
        while pending:
            directory, prefix = pending.pop()
            try:
                entries = list(os.scandir(directory))
            except OSError:
                continue
            for entry in entries:
                try:
                    if entry.is_symlink() or entry.is_junction():
                        continue
                    name = entry.name
                    if entry.is_dir():
                        if not name.startswith('.') or (not prefix and name in INTERNAL):
                            pending.append((Path(entry.path), prefix + name + '/'))
                        continue
                    if name.startswith('.') or Path(name).suffix.lower() not in EXTENSIONS:
                        continue
                    key = prefix + name
                    st = entry.stat()
                    old = self.notes.get(key)
                    if old and old.modified == st.st_mtime and old.size == st.st_size:
                        found[key] = old
                    else:
                        found[key] = self._read(Path(entry.path), st, key)
                except (OSError, UnicodeError, ValueError):
                    continue
        changed = {key for key in self.notes.keys() | found.keys()
                   if self.notes.get(key) is not found.get(key)}
        self.notes = found
        self.groups = sorted(groups, key=str.casefold)
        if self._meta_dirty:
            try:
                self._metadata()
            except OSError:
                pass  # Notes remain readable even if optional metadata cannot be written.
        return changed

    def _inside(self, path: Path) -> bool:
        try:
            return not path.is_symlink() and path.resolve().is_relative_to(self.root)
        except OSError:
            return False

    def key_for(self, path) -> str | None:
        """The key of the note stored at `path`, or None when it is not a known note."""
        try:
            key = Path(path).resolve().relative_to(self.root).as_posix()
        except (OSError, ValueError):
            return None
        return key if key in self.notes else None

    def all(self, collection='active', group=None, pinned=False, query='', sort='modified') -> list[Note]:
        # Every word must appear somewhere in the title or text, in any order.
        terms = query.casefold().split()
        notes = [n for n in self.notes.values() if n.collection == collection
                 and (not group or n.group.casefold() == group.casefold())
                 and (not pinned or n.pinned)
                 and all(term in n.haystack for term in terms)]
        if sort == 'title':
            return sorted(notes, key=lambda n: (n.title.casefold(), n.key.casefold()))
        if sort == 'created':
            return sorted(notes, key=lambda n: (-n.created, n.key.casefold()))
        return sorted(notes, key=lambda n: (-n.modified, n.key.casefold()))

    def _unique(self, path: Path) -> Path:
        if not path.exists():
            return path
        for i in range(2, 10000):
            candidate = path.with_name(f'{path.stem} ({i}){path.suffix}')
            if not candidate.exists():
                return candidate
        raise FileExistsError('Too many files with this title.')

    def create(self, title='Untitled Note', group='Other', extension='.md') -> Note:
        if extension not in EXTENSIONS:
            raise ValueError('Unsupported note format.')
        title = valid_name(title)
        group = valid_name(group)
        parent = self.root if group == 'Other' else self.root / group
        if parent.is_symlink() or not parent.resolve().is_relative_to(self.root):
            raise ValueError('Unsafe group directory.')
        parent.mkdir(parents=True, exist_ok=True)
        path = self._unique(parent / (title + extension))
        with path.open('xb') as stream:
            stream.flush()
            os.fsync(stream.fileno())
        note = self._read(path)
        self.notes[note.key] = note
        if self._meta_dirty:
            try:
                self._metadata()
            except OSError:
                pass
        return note

    def import_file(self, source, group='Other') -> Note:
        """Copy an outside .md/.markdown/.txt file into a group; the original stays put.

        A file that already lives inside Notes is returned as-is, never duplicated.
        """
        source = Path(source)
        if source.suffix.lower() not in EXTENSIONS:
            raise ValueError('Only .md, .markdown and .txt files can become notes.')
        if not source.is_file():
            raise FileNotFoundError('The file was not found.')
        if self._inside(source):
            self.scan()
            key = self._key(source)
            if key in self.notes:
                return self.notes[key]
            raise ValueError('It is inside Notes but is not a readable text note.')
        raw = source.read_bytes()
        _decode(raw)  # refuse binary or non-text content before anything is written
        group = valid_name(group)
        parent = self.root if group == 'Other' else self.root / group
        if parent.is_symlink() or not parent.resolve().is_relative_to(self.root):
            raise ValueError('Unsafe group directory.')
        parent.mkdir(parents=True, exist_ok=True)
        name = source.name.lstrip('.') or 'Imported note' + source.suffix
        path = self._unique(parent / name)
        with path.open('xb') as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        note = self._read(path)
        self.notes[note.key] = note
        if self._meta_dirty:
            try:
                self._metadata()
            except OSError:
                pass
        return note

    def add_group(self, name: str) -> str:
        name = valid_name(name)
        path = self.root / name
        if path.is_symlink():
            raise ValueError('A linked folder cannot be a Notes group.')
        if path.exists() and not path.is_dir():
            raise FileExistsError('A file already uses that group name.')
        path.mkdir(exist_ok=True)
        self.scan()
        return name

    def save(self, key: str, text: str, expected_revision: str, overwrite=False) -> Note:
        path = self._path(key)
        if path.suffix.lower() not in EXTENSIONS or not path.is_file() or path.is_symlink():
            raise FileNotFoundError('The note was removed or moved outside Notes.')
        current = path.read_bytes()
        if not overwrite and _digest(current) != expected_revision:
            raise NoteConflict('The file changed outside AI Manager.')
        note = self.notes.get(key) or self._read(path)
        if note.newline != '\n':
            text = text.replace('\r\n', '\n').replace('\r', '\n').replace('\n', note.newline)
        if note.encoding == 'utf-16-le-bom':
            raw = b'\xff\xfe' + text.encode('utf-16-le', errors='strict')
        elif note.encoding == 'utf-16-be-bom':
            raw = b'\xfe\xff' + text.encode('utf-16-be', errors='strict')
        else:
            raw = text.encode(note.encoding, errors='strict')
        if raw != current:
            mode = stat.S_IMODE(path.stat().st_mode)
            # Windows readers may hold an open handle briefly. Never retry over
            # someone else's edit, even if the previous revision was approved.
            for delay in (0.02, 0.05, 0.10, None):
                try:
                    atomic_write_bytes(path, raw)
                    break
                except PermissionError:
                    if delay is None:
                        raise
                    time.sleep(delay)
                    if path.is_symlink() or path.read_bytes() != current:
                        raise NoteConflict('The file changed while waiting for write access.') from None
            os.chmod(path, mode)
        fresh = self._read(path)
        self.notes[key] = fresh
        return fresh

    def set_pinned(self, key: str, enabled: bool) -> Note:
        note = self.notes[key]
        if enabled:
            self.meta['pinned'][key] = True
        else:
            self.meta['pinned'].pop(key, None)
        self._metadata()
        note.pinned = enabled
        return note

    def view_mode(self, key: str) -> str:
        mode = self.meta['view_mode'].get(key)
        if mode in ('raw', 'preview'):
            return mode
        return 'preview' if self.notes[key].kind == 'Markdown' else 'raw'

    def set_view_mode(self, key: str, mode: str) -> None:
        if mode not in ('raw', 'preview'):
            raise ValueError('Unsupported note view mode.')
        self.meta['view_mode'][key] = mode
        self._metadata()

    def _move(self, key: str, destination: Path) -> Note:
        source = self._path(key)
        if key not in self.notes or not source.is_file() or source.is_symlink():
            raise FileNotFoundError('Note is no longer at its original path.')
        if not destination.resolve().is_relative_to(self.root):
            raise ValueError('Move would leave Notes.')
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination = self._unique(destination)
        source.rename(destination)
        new_key = self._key(destination)
        if key in self.meta['pinned']:
            self.meta['pinned'][new_key] = self.meta['pinned'].pop(key)
        if key in self.meta['origin']:
            self.meta['origin'][new_key] = self.meta['origin'].pop(key)
        for field in ('created', 'view_mode'):
            if key in self.meta[field]:
                self.meta[field][new_key] = self.meta[field].pop(key)
        self._metadata()
        self.notes.pop(key, None)
        note = self._read(destination)
        self.notes[new_key] = note
        return note

    def rename(self, key: str, title: str) -> Note:
        title = valid_name(title)
        note = self.notes[key]
        if title == note.title:
            return note
        return self._move(key, note.path.with_name(title + note.path.suffix))

    def change_format(self, key: str, extension: str) -> Note:
        extension = extension.lower()
        if extension not in {'.md', '.txt'}:
            raise ValueError('Choose Markdown (.md) or Plain Text (.txt).')
        note = self.notes[key]
        if note.path.suffix.lower() == extension:
            return note
        # The source is already plain text. Conversion changes only its filename,
        # preserving its bytes, encoding, and any Markdown syntax inside it.
        return self._move(key, note.path.with_suffix(extension))

    def move_group(self, key: str, group: str) -> Note:
        group = valid_name(group)
        note = self.notes[key]
        if note.collection != 'active':
            raise ValueError('Restore the note before changing its group.')
        if group.casefold() == note.group.casefold():
            return note
        parent = self.root if group == 'Other' else self.root / group
        if parent.is_symlink():
            raise ValueError('A linked folder cannot be a Notes group.')
        return self._move(key, parent / note.path.name)

    def archive(self, key: str) -> Note:
        note = self.notes[key]
        if note.collection != 'active':
            raise ValueError('Only active notes can be archived.')
        moved = self._move(key, self.root / '.archive' / key)
        self.meta['origin'][moved.key] = key
        self._metadata()
        return moved

    def trash(self, key: str) -> Note:
        note = self.notes[key]
        if note.collection == 'trash':
            return note
        origin = self.meta['origin'].get(key, key)
        moved = self._move(key, self.root / '.trash' / origin)
        self.meta['origin'][moved.key] = origin
        self._metadata()
        return moved

    def restore(self, key: str) -> Note:
        note = self.notes[key]
        if note.collection == 'active':
            return note
        origin = self.meta['origin'].get(key) or '/'.join(key.split('/')[1:])
        destination = self._path(origin)
        moved = self._move(key, destination)
        self.meta['origin'].pop(moved.key, None)
        self._metadata()
        return moved

    def delete_permanently(self, key: str, confirmed=False) -> None:
        if not confirmed:
            raise ValueError('Permanent deletion requires explicit confirmation.')
        if self.notes[key].collection != 'trash':
            raise ValueError('Only notes in Trash can be deleted permanently.')
        path = self._path(key)
        if path.is_symlink():
            raise ValueError('Refusing to delete a link.')
        path.unlink()
        self.notes.pop(key)
        self.meta['origin'].pop(key, None)
        self.meta['pinned'].pop(key, None)
        self.meta['created'].pop(key, None)
        self.meta['view_mode'].pop(key, None)
        self._metadata()

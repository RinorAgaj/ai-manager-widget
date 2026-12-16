"""In-app notifications (the widget's bell box), never Windows toasts.

Sources (all push, nothing here polls):
  * AutomationService.notification -- job outcomes (sent, failed, needs review,
    primer done), replies to scheduled messages, sessions that stopped at a
    usage limit (with the reset time, so "Continue at reset" is one click);
  * a few app notices (errors) routed by MainWindow.
Stored in %LOCALAPPDATA%\\AIManagerPublic\\notifications.json (newest 120), so the
red dot survives a restart. The same `key` is never shown twice.
"""
import json
import time
import uuid
from typing import List, Optional

from PyQt6.QtCore import QObject, pyqtSignal

from core import app_paths
from core.fs_util import atomic_write_text

KEEP = 120
KINDS = ('reply', 'limit', 'sent', 'failed', 'review', 'primer', 'info')


class NotificationCenter(QObject):
    changed = pyqtSignal()

    def __init__(self, path=None, parent=None):
        super().__init__(parent)
        self.path = path or (app_paths.data_dir() / 'notifications.json')
        self.items: List[dict] = []
        try:
            data = json.loads(self.path.read_text(encoding='utf-8'))
            if isinstance(data, list):
                self.items = [i for i in data if isinstance(i, dict) and i.get('id')][:KEEP]
        except (OSError, ValueError):
            self.items = []

    # ------------------------------------------------------------ changes
    def add(self, event: dict) -> Optional[dict]:
        key = event.get('key')
        if key and any(i.get('key') == key for i in self.items):
            return None
        item = {'id': uuid.uuid4().hex, 'at': time.time(), 'read': False,
                'kind': event.get('kind') if event.get('kind') in KINDS else 'info',
                'title': str(event.get('title') or '')[:200], 'body': str(event.get('body') or '')[:2000],
                'key': key or '', 'session': event.get('session'), 'limit': event.get('limit')}
        self.items.insert(0, item)
        del self.items[KEEP:]
        self._save()
        return item

    def mark_all_read(self):
        if any(not i.get('read') for i in self.items):
            for item in self.items:
                item['read'] = True
            self._save()

    def remove(self, item_id: str):
        before = len(self.items)
        self.items = [i for i in self.items if i.get('id') != item_id]
        if len(self.items) != before:
            self._save()

    def clear(self):
        if self.items:
            self.items = []
            self._save()

    # ------------------------------------------------------------- queries
    def unread(self) -> int:
        return sum(1 for i in self.items if not i.get('read'))

    def _save(self):
        try:
            atomic_write_text(self.path, json.dumps(self.items, ensure_ascii=False))
        except OSError:
            pass            # notifications are a convenience; never break the app over them
        self.changed.emit()

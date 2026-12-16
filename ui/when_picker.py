"""When should it run: now / in H h M min / at HH:MM [on a date] / when an
account's usage window resets (+ N min). Shows the full local fire time."""
import time

from PyQt6.QtCore import pyqtSignal
from PyQt6.QtWidgets import (QWidget, QHBoxLayout, QVBoxLayout, QRadioButton, QButtonGroup, QSpinBox, QLineEdit,
                             QLabel, QComboBox)

from core import jobs as J
from core.config import SESSION_ACCOUNTS, profile_display_name


def _account_name(key):
    return profile_display_name(key)


class WhenPicker(QWidget):
    """Run now / in H h M min / at HH:MM [on YYYY-MM-DD] / at an account's reset.

    The reset option appears when a UsageService is given: it uses the reset
    time AI Manager already shows for that account (Codex: app-server
    metadata; Claude: last status-line observation)."""

    changed = pyqtSignal()

    def __init__(self, allow_now=True, default_minutes=120, default_time='09:00', parent=None, usage=None,
                 account=None, vertical=False):
        super().__init__(parent)
        self.usage = usage
        self.group = QButtonGroup(self)
        self.now = QRadioButton('Now' if vertical else 'Run now')
        self.after = QRadioButton('In')
        self.at = QRadioButton('At')
        self.reset = QRadioButton('When the usage window resets')
        self.hours = QSpinBox()
        self.hours.setRange(0, 9999)
        self.hours.setSuffix(' h')
        self.minutes = QSpinBox()
        self.minutes.setRange(0, 59)
        self.minutes.setSuffix(' min')
        self.hours.setValue(default_minutes // 60)
        self.minutes.setValue(default_minutes % 60)
        self.time = QLineEdit(default_time)
        self.time.setFixedWidth(78)
        self.time.setPlaceholderText('HH:MM')
        self.date = QLineEdit()
        self.date.setPlaceholderText('YYYY-MM-DD (optional)')
        self.date.setFixedWidth(180)
        self.account = QComboBox()
        for key in SESSION_ACCOUNTS:
            self.account.addItem(_account_name(key), key)
        if account:
            index = self.account.findData(account)
            if index >= 0:
                self.account.setCurrentIndex(index)
        self.window = QComboBox()
        self.window.addItem('5-hour', 'five')
        self.window.addItem('weekly', 'week')
        self.offset = QSpinBox()
        self.offset.setRange(2, 600)            # never at the reset itself: 2+ minutes after, for safety
        self.offset.setValue(3)
        self.offset.setPrefix('+ ')
        self.offset.setSuffix(' min')
        for i, b in enumerate((self.now, self.after, self.at, self.reset)):
            self.group.addButton(b, i)
        self.preview = QLabel('')
        self.preview.setObjectName('MutedText')

        def line(*widgets):
            box = QHBoxLayout()
            box.setContentsMargins(0, 0, 0, 0)
            for w in widgets:
                box.addWidget(w)
            box.addStretch()
            return box
        reset_parts = [self.reset, self.account, self.window, self.offset]
        if vertical:
            lay = QVBoxLayout(self)
            lay.setContentsMargins(0, 0, 0, 0)
            lay.setSpacing(6)
            if allow_now:
                lay.addLayout(line(self.now))
            lay.addLayout(line(self.after, self.hours, self.minutes))
            lay.addLayout(line(self.at, self.time, self.date))
            if usage is not None:
                lay.addLayout(line(*reset_parts))
            lay.addWidget(self.preview)
        else:
            lay = QHBoxLayout(self)
            lay.setContentsMargins(0, 0, 0, 0)
            for w in ([self.now] if allow_now else []) + [self.after, self.hours, self.minutes]:
                lay.addWidget(w)
            lay.addSpacing(10)
            for w in (self.at, self.time, self.date):
                lay.addWidget(w)
            if usage is not None:
                lay.addSpacing(10)
                for w in reset_parts:
                    lay.addWidget(w)
            lay.addStretch()
            lay.addWidget(self.preview)
        if not allow_now:
            self.now.hide()
        if usage is None:
            for w in reset_parts:
                w.hide()
        (self.now if allow_now else self.after).setChecked(True)
        for w in (self.hours, self.minutes, self.offset):
            w.valueChanged.connect(self._update)
        for w in (self.time, self.date):
            w.textChanged.connect(self._update)
        for w in (self.account, self.window):
            w.currentIndexChanged.connect(self._update)
        self.group.idToggled.connect(lambda *_: self._update())
        if usage is not None:
            usage.account_updated.connect(lambda *_: self._update())
        self._update()

    def total_minutes(self) -> int:
        return self.hours.value() * 60 + self.minutes.value()

    def value(self) -> dict:
        if self.now.isChecked():
            return {'mode': 'now'}
        if self.after.isChecked():
            return {'mode': 'duration', 'minutes': self.total_minutes()}
        if self.reset.isChecked():
            return {'mode': 'reset', 'account': self.account.currentData(), 'window': self.window.currentData(),
                    'offset': self.offset.value()}
        return {'mode': 'exact', 'time': self.time.text().strip(), 'date': self.date.text().strip()}

    def fire_time(self):
        """Epoch the current choice fires at (None for Now). Raises ValueError."""
        when = self.value()
        if when['mode'] == 'now':
            return None
        if when['mode'] == 'duration':
            if when['minutes'] <= 0:
                raise ValueError('Choose a delay longer than 0 minutes.')
            return time.time() + when['minutes'] * 60
        if when['mode'] == 'reset':
            from core.automation_service import reset_due
            quota = (self.usage.latest if self.usage else {}).get(when['account'])
            return reset_due(quota, when['window'], when['offset'], time.time())
        return J.next_exact_time(when['time'], None, when['date'])

    def set_account(self, account):
        index = self.account.findData(account)
        if index >= 0:
            self.account.setCurrentIndex(index)

    def _update(self):
        try:
            due = self.fire_time()
            self.preview.setText('Immediately' if due is None else 'Fires ' + J.format_local(due))
            self.preview.setObjectName('MutedText')
        except ValueError as error:
            self.preview.setText(str(error))
        self.changed.emit()

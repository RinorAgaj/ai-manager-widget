"""Reusable jobs table: pending/running/recent jobs of selected kinds."""
import os
import time

from PyQt6.QtCore import Qt, QTimer, pyqtSignal
from PyQt6.QtGui import QColor
from PyQt6.QtWidgets import (QWidget, QVBoxLayout, QPushButton, QMessageBox, QTableWidget, QTableWidgetItem,
                             QHeaderView, QAbstractItemView, QDialog, QDialogButtonBox, QPlainTextEdit)

from core import jobs as J, launch
from ui.components import section, row

STATE_COLORS = {J.SCHEDULED: '#89b4fa', J.DISPATCHING: '#f9e2af', J.SPAWNING: '#f9e2af', J.LAUNCHED: '#a6e3a1',
                J.RUNNING: '#a6e3a1', J.EXITED: '#9399b2', J.COMPLETED: '#a6e3a1', J.FAILED: '#f38ba8',
                J.CANCELLED: '#9399b2', J.MISSED: '#fab387', J.BLOCKED: '#f38ba8', J.UNCERTAIN: '#fab387',
                J.EXPIRED: '#9399b2'}


class JobsPanel(QWidget):
    status = pyqtSignal(str)

    def __init__(self, automation, kinds, title, subtitle, parent=None):
        super().__init__(parent)
        self.automation, self.kinds = automation, set(kinds)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.addWidget(self._build(title, subtitle))
        self._dirty = False
        automation.jobs_changed.connect(self._jobs_changed)
        self.timer = QTimer(self)
        self.timer.timeout.connect(self._tick)
        self.timer.start(1000)
        self.refresh_jobs()

    def _jobs_changed(self):
        """Rebuild the table now if it is on screen, else when it is next shown."""
        if self.isVisible():
            self.refresh_jobs()
        else:
            self._dirty = True

    def showEvent(self, event):  # noqa: N802
        super().showEvent(event)
        if self._dirty:
            self.refresh_jobs()

    # ================================================================= Jobs
    def _build(self, title, subtitle):
        frame, body = section(title, subtitle)
        self.pause_btn = QPushButton('Pause all automations')
        self.pause_btn.setCheckable(True)
        self.pause_btn.toggled.connect(self.automation.set_paused)
        self.pause_btn.setChecked(self.automation.core.paused)
        cancel_all = QPushButton('Cancel all pending')
        cancel_all.setObjectName('DangerButton')
        cancel_all.clicked.connect(self._cancel_all)
        body.addLayout(row(self.pause_btn, cancel_all, None))
        self.jobs_table = QTableWidget(0, 6)
        self.jobs_table.setHorizontalHeaderLabels(('Kind', 'Job', 'State', 'Fires at', 'Remaining', 'Outcome'))
        self.jobs_table.verticalHeader().hide()
        self.jobs_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.jobs_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.jobs_table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.jobs_table.setMinimumHeight(220)
        head = self.jobs_table.horizontalHeader()
        for c in (0, 2, 3, 4):
            head.setSectionResizeMode(c, QHeaderView.ResizeMode.ResizeToContents)
        head.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        head.setSectionResizeMode(5, QHeaderView.ResizeMode.Stretch)
        self.jobs_table.doubleClicked.connect(self._details)
        body.addWidget(self.jobs_table)
        cancel = QPushButton('Cancel selected')
        approve = QPushButton('Approve && run now')
        self.duplicate_btn = duplicate = QPushButton('Duplicate (run in 1 min)')
        details = QPushButton('Details…')
        cancel.clicked.connect(lambda: self._job_action('cancel'))
        approve.clicked.connect(lambda: self._job_action('approve'))
        duplicate.clicked.connect(lambda: self._job_action('duplicate'))
        details.clicked.connect(self._details)
        body.addLayout(row(cancel, approve, duplicate, details, None))
        return frame

    def _selected_job_id(self):
        rows = self.jobs_table.selectionModel().selectedRows()
        return self.jobs_table.item(rows[0].row(), 0).data(Qt.ItemDataRole.UserRole) if rows else None

    def _job_action(self, action):
        job_id = self._selected_job_id()
        if not job_id:
            return
        job = self.automation.store.get(job_id)
        if action == 'cancel':
            if not self.automation.cancel(job_id):
                QMessageBox.information(self, 'Cancel', 'This job is already launching or finished; nothing to cancel. '
                                        'Running agent terminals are never closed by AI Manager.')
        elif action == 'approve':
            if job.state not in J.REVIEW_STATES:
                QMessageBox.information(self, 'Approve', 'Only missed, blocked or uncertain jobs need approval.')
                return
            text = f'{job.title}\n\n{job.outcome}\n\nRun it now?'
            if job.state == J.UNCERTAIN:
                text += '\n\nCheck first whether a terminal already opened for this job — approving may start a second launch.'
            if QMessageBox.question(self, 'Approve job', text, defaultButton=QMessageBox.StandardButton.No) == \
                    QMessageBox.StandardButton.Yes:
                self.automation.approve(job_id)
        elif action == 'duplicate':
            if job.kind != J.KIND_AGENT:
                QMessageBox.information(self, 'Duplicate', 'Only agent jobs can be duplicated.')
                return
            confirmation = ''
            if self.automation.needs_confirmation(job_id):
                if QMessageBox.warning(self, 'Duplicate full-access job',
                                       'This job runs with FULL ACCESS. Confirm again for the new run?',
                                       QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
                                       QMessageBox.StandardButton.Cancel) != QMessageBox.StandardButton.Yes:
                    return
                confirmation = (f"Full access re-confirmed by {os.environ.get('USERNAME', 'user')} "
                                f"at {J.format_local(time.time())}")
            try:
                new = self.automation.duplicate(job_id, {'mode': 'duration', 'minutes': 1}, confirmation)
            except ValueError as error:
                QMessageBox.warning(self, 'Duplicate', str(error))
                return
            if new:
                self.status.emit(f'Duplicated: {new.title} — {new.local_text}')
        self.refresh_jobs()

    def _details(self, *_):
        job_id = self._selected_job_id()
        if not job_id:
            return
        job = self.automation.store.get(job_id)
        lines = [job.title, f'State: {job.state}', f'Fires at: {job.local_text}', f'Outcome: {job.outcome or "—"}']
        if job.kind == J.KIND_AGENT and not job.payload.get('_unreadable'):
            spec = launch.LaunchSpec.from_dict(job.payload['spec'])
            lines += ['', 'Command preview:', launch.preview(spec), '', 'Prompt:', spec.prompt or '(none)']
        if job.confirmation:
            lines += ['', job.confirmation]
        lines += ['', 'History:'] + job.events
        dialog = QDialog(self)
        dialog.setWindowTitle('Job details')
        dialog.resize(720, 480)
        lay = QVBoxLayout(dialog)
        text = QPlainTextEdit('\n'.join(lines))
        text.setReadOnly(True)
        lay.addWidget(text)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        buttons.rejected.connect(dialog.reject)
        lay.addWidget(buttons)
        dialog.exec()

    def _cancel_all(self):
        if QMessageBox.question(self, 'Cancel all pending', 'Cancel every pending automation? Running agents keep running.',
                                defaultButton=QMessageBox.StandardButton.No) == QMessageBox.StandardButton.Yes:
            count = self.automation.cancel_all_pending()
            self.status.emit(f'Cancelled {count} pending job(s).')

    def refresh_jobs(self):
        self._dirty = False
        selected = self._selected_job_id()
        jobs = self.automation.store.list(kinds=self.kinds)
        order = {J.SCHEDULED: 0, J.MISSED: 1, J.BLOCKED: 1, J.UNCERTAIN: 1, J.DISPATCHING: 2, J.SPAWNING: 2,
                 J.LAUNCHED: 3, J.RUNNING: 3}
        jobs.sort(key=lambda j: (order.get(j.state, 9), j.due_at if j.state == J.SCHEDULED else -j.updated_at))
        jobs = jobs[:80]
        self.jobs_table.setRowCount(len(jobs))
        for r, job in enumerate(jobs):
            remaining = J.format_remaining(self.automation.remaining(job)) if job.state == J.SCHEDULED else ''
            values = (job.kind, job.title, job.state, job.local_text, remaining, job.outcome)
            for c, value in enumerate(values):
                item = QTableWidgetItem(value)
                item.setToolTip(value)
                if c == 0:
                    item.setData(Qt.ItemDataRole.UserRole, job.id)
                if c == 2:
                    item.setForeground(QColor(STATE_COLORS.get(job.state, '#cdd6f4')))
                self.jobs_table.setItem(r, c, item)
            if job.id == selected:
                self.jobs_table.selectRow(r)
        self.pause_btn.blockSignals(True)
        self.pause_btn.setChecked(self.automation.core.paused)
        self.pause_btn.setText('Automations paused — click to resume' if self.automation.core.paused else 'Pause all automations')
        self.pause_btn.blockSignals(False)

    def _tick(self):
        if not self.isVisible():
            return
        for r in range(self.jobs_table.rowCount()):
            item = self.jobs_table.item(r, 2)
            if item and item.text() == J.SCHEDULED:
                job = self.automation.store.get(self.jobs_table.item(r, 0).data(Qt.ItemDataRole.UserRole),
                                                events=False)
                if job:
                    self.jobs_table.item(r, 4).setText(J.format_remaining(self.automation.remaining(job)))

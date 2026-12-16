"""
Modern Dark Theme QSS and Color Constants for AI Manager
"""

DARK_STYLESHEET = """
QMainWindow {
    background-color: #11111b;
    color: #cdd6f4;
}

QWidget {
    font-family: 'Segoe UI', 'SF Pro Text', -apple-system, sans-serif;
    font-size: 13px;
    color: #cdd6f4;
}

QScrollBar:vertical {
    border: none;
    background: #181825;
    width: 10px;
    margin: 0px;
    border-radius: 5px;
}

QScrollBar::handle:vertical {
    background: #45475a;
    min-height: 25px;
    border-radius: 5px;
}

QScrollBar::handle:vertical:hover {
    background: #585b70;
}

QScrollBar::add-page, QScrollBar::sub-page {
    background: none;
}

QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {
    height: 0px;
}

QScrollBar:horizontal {
    border: none;
    background: #181825;
    height: 10px;
    margin: 0px;
    border-radius: 5px;
}

QScrollBar::handle:horizontal {
    background: #45475a;
    min-width: 25px;
    border-radius: 5px;
}

QScrollBar::handle:horizontal:hover {
    background: #585b70;
}

QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal {
    width: 0px;
}

QLineEdit {
    background-color: #1e1e2e;
    border: 1px solid #313244;
    border-radius: 6px;
    padding: 6px 12px;
    color: #cdd6f4;
    selection-background-color: #89b4fa;
    selection-color: #11111b;
}

QLineEdit:focus {
    border: 1px solid #89b4fa;
    background-color: #24273a;
}

QPushButton {
    background-color: #313244;
    border: 1px solid #45475a;
    border-radius: 6px;
    padding: 6px 14px;
    color: #cdd6f4;
    font-weight: 500;
}

QPushButton:hover {
    background-color: #45475a;
    border: 1px solid #585b70;
}

QPushButton:pressed {
    background-color: #585b70;
}

QPushButton:disabled {
    background-color: #1e1e2e;
    color: #6c7086;
    border: 1px solid #313244;
}

QPushButton#PrimaryButton {
    background-color: #89b4fa;
    color: #11111b;
    border: 1px solid #74c7ec;
    font-weight: 600;
}

QPushButton#PrimaryButton:hover {
    background-color: #b4befe;
    border: 1px solid #89b4fa;
}

QPushButton#SuccessButton {
    background-color: #a6e3a1;
    color: #11111b;
    border: 1px solid #94e2d5;
    font-weight: 600;
}

QPushButton#SuccessButton:hover {
    background-color: #94e2d5;
}

QComboBox {
    background-color: #1e1e2e;
    border: 1px solid #313244;
    border-radius: 6px;
    padding: 6px 12px;
    color: #cdd6f4;
    min-width: 120px;
}

QComboBox:hover {
    border: 1px solid #585b70;
}

QComboBox:focus {
    border: 1px solid #89b4fa;
}

QComboBox::drop-down {
    border: none;
    padding-right: 8px;
}

QComboBox QAbstractItemView {
    background-color: #1e1e2e;
    border: 1px solid #313244;
    border-radius: 6px;
    color: #cdd6f4;
    selection-background-color: #45475a;
    selection-color: #cdd6f4;
    outline: none;
    padding: 4px;
}

QTableWidget {
    background-color: #181825;
    border: 1px solid #313244;
    border-radius: 8px;
    gridline-color: #262738;
    color: #cdd6f4;
    selection-background-color: #3b3e5b;
    selection-color: #f5e0dc;
    outline: none;
}

QTableWidget::item {
    padding: 6px 10px;
    border-bottom: 1px solid #242638;
}

QTableWidget::item:selected {
    background-color: #3b3e5b;
    color: #ffffff;
}

QTableWidget::item:hover {
    background-color: #24273a;
}

QHeaderView::section {
    background-color: #1e1e2e;
    color: #a6adc8;
    padding: 8px 10px;
    border: none;
    border-bottom: 2px solid #313244;
    font-weight: 600;
    font-size: 12px;
    text-transform: uppercase;
}

QHeaderView::section:hover {
    background-color: #282a36;
    color: #cdd6f4;
}

QMenu {
    background-color: #1e1e2e;
    border: 1px solid #313244;
    border-radius: 8px;
    padding: 6px;
}

QMenu::item {
    padding: 7px 24px 7px 12px;
    border-radius: 4px;
    color: #cdd6f4;
}

QMenu::item:selected {
    background-color: #313244;
    color: #89b4fa;
}

QMenu::separator {
    height: 1px;
    background: #313244;
    margin: 4px 6px;
}

QStatusBar {
    background-color: #11111b;
    border-top: 1px solid #242638;
    color: #a6adc8;
    font-size: 12px;
    padding: 4px 10px;
}

QToolTip {
    background-color: #1e1e2e;
    color: #cdd6f4;
    border: 1px solid #45475a;
    border-radius: 4px;
    padding: 4px 8px;
    font-size: 12px;
}
"""

DARK_STYLESHEET += """
QTableView {
    background-color: #181825;
    alternate-background-color: #1c1c2c;
    border: 1px solid #313244;
    border-radius: 8px;
    color: #cdd6f4;
    selection-background-color: #3b3e5b;
    selection-color: #ffffff;
    outline: none;
}
QTableView::item { padding: 5px 8px; }

QListWidget#Sidebar {
    background-color: #181825;
    border: none;
    border-right: 1px solid #262738;
    padding: 10px 6px;
    outline: none;
    font-size: 13px;
}
QListWidget#Sidebar::item {
    padding: 10px 14px;
    margin: 2px 0px;
    border-radius: 8px;
    color: #a6adc8;
}
QListWidget#Sidebar::item:selected {
    background-color: #313244;
    color: #cdd6f4;
    border-left: 3px solid #89b4fa;
}
QListWidget#Sidebar::item:hover:!selected { background-color: #24273a; }

QLabel#PageTitle { font-size: 20px; font-weight: 800; color: #cdd6f4; }
QLabel#PageSubtitle { font-size: 12px; color: #a6adc8; }
QLabel#SectionTitle { font-size: 12px; font-weight: 800; color: #89b4fa; letter-spacing: 0.8px; }
QLabel#MutedText { color: #7f849c; font-size: 12px; }
QLabel#WarningText { color: #f9e2af; font-size: 12px; }
QLabel#DangerText { color: #f38ba8; font-size: 12px; font-weight: 600; }
QLabel#OkText { color: #a6e3a1; font-size: 12px; }

QFrame#Section {
    background-color: #1e1e2e;
    border: 1px solid #313244;
    border-radius: 10px;
}
QFrame#Section QLabel { background: transparent; border: none; }
QFrame#Banner {
    background-color: #2b2433;
    border: 1px solid #f9e2af;
    border-radius: 8px;
}
QFrame#Banner QLabel { background: transparent; border: none; color: #f9e2af; }

QPushButton#DangerButton {
    background-color: #45273a;
    color: #f38ba8;
    border: 1px solid #f38ba8;
    font-weight: 600;
}
QPushButton#DangerButton:hover { background-color: #5a2d45; }
QPushButton#DangerButton:disabled { background-color: #1e1e2e; color: #6c7086; border: 1px solid #313244; }

QPlainTextEdit, QTextEdit, QSpinBox, QDateTimeEdit, QTimeEdit {
    background-color: #1e1e2e;
    border: 1px solid #313244;
    border-radius: 6px;
    padding: 4px 8px;
    color: #cdd6f4;
    selection-background-color: #89b4fa;
    selection-color: #11111b;
}
QPlainTextEdit:focus, QSpinBox:focus, QTimeEdit:focus, QDateTimeEdit:focus { border: 1px solid #89b4fa; }
QRadioButton, QCheckBox { spacing: 6px; color: #cdd6f4; }
QScrollArea { border: none; background: transparent; }
QScrollArea > QWidget > QWidget { background: transparent; }
"""


def get_progress_bar_style(remaining_percent: float) -> str:
    """
    Returns dynamic QSS stylesheet for progress bar based on REMAINING percentage:
    - > 50%: Mint Green
    - 25% - 50%: Yellow / Amber
    - 10% - 25%: Orange / Peach
    - < 10%: Crimson Red
    """
    if remaining_percent >= 50.0:
        chunk_color = "#a6e3a1"  # Mint Green (>50% remaining)
    elif remaining_percent >= 25.0:
        chunk_color = "#f9e2af"  # Yellow / Amber (25-50% remaining)
    elif remaining_percent >= 10.0:
        chunk_color = "#fab387"  # Orange / Peach (10-25% remaining)
    else:
        chunk_color = "#f38ba8"  # Crimson Red (<10% remaining)

    return f"""
    QProgressBar {{
        background-color: #313244;
        border: none;
        border-radius: 5px;
        height: 10px;
        text-align: center;
        qproperty-textVisible: 0;
    }}
    QProgressBar::chunk {{
        background-color: {chunk_color};
        border-radius: 5px;
    }}
    """

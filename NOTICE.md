# AI Manager + Widget

Copyright 2026 RinorAgaj and AI Manager contributors.

The application, build scripts, icon renderer and helper scripts are licensed under [GPL-3.0-only](LICENSE) and come without warranty. The Windows icon is rendered by [tools/make_icon.py](tools/make_icon.py) using [ui/brand.py](ui/brand.py).

AI Manager + Widget is an independent project. Product names identify the tools it supports.

## Windows installer

The v5.0.0 online installer contains the application's readable Python code, helper scripts, icons, documentation, license texts and NSIS installation logic. The matching [source tree and build scripts](https://github.com/RinorAgaj/ai-manager-widget/tree/v5.0.0) are available with the release. A copy of the GPL is installed as LICENSE.

Setup uses NSIS 3.11 with zlib compression. See [the NSIS license](licenses/NSIS.txt) and [upstream terms](https://nsis.sourceforge.io/License). The installer does not contain the Python interpreter, PyQt, Qt, Microsoft runtime DLLs or provider tools.

## Packages fetched during setup

Setup retrieves the following archives directly from Python.org and PyPI. The [manifest](https://github.com/RinorAgaj/ai-manager-widget/blob/v5.0.0/installer/runtime.lock) records each URL and SHA-256 digest. The packages are extracted into the application's private runtime directory. Their license files and metadata remain there.

* [CPython 3.13.17](https://www.python.org/downloads/release/python-31317/) uses the Python Software Foundation license and includes third-party components. See runtime/LICENSE.txt for this version.
* [PyQt6 6.11.0](https://pypi.org/project/PyQt6/6.11.0/) uses the GPLv3 option. See [PyQt6](licenses/pyqt6.txt) and [SIP 13.13.1](licenses/pyqt6_sip.txt).
* [PyQt6-Qt6 6.11.2](https://pypi.org/project/PyQt6-Qt6/6.11.2/) supplies the dynamically loaded Qt libraries and plugins. See [LGPLv3](licenses/LGPL-3.0.txt), [Qt sources](https://download.qt.io/archive/qt/6.11/6.11.2/) and [third-party notices](https://doc.qt.io/qt-6.11/licenses-used-in-qt.html). Users may replace compatible libraries in runtime/PyQt6/Qt6 and reverse engineer the application to debug changes to those libraries.
* [Mistune 3.1.4](https://pypi.org/project/mistune/3.1.4/) uses the [BSD license](licenses/mistune.txt).

The application does not include the agent CLIs, Git, GitHub CLI, Node, jq or AutoHotkey interpreter. Each is installed separately under its own terms.

## Other builds

The optional local build.py workflow uses Python 3.12.7 and PyInstaller 6.22.2. See [Python](licenses/Python.txt) and [PyInstaller](licenses/pyinstaller.txt). Before distributing an offline bundle, review the exact runtime files, redistribution permissions, notices and corresponding sources for that build.

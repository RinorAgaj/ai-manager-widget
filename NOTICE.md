# AI Manager + Widget

Copyright 2026 RinorAgaj and AI Manager contributors.

The application, build scripts, icon renderer and helper scripts are licensed under [GPL-3.0-only](LICENSE) and come without warranty. The Windows icon is rendered by [tools/make_icon.py](tools/make_icon.py) using [ui/brand.py](ui/brand.py).

AI Manager + Widget is an independent project. Product names identify the tools it supports.

## Source repository

The repository contains the application source, build instructions and third-party notices. The Windows installer and its bundled dependencies are built separately. See the [README](README.md) for setup and build instructions.

## Runtime and build materials

* Python 3.12.7 includes its standard library and Windows extensions under the PSF terms and additional notices in licenses/Python.txt. [CPython sources](https://www.python.org/downloads/release/python-3127/).
* [PyQt6](https://www.riverbankcomputing.com/software/pyqt/intro) 6.11.0 is GPLv3 here. See licenses/pyqt6.txt and licenses/pyqt6_sip.txt for the bindings and SIP runtime. [Binding source](https://pypi.org/project/PyQt6/6.11.0/#files) and [SIP runtime](https://pypi.org/project/PyQt6-sip/13.13.1/#files).
* PyQt6-Qt6 6.11.2 provides dynamically loaded Qt 6 libraries and plugins. See licenses/pyqt6_qt6.txt and licenses/LGPL-3.0.txt. [Qt sources](https://download.qt.io/archive/qt/6.11/6.11.2/) and [third-party information](https://doc.qt.io/qt-6.11/licenses-used-in-qt.html). Qt is replaceable in _internal/PyQt6/Qt6. Users may modify and replace the libraries and reverse engineer the application to debug these modifications. Keep compatible DLL names and ABI. Rebuild with the documented scripts for other versions.
* Mistune 3.1.4 is BSD licensed. See licenses/mistune.txt. [Source](https://pypi.org/project/mistune/3.1.4/).
* The unchanged [PyInstaller](https://pyinstaller.org/en/stable/license.html) 6.22.2 bootloader uses the distribution exception in licenses/pyinstaller.txt. [NSIS](https://nsis.sourceforge.io/License) 3.11 uses zlib compression for this installer. See licenses/NSIS.txt.
* No provider CLI, Git, GitHub CLI, Node, jq or AutoHotkey interpreter is included. These are separate optional installations with their own terms. The AutoHotkey v2 helper is shipped as readable source.
* Microsoft runtime DLLs, OpenSSL, SQLite, libffi and Qt plugin dependencies are part of the upstream Windows runtime distributions. Their separate obligations still apply.

## Before distributing a Windows build

Binary distribution is pending review. Confirm the rights to any inherited code, artwork and helper scripts. Check Microsoft runtime redistribution permissions and inventory the files in the final installer, including Qt plugins, codecs, Python components and runtime libraries.

Provide the applicable notices, complete matching source and build materials for the distributed components. The upstream links above are references only. See the [release checklist](README.md#release-checklist).

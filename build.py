"""Build AI Manager + Widget into dist/AIManagerPublic/ (does NOT deploy it).

Run with the project environment:  .venv\\Scripts\\python build.py
Build the per-user installer with tools/package.py.
"""
import hashlib
import os
import subprocess
import sys


def build():
    base_dir = os.path.dirname(os.path.abspath(__file__))
    print("=" * 60)
    print("Building AI Manager + Widget (PyInstaller, AIManager.spec)")
    print("Interpreter:", sys.executable)
    print("=" * 60)
    res = subprocess.run([sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean", "AIManager.spec"],
                         cwd=base_dir)
    folder = os.path.join(base_dir, "dist", "AIManagerPublic")
    exe_path = os.path.join(folder, "AIManagerPublic.exe")
    if res.returncode == 0 and os.path.exists(exe_path):
        digest = hashlib.sha256(open(exe_path, "rb").read()).hexdigest()
        size = sum(os.path.getsize(os.path.join(root, f)) for root, _d, files in os.walk(folder) for f in files)
        print("=" * 60)
        print(f"BUILD SUCCESSFUL: {folder} ({size / 1048576:.1f} MB)")
        print(f"AIManagerPublic.exe SHA-256: {digest}")
        print("=" * 60)
        return 0
    print("Build failed with return code:", res.returncode)
    return res.returncode or 1


if __name__ == "__main__":
    sys.exit(build())

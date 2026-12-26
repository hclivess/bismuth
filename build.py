#!/usr/bin/env python3
"""
Build a self-contained node (no Python required on the target) using PyInstaller, then package it as
    dist/bismuth-node-<version>-<os>-<arch>.zip      (Windows)
    dist/bismuth-node-<version>-<os>-<arch>.tar.gz   (Linux / macOS, keeps exec bits)

Usage:  python build.py            (run from the repository root)
Needs:  pip install -r requirements-node.txt pyinstaller
"""
import hashlib
import os
import platform
import re
import shlex
import shutil
import subprocess
import sys
import tarfile
import zipfile

ROOT = os.path.dirname(os.path.abspath(__file__))
APP_NAME = "bismuth-node"
APP_DESCRIPTION = "Bismuth cryptocurrency node"

BUILD_DIR = os.path.join(ROOT, "build")
DIST_DIR = os.path.join(ROOT, "dist")
# what a node reads from the folder it runs in, plus the texts and the icon
EXTRA_FILES = ("README.md", "RELEASE_NOTES.md", "LICENSE", "license.txt", "icon.ico", "config.toml.example",
               "mandatory_message.json", "peers.txt", "suggested_peers.txt")


def read_version() -> str:
    """The version is node.VERSION; importing the node for it would start loading its config."""
    with open(os.path.join(ROOT, "node.py"), encoding="utf-8") as fh:
        return re.search(r'^VERSION = "([\d.]+)"', fh.read(), re.M).group(1)


APP_VERSION = read_version()


def os_tag() -> str:
    return {"windows": "windows", "linux": "linux", "darwin": "macos"}.get(
        platform.system().lower(), platform.system().lower())


def arch_tag() -> str:
    machine = platform.machine().lower()
    return {"amd64": "x64", "x86_64": "x64", "arm64": "arm64", "aarch64": "arm64"}.get(machine, machine)


VERSION_INFO_TEMPLATE = """\
# Windows version resource. An executable with no publisher/product metadata looks like malware to
# SmartScreen and to antivirus heuristics; this does not replace a signature, but it is the cheap half.
VSVersionInfo(
  ffi=FixedFileInfo(filevers=%(vers)s, prodvers=%(vers)s, mask=0x3f, flags=0x0, OS=0x40004,
                    fileType=0x1, subtype=0x0, date=(0, 0)),
  kids=[
    StringFileInfo([StringTable("040904B0", [
      StringStruct("CompanyName", "%(author)s"),
      StringStruct("FileDescription", "%(description)s"),
      StringStruct("FileVersion", "%(version)s"),
      StringStruct("InternalName", "%(name)s"),
      StringStruct("LegalCopyright", "%(copyright)s"),
      StringStruct("OriginalFilename", "%(name)s.exe"),
      StringStruct("ProductName", "%(name)s"),
      StringStruct("ProductVersion", "%(version)s"),
    ])]),
    VarFileInfo([VarStruct("Translation", [1033, 1200])]),
  ]
)
"""


def write_version_info() -> str:
    """Windows version resource for the .exe, generated from node.VERSION and license.txt (returns its path)."""
    parts = [int(p) for p in APP_VERSION.split(".")][:4]
    parts += [0] * (4 - len(parts))
    with open(os.path.join(ROOT, "license.txt"), encoding="utf-8") as fh:
        copyright_line = next(line.strip() for line in fh if line.startswith("Copyright"))
    author = re.sub(r"^copyright\s*(\(c\))?\s*\d{4}\s*", "", copyright_line, flags=re.I)
    os.makedirs(BUILD_DIR, exist_ok=True)
    path = os.path.join(BUILD_DIR, "version_info.txt")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(VERSION_INFO_TEMPLATE % {
            "vers": tuple(parts), "version": APP_VERSION, "name": APP_NAME, "author": author,
            "description": APP_DESCRIPTION, "copyright": copyright_line})
    return path


def pyinstaller_command() -> list:
    cmd = [
        sys.executable, "-m", "PyInstaller",
        "--noconfirm", "--clean", "--onedir", "--console", "--noupx",
        f"--name={APP_NAME}",
        f"--distpath={os.path.join(BUILD_DIR, 'out')}",
        f"--workpath={os.path.join(BUILD_DIR, 'work')}",
        f"--specpath={BUILD_DIR}",
        "--collect-all=Cryptodome", "--collect-all=coincurve", "--collect-all=lmdb", "--collect-all=dilithium_py",
        # imported by name at run time (polysign/signerfactory.py)
        "--collect-submodules=polysign", "--collect-submodules=ed25519",
        # plugins are loaded from a folder, so nothing imports them or token_index; PluginManager falls back to the
        # bundled folder when there is no ./plugins where the node runs
        f"--add-data={os.path.join(ROOT, 'plugins')}{os.pathsep}plugins", "--hidden-import=token_index",
        f"--add-data={os.path.join(ROOT, 'bip39_english.txt')}{os.pathsep}.",
        "--exclude-module=tkinter", "--exclude-module=matplotlib", "--exclude-module=numpy",
        "--exclude-module=PySide6", "--exclude-module=pytest",
    ]
    if platform.system() != "Darwin":
        cmd.append(f"--icon={os.path.join(ROOT, 'icon.ico')}")
    if platform.system() == "Windows":
        cmd.append(f"--version-file={write_version_info()}")
    cmd.append(os.path.join(ROOT, "node.py"))
    return cmd


def sign(out_dir: str) -> None:
    """
    Authenticode-sign the executable when SIGN_COMMAND is set (Windows releases).

    SIGN_COMMAND is a full command line with {file} where the path goes, e.g.
        signtool sign /fd SHA256 /tr http://timestamp.digicert.com /td SHA256 /f cert.pfx /p PASS {file}
    A failing signature fails the build - a release must never go out silently unsigned.
    """
    command = os.environ.get("SIGN_COMMAND", "").strip()
    if not command:
        return
    exe = os.path.join(out_dir, f"{APP_NAME}.exe" if platform.system() == "Windows" else APP_NAME)
    if not os.path.exists(exe):
        raise SystemExit(f"SIGN_COMMAND is set but {exe} does not exist")
    print(f"Signing {exe}", flush=True)      # never the command line itself: it carries the key password
    if platform.system() == "Windows":
        # let Windows parse the command line - signtool lives under "C:\Program Files (x86)\..."
        result = subprocess.run(command.replace("{file}", f'"{exe}"'))
    else:
        result = subprocess.run([part.replace("{file}", exe) for part in shlex.split(command)])
    if result.returncode:
        raise SystemExit(f"signing failed with exit code {result.returncode}")


def checksum(archive: str) -> str:
    """Write <archive>.sha256 next to the archive so downloads can be verified"""
    digest = hashlib.sha256()
    with open(archive, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    path = archive + ".sha256"
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(f"{digest.hexdigest()}  {os.path.basename(archive)}\n")
    return path


def package(out_dir: str) -> str:
    os.makedirs(DIST_DIR, exist_ok=True)
    stem = f"{APP_NAME}-{APP_VERSION}-{os_tag()}-{arch_tag()}"
    for name in EXTRA_FILES:
        shutil.copy2(os.path.join(ROOT, name), os.path.join(out_dir, name))
    if platform.system() == "Windows":
        archive = os.path.join(DIST_DIR, stem + ".zip")
        with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as zf:
            for folder, _dirs, files in os.walk(out_dir):
                for fn in files:
                    full = os.path.join(folder, fn)
                    zf.write(full, os.path.join(stem, os.path.relpath(full, out_dir)))
    else:
        archive = os.path.join(DIST_DIR, stem + ".tar.gz")
        with tarfile.open(archive, "w:gz") as tf:
            tf.add(out_dir, arcname=stem)
    return archive


def main():
    os.chdir(ROOT)
    if "--checksum" in sys.argv:
        # CI re-runs this on an archive that came back signed from a signing service: the bytes changed,
        # so the .sha256 written at packaging time no longer matches what people download.
        for archive in sys.argv[sys.argv.index("--checksum") + 1:]:
            print(f"Checksum: {checksum(archive)}")
        return
    shutil.rmtree(BUILD_DIR, ignore_errors=True)
    cmd = pyinstaller_command()
    print("Running:", " ".join(cmd), flush=True)
    subprocess.run(cmd, check=True)
    out_dir = os.path.join(BUILD_DIR, "out", APP_NAME)
    sign(out_dir)
    archive = package(out_dir)
    print(f"\nBuilt {archive} ({os.path.getsize(archive) / (1024 * 1024):.1f} MB)")
    print(f"Checksum: {checksum(archive)}")


if __name__ == "__main__":
    main()

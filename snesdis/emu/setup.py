"""setup.py -- fetch the pinned emulator into tools/ext/ (gitignored).

    python tools/emu/setup.py            download + verify + unpack (idempotent)
    python tools/emu/setup.py --force    re-download even if present
    python tools/emu/setup.py --dest DIR unpack somewhere else (used to test this script)

Emulator: Mesen 2.1.1 (Windows build), from the official GitHub release page
https://github.com/SourMesen/Mesen2/releases/tag/2.1.1 . The archive is verified against a
pinned SHA-256 before it is unpacked. Mesen needs the .NET 8 desktop runtime.

The unpack directory gets a `settings.json`, which makes Mesen "portable": everything it
writes (extracted native DLLs, save states, battery saves, logs) stays inside
tools/ext/mesen/ instead of the user's Documents folder. run.py gives every emulator
instance its own copy of that directory layout (see run.py) so parallel runs cannot
share state.

The release zip holds one file, Mesen.exe; the emulation core (MesenCore.dll) is packed
inside it and Mesen unpacks it on first start. This script triggers that with
`Mesen.exe --testrunner` and no ROM: the test-runner branch of Mesen's Program.Main unpacks
the dependencies, finds nothing to run and exits without ever creating the Avalonia
application (no window, no audio device). settings.json is written BEFORE that launch;
without it Mesen would open its first-run configuration dialog.
"""
import hashlib
import json
import os
import subprocess
import sys
import urllib.request
import zipfile

from snesdis import cli
from snesdis.toolchain import EXT_ROOT as EXT

VERSION = "2.1.1"
URL = "https://github.com/SourMesen/Mesen2/releases/download/2.1.1/Mesen_2.1.1_Windows.zip"
SHA256 = "23ccc2bc060b663c68dad3a8c5d6da7d23a50f872d04f135bafa2b04ff7d5cbe"
SIZE = 34058170

DEST = os.path.join(EXT, "mesen")
ZIP = os.path.join(EXT, "Mesen_%s_Windows.zip" % VERSION)
EXE = os.path.join(DEST, "Mesen.exe")


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for blk in iter(lambda: f.read(1 << 20), b""):
            h.update(blk)
    return h.hexdigest()


def main(argv=None):
    global DEST, EXE
    ap = cli.parser(__doc__)
    ap.add_argument("--force", action="store_true", help="download again even if present")
    ap.add_argument("--dest", metavar="DIR", help="unpack somewhere else")
    args = ap.parse_args(argv)
    force = args.force
    if args.dest:
        DEST = os.path.abspath(args.dest)
        EXE = os.path.join(DEST, "Mesen.exe")
    os.makedirs(EXT, exist_ok=True)
    if force or not (os.path.exists(ZIP) and sha256(ZIP) == SHA256):
        print("downloading", URL)
        req = urllib.request.Request(URL, headers={"User-Agent": "python-urllib"})
        with urllib.request.urlopen(req) as r, open(ZIP + ".part", "wb") as f:
            while True:
                blk = r.read(1 << 20)
                if not blk:
                    break
                f.write(blk)
        got = sha256(ZIP + ".part")
        if got != SHA256:
            os.remove(ZIP + ".part")
            sys.exit("SHA-256 mismatch: got %s, pinned %s" % (got, SHA256))
        os.replace(ZIP + ".part", ZIP)
    print("archive ok:", ZIP, sha256(ZIP))
    os.makedirs(DEST, exist_ok=True)
    if force or not os.path.exists(EXE):
        with zipfile.ZipFile(ZIP) as z:
            for info in z.infolist():
                # refuse path traversal; the release holds a flat list of files
                name = info.filename.replace("\\", "/")
                if name.startswith("/") or ".." in name.split("/"):
                    sys.exit("unsafe path in archive: " + info.filename)
            z.extractall(DEST)
    marker = os.path.join(DEST, "settings.json")
    if not os.path.exists(marker):
        # presence of settings.json next to the exe = portable mode (home folder = exe folder)
        with open(marker, "w") as f:
            json.dump({}, f)
    core = os.path.join(DEST, "MesenCore.dll")
    if not os.path.exists(core):
        # unpack the embedded core; headless (see module docstring), exits by itself
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            subprocess.run([EXE, "--testrunner"], cwd=DEST, timeout=120, creationflags=flags,
                           stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except subprocess.TimeoutExpired:
            sys.exit("Mesen.exe --testrunner did not exit within 120 s (it was stopped)")
        if not os.path.exists(core):
            sys.exit("MesenCore.dll was not unpacked; is the .NET 8 desktop runtime installed?")
    with open(os.path.join(DEST, "VERSION.txt"), "w") as f:
        f.write("Mesen %s\n%s\nsha256 %s\nMesenCore.dll sha256 %s\n" % (VERSION, URL, SHA256, sha256(core)))
    print("emulator ready:", EXE)
    print("core:", core)

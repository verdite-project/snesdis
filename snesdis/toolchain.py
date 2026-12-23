#!/usr/bin/env python3
"""Fetch and build the assembler toolchain (ca65 / ld65) into tools/ext/cc65.

    python tools/setup.py            build if missing
    python tools/setup.py --force    rebuild from scratch
    python tools/setup.py --check    print the installed version, exit 1 if missing

The toolchain is the cc65 project's official source, pinned to a release tag and to the
SHA-256 of the source archive. Only ca65 and ld65 are built (plain `gcc`, no make), so
the result does not depend on a snapshot that changes from day to day.
"""
import hashlib
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import urllib.request
from concurrent.futures import ThreadPoolExecutor

from snesdis import cli

CC65_TAG = "V2.19"
CC65_URL = "https://github.com/cc65/cc65/archive/refs/tags/%s.tar.gz" % CC65_TAG
CC65_SHA256 = "157b8051aed7f534e5093471e734e7a95e509c577324099c3c81324ed9d0de77"
CC65_ROOT = "cc65-2.19"                       # top directory inside the archive
PROGRAMS = ("ca65", "ld65")

# where the assembler and the emulator are put: tools/ext of the game, ext/ of a checkout of the toolkit alone, or $SNESDIS_EXT
EXT_ROOT = os.path.abspath(os.environ.get("SNESDIS_EXT") or os.path.join(*((cli.game(), "tools") if cli.game() else (cli.PARENT,)), "ext"))
EXT = os.path.join(EXT_ROOT, "cc65")
EXE = ".exe" if os.name == "nt" else ""


def tool(name):
    """Absolute path of a built tool (ca65, ld65)."""
    return os.path.join(EXT, "bin", name + EXE)


def installed_version():
    try:
        with open(os.path.join(EXT, "VERSION")) as f:
            return f.read().strip()
    except OSError:
        return None


def is_ready():
    return installed_version() is not None and all(os.path.exists(tool(p)) for p in PROGRAMS)


def _download(dst):
    print("downloading", CC65_URL)
    req = urllib.request.Request(CC65_URL, headers={"User-Agent": "python-urllib"})
    with urllib.request.urlopen(req, timeout=120) as r:
        data = r.read()
    digest = hashlib.sha256(data).hexdigest()
    if digest != CC65_SHA256:
        raise SystemExit("cc65 archive SHA-256 mismatch: got %s, want %s" % (digest, CC65_SHA256))
    with open(dst, "wb") as f:
        f.write(data)


def _extract(archive, dst):
    """Extract only the source directories that are needed, refusing odd paths."""
    want = tuple("%s/src/%s/" % (CC65_ROOT, d) for d in ("common",) + PROGRAMS)
    with tarfile.open(archive, "r:gz") as tf:
        for m in tf.getmembers():
            name = m.name.replace("\\", "/")
            keep = name.startswith(want) or name == CC65_ROOT + "/LICENSE"
            if not keep or not m.isfile() or ".." in name.split("/"):
                continue
            out = os.path.join(dst, *name.split("/")[1:])
            os.makedirs(os.path.dirname(out), exist_ok=True)
            with tf.extractfile(m) as src, open(out, "wb") as f:
                shutil.copyfileobj(src, f)


def _compile(cc, src, obj, inc):
    r = subprocess.run([cc, "-O2", "-w", "-I", inc, "-c", src, "-o", obj], capture_output=True, text=True)
    if r.returncode != 0:
        raise SystemExit("compile failed: %s\n%s" % (src, r.stderr))


def build(force=False):
    if is_ready() and not force:
        print("cc65 %s already built in %s" % (installed_version(), EXT))
        return
    cc = shutil.which("gcc") or shutil.which("cc") or shutil.which("clang")
    if not cc:
        raise SystemExit("no C compiler (gcc / cc / clang) on PATH")
    # in a folder of its own, put in place when it is complete: several builds may start at once in a fresh tree
    os.makedirs(EXT_ROOT, exist_ok=True)
    new = tempfile.mkdtemp(prefix="cc65.", dir=EXT_ROOT)
    try:
        banner = _build_in(new, cc)
        _install(new, force)
    finally:
        shutil.rmtree(new, ignore_errors=True)
    print("built:", banner)
    print("installed in", EXT)


def _install(new, force):
    """Make the complete folder `new` the toolchain, unless another build was faster."""
    if is_ready() and not force:
        return
    try:
        if os.path.isdir(EXT):
            shutil.rmtree(EXT)
        os.rename(new, EXT)
    except OSError:
        if not is_ready():
            raise


def _build_in(ext, cc):
    """Fetch and compile the programs into the folder ext. Returns what the assembler says of itself."""
    work = os.path.join(ext, "build")
    os.makedirs(work)
    archive = os.path.join(work, "cc65-%s.tar.gz" % CC65_TAG)
    _download(archive)
    srcroot = os.path.join(work, "cc65")
    _extract(archive, srcroot)
    src = os.path.join(srcroot, "src")
    inc = os.path.join(src, "common")
    objdir = os.path.join(work, "obj")
    jobs = []
    objs = {}
    for d in ("common",) + PROGRAMS:
        os.makedirs(os.path.join(objdir, d))
        objs[d] = []
        for fn in sorted(os.listdir(os.path.join(src, d))):
            if fn.endswith(".c"):
                o = os.path.join(objdir, d, fn[:-2] + ".o")
                objs[d].append(o)
                jobs.append((cc, os.path.join(src, d, fn), o, inc))
    print("compiling %d files with %s" % (len(jobs), cc))
    with ThreadPoolExecutor(max_workers=os.cpu_count() or 4) as ex:
        list(ex.map(lambda j: _compile(*j), jobs))
    exe = {p: os.path.join(ext, "bin", p + EXE) for p in PROGRAMS}
    os.makedirs(os.path.join(ext, "bin"))
    for p in PROGRAMS:
        r = subprocess.run([cc, "-O2", "-o", exe[p]] + objs[p] + objs["common"], capture_output=True, text=True)
        if r.returncode != 0:
            raise SystemExit("link failed: %s\n%s" % (p, r.stderr))
    shutil.copyfile(os.path.join(srcroot, "LICENSE"), os.path.join(ext, "LICENSE"))
    ver = subprocess.run([exe["ca65"], "--version"], capture_output=True, text=True)
    banner = (ver.stdout + ver.stderr).strip()
    with open(os.path.join(ext, "VERSION"), "w") as f:
        f.write("cc65 %s\nsource %s\nsha256 %s\nbuilt-with %s\n%s\n" % (CC65_TAG, CC65_URL, CC65_SHA256,
                                                                    os.path.basename(cc), banner))
    shutil.rmtree(work)
    return banner


def main(argv=None):
    ap = cli.parser(__doc__)
    ap.add_argument("--force", action="store_true", help="rebuild from scratch")
    ap.add_argument("--check", action="store_true", help="print the installed version, exit 1 if missing")
    args = ap.parse_args(argv)
    if args.check:
        v = installed_version()
        if not is_ready():
            print("cc65 not installed; run: python tools/setup.py")
            return 1
        print(v)
        return 0
    build(force=args.force)
    return 0

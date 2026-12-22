"""vendor.py -- the copy of this package that a game's repository holds.

    python tools/kit.py verify              in a game: is the copy what the version file says?
    python tools/kit.py sync TOOLKIT        in a game: replace the copy by the package of a toolkit checkout
    python -m snesdis kit install GAME      in the toolkit: the same, from the other side

A game keeps the package in `tools/snesdis/`, so a clone or a downloaded archive builds with nothing
else to fetch. `tools/snesdis.version` says which commit of the toolkit it is and holds a hash of
every file. The rule that keeps copies from drifting apart: a change is made in the toolkit, then
synced; `verify` (in the game's `make check`) fails when a file of the copy was edited, added or
removed, and when one of the thin command files that call the package is missing or different.

`sync` and `install` refuse a toolkit with uncommitted changes in the package unless --dirty is
given; the version file then says so.
"""
import argparse
import hashlib
import os
import shutil
import subprocess
import sys

from snesdis import cli

VERSION = "snesdis.version"
SKIP = ("__pycache__",)


def tree(package):
    """{path in the package: SHA-1 of its text with \\n line ends}"""
    out = {}
    for top, dirs, files in os.walk(package):
        dirs[:] = sorted(d for d in dirs if d not in SKIP)
        for fn in sorted(files):
            if fn.endswith(".pyc"):
                continue
            p = os.path.join(top, fn)
            with open(p, "rb") as f:
                out[os.path.relpath(p, package).replace("\\", "/")] = hashlib.sha1(f.read().replace(b"\r\n", b"\n")).hexdigest()
    return out


def total(files):
    return hashlib.sha1("".join("%s %s\n" % (h, p) for p, h in sorted(files.items())).encode()).hexdigest()


def commit_of(folder):
    """(commit, True when the package has uncommitted changes) of a toolkit checkout; ("unknown", False) without git."""
    def git(*a):
        return subprocess.run(["git", "-C", folder] + list(a), capture_output=True, text=True)
    try:
        r = git("rev-parse", "HEAD")
        if r.returncode:
            return "unknown", False
        return r.stdout.strip(), bool(git("status", "--porcelain", "--", cli.PACKAGE).stdout.strip())
    except OSError:
        return "unknown", False


def read_version(path):
    head, files = {}, {}
    with open(path, encoding="utf-8") as f:
        for line in f:
            t = line.split()
            if not t or t[0].startswith("#"):
                continue
            if t[0] == "file":
                files[t[2]] = t[1]
            else:
                head[t[0]] = " ".join(t[1:])
    return head, files


def verify(tools):
    """[problem] of the copy in a game's tools directory."""
    path = os.path.join(tools, VERSION)
    if not os.path.isfile(path):
        return ["no %s in %s: this is not a copy in a game (kit install GAME makes one)" % (VERSION, tools)]
    head, want = read_version(path)
    have = tree(os.path.join(tools, "snesdis"))
    bad = ["edited:  snesdis/" + p for p in sorted(want) if p in have and have[p] != want[p]]
    bad += ["missing: snesdis/" + p for p in sorted(want) if p not in have]
    bad += ["added:   snesdis/" + p for p in sorted(have) if p not in want]
    if head.get("tree") != total(want):
        bad.append("the version file itself was edited: its file list does not give its tree hash")
    for p, text in sorted(cli.wrappers().items()):
        try:
            with open(os.path.join(tools, *p.split("/")), encoding="utf-8") as f:
                same = f.read() == text
        except OSError:
            bad.append("missing: %s" % p)
            continue
        if not same:
            bad.append("edited:  %s (a thin command file)" % p)
    return bad


def install(game, dirty=False):
    """Put this package into a game's tools directory, with its version file and the thin commands."""
    tools = os.path.join(os.path.abspath(game), "tools")
    dst = os.path.join(tools, "snesdis")
    if os.path.normcase(os.path.realpath(dst)) == os.path.normcase(os.path.realpath(cli.PACKAGE)):
        raise SystemExit("this is that copy: run it from the toolkit, or use sync TOOLKIT")
    commit, changed = commit_of(cli.PARENT)
    if changed and not dirty:
        raise SystemExit("the toolkit has uncommitted changes in the package: commit them, or give --dirty")
    if os.path.isdir(dst):
        if not os.path.isfile(os.path.join(dst, "cli.py")):
            raise SystemExit("%s is not a copy of this package; not touched" % dst)
        shutil.rmtree(dst)
    files = tree(cli.PACKAGE)
    for p in files:
        to = os.path.join(dst, *p.split("/"))
        os.makedirs(os.path.dirname(to), exist_ok=True)
        with open(os.path.join(cli.PACKAGE, *p.split("/")), "rb") as f, open(to, "wb") as g:
            g.write(f.read().replace(b"\r\n", b"\n"))
    for p, text in cli.wrappers().items():
        to = os.path.join(tools, *p.split("/"))
        os.makedirs(os.path.dirname(to), exist_ok=True)
        with open(to, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
    with open(os.path.join(tools, VERSION), "w", encoding="utf-8", newline="\n") as f:
        f.write("# The copy of the toolkit in tools/snesdis/ (`python tools/kit.py verify`). Do not edit either.\n"
                "commit %s%s\ntree %s\n" % (commit, " + uncommitted changes" if changed else "", total(files)))
        f.writelines("file %s %s\n" % (h, p) for p, h in sorted(files.items()))
    print("tools/snesdis: %d files, toolkit commit %s%s" % (len(files), commit[:12], " + uncommitted changes" if changed else ""), flush=True)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("what", choices=("verify", "sync", "install"))
    ap.add_argument("dir", nargs="?", help="sync: the toolkit's checkout; install: the game")
    ap.add_argument("--dirty", action="store_true", help="take a package with uncommitted changes")
    a = ap.parse_args(argv)
    if a.what == "verify":
        bad = verify(cli.PARENT)
        for b in bad:
            print(b)
        if bad:
            print("kit verify: %d problem(s). Make the change in the toolkit, then: python tools/kit.py sync TOOLKIT" % len(bad))
            return 1
        head, files = read_version(os.path.join(cli.PARENT, VERSION))
        print("kit verify: tools/snesdis is the toolkit's commit %s, %d files unmodified" % (head["commit"][:12], len(files)))
        return 0
    if not a.dir:
        ap.error("%s needs a directory" % a.what)
    if a.what == "install":
        install(a.dir, a.dirty)
        return 0
    package = os.path.join(os.path.abspath(a.dir), "snesdis")
    if not os.path.isfile(os.path.join(package, "kit", "vendor.py")):
        raise SystemExit("%s is not a toolkit checkout (no snesdis/kit/vendor.py)" % a.dir)
    # the new package does it: its own list of commands, its own way of hashing
    return subprocess.call([sys.executable, package, "kit", "install", os.path.dirname(cli.PARENT)] + (["--dirty"] if a.dirty else []))

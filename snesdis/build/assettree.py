#!/usr/bin/env python3
"""The extracted asset tree and its extraction record (docs/database.md, "The extraction record").

    python tools/assettree.py status    [--assets DIR] [--build-dir DIR]
    python tools/assettree.py update    [--assets DIR] [--build-dir DIR]
    python tools/assettree.py migrate   [--assets DIR] [--build-dir DIR] [FILE ...]
    python tools/assettree.py reextract [--assets DIR] [--build-dir DIR] FILE ... | --codec C
    python tools/assettree.py adopt     [--assets DIR] [--build-dir DIR] FILE ... | --codec C

The codecs of the game write their text files into the asset tree (`assets/`, or the tree
a --mod build is given). When a codec changes the text it writes (format, label names, comments),
a tree extracted before the change no longer fits the codec. The tree therefore carries a record
of what was extracted: `<tree>/.extracted/<codec>.json` (the tools stamp it was checked against,
the SHA-1 of every file as extracted) and a pristine copy of each file under
`<tree>/.extracted/pristine/<codec>/`. tools/build.py calls sync() before the codec steps:

* tools stamp unchanged (no source file of the codecs changed): nothing is done.
* otherwise every codec is extracted afresh into <build>/fresh-assets/ and each file of the
  tree is compared with the record and the fresh extraction:
  - unedited (equals the record) and extracted differently now: replaced by the fresh file;
  - edited and the codec still extracts the same text as before: kept, it is the user's edit;
  - edited and extracted differently now: a conflict. The file is never touched; the build
    names it and the commands above (`migrate`: three-way merge of the edit onto the new
    extraction; `reextract`: drop the edit; `adopt`: keep the file as it is);
  - no record (a tree extracted before records existed) and different from the fresh file:
    cannot be told apart from an edit. A normal build moves it to
    `<tree>/.extracted/backup/<time>/` and takes the fresh file; a --mod build refuses.
  - missing: copied from the fresh extraction.

Files a codec no longer writes (`actions.txt` after `actions_v2.txt` replaced it) are left
alone and dropped from the record.
"""
import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor

from snesdis import cli
from snesdis.cli import command
from snesdis.codec import registry as codecreg
from snesdis import profile as gameprofile

ROOT = gameprofile.current().root

META = ".extracted"
RECORD_VERSION = 1

def codec_names():
    return codecreg.current().names


def sha1_file(path):
    h = hashlib.sha1()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def tools_stamp():
    """SHA-1 over every file that can change an extraction: the codecs' sources (codecreg.Codecs.sources),
    the code they share included."""
    h = hashlib.sha1()
    h.update(b"record %d\n" % RECORD_VERSION)

    def add(p):
        h.update((src + p[len(top):]).replace("\\", "/").encode() + b"\n")
        with open(p, "rb") as fh:
            h.update(fh.read().replace(b"\r\n", b"\n"))

    for src in codecreg.current().sources:
        top = os.path.join(ROOT, *src.split("/"))
        if src.startswith("toolkit/"):                      # the toolkit in use, which SNESDIS_TOOLKIT may have moved
            top = os.path.join(cli.PARENT, *src.split("/")[1:])
        if os.path.isfile(top):
            add(top)
        elif not os.path.isdir(top):
            raise TreeError("codec source %s does not exist" % src)
        for dp, dn, fn in os.walk(top):
            dn[:] = sorted(d for d in dn if d != "__pycache__")
            for f in sorted(fn):
                if not f.endswith((".pyc", ".pyo")):
                    add(os.path.join(dp, f))
    return h.hexdigest()[:20]


def walk_files(top):
    out = {}
    if not os.path.isdir(top):
        return out
    for dp, dn, fn in os.walk(top):
        dn[:] = [d for d in dn if not d.startswith(".")]
        for f in fn:
            p = os.path.join(dp, f)
            out[os.path.relpath(p, top).replace("\\", "/")] = p
    return out


def rel(path):
    try:
        return os.path.relpath(path, ROOT).replace("\\", "/")
    except ValueError:
        return path.replace("\\", "/")


# ---------------------------------------------------------------------------------------------
# fresh extraction (cached per build directory and tools stamp)

def fresh_tree(build_dir, stamp, codecs=None, quiet=True):
    """Extract `codecs` from the ROM into <build>/fresh-assets/. -> path of that tree."""
    codecs = codec_names() if codecs is None else codecs
    top = os.path.join(build_dir, "fresh-assets")
    key = "%s %s\n" % (stamp, gameprofile.current().env("DB", ""))
    keyfile = os.path.join(top, ".stamp")
    try:
        with open(keyfile, encoding="utf-8") as f:
            have = f.read()
    except OSError:
        have = None
    done = set()
    if have == key:
        done = {c for c in codecs if os.path.isfile(os.path.join(top, ".done-" + c))}
    else:
        shutil.rmtree(top, ignore_errors=True)
        os.makedirs(top, exist_ok=True)
        with open(keyfile, "w", encoding="utf-8", newline="\n") as f:
            f.write(key)
    todo = [c for c in codecs if c not in done]
    if not todo:
        return top
    env = dict(os.environ)
    env.pop(gameprofile.current().var("MOD"), None)
    env[gameprofile.current().var("ASSETS")] = top

    def run(c):
        shutil.rmtree(os.path.join(top, c), ignore_errors=True)
        r = subprocess.run(codecreg.current().extract_command(c), cwd=ROOT,
                           capture_output=True, text=True, env=env, timeout=900)
        return c, r

    if not quiet:
        print("asset tree: codec tools changed; extracting %d codec(s) afresh into %s" % (len(todo), rel(top)))
        sys.stdout.flush()
    with ThreadPoolExecutor(max_workers=min(5, len(todo))) as ex:
        for c, r in ex.map(run, todo):
            if r.returncode != 0:
                raise TreeError("codec %s: `extract` failed (exit %d): %s" % (
                    c, r.returncode, " / ".join((r.stderr or r.stdout).strip().splitlines()[-3:])))
            open(os.path.join(top, ".done-" + c), "w").close()
    return top


class TreeError(Exception):
    pass


# ---------------------------------------------------------------------------------------------
# the record

def edited_files(tree, codecs=None):
    """{codec: [rel path]} of the files of `tree` that differ from their extraction record (the
    user's edits). A codec without a record has no known edits."""
    out = {}
    for c in codec_names() if codecs is None else codecs:
        rec = load_record(tree, c)
        if not rec:
            continue
        for r, h in sorted(rec.get("files", {}).items()):
            path = os.path.join(tree, c, r)
            if os.path.exists(path) and sha1_file(path) != h:
                out.setdefault(c, []).append(r)
    return out


def record_path(tree, codec):
    return os.path.join(tree, META, codec + ".json")


def load_record(tree, codec):
    try:
        with open(record_path(tree, codec), encoding="utf-8") as f:
            rec = json.load(f)
        if rec.get("version") == RECORD_VERSION:
            return rec
    except (OSError, ValueError):
        pass
    return None


def save_record(tree, codec, stamp, files):
    path = record_path(tree, codec)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp%d" % os.getpid()
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        json.dump({"version": RECORD_VERSION, "codec": codec, "stamp": stamp,
                   "files": dict(sorted(files.items()))}, f, indent=0)
        f.write("\n")
    os.replace(tmp, path)


def copy_atomic(src, dst):
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    tmp = dst + ".tmp%d" % os.getpid()
    shutil.copyfile(src, tmp)
    os.replace(tmp, dst)


class Lock:
    """<tree>/.extracted/lock while the tree is being changed (builds may share a tree)."""

    def __init__(self, tree):
        self.path = os.path.join(tree, META, "lock")

    def __enter__(self):
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        t0 = time.time()
        while True:
            try:
                fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                os.write(fd, str(os.getpid()).encode())
                os.close(fd)
                return self
            except FileExistsError:
                try:
                    if time.time() - os.path.getmtime(self.path) > 600:
                        os.remove(self.path)          # left behind by a killed build
                        continue
                except OSError:
                    continue
                if time.time() - t0 > 300:
                    raise TreeError("%s is held by another build (remove it if no build is running)" % rel(self.path))
                time.sleep(0.2)

    def __exit__(self, *a):
        try:
            os.remove(self.path)
        except OSError:
            pass


class Result:
    def __init__(self, tree):
        self.tree = tree
        self.replaced = []      # (codec, rel): unedited, extracted differently now
        self.added = []         # (codec, rel): missing, copied in
        self.backed_up = []     # (codec, rel): no record, differed; moved to backup_dir
        self.conflicts = []     # (codec, rel, kind): kind "edited" or "unrecorded"
        self.checked = []       # codecs compared with a fresh extraction
        self.backup_dir = None

    def notes(self):
        out = []
        if self.replaced:
            out.append("asset tree %s: %d unedited file(s) re-extracted after a codec change (%s)" % (
                rel(self.tree), len(self.replaced), short(self.replaced)))
        if self.added:
            out.append("asset tree %s: %d missing file(s) extracted (%s)" % (
                rel(self.tree), len(self.added), short(self.added)))
        if self.backed_up:
            out.append("asset tree %s: %d file(s) without an extraction record differed from what the codecs "
                       "write now; moved to %s and re-extracted (%s)" % (
                           rel(self.tree), len(self.backed_up), rel(self.backup_dir), short(self.backed_up)))
        return out


def short(items, n=6):
    names = ["%s/%s" % (c, r) for (c, r, *_x) in items]
    return ", ".join(names[:n]) + (", ..." if len(names) > n else "")


def conflict_message(res, mod, assets_arg):
    """The text a build prints when the tree has conflicts."""
    a = (" --assets %s" % assets_arg) if assets_arg else ""
    lines = []
    edited = [(c, r) for (c, r, k) in res.conflicts if k == "edited"]
    unrec = [(c, r) for (c, r, k) in res.conflicts if k == "unrecorded"]
    lines.append("asset tree %s does not fit the codecs any more:" % rel(res.tree))
    if edited:
        lines.append("  %d file(s) edited since extraction, which the codecs now extract differently (format, "
                     "label names or comments changed):" % len(edited))
        lines += ["      %s/%s" % x for x in edited[:40]]
    if unrec:
        lines.append("  %d file(s) with no extraction record (the tree predates records) that differ from what the "
                     "codecs write now; an edit cannot be told from an old format:" % len(unrec))
        lines += ["      %s/%s" % x for x in unrec[:40]]
    if len(res.conflicts) > 40:
        lines.append("      ...")
    lines.append("  Nothing was changed in those files. Then one of:")
    lines.append("    python tools/assettree.py migrate%s      carry the edits over (three-way merge onto the new "
                 "extraction, label renames only for a tree without records; originals kept in %s/backup/)" % (a, META))
    lines.append("    python tools/assettree.py reextract%s FILE...   drop the edits, take the new extraction "
                 "(originals kept)" % a)
    lines.append("    python tools/assettree.py adopt%s FILE...       keep the files as they are (you checked "
                 "they are in the current form)" % a)
    lines.append("    python tools/assettree.py status%s       what differs, per file" % a)
    return "\n".join(lines)


def sync(tree, build_dir, mod=False, write=True, codecs=None, quiet=True):
    """Bring the extraction record of `tree` up to date (module docstring). -> Result."""
    tree = os.path.abspath(tree)
    res = Result(tree)
    stamp = tools_stamp()
    codecs = codec_names() if codecs is None else codecs
    recs = {c: load_record(tree, c) for c in codecs}
    todo = [c for c in codecs if not (recs[c] and recs[c].get("stamp") == stamp)]
    if not todo:
        return res
    fresh = fresh_tree(build_dir, stamp, todo, quiet)
    if not write:
        for c in todo:
            _sync_codec(res, tree, fresh, c, recs[c], stamp, mod, False)
        return res
    os.makedirs(tree, exist_ok=True)
    with Lock(tree):
        for c in todo:
            rec = load_record(tree, c)          # another build may have done it meanwhile
            if rec and rec.get("stamp") == stamp:
                continue
            _sync_codec(res, tree, fresh, c, rec, stamp, mod, True)
    return res


def _sync_codec(res, tree, fresh, codec, rec, stamp, mod, write):
    res.checked.append(codec)
    have = (rec or {}).get("files", {})
    new = {}
    ok = True
    pristine = os.path.join(tree, META, "pristine", codec)
    for r, fpath in sorted(walk_files(os.path.join(fresh, codec)).items()):
        fh = sha1_file(fpath)
        path = os.path.join(tree, codec, r)
        base = have.get(r)
        if not os.path.exists(path):
            res.added.append((codec, r))
            if write:
                copy_atomic(fpath, path)
                copy_atomic(fpath, os.path.join(pristine, r))
            new[r] = fh
            continue
        cur = sha1_file(path)
        if base is None:
            if cur == fh:
                if write and not os.path.exists(os.path.join(pristine, r)):
                    copy_atomic(fpath, os.path.join(pristine, r))
                new[r] = fh
            elif mod:
                res.conflicts.append((codec, r, "unrecorded"))
                ok = False
            else:
                if res.backup_dir is None:
                    res.backup_dir = os.path.join(tree, META, "backup", time.strftime("%Y%m%d-%H%M%S"))
                res.backed_up.append((codec, r))
                if write:
                    copy_atomic(path, os.path.join(res.backup_dir, codec, r))
                    copy_atomic(fpath, path)
                    copy_atomic(fpath, os.path.join(pristine, r))
                new[r] = fh
        elif cur == base:
            if fh != base:
                res.replaced.append((codec, r))
                if write:
                    copy_atomic(fpath, path)
                    copy_atomic(fpath, os.path.join(pristine, r))
            new[r] = fh
        elif fh == base:
            new[r] = base                       # the user's edit, still in the current form
        else:
            res.conflicts.append((codec, r, "edited"))
            new[r] = base                       # keep the old base for `migrate`
            ok = False
    if write:
        # a conflict keeps the old stamp: the next build checks (and reports) again
        save_record(tree, codec, stamp if ok else (rec or {}).get("stamp", ""), new)


# ---------------------------------------------------------------------------------------------
# commands

def resolve_files(tree, names, codec):
    out = []
    if codec:
        for r in sorted(walk_files(os.path.join(tree, codec))):
            out.append((codec, r))
    for n in names:
        n = n.replace("\\", "/")
        p = os.path.abspath(n)
        if os.path.exists(p) and os.path.normcase(p).startswith(os.path.normcase(tree + os.sep)):
            n = os.path.relpath(p, tree).replace("\\", "/")
        c, _, r = n.partition("/")
        if c not in codec_names() or not r:
            raise SystemExit("%s: give files as <codec>/<path> inside the tree (setup/actions_v2.txt)" % n)
        out.append((c, r))
    return out


def set_base(tree, codec, r, fresh_file, stamp_if_clean=None):
    rec = load_record(tree, codec) or {"files": {}, "stamp": ""}
    files = rec["files"]
    files[r] = sha1_file(fresh_file)
    copy_atomic(fresh_file, os.path.join(tree, META, "pristine", codec, r))
    save_record(tree, codec, rec.get("stamp", ""), files)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("cmd", choices=["status", "update", "migrate", "reextract", "adopt"])
    ap.add_argument("files", nargs="*")
    ap.add_argument("--assets", help="the asset tree (default assets/)")
    ap.add_argument("--build-dir", default=os.path.join(ROOT, "build", "assettree"),
                    help="where the fresh extraction is cached (default build/assettree)")
    ap.add_argument("--codec", choices=codec_names())
    args = ap.parse_args(argv)
    tree = os.path.abspath(args.assets or os.path.join(ROOT, "assets"))
    build_dir = os.path.abspath(args.build_dir)
    stamp = tools_stamp()

    if args.cmd in ("status", "update"):
        res = sync(tree, build_dir, mod=(args.cmd == "status"), write=(args.cmd == "update"), quiet=False)
        if args.cmd == "status":
            fresh = os.path.join(build_dir, "fresh-assets")
            for c in codec_names():
                rec = load_record(tree, c)
                state = "no record" if rec is None else ("up to date" if rec.get("stamp") == stamp else "to check")
                edited = []
                if rec:
                    for r, h in rec["files"].items():
                        p = os.path.join(tree, c, r)
                        if os.path.exists(p) and sha1_file(p) != h:
                            edited.append(r)
                print("%-7s %-11s %4d file(s) recorded, %d edited%s" % (
                    c, state, len((rec or {}).get("files", {})), len(edited),
                    (": " + ", ".join(edited[:8]) + (" ..." if len(edited) > 8 else "")) if edited else ""))
            if res.checked:
                for (c, r) in res.replaced:
                    print("  would re-extract (unedited): %s/%s" % (c, r))
                for (c, r) in res.added:
                    print("  would extract (missing):     %s/%s" % (c, r))
                for (c, r, k) in res.conflicts:
                    print("  conflict (%s): %s/%s   compare: git diff --no-index %s %s" % (
                        k, c, r, rel(os.path.join(tree, c, r)), rel(os.path.join(fresh, c, r))))
            return 1 if res.conflicts else 0
        for n in res.notes():
            print(n)
        if res.conflicts:
            print(conflict_message(res, False, args.assets))
            return 1
        print("asset tree %s: up to date" % rel(tree))
        return 0

    fresh = fresh_tree(build_dir, stamp, codec_names(), quiet=False)
    backup = os.path.join(tree, META, "backup", time.strftime("%Y%m%d-%H%M%S"))
    if args.cmd == "migrate":
        res = sync(tree, build_dir, mod=True, write=False)
        want = set(resolve_files(tree, args.files, args.codec)) if (args.files or args.codec) else None
        todo = [(c, r, k) for (c, r, k) in res.conflicts if want is None or (c, r) in want]
        if not todo:
            print("nothing to migrate")
            return 0
        renames = codecreg.current().renames()
        bad = 0
        with Lock(tree):
            for (c, r, k) in todo:
                path = os.path.join(tree, c, r)
                new = os.path.join(fresh, c, r)
                old = os.path.join(tree, META, "pristine", c, r)
                copy_atomic(path, os.path.join(backup, c, r))
                if k == "edited" and os.path.exists(old):
                    merged = subprocess.run(["git", "merge-file", "-p", "-L", "your edit", "-L", "old extraction",
                                             "-L", "new extraction", path, old, new], capture_output=True)
                    if merged.returncode < 0 or merged.returncode >= 128:
                        print("  %s/%s: git merge-file failed (%s); left as it was" % (
                            c, r, merged.stderr.decode(errors="replace").strip()))
                        bad += 1
                        continue
                    if merged.returncode:
                        out = os.path.join(tree, META, "merge", c, r)
                        os.makedirs(os.path.dirname(out), exist_ok=True)
                        with open(out, "wb") as f:
                            f.write(merged.stdout)
                        print("  %s/%s: %d conflicting hunk(s); merged text with conflict markers in %s, your file "
                              "left as it was. Resolve, copy it over the file, then: python tools/assettree.py "
                              "adopt%s %s/%s" % (c, r, merged.returncode, rel(out),
                                                    (" --assets " + args.assets) if args.assets else "", c, r))
                        bad += 1
                        continue
                    with open(path, "wb") as f:
                        f.write(merged.stdout)
                    print("  %s/%s: merged" % (c, r))
                else:
                    table = renames.get(c, {})
                    with open(path, "rb") as f:
                        data = f.read()
                    n = 0
                    try:
                        text = data.decode("utf-8")
                        for o, nw in table.items():
                            text, k2 = re.subn(r"\b%s\b" % re.escape(o), nw, text)
                            n += k2
                        if n:
                            with open(path, "wb") as f:
                                f.write(text.encode("utf-8"))
                    except UnicodeDecodeError:
                        pass
                    print("  %s/%s: no pristine copy (tree older than the record): %d known label rename(s) applied; "
                          "check the rest against the new extraction: git diff --no-index %s %s" % (
                              c, r, n, rel(path), rel(new)))
                set_base(tree, c, r, new)
        print("originals in %s" % rel(backup))
        if bad:
            return 1
        print("next build re-checks the tree")
        return 0

    items = resolve_files(tree, args.files, args.codec)
    if not items:
        raise SystemExit("name the files (<codec>/<path>) or --codec")
    with Lock(tree):
        for (c, r) in items:
            new = os.path.join(fresh, c, r)
            if not os.path.exists(new):
                print("  %s/%s: the codec does not write this file; skipped" % (c, r))
                continue
            path = os.path.join(tree, c, r)
            if args.cmd == "reextract":
                if os.path.exists(path):
                    copy_atomic(path, os.path.join(backup, c, r))
                copy_atomic(new, path)
                print("  %s/%s: re-extracted" % (c, r))
            else:
                print("  %s/%s: kept as it is, recorded against the current extraction" % (c, r))
            set_base(tree, c, r, new)
    if args.cmd == "reextract" and os.path.isdir(backup):
        print("originals in %s" % rel(backup))
    return 0

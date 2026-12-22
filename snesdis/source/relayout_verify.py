#!/usr/bin/env python3
"""Prove that a relayout changed only where the code lives, not the code.

    python tools/dis/relayout_verify.py snapshot DIR --src BUILD/src    before: record the database's
                                                                       labels and the generated source
    python tools/dis/relayout_verify.py compare DIR --src BUILD/src     after: compare with DIR

`snapshot` writes DIR/labels.txt (address and name of every label, locals included, from the database
as it is) and DIR/source.txt (every generated file of BUILD/src except include/ and sound/spc/, in
address order -- ROM, then the RAM programs --, without the per-file lines: the three header comment
lines, blank lines, .include / .segment / .export / .import). `compare` makes the same two files from
the current database and BUILD/src and checks:

  1. the label lists are identical;
  2. the label definitions in the source (`Name:` and `@local:` lines) are the same multiset;
  3. the source text is identical apart from comment lines (old module names rewritten in database
     comments) and data written as .incbin before and .byte after or the other way round (a data tail
     that moved into a file with code; the build's MATCH proves the bytes). Every such line is listed.

It also counts the placeholder module names (`ui_1`, `engine_3`, `module_e_2`, `object_4`, ...) left
in db/, docs/ (except the old-name table of docs/layout.md), tools/ (except tools/snesdis/ and the
relayout tools) and CLAUDE.md; files git ignores are not counted. Exit status 1 when check 1, 2 or 3 fails or old
names are left.
"""
import argparse
import collections
import difflib
import os
import re
import sys

from snesdis import profile as gameprofile
from snesdis.mapping import M

ROOT = gameprofile.current().root
DROP = re.compile(r"^\s*\.(include|segment|export|import|exportzp|importzp|global|globalzp)\b")
LABEL = re.compile(r"^(@?[A-Za-z_][A-Za-z0-9_]*):")
OLD_NAMES = re.compile(r"(?<![A-Za-z0-9_])(ui_[12]|module_[bce]_[123]|module_h|engine_[1-7]|object_[1-4])(?![A-Za-z0-9_])")


def labels_text():
    from snesdis import db as dbmod
    from snesdis.trace import run as tracemod
    from snesdis.model import analysis
    from snesdis.c816 import canon, fa
    d = dbmod.DB(dbmod.DBDIR)
    p = analysis.Program(tracemod.load_image(d), d)
    out = []
    for o, lab in p.labels.items():
        reg = p.region_of(o)
        a = canon(o) if o < M.size else o + reg.delta
        out.append("%s %s" % (fa(a), lab.text))
    out.sort()
    return "\n".join(out) + "\n"


def source_text(src):
    files = []
    for dp, dn, fn in os.walk(src):
        r = os.path.relpath(dp, src).replace("\\", "/")
        if r == "include" or r.startswith("sound/spc"):
            continue
        for f in fn:
            if not f.endswith(".s"):
                continue
            p = os.path.join(dp, f)
            with open(p, "r", encoding="utf-8") as fh:
                lines = fh.read().splitlines()
            m = re.match(r"; ([0-9A-F]{2}):([0-9A-F]{4})-", lines[1]) if len(lines) > 1 else None
            if not m:
                sys.exit("relayout_verify: %s has no range in its header" % p)
            a = int(m.group(1) + m.group(2), 16)
            files.append((M.order(a), lines))
    files.sort(key=lambda x: x[0])
    out = []
    for _k, lines in files:
        out += [ln for ln in lines[3:] if ln.strip() and not DROP.match(ln)]
    return "\n".join(out) + "\n", len(files)


def old_names_left():
    from snesdis.source import relayout_text as rt
    left = []
    for p in rt.text_targets(ROOT):
        try:
            with open(p, "r", encoding="utf-8") as f:
                t = f.read()
        except (OSError, UnicodeDecodeError):
            continue
        if rt.rel(p) == "docs/layout.md":
            t = rt.protect_layout_table(t)[0]
        for n, ln in enumerate(t.splitlines(), 1):
            if OLD_NAMES.search(ln):
                left.append("%s:%d: %s" % (rt.rel(p), n, ln.strip()[:120]))
    return left


def is_data_line(ln):
    s = ln.strip()
    return s.startswith(".incbin") or s.startswith(".byte") or s.startswith(".res")


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("mode", choices=("snapshot", "compare"))
    ap.add_argument("dir")
    ap.add_argument("--src", required=True, help="the generated source tree of a build (BUILD/src)")
    args = ap.parse_args(argv)
    lab = labels_text()
    src, nfiles = source_text(args.src)
    if args.mode == "snapshot":
        os.makedirs(args.dir, exist_ok=True)
        for name, text in (("labels.txt", lab), ("source.txt", src)):
            with open(os.path.join(args.dir, name), "w", encoding="utf-8", newline="\n") as f:
                f.write(text)
        print("relayout_verify: snapshot of %d labels and %d source files in %s" % (lab.count("\n"), nfiles, args.dir))
        return 0
    with open(os.path.join(args.dir, "labels.txt"), encoding="utf-8") as f:
        lab0 = f.read()
    with open(os.path.join(args.dir, "source.txt"), encoding="utf-8") as f:
        src0 = f.read()
    ok = True
    if lab0 == lab:
        print("1. label list identical (%d labels, locals included)" % lab.count("\n"))
    else:
        a, b = set(lab0.splitlines()), set(lab.splitlines())
        print("1. LABEL LIST DIFFERS: %d lost, %d gained" % (len(a - b), len(b - a)))
        for x in sorted(a - b)[:20]:
            print("   lost   " + x)
        for x in sorted(b - a)[:20]:
            print("   gained " + x)
        ok = False
    l0 = collections.Counter(m.group(1) for m in map(LABEL.match, src0.splitlines()) if m)
    l1 = collections.Counter(m.group(1) for m in map(LABEL.match, src.splitlines()) if m)
    if l0 == l1:
        print("2. label definitions in the source: same multiset (%d)" % sum(l1.values()))
    else:
        print("2. LABEL DEFINITIONS DIFFER: %s" % ", ".join("%s %+d" % (k, l1[k] - l0[k]) for k in sorted(set(l0) | set(l1))
                                                          if l0[k] != l1[k])[:400])
        ok = False
    a, b = src0.splitlines(), src.splitlines()
    comments, data, other = [], [], []
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
        if tag == "equal":
            continue
        olds, news = a[i1:i2], b[j1:j2]
        pair = (olds, news)
        if all(x.lstrip().startswith(";") for x in olds + news):
            comments.append(pair)
        elif all(is_data_line(x) for x in olds + news):
            data.append(pair)
        else:
            other.append(pair)
    print("3. source text: %d lines before, %d after; %d comment change(s), %d data emission change(s), "
          "%d other change(s)" % (len(a), len(b), len(comments), len(data), len(other)))
    for title, lst in (("comment", comments), ("data", data), ("OTHER", other)):
        for olds, news in lst:
            for x in olds:
                print("   %s - %s" % (title, x.strip()[:150]))
            for x in news:
                print("   %s + %s" % (title, x.strip()[:150]))
    if other:
        ok = False
    left = old_names_left()
    print("4. placeholder module names left outside the old-name table: %d" % len(left))
    for x in left[:40]:
        print("   " + x)
    if left:
        ok = False
    print("relayout_verify: %s" % ("OK" if ok else "FAILED"))
    return 0 if ok else 1

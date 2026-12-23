#!/usr/bin/env python3
"""The fill runs the padded shifted builds may take room from: db/unread_fill.txt.

    python tools/dis/unreadfill.py --check                 the file lists exactly today's candidate runs
    python tools/dis/unreadfill.py --check --cdl FILE      ... and marks each as FILE says
    python tools/dis/unreadfill.py --write --cdl FILE      write the file from the coverage FILE

A padded build (`tools/build.py --shift pad=N` or `data=N`) needs room for its insertions. It takes
it from the free space at the end of each memory area and then from fill runs (32 or more bytes of
one $00/$FF value) inside the area. A run that ends its file or is followed by code is padding and
may always be taken. A run that ends an object (a label or a typed/codec range starts right after
it) may be the tail of a table read by computed offsets, so it is taken only when the emulator never
read or executed any byte of it while running the original ROM (toolkit/snesdis/source/gen.py,
Generator.pad_fill_runs). The same goes for the run at the end of a bank when it is not right behind code or
typed data and no `filler` line names it (Generator._trailing_free). This is the only thing a coverage file decides in a shifted build.

db/unread_fill.txt holds that decision for every such run, `unread` (may be taken) or `read`.
The shifted build reads it by default; `cdl=FILE` in the --shift spec decides from a coverage file
instead, and `cdl=none` takes no such run. FILE is a Mesen code/data log of the original ROM: one
flag byte per ROM byte, nonzero when the byte was executed or read. Two give the recorded file:
`build/emu/coverage/merged.cdl` (`tools/emu/coverage.py merge`), or the OR of the per-worker logs a
full selection run writes (`tools/emu/jobcmp.py cdl OUT FILE` after
`jobcmp.py run tools/emu/joblists/selection.jsonl OUT ...`; docs/emulator.md).

The file holds addresses and flags, no ROM bytes. --check without --cdl loads the database and
fails when a candidate run inside a bank is missing from the file (one at the end of a bank is only
named: the build says itself what it does with it) or the file lists a run that is no longer one
(after a layout or database change: rerun --write with a coverage file, or mark a new run by hand;
a run left out counts as read).
"""
import argparse
import os
import sys


from snesdis import profile as gameprofile
from snesdis.c816 import fa, canon, to_off, parse_addr, parse_end

ROOT = gameprofile.current().root

PATH = os.path.join(gameprofile.current().db_dir, "unread_fill.txt")

HEADER = """\
# Fill runs a padded shifted build may take room from only with the emulator's evidence
# (tools/dis/unreadfill.py; docs/relocation.md, "How to run the proof").
#
# Each run is 32 or more bytes of one $00/$FF value inside a movable ROM area that ends an object
# (a label or a typed/codec range starts at `end`). `unread`: no byte of start..end-1 was executed
# or read while the comparison runs played the original ROM, so `--shift pad=N` / `data=N` may take
# bytes out of it; `read`: it may not. Runs that end a file or are followed by code are not listed
# (always allowed), but a run at the end of a bank is, unless it is right behind code or typed data.
#
# Made by `python tools/dis/unreadfill.py --write --cdl build/emu/coverage/merged.cdl` from the
# emulator's code/data log of the original ROM (flags per ROM address, no ROM bytes); the OR of the
# three cdl_base_*.bin logs of a full selection run gives the same file. Addresses, end exclusive.
#
# start   end      state
"""


def load(path=PATH):
    """-> {(start off, end off): True when unread}. Missing file -> {}."""
    out = {}
    if not os.path.exists(path):
        return out
    with open(path, encoding="utf-8") as f:
        for n, line in enumerate(f, 1):
            line = line.split("#", 1)[0].strip()
            if not line:
                continue
            parts = line.split()
            if len(parts) != 3 or parts[2] not in ("read", "unread"):
                raise SystemExit("%s:%d: want `START END read|unread`" % (path, n))
            out[(to_off(parse_addr(parts[0])), to_off(parse_end(parts[1]) - 1) + 1)] = parts[2] == "unread"
    return out


def unread_set(path=PATH):
    """The runs the build may take: {(start off, end off)}."""
    return set(k for k, v in load(path).items() if v)


def candidates():
    from snesdis import db as dbmod
    from snesdis.trace import run as tracemod
    from snesdis.model import analysis
    from snesdis.source import gen
    database = dbmod.DB()
    img = tracemod.load_image(database)
    prog = analysis.Program(img, database)
    g = gen.Generator(prog, None)
    g._prepare()
    return sorted(set(g.evidence_fill_runs() + g.end_candidates())), set(g.end_candidates())


def render(runs, cdl):
    lines = [HEADER]
    for (fo, fe) in runs:
        lines.append("%s %s  %s\n" % (fa(canon(fo)), fa(canon(fe - 1) + 1),
                                      "unread" if not any(cdl[fo:fe]) else "read"))
    return "".join(lines)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--write", action="store_true")
    ap.add_argument("--cdl", metavar="FILE", help="Mesen code/data log of the original ROM")
    args = ap.parse_args(argv)
    if args.check == args.write:
        ap.error("give --check or --write")
    if args.write and not args.cdl:
        ap.error("--write needs --cdl FILE")
    cdl = None
    if args.cdl:
        with open(args.cdl, "rb") as f:
            cdl = f.read()
    runs, ends = candidates()
    if args.write:
        text = render(runs, cdl)
        with open(PATH, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
        print("wrote %s: %d run(s), %d unread" % (os.path.relpath(PATH, ROOT).replace("\\", "/"),
                                                  len(runs), text.count(" unread\n")))
        return 0
    have = load()
    bad = []
    for r in runs:
        if r not in have and r in ends:
            print("note: no evidence about the end of the bank, %s %s" % (fa(canon(r[0])), fa(canon(r[1] - 1) + 1)))
        elif r not in have:
            bad.append("missing: %s %s" % (fa(canon(r[0])), fa(canon(r[1] - 1) + 1)))
    for r in sorted(set(have) - set(runs)):
        bad.append("not a candidate run any more: %s %s" % (fa(canon(r[0])), fa(canon(r[1] - 1) + 1)))
    if cdl is not None:
        for r in runs:
            if r in have and have[r] != (not any(cdl[r[0]:r[1]])):
                bad.append("%s %s: file says %s, %s says %s" % (
                    fa(canon(r[0])), fa(canon(r[1] - 1) + 1), "unread" if have[r] else "read",
                    args.cdl, "read" if have[r] else "unread"))
    for b in bad:
        print(b)
    n_unread = sum(1 for r in runs if have.get(r))
    print("db/unread_fill.txt: %d candidate run(s), %d unread, %d problem(s)%s" % (
        len(runs), n_unread, len(bad), " (compared with %s)" % args.cdl if cdl is not None else ""))
    return 1 if bad else 0

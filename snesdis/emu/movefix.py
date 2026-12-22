"""movefix.py -- find the undeclared pointers of a game by playing a moved ROM, again and again.

    python tools/emu/movefix.py --inputs SCRIPT --frames N [--shift rotate] [--from F] [--rounds 40]

One round: build the moved ROM, compare it with the original (compare.py), take the first frame that differs, follow both
ROMs around it (strayread.py), and add the lines it proposes to db/seeds.txt, under a heading that says where they come
from. It ends when nothing differs in the N frames, or when a difference is left for which no line could be proposed:
then strayread.py without --lines shows the place, and the rest is reading code.

The lines are proposals. Each was seen in one run at one place; the pointer may be one of a table or of a record, and a
`stride=` line that covers all of them is better than the ten entries that this run happened to use. So a run that ends
without a difference proves this run, and nothing about what it did not reach.

Exit status 0: no difference in the N frames; 1: a difference is left.
"""
import argparse
import os
import re
import subprocess
import sys

from snesdis import profile as gameprofile
from snesdis.cli import command
from snesdis.emu.env import ROOT

CHANNELS = "video,apu,spc,ppu"
WINDOWS = (20, 80, 250)                 # frames before the difference to follow, tried in this order


def first_difference(text):
    """The earliest frame in the output of compare.py, or None when no channel differs."""
    found = [int(f) for f in re.findall(r"FIRST DIFFERENCE at frame (\d+)", text)]
    return min(found) if found else None


def new_lines(proposed, seeds):
    """The proposals for places that db/seeds.txt has no line of the same kind for, each place once."""
    have = {tuple(l.split("#")[0].split()[:2]) for l in seeds.split("\n")}
    out = []
    for l in proposed:
        key = tuple(l.split()[:2])
        if len(key) == 2 and key not in have:
            have.add(key)
            out.append(l)
    return out


def call(*args):
    r = subprocess.run(command(*args), cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8",
                       errors="replace")
    return r.returncode, r.stdout


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--inputs", required=True)
    ap.add_argument("--frames", type=int, required=True)
    ap.add_argument("--shift", default="rotate", help="how to move, as for build.py")
    ap.add_argument("--from", type=int, default=0, dest="start", help="the ROMs are known to agree up to this frame")
    ap.add_argument("--rounds", type=int, default=40)
    ap.add_argument("--name", default="movefix", help="folder under build/")
    a = ap.parse_args(argv)
    p = gameprofile.current()
    folder = os.path.join(ROOT, "build", a.name)
    rom, moved = p.rom_path, os.path.join(folder, p.output("sfc"))
    seeds = os.path.join(p.db_dir, "seeds.txt")
    good, at, added = a.start, None, 0
    for turn in range(1, a.rounds + 1):
        call("reloc")
        if os.path.exists(moved):
            os.remove(moved)
        code, text = call("build", "--build-dir", folder, "--shift", a.shift, "-q")
        if not os.path.exists(moved):
            print(text[-3000:])
            print("no moved ROM: the database does not build")
            return 1
        verdict = "" if code == 0 else "  (the static check says no: %s)" % os.path.join(folder, "shift-report.txt")
        while True:
            if at is None:
                upto = min(a.frames, good + 1200)
                text = call("emu compare", "--a", rom, "--b", moved, "--inputs", a.inputs, "--frames", str(upto),
                            "--channels", CHANNELS, "--name", a.name)[1]
                if "RESULT" not in text:
                    print(text[-3000:])
                    return 1
                at = first_difference(text)
                if at is None:
                    good = upto
                    print("round %d: no difference in %d frames%s" % (turn, upto, verdict), flush=True)
                    if upto >= a.frames:
                        print("%d line(s) added to db/seeds.txt" % added)
                        return 0
                    continue
                fresh = True
            for w in WINDOWS:
                start = max(0, at - w)
                proposed = call("emu strayread", "--a", rom, "--b", moved, "--inputs", a.inputs, "--from", str(start),
                                "--frames", str(at - start + 8), "--max", "60", "--lines", "--name", a.name)[1].split("\n")
                with open(seeds, encoding="utf-8") as f:
                    old = f.read()
                lines = new_lines([l for l in proposed if l.startswith(("ptrimm ", "ptrfield ", "unit "))], old)
                if lines or start == 0 or not fresh:
                    break
            if lines:
                with open(seeds, "w", encoding="utf-8", newline="\n") as f:
                    f.write(old.rstrip("\n") + "\n" + ("" if added else "\n# proposed by movefix.py, from one run each: read the code\n") +
                            "\n".join(lines) + "\n")
                added += len(lines)
                print("round %d: frame %d: %d line(s), such as %s%s" % (turn, at, len(lines), lines[0], verdict), flush=True)
                fresh = False
                break
            if fresh:
                print("round %d: frame %d differs, and no line could be proposed%s" % (turn, at, verdict))
                print("%d line(s) added to db/seeds.txt; next:\n  strayread.py --a %s --b %s --inputs %s --from %d --frames %d" % (
                    added, rom, moved, a.inputs, max(0, at - WINDOWS[0]), WINDOWS[0] + 8))
                return 1
            at = None                                   # that place is clean now: compare again
    print("round limit reached; %d line(s) added to db/seeds.txt" % added)
    return 1


if __name__ == "__main__":
    sys.exit(main())

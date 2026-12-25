"""compare.py -- run two ROMs with identical input and report the first behavioural difference.

    python tools/emu/compare.py --a baserom.sfc --b build/rebuilt.sfc
           --inputs S.inp --frames 20000
           [--channels video,apu,spc,wram_safe]   what must match (default shown)
           [--strict]                             = --channels video,apu,spc,wram,wram_safe
           [--wram-exclude SPEC|FILE]             WRAM offsets left out of wram_safe
           [--learn FILE]                         write the WRAM pages that ever differed
           [--sram FILE.srm]                      battery RAM for both runs (e.g. for load_slot1.inp)
           [--list]                               also print every differing frame per channel
           [--name NAME] [--keep] [--sequential]

Exit status 0 = no difference in the chosen channels, 1 = difference, 2 = error.

How it works: ROM A is run with the input script and its per-frame pad log is recorded;
ROM B is then run with that exact pad log (so even a script with reactive random play
feeds both ROMs the same buttons). If the script is already a fixed log, or contains no
reactive segment, both run at the same time. Each run writes frames.tsv (see run.py);
the two files are compared column by column.

Channels:
    video      hash of every pixel of every frame
    apu        running hash of every CPU write to the APU ports $2140-$2143 (value and order)
               plus the write count
    spc        hash of the sound CPU's 64 KB RAM and the DSP registers at each frame end
    wram       hash of all 128 KB of work RAM at each frame end; on an SA-1 cartridge of its I-RAM and
               BW-RAM as well (ram.py)
    wram_safe  the same without the excluded ranges (default list: [emulator] wram_exclude
               of the profile)
    ppu        (on request) hash of VRAM, CGRAM and OAM at each frame end: the data the picture
               is drawn from, whether or not it is on screen, and not when in the frame a
               register was written
    spcio      (on request) every value the sound CPU reads from its four ports, in order,
               hashed in blocks of 1,024 reads (lua/spcio.lua). Equal means the sound CPU ran
               the same instructions cycle for cycle; it does not depend on where a video
               frame ends, which the per-frame `spc` hash does
    sram       (on request) the save RAM that the two runs leave behind, byte by byte: for a script
               that saves the game. It says nothing about when a byte was written

When `video` or `apu` differs, a line says whether that is only time: the same pictures in the same order (each run of equal
frames counted once), the same writes to the ports in the same order. A moved ROM may take a frame more for the same work, and
every later frame then differs. The line changes nothing in the result; it says where a fault cannot be.

A ROM whose code has moved (padding inserted, routines relocated) legitimately differs in
`wram`: return addresses on the stack and stored code pointers change. Use the default
channels for such a ROM; `wram_safe` leaves out the stack area and the known pointer cells.
For a ROM that should be byte-for-byte equivalent in memory too, use --strict.

Without a list of excluded ranges ([emulator] wram_exclude, or --wram-exclude) nobody can say which bytes
of a moved ROM's work RAM hold addresses. Then `wram_safe` is not judged: when B is a moved ROM (it has a
shift-map.tsv beside it) and the channels are the default ones, the work RAM is compared and shown, the last
line says NOT CHECKED, and the exit status speaks for the other channels. What to do about it:
docs/emulator.md, "Work RAM of a moved ROM".

Two compare.py at the same time do not disturb each other: the second one writes to compare-2_a and _b.

--learn FILE: both runs additionally record a checksum per 256-byte WRAM page per frame;
every page that differs on any frame is written to FILE in --wram-exclude syntax. Use it
on a pair of ROMs known to behave the same (video/apu/spc equal) to find out which pages
hold addresses that moved.
"""
import argparse
import json
import os
import subprocess
import sys

from snesdis.cli import command
from snesdis.emu import ram
from snesdis.emu.env import P, ROOT, claim

COLS = {"video": (2,), "apu": (3, 4), "spc": (5,), "wram": (6,), "wram_safe": (7,), "ppu": (8,)}
OPTIONAL = ("ppu", "spcio")          # recorded only when asked for (run.py --ppu / --spcio)
DEFAULT = "video,apu,spc,wram_safe"


def _run(rom, inputs, frames, name, extra, wait=True):
    cmd = command("emu run", "--rom", os.path.abspath(rom), "--name", name, "--quiet")
    if inputs:
        cmd += ["--inputs", os.path.abspath(inputs)]
    if frames:
        cmd += ["--frames", str(frames)]
    cmd += extra
    p = subprocess.Popen(cmd, cwd=ROOT)
    if wait:
        rc = p.wait()
        if rc:
            raise RuntimeError("run failed (%d): %s" % (rc, " ".join(cmd)))
    return p


def _is_reactive(path):
    """True if the script contains a `random` segment whose profile reads emulated RAM."""
    if path is None or path.endswith(".inlog"):
        return False
    from snesdis.emu import explore
    with open(path, encoding="utf-8") as f:
        for line in f:
            t = line.split("#", 1)[0].split()
            if t and t[0].lower() == "random":
                prof = explore.DEFAULT
                for a in t[1:]:
                    if a.lower().startswith("profile="):
                        prof = a.split("=", 1)[1]
                if prof in explore.REACTIVE:
                    return True
            if t and t[0].lower() == "include":
                if _is_reactive(os.path.join(os.path.dirname(os.path.abspath(path)), t[1])):
                    return True
    return False


def load_frames(path):
    rows = []
    with open(path, encoding="utf-8") as f:
        for line in f:
            if not line.startswith("#"):
                rows.append(line.rstrip("\n").split("\t"))
    return rows


def compare_frames(fa, fb, channels):
    """Returns dict channel -> first differing frame (or None), and the frame count compared."""
    a, b = load_frames(fa), load_frames(fb)
    n = min(len(a), len(b))
    first = {c: None for c in channels}
    pad_diff = None
    for i in range(n):
        ra, rb = a[i], b[i]
        if pad_diff is None and ra[1] != rb[1]:
            pad_diff = i + 1
        for c in channels:
            if first[c] is None and any(ra[k] != rb[k] for k in COLS[c]):
                first[c] = i + 1
        if all(v is not None for v in first.values()):
            break
    return first, n, len(a), len(b), pad_diff


def differing_frames(fa, fb, channels):
    """dict channel -> list of every frame that differs."""
    a, b = load_frames(fa), load_frames(fb)
    out = {c: [] for c in channels}
    for i in range(min(len(a), len(b))):
        for c in channels:
            if any(a[i][k] != b[i][k] for k in COLS[c]):
                out[c].append(i + 1)
    return out


def same_pictures(a, b):
    """The pictures of two runs (rows of frames.tsv), each run of equal frames counted once, up to where the shorter one ends:
    (how many are the same from the start on, how many were compared, frames that B shows them later: least, most, frame of A of the first other one)."""
    def steps(rows):
        return [(r[2], i + 1) for i, r in enumerate(rows) if not i or rows[i - 1][2] != r[2]]
    sa, sb = steps(a), steps(b)
    n = min(len(sa), len(sb))
    same = next((i for i in range(n) if sa[i][0] != sb[i][0]), n)
    late = [sb[i][1] - sa[i][1] for i in range(same)] or [0]
    return same, n, min(late), max(late), sa[same][1] if same < n else None


def same_writes(a, b):
    """The writes to the APU ports of two runs: `apu` is a running hash, so at two frame ends with the same number of writes it must be
    the same. -> (writes up to which it is, frame ends compared, number of writes at the first frame end with another hash or None)"""
    at = {int(r[4]): r[3] for r in b}
    good = seen = 0
    for r in a:
        n = int(r[4])
        if n in at:
            if at[n] != r[3]:
                return good, seen, n
            good, seen = n, seen + 1
    return good, seen, None


def only_later(fa, fb, differs):
    """The lines that say whether what differs is the same, only at another time."""
    a, b = load_frames(fa), load_frames(fb)
    out = []
    if "video" in differs:
        same, n, least, most, frame = same_pictures(a, b)
        when = "%d to %d frame(s) later in B" % (least, most)
        out.append("  video     %s" % ("the same %d pictures in the same order, %s" % (n, when) if frame is None else
                                       "%d of %d pictures in the same order, %s; then another one at frame %d of A" % (same, n, when, frame)))
    if "apu" in differs:
        good, seen, bad = same_writes(a, b)
        out.append("  apu       %s" % ("the same %d writes in the same order (compared at %d frame ends)" % (good, seen) if bad is None else
                                       "%d writes in the same order, then others (%d writes at the next frame end that both have)" % (good, bad)))
    return out


def frame_ranges(frames, limit=400):
    out, s, p = [], None, None
    for f in frames:
        if s is None:
            s = p = f
        elif f == p + 1:
            p = f
        else:
            out.append((s, p))
            s = p = f
    if s is not None:
        out.append((s, p))
    text = " ".join("%d" % a if a == b else "%d-%d" % (a, b) for a, b in out[:limit])
    return text + (" ..." if len(out) > limit else "")


def compare_spcio(dir_a, dir_b):
    """Compare the checkpoints of two spcio.txt files. Returns (blocks compared, index of the
    first differing block or None, frame hint, total reads a, total reads b). The reads after
    the last common full block are not compared: the two runs end at slightly different
    points of the sound program."""
    def load(d):
        rows, end = [], 0
        with open(os.path.join(d, "spcio.txt"), encoding="utf-8") as f:
            for line in f:
                t = line.split()
                if t and t[0] == "end":
                    end = int(t[1])
                elif len(t) == 3:
                    rows.append((int(t[0]), t[1], int(t[2])))
        return rows, end
    (a, ea), (b, eb) = load(dir_a), load(dir_b)
    n = min(len(a), len(b))
    for i in range(n):
        if a[i][:2] != b[i][:2]:
            return n, i, a[i][2], ea, eb
    return n, None, None, ea, eb


def left_sram(run):
    """The save RAM a run left in its folder; empty when the ROM has none."""
    d = os.path.join(run, "home", "Saves")
    files = [f for f in (os.listdir(d) if os.path.isdir(d) else ()) if f.endswith(".srm")]
    if len(files) > 1:
        raise RuntimeError("%s: more than one .srm" % d)
    if not files:
        return b""
    with open(os.path.join(d, files[0]), "rb") as f:
        return f.read()


def compare_sram(a, b):
    """The offsets at which two save RAMs differ; a missing end counts as different."""
    n = min(len(a), len(b))
    return [i for i in range(n) if a[i] != b[i]] + list(range(n, max(len(a), len(b))))


def learn_pages(dir_a, dir_b, out):
    import numpy as np
    pa, pb = (np.fromfile(os.path.join(d, "wram_pages.bin"), dtype=np.uint32).reshape(-1, ram.size() >> 8) for d in (dir_a, dir_b))
    n = min(len(pa), len(pb))
    diff = pa[:n] != pb[:n]
    pages = np.flatnonzero(diff.any(axis=0)).tolist()
    firsts = {p: int(np.argmax(diff[:, p])) + 1 for p in pages}
    with open(out, "w", encoding="utf-8", newline="\n") as f:
        f.write("# WRAM pages that differed between the two runs (offset range, first frame)\n")
        for p in pages:
            f.write("%s-%s   # first differs at frame %d\n" % (ram.show(p << 8), ram.show((p << 8) | 0xFF), firsts[p]))
    return pages, firsts


UNLISTED = """  work RAM  not judged: it %s, and in a moved ROM the bytes that hold addresses have to differ. To check it:
    tools/emu/wramptr.py decl, record, classify     says for every differing byte whether it is an address that moved (the proof)
    --learn db/wram_exclude.txt                     writes the pages that differ here, to leave out later; then set
                                                    [emulator] wram_exclude = "db/wram_exclude.txt" in game.toml (a shortcut)
    docs/emulator.md, "Work RAM of a moved ROM", has both"""


def wram_unlisted(args):
    """True when the work RAM cannot be judged: B is a moved ROM, the default channels, and no list of cells that
    hold addresses."""
    moved = os.path.isfile(os.path.join(os.path.dirname(os.path.abspath(args.b)), "shift-map.tsv"))
    return moved and args.wram_exclude is None and not P.wram_exclude and not args.strict and args.channels == DEFAULT


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--a", required=True)
    ap.add_argument("--b", required=True)
    ap.add_argument("--inputs")
    ap.add_argument("--frames", type=int, default=0)
    ap.add_argument("--channels", default=DEFAULT)
    ap.add_argument("--strict", action="store_true")
    ap.add_argument("--wram-exclude")
    ap.add_argument("--learn")
    ap.add_argument("--sram")
    ap.add_argument("--name", default="compare")
    ap.add_argument("--sequential", action="store_true")
    ap.add_argument("--keep", action="store_true", help="keep both run directories (default: kept only on a difference)")
    ap.add_argument("--list", action="store_true", help="print every differing frame of each channel, not only the first")
    args = ap.parse_args(argv)
    channels = ["video", "apu", "spc", "wram", "wram_safe"] if args.strict else [c.strip() for c in args.channels.split(",") if c.strip()]
    for c in channels:
        if c not in COLS and c not in ("spcio", "sram"):
            print("unknown channel", c)
            return 2
    spcio = "spcio" in channels
    sram = "sram" in channels
    channels = [c for c in channels if c not in ("spcio", "sram")]
    extra = []
    if "ppu" in channels:
        extra += ["--ppu"]
    if spcio:
        extra += ["--spcio"]
    if args.wram_exclude is not None:
        extra += ["--wram-exclude", args.wram_exclude]
    if args.learn:
        extra += ["--wram-pages"]
    if args.sram:
        extra += ["--sram", args.sram]
    unlisted = wram_unlisted(args)
    if unlisted:
        channels.remove("wram_safe")
    name = os.path.basename(claim(os.path.join(ROOT, "build", "emu", "runs", args.name)))
    if name != args.name:
        print("the name %s is in use by another compare.py; this one writes to %s" % (args.name, name))
    na, nb = name + "_a", name + "_b"
    da = os.path.join(ROOT, "build", "emu", "runs", na)
    db = os.path.join(ROOT, "build", "emu", "runs", nb)
    try:
        if args.sequential or _is_reactive(args.inputs):
            _run(args.a, args.inputs, args.frames, na, extra)
            _run(args.b, os.path.join(da, "inputs.inlog"), args.frames, nb, extra)
        else:
            pa = _run(args.a, args.inputs, args.frames, na, extra, wait=False)
            pb = _run(args.b, args.inputs, args.frames, nb, extra, wait=False)
            ra, rb = pa.wait(), pb.wait()
            if ra or rb:
                raise RuntimeError("run failed (a=%d, b=%d)" % (ra, rb))
    except RuntimeError as e:
        print("error:", e)
        return 2
    first, n, la, lb, pad_diff = compare_frames(os.path.join(da, "frames.tsv"), os.path.join(db, "frames.tsv"), channels)
    sa = json.load(open(os.path.join(da, "summary.json")))
    sb = json.load(open(os.path.join(db, "summary.json")))
    print("A: %s  %d frames  %.0f fps" % (args.a, la, sa["fps"]))
    print("B: %s  %d frames  %.0f fps" % (args.b, lb, sb["fps"]))
    for side, x in (("A", sa), ("B", sb)):
        if x.get("cpu_stopped"):
            print("%s: the processor stopped (STP, or WAI with nothing to wake it)" % side)
    if pad_diff:
        print("ERROR: pad input differs at frame %d (the runs did not get the same input)" % pad_diff)
        return 2
    differs = {c: f for c, f in first.items() if f is not None}
    for c in channels:
        print("  %-9s %s" % (c, "identical for %d frames" % n if first[c] is None else "FIRST DIFFERENCE at frame %d" % first[c]))
    if spcio:
        blocks, bad, hint, ea, eb = compare_spcio(da, db)
        if bad is None:
            print("  %-9s identical for %d blocks of 1024 port reads (%d / %d reads in all)" % ("spcio", blocks, ea, eb))
        else:
            print("  %-9s FIRST DIFFERENCE in block %d (reads %d-%d), about frame %d" % ("spcio", bad + 1, bad * 1024 + 1, (bad + 1) * 1024, hint))
            differs["spcio"] = hint
            first["spcio"] = hint
    if sram:
        try:
            ba, bb = left_sram(da), left_sram(db)
        except RuntimeError as e:
            print("error:", e)
            return 2
        if not ba and not bb:
            print("error: channel sram: no run left a save RAM")
            return 2
        bad = compare_sram(ba, bb)
        print("  %-9s %s" % ("sram", "%d byte(s) differ, the first at $%04X" % (len(bad), bad[0]) if bad else "identical, %d bytes" % len(ba)))
        if bad:
            differs["sram"] = first["sram"] = n
    for line in only_later(os.path.join(da, "frames.tsv"), os.path.join(db, "frames.tsv"), differs):
        print(line)
    if args.list:
        for c, fl in differing_frames(os.path.join(da, "frames.tsv"), os.path.join(db, "frames.tsv"), channels).items():
            print("  %-9s %d differing frame(s)%s" % (c, len(fl), ": " + frame_ranges(fl) if fl else ""))
    # informational: the channels not selected
    others = [c for c in COLS if c not in channels and c not in OPTIONAL]
    if others:
        f2 = compare_frames(os.path.join(da, "frames.tsv"), os.path.join(db, "frames.tsv"), others)[0]
        for c in others:
            print("  (%-9s %s; not part of the verdict)" % (c, "identical" if f2[c] is None else "differs from frame %d" % f2[c]))
    note = ""
    if unlisted:
        note = "; WORK RAM NOT CHECKED"
        at = compare_frames(os.path.join(da, "frames.tsv"), os.path.join(db, "frames.tsv"), ["wram"])[0]["wram"]
        print(UNLISTED % ("is the same" if at is None else "differs from frame %d on" % at))
    if args.learn:
        pages, firsts = learn_pages(da, db, args.learn)
        print("WRAM pages that ever differed: %d -> %s" % (len(pages), args.learn))
    if differs:
        f = min(differs.values())
        print("RESULT: behaviour differs, first at frame %d (%s)%s" % (f, ", ".join(c for c in list(channels) + ["spcio"] * spcio + ["sram"] * sram if first.get(c) == f), note))
        print("  run directories kept: %s , %s" % (da, db))
        return 1
    print("RESULT: no difference in %s over %d frames%s" % (",".join(list(channels) + ["spcio"] * spcio + ["sram"] * sram), n, note))
    return 0

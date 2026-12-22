"""inputs.py -- controller input scripts for the emulator harness.

Two file formats, both plain text:

1. Input script (`*.inp`), a small command language, one command per line, `#` comments:

       wait N                    N frames with nothing pressed
       hold BTNS N               hold the buttons (e.g. Right, Up+Left, B+Right) for N frames
       press BTNS [N] [GAP]      hold for N frames (default 3), then release for GAP (default 9)
       mash BTNS N [PERIOD]      for N frames: press for half of every PERIOD (default 10) frames
       repeat K                  repeat the block up to the matching `end` K times
       end
       shot NAME                 screenshot (PNG) of the frame reached, into <out>/shots/NAME.png
       save NAME                 savestate into <out>/states/NAME.mss at the frame reached
       mark NAME                 write the frame number reached to the run summary
       random N seed=S [profile=P]   N frames of seeded pseudo-random play (see explore.py)
       include FILE              splice another script (path relative to this file)

   Buttons: A B X Y L R Up Down Left Right Select Start (case-insensitive), combined
   with `+`; `none` = nothing pressed.

2. Input log (`*.inlog`), the fully expanded form: one line per frame, a 12-character
   field in the fixed order `BYsSUDLRAXlr` (the SNES pad's serial order: B Y Select Start
   Up Down Left Right A X L R) with `.` for released, optionally followed by ` @shot NAME`,
   ` @save NAME` or ` @mark NAME`. run.py writes one for every run (`inputs.inlog`), so any
   run, including reactive random play, can be replayed exactly.

   Timing: line N+1 is the pad state set at the end of frame N; the console latches it at
   that moment and the game reads it during frame N+1. Line 1 is set before the first
   frame and is overwritten before any latch, so it never reaches the game.

Everything here is deterministic: a script plus its seeds always expands to the same log,
unless it contains a reactive `random` profile, which also depends on emulated RAM (and is
therefore still deterministic for a given ROM).
"""
import sys
import os

from snesdis import cli

ORDER = ("B", "Y", "Select", "Start", "Up", "Down", "Left", "Right", "A", "X", "L", "R")
LETTERS = "BYsSUDLRAXlr"
BIT = {name: 1 << i for i, name in enumerate(ORDER)}
_CANON = {n.lower(): n for n in ORDER}


def parse_buttons(text):
    """'Right+B' -> bitmask. 'none' or '-' -> 0."""
    mask = 0
    if text.lower() in ("none", "-", ""):
        return 0
    for part in text.split("+"):
        key = part.strip().lower()
        if key not in _CANON:
            raise ValueError("unknown button %r" % part)
        mask |= BIT[_CANON[key]]
    return mask


def mask_to_names(mask):
    return [n for n in ORDER if mask & BIT[n]]


DIRS8 = ["Up", "Down", "Left", "Right", "Up+Left", "Up+Right", "Down+Left", "Down+Right"]


def _hold(mask, n):
    """Generator pieces for the seeded profiles: a pad mask for n frames."""
    for _ in range(n):
        yield mask


def _press(mask, n=3, gap=6):
    yield from _hold(mask, n)
    yield from _hold(0, gap)


def mask_to_field(mask):
    return "".join(LETTERS[i] if mask & (1 << i) else "." for i in range(12))


def field_to_mask(field):
    if len(field) != 12:
        raise ValueError("bad input field %r" % field)
    mask = 0
    for i, ch in enumerate(field):
        if ch != ".":
            if ch != LETTERS[i]:
                raise ValueError("bad input field %r" % field)
            mask |= 1 << i
    return mask


class Step:
    """One expanded element of a script: `frames` frames of the fixed mask `mask`, or a
    generator segment (`gen` is a callable(context) yielding one mask per frame), preceded
    by the listed events."""
    __slots__ = ("mask", "frames", "events", "gen")

    def __init__(self, mask=0, frames=0, events=None, gen=None):
        self.mask, self.frames, self.events, self.gen = mask, frames, events or [], gen


def _kv(args):
    pos, kw = [], {}
    for a in args:
        if "=" in a:
            k, v = a.split("=", 1)
            kw[k.lower()] = v
        else:
            pos.append(a)
    return pos, kw


def parse_script(path, _depth=0):
    """Parse an input script into a list of Step."""
    if _depth > 8:
        raise ValueError("include nesting too deep")
    lines = []
    with open(path, encoding="utf-8") as f:
        for n, raw in enumerate(f, 1):
            line = raw.split("#", 1)[0].strip()
            if line:
                lines.append((n, line.split()))
    steps, pos = _parse_block(lines, 0, path, _depth, top=True)
    return steps


def _parse_block(lines, i, path, depth, top=False):
    steps = []
    pending = []                # events to attach to the next step

    def emit(mask, frames, gen=None):
        nonlocal pending
        steps.append(Step(mask, frames, pending, gen))
        pending = []

    while i < len(lines):
        n, tok = lines[i]
        cmd, args = tok[0].lower(), tok[1:]
        i += 1
        try:
            if cmd == "end":
                if top:
                    raise ValueError("`end` without `repeat`")
                if pending:
                    emit(0, 0)
                return steps, i
            elif cmd == "wait":
                emit(0, int(args[0]))
            elif cmd == "hold":
                emit(parse_buttons(args[0]), int(args[1]))
            elif cmd == "press":
                hold = int(args[1]) if len(args) > 1 else 3
                gap = int(args[2]) if len(args) > 2 else 9
                emit(parse_buttons(args[0]), hold)
                emit(0, gap)
            elif cmd == "mash":
                mask, total = parse_buttons(args[0]), int(args[1])
                period = int(args[2]) if len(args) > 2 else 10
                on = max(1, period // 2)
                done = 0
                while done < total:
                    a = min(on, total - done)
                    emit(mask, a)
                    done += a
                    b = min(period - on, total - done)
                    if b > 0:
                        emit(0, b)
                        done += b
            elif cmd == "repeat":
                count = int(args[0])
                body, i = _parse_block(lines, i, path, depth)
                for _ in range(count):
                    if pending:
                        emit(0, 0)
                    steps.extend(Step(s.mask, s.frames, list(s.events), s.gen) for s in body)
            elif cmd in ("shot", "save", "mark"):
                pending.append((cmd, args[0]))
            elif cmd == "random":
                p, kw = _kv(args)
                frames = int(p[0])
                seed = int(kw.get("seed", "1"))
                from snesdis.emu import explore
                profile = kw.get("profile", explore.DEFAULT)
                emit(0, frames, explore.make(profile, seed, frames, kw))
            elif cmd == "include":
                inc = os.path.join(os.path.dirname(os.path.abspath(path)), args[0])
                if pending:
                    emit(0, 0)
                steps.extend(parse_script(inc, depth + 1))
            else:
                raise ValueError("unknown command %r" % cmd)
        except (IndexError, ValueError) as e:
            raise ValueError("%s line %d: %s" % (path, n, e))
    if not top:
        raise ValueError("%s: `repeat` without `end`" % path)
    if pending:
        emit(0, 0)
    return steps, i


class InputSource:
    """Frame-by-frame input. next(ctx) returns (mask, events) for the next frame, or None
    when the script is exhausted (the runner then keeps everything released)."""

    def __init__(self, steps):
        self.steps = steps
        self.i = 0
        self.left = 0
        self.gen = None
        self.started = False

    @classmethod
    def from_file(cls, path):
        if path is None:
            return cls([])
        if path.endswith(".inlog"):
            return cls(_load_log(path))
        return cls(parse_script(path))

    def next(self, ctx):
        events = []
        while True:
            if self.gen is not None:
                if self.left > 0:
                    self.left -= 1
                    mask = next(self.gen, 0)
                    return mask, events
                self.gen = None
            if self.started and self.left > 0:
                self.left -= 1
                return self.steps[self.i - 1].mask, events
            if self.i >= len(self.steps):
                return (None, events) if not events else (0, events)
            s = self.steps[self.i]
            self.i += 1
            self.started = True
            events.extend(s.events)
            self.left = s.frames
            if s.gen is not None:
                self.gen = s.gen(ctx)

    def total_frames(self):
        return sum(s.frames for s in self.steps)


def _load_log(path):
    steps = []
    with open(path, encoding="utf-8") as f:
        for raw in f:
            line = raw.rstrip("\n")
            if not line or line.startswith("#"):
                continue
            parts = line.split(" @")
            mask = field_to_mask(parts[0].strip())
            events = [tuple(p.split(None, 1)) for p in parts[1:]]
            if steps and not events and steps[-1].mask == mask and steps[-1].gen is None:
                steps[-1].frames += 1
            else:
                steps.append(Step(mask, 1, events))
    return steps


def compact(paths):
    """Input logs (*.inlog), concatenated, as input-script text: one `hold`/`wait` line per
    run of identical frames. Every line of every log is kept, the first included, so the
    result replays the same frames as the logs did when each was run from the previous
    one's end state."""
    out = []
    for p in paths:
        out.append("# from %s" % os.path.basename(p))
        for s in _load_log(p):
            for kind, name in s.events:
                out.append("%s %s" % (kind, name))
            names = "+".join(mask_to_names(s.mask))
            out.append(("hold %s %d" % (names, s.frames)) if names else ("wait %d" % s.frames))
    return "\n".join(out) + "\n"


def main(argv=None):
    ap = cli.parser(__doc__)
    sub = ap.add_subparsers(dest="command", required=True, metavar="COMMAND")
    p = sub.add_parser("compact", help="input logs -> one input script")
    p.add_argument("logs", nargs="+", metavar="LOG")
    p.add_argument("-o", dest="out", metavar="OUT.inp")
    p = sub.add_parser("frames", help="number of frames of a script or log")
    p.add_argument("script", metavar="SCRIPT")
    args = ap.parse_args(argv)
    if args.command == "compact":
        text = compact(args.logs)
        if args.out:
            with open(args.out, "w", encoding="utf-8", newline="\n") as f:
                f.write(text)
        else:
            sys.stdout.write(text)
    else:
        print(InputSource.from_file(args.script).total_frames())

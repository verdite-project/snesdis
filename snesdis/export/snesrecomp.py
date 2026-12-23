#!/usr/bin/env python3
"""What the database knows about the code, as input for the static recompiler SNESRecomp (docs/export.md).

    python tools/export/snesrecomp.py                   # into build/export/snesrecomp
    python tools/export/snesrecomp.py --out ../port/recomp
    python tools/export/snesrecomp.py --guesses         # code of tier 2 and 3 as well

Writes disassembly-layout.json (instructions, data, entries with their widths, targets of indirect jumps; no byte of
the ROM) and one bankBB.cfg for each bank code runs in, with the names of the routines. A bankBB.cfg that is there
already is never written over: ports add lines of their own. --force does.

What it leaves out, and says so: code of tier 2 and 3, bytes nobody typed (the recompiler takes "data" as "never code",
so an untraced routine must not be called that), programs that run from RAM, and tables behind an RTS or RTL.
"""
import bisect
import collections
import hashlib
import json
import os

from snesdis import cli
from snesdis import profile as gameprofile
from snesdis.c816 import canon, to_off
from snesdis.mapping import M

SCHEMA = "snesrecomp disassembly layout v1"
LAYOUT = "disassembly-layout.json"
MARK = "# written by snesdis export snesrecomp"
CALLS = (0xFC,)                                     # jsr (table,x)
JUMPS = (0x6C, 0x7C, 0xDC)                          # jmp (cell), jmp (table,x), jml [cell]
MAX_TARGETS = 4096                                  # of one jump: the recompiler refuses more


def h24(a):
    return "0x%06X" % a


def typed_bytes(p):
    """1 for each ROM byte that a person, a codec or the trace says is data, never for code."""
    out = bytearray(M.size)

    def mark(o, e):
        if o is not None and o < M.size:
            out[o:min(e, M.size)] = b"\1" * (min(e, M.size) - o)
    for d in p.datadefs:
        mark(d.args["_off"], d.args["_end"])
    for (o, e, _a) in p.assets:
        mark(o, e)
    for o, tb in p.table_at.items():
        mark(o, o + tb.end - tb.start)
    for (s, e, *_r) in p.db.fillers:
        o = to_off(s)
        mark(o, (o or 0) + e - s)
    for (s, e) in p.db.param_ranges:                # behind a COP or BRK
        o = to_off(s)
        mark(o, (o or 0) + e - s)
    for o in range(M.size):
        if p.kind[o]:
            out[o] = 0
    return out


def runs(flags):
    """[(start, end)] of the ones, cut where a bank ends."""
    out, o, n = [], flags.find(1), len(flags)
    while o >= 0:
        stop = min(n, (o // M.bank_size + 1) * M.bank_size)
        e = flags.find(0, o, stop)
        e = stop if e < 0 else e
        out.append((o, e))
        o = flags.find(1, e)
    return out


def exported(p, guesses):
    """Offsets of the instructions that go out."""
    return {o for o in p.insn_offs if o < M.size and (guesses or p.insn[o].tier <= 1)}


def dispatches(p, good):
    """-> ([(site, is it a call, [run addresses])], Counter of what was left out)."""
    from snesdis.model.regs import RegContexts
    rc = RegContexts(p)
    rc._graph()
    out, left = [], collections.Counter()
    for site in sorted(good):
        op = p.insn[site].op
        ents = rc.site_table.get(site, ((), False))[0]
        if op not in CALLS + JUMPS:
            if ents:
                left["behind RTS or RTL"] += 1
            continue
        if not ents:
            left["targets not known"] += 1
            continue
        targets = set()
        for t in ents:
            a = p.value(t) if t in good else None
            if a is not None and op != 0xDC:        # a word: the target is in the bank the jump runs in
                a = M.bank_of_run(t, p.run_bank(site))
            if a is None:
                left["targets not exported"] += 1
                break
            targets.add(a)
        else:
            if len(targets) > MAX_TARGETS:
                left["too many targets"] += 1
            else:
                out.append((site, op in CALLS, sorted(targets)))
    return out, left


def with_parameters(p):
    """-> (COP and BRK with parameters behind them, routines that hold one)."""
    sites = [to_off(a) for a, (size, _bank, _code) in p.db.copargs.items() if size != 0]
    sites = [o for o in sites if o is not None and o < M.size]
    return len(sites), len({bisect.bisect_right(p.routines, o) for o in sites})


def layout(p, rom, title, guesses=False):
    """-> (the layout, [(run address, name, m, x)] of the routines, Counter of what was left out)."""
    good = exported(p, guesses)
    left = collections.Counter()
    left["instructions of tier 2 and 3"] = sum(1 for o in p.insn_offs if o < M.size) - len(good)
    left["instructions that run from RAM"] = sum(1 for o in p.insn_offs if o >= M.size)
    typed = typed_bytes(p)
    left["bytes nobody typed"] = M.size - sum(typed) - sum(1 for o in range(M.size) if p.kind[o])
    routines = []
    for o in p.routines:
        if o in good:
            i = p.insn[o]
            routines.append((p.value(o), p.labels[o].name if o in p.labels else "sub_%06X" % canon(o), i.m, i.x))
    jumps, skipped = dispatches(p, good)
    for k, n in skipped.items():
        left["indirect jumps: " + k] = n
    out = {
        "schema": SCHEMA,
        "rom_sha256": hashlib.sha256(rom).hexdigest(),
        "provenance": {"tool": "snesdis", "title": title},
        "probe_entry_modes": True,
        "instructions": [[h24(p.value(o)), p.insn[o].ln] for o in sorted(good)],
        "entries": [{"pc24": h24(a), "m": m, "x": x} for a, _n, m, x in routines],
        "data_regions": [{"start_pc24": h24(canon(o)), "end_pc24": h24(canon(e - 1) + 1)} for o, e in runs(typed)],
        "dispatches": [{"site_pc24": h24(p.value(s)), "kind": "ptrcall" if call else "ptrtail", "targets": [h24(t) for t in ts]}
                       for s, call, ts in jumps],
    }
    return out, routines, left


def dump(value):
    """JSON with one item a line, so that a change of the database is a small change of the file."""
    parts = []
    for k, v in value.items():
        if isinstance(v, list) and v:
            text = "[\n" + ",\n".join("  " + json.dumps(i) for i in v) + "\n ]"
        else:
            text = json.dumps(v)
        parts.append(" %s: %s" % (json.dumps(k), text))
    return "{\n" + ",\n".join(parts) + "\n}\n"


def configs(routines):
    """{file name: text}: the names of the routines, by the bank they run in."""
    banks = collections.defaultdict(list)
    banks[0]
    for a, name, m, x in routines:
        # with LoROM the recompiler takes $80+n and $n as one bank
        banks[a >> 16 & 0x7F if M.mode == "lorom" else a >> 16].append((a & 0xFFFF, name, m, x))
    out = {}
    for b, lst in banks.items():
        lines = [MARK, "bank = %02X" % b] + (["auto_vectors"] if b == 0 else [])
        lines += ["func %s %04X entry_mx:%d,%d" % (name, a, m, x) for a, name, m, x in sorted(lst)]
        out["bank%02x.cfg" % b] = "\n".join(lines) + "\n"
    return out


def main(argv=None):
    ap = cli.parser(__doc__)
    ap.add_argument("--out", help="directory (default: build/export/snesrecomp of the game)")
    ap.add_argument("--guesses", action="store_true", help="code of tier 2 and 3 as well")
    ap.add_argument("--force", action="store_true", help="write over the bankBB.cfg files that are there")
    args = ap.parse_args(argv)
    P = gameprofile.current()
    out = os.path.abspath(args.out) if args.out else os.path.join(P.root, "build", "export", "snesrecomp")
    from snesdis.unrefcheck import load_program
    p = load_program()
    errors = [e for e in p.db.problems + p.problems if e.sev == "error"]
    if errors:
        print("export: the database has %d error(s), the first: %s\nexport: nothing written; see python tools/lint.py" % (len(errors), errors[0]))
        return 1
    value, routines, left = layout(p, P.read_rom(), P.title, args.guesses)
    if not value["instructions"]:
        print("export: no code in the database; run python tools/dis/trace.py first")
        return 1
    os.makedirs(out, exist_ok=True)
    with open(os.path.join(out, LAYOUT), "w", encoding="utf-8", newline="\n") as f:
        f.write(dump(value))
    kept = []
    files = configs(routines)
    for name, text in sorted(files.items()):
        path = os.path.join(out, name)
        if os.path.exists(path) and not args.force:
            kept.append(name)
            continue
        with open(path, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
    print("export: %d instructions, %d routines, %d data ranges, %d indirect jumps, %d bank files" % (
        len(value["instructions"]), len(routines), len(value["data_regions"]), len(value["dispatches"]), len(files)))
    for k, n in left.items():
        if n:
            print("  left out: %d %s" % (n, k))
    calls, inside = with_parameters(p)
    if calls:
        print("  %d routines hold %d COP or BRK with parameters behind them: SNESRecomp interprets such a routine (docs/export.md)" % (
            inside, calls))
    if kept:
        print("  not written, already there (--force writes them): %s" % ", ".join(kept))
    print("export: written to %s" % out)
    return 0

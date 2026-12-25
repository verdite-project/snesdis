#!/usr/bin/env python3
"""wramptr.py -- explain WRAM differences between the original and a shifted (relocated) ROM.

A ROM whose code and data have moved legitimately differs in work RAM wherever the game keeps a
ROM address: the cell holds the relocated value. This tool tells those cells apart from real
behaviour differences, so the `wram_safe` channel of a shifted build gets a verdict.

    # 1. the pointer cells, derived from the database (written with the evidence of each)
    python tools/emu/wramptr.py decl --out build/<name>/wram_ptrs.tsv

    # 2. record both runs: per frame, the WRAM bytes that changed (zlib stream, ~1 MB per 1,000 frames)
    python tools/emu/wramptr.py record --rom baserom.sfc --inputs S.inp \\
        --out build/<name>/a.wd [--frames N] [--inlog-out build/<name>/a.inlog] [--sram F.srm]
    python tools/emu/wramptr.py record --rom build/<shift>/NAME.sfc --inputs build/<name>/a.inlog \\
        --out build/<name>/b.wd

    # 3. classify every differing WRAM byte of every frame
    python tools/emu/wramptr.py classify --a build/<name>/a.wd --b build/<name>/b.wd \\
        --map build/<shift>/shift-map.tsv --decl build/<name>/wram_ptrs.tsv \\
        --boot-a build/<match build>/boot.bin --exclude 00100-001FF [--list 40] [--explained-out F]

classify: a differing byte is EXPLAINED when it lies in a declared pointer cell (2 bytes, or 3 for
a long pointer) and the cell's value in run B is the layout-map image of its value in run A:
value_a, read as an address in the cell's declared bank, maps through shift-map.tsv to value_b
(an address one past the end of a moved piece is mapped as end-1, +1). Also explained: a byte of a
block copy of the ROM that still holds the copied byte in both runs; a byte of the boot program's
RAM copy (7E:8000) that is still the assembled byte of its own build (--boot-a / --boot-b); a byte
of declared stack memory that is part of a return address or pushed address (docs/relocation.md);
and a byte of a declared cell that is caught half-written at the frame end (it keeps its value
into the next frame, where the cell maps). Everything else is UNEXPLAINED. Exit status 0 = no
unexplained byte in any frame, 1 = some, 2 = error. --explained-out writes every byte that was
explained, the input for the `wram_safe` exclusion list (tools/emu/wram_exclude.txt).

decl: a WRAM cell is a pointer cell with bank B when the code stores into it a value that was
    (imm)   loaded as an immediate the database writes as a ROM label of bank B (operands.txt /
            operands.auto.txt, i.e. a proven pointer operand);
    (field) loaded from a pointer field / pointer table (data.auto.txt, typed tables) whose
            targets are in bank B;
    (copy)  loaded from another pointer cell of bank B (fixpoint), possibly with an ADC/SBC/INC
            in between (pointer arithmetic: advancing through the object);
    (seed)  declared in db/seeds.txt with `wramptr <addr> ptr16|ptr24 bank=BB [stride=N count=K]`
            and evidence in the comment (copies the data flow above cannot follow: block copies of
            a record that holds pointer fields, pointers built in the stack frame, ...).
The source register is followed backwards inside the basic block (no label, no branch in
between) through TAX/TXA/TAY/TYA/TXY/TYX and PHA/PLA pairs are not followed. A store that is
indexed and whose operand lies in a RAM array declared `of=Struct` declares that field in every
record of the array; other indexed stores declare nothing (use a seed).

On an SA-1 cartridge the I-RAM and the BW-RAM are recorded and classified like work RAM; the stack of the SA-1 is in the I-RAM
(`wramstack 00:3700-37FF`). Places are written as in ram.py: work RAM by its offset, the rest by its address.
"""
import argparse
import bisect
import collections
import os
import re
import struct
import sys
import zlib

from snesdis.c816 import fa
from snesdis.emu import ram
from snesdis.emu.env import M, P, ROM, ROOT


# ---- shift map --------------------------------------------------------------------------------

def to_off(addr):
    """CPU address -> file offset, or None for non-ROM."""
    return M.rom_off(addr)


def in_bank(n, bank):
    """The 16-bit address of file offset n when `bank` shows it, else None."""
    if n is None or not 0 <= n < M.size:
        return None
    a = M.canon(n)
    return a & 0xFFFF if a >> 16 == M.canon_bank(bank) else None


class ShiftMap:
    def __init__(self, path):
        self.pieces = []                       # (start off, end off, new off)
        with open(path, encoding="utf-8") as f:
            lines = f.readlines()
        for line in lines:
            c = line.rstrip("\n").split("\t")
            if len(c) != 3 or ":" not in c[0] or line.startswith("#"):
                continue
            try:
                a = to_off(int(c[0].replace(":", ""), 16))
                e = to_off(int(c[1].replace(":", ""), 16) - 1)
                n = to_off(int(c[2].replace(":", ""), 16))
            except ValueError:
                continue
            if a is None or e is None or n is None:
                continue
            self.pieces.append((a, e + 1, n))
        self.pieces.sort()
        self.starts = [p[0] for p in self.pieces]

    def off(self, o):
        i = bisect.bisect_right(self.starts, o) - 1
        if i >= 0 and o < self.pieces[i][1]:
            return self.pieces[i][2] + (o - self.pieces[i][0])
        return None

    def image(self, addr):
        """Address (bank:offset) -> the file offset of the same byte in the shifted ROM, or None."""
        o = to_off(addr)
        if o is None:
            return None
        n = self.off(o)
        if n is None and o > 0:
            p = self.off(o - 1)                 # one past the end of a piece
            n = p + 1 if p is not None else None
        return n

    def image_end(self, addr):
        """The image of an address read as one past the end of the byte before it (a pointer left
        at the end of a stream whose next byte belongs to another piece), or None."""
        o = to_off(addr)
        if o is None or o == 0:
            return None
        p = self.off(o - 1)
        return p + 1 if p is not None else None


# ---- WRAM delta streams ------------------------------------------------------------------------

MAGIC = b"WRAMDLT1"


def record(args):
    import numpy as np
    import shutil
    from snesdis.emu import inputs as inp
    from snesdis.emu import mesen
    out = os.path.abspath(args.out)
    home = out + ".home"
    shutil.rmtree(home, ignore_errors=True)
    os.makedirs(home)
    src = inp.InputSource.from_file(args.inputs)
    frames = args.frames or src.total_frames()
    m = mesen.Mesen(home)
    m.load(os.path.abspath(args.rom), sram=os.path.abspath(args.sram) if args.sram else None)
    ctx = type("Ctx", (), {})()
    ctx.m, ctx.frame, ctx.rom = m, 0, args.rom
    comp = zlib.compressobj(6)
    f = open(out, "wb")
    f.write(MAGIC)
    prev = np.zeros(len(m.ram()), dtype=np.uint8)
    log = []

    def emit(b):
        f.write(comp.compress(b))

    def on_frame(mm, frame):
        ctx.frame = frame
        cur = np.frombuffer(mm.ram(), dtype=np.uint8).copy()
        idx = np.flatnonzero(cur != prev)
        runs = []
        if len(idx):
            brk = np.flatnonzero(np.diff(idx) > 4) + 1
            for seg in np.split(idx, brk):
                s, e = int(seg[0]), int(seg[-1]) + 1
                runs.append((s, cur[s:e].tobytes()))
        emit(struct.pack("<II", frame, len(runs)))
        for s, b in runs:
            emit(struct.pack("<IH", s, len(b)) + b)
        prev[:] = cur
        mask, _ev = src.next(ctx)
        mask = mask or 0
        mm.set_input(inp.mask_to_names(mask))
        log.append(inp.mask_to_field(mask))

    mask, _ev = src.next(ctx)
    mask = mask or 0
    m.set_input(inp.mask_to_names(mask))
    log.append(inp.mask_to_field(mask))
    try:
        n = m.run(on_frame, frames, timeout=args.timeout)
    finally:
        m.close()
        f.write(comp.flush())
        f.close()
        shutil.rmtree(home, ignore_errors=True)
    if args.inlog_out:
        with open(args.inlog_out, "w", encoding="utf-8", newline="\n") as g:
            g.write("\n".join(log) + "\n")
    print("recorded %d frames -> %s" % (n, args.out))


def read_stream(path):
    """Yield (frame, [(offset, bytes)]) from a delta stream."""
    d = zlib.decompressobj()
    with open(path, "rb") as f:
        if f.read(len(MAGIC)) != MAGIC:
            raise SystemExit("%s: not a WRAM delta stream" % path)
        buf = b""
        pos = 0
        while True:
            chunk = f.read(1 << 20)
            if chunk:
                buf = buf[pos:] + d.decompress(chunk)
            else:
                buf = buf[pos:] + d.flush()
            pos = 0
            while True:
                if len(buf) - pos < 8:
                    break
                frame, n = struct.unpack_from("<II", buf, pos)
                p = pos + 8
                runs = []
                ok = True
                for _ in range(n):
                    if len(buf) - p < 6:
                        ok = False
                        break
                    s, ln = struct.unpack_from("<IH", buf, p)
                    if len(buf) - p - 6 < ln:
                        ok = False
                        break
                    runs.append((s, buf[p + 6:p + 6 + ln]))
                    p += 6 + ln
                if not ok:
                    break
                yield frame, runs
                pos = p
            if not chunk:
                return


# ---- declarations ------------------------------------------------------------------------------

def parse_ranges(path):
    """A file of ranges (`lo-hi`, commas or lines, `#` comments) or the same as a string
    (`00100-001FF`), as run.py reads --wram-exclude."""
    out = []
    if not path:
        return out
    lines = open(path, encoding="utf-8") if os.path.exists(path) else [path]
    for line in lines:
        for part in line.split("#", 1)[0].strip().replace(" ", "").split(","):    # as run.py reads the file
            if not part:
                continue
            a, _, b = part.partition("-")
            out.append((ram.parse(a), ram.parse(b or a)))
    return out


def load_decl(path):
    """-> {WRAM offset of a byte: (cell offset, size, bank, decl index)}, [decl lines]."""
    cover = {}
    lines = []
    stacks = []                                  # (first, last, decl index, banks)
    rets = set()                                 # return addresses (bank:address a JSR/JSL pushes)
    copies = []                                  # (WRAM destination, length, ROM source, decl index)
    for line in open(path, encoding="utf-8"):
        if line.startswith("#") or not line.strip():
            continue
        c = line.rstrip("\n").split("\t")
        lines.append(c)
        k = len(lines) - 1
        if c[1] == "stack":
            sb = tuple(int(x, 16) for x in c[2].split(",") if x != "-")
            stacks.append((ram.parse(c[0]), ram.parse(c[0]) + int(c[4]) - 1, k, sb))
            continue
        if c[1] == "copy":
            copies.append((ram.parse(c[0]), int(c[4]), int(c[2], 16), k))
            continue
        if c[1] == "ret":
            rets.update(int(x, 16) for x in c[5].split(": ", 1)[1].split(","))
            continue
        cell, size, bank = ram.parse(c[0]), int(c[1]), tuple(int(x, 16) for x in c[2].split(","))
        stride, count = int(c[3], 16), int(c[4])
        for i in range(count):
            o = cell + i * stride
            for j in range(size):
                cover.setdefault(o + j, []).append((o, size, bank, k))
    return cover, lines, stacks, rets, copies


def ram_program():
    """(WRAM offset, image name) of the program that is unpacked into RAM (the first `overlay` line of the
    database), or (0, None)."""
    from snesdis import db as dbmod
    d = dbmod.DB(load_code=False)
    if not d.overlays:
        return 0, None
    ram = d.overlays[0][0]
    return ram - 0x7E0000, next((r.image for r in d.regions if r.start == ram), None)


def classify(args):
    import numpy as np
    sm = ShiftMap(args.map)
    cover, dlines, stacks, rets, copies = load_decl(args.decl)
    rom_a = open(args.rom_a, "rb").read()
    rom_b = open(args.rom_b or os.path.join(os.path.dirname(os.path.abspath(args.map)), P.output("sfc")), "rb").read()
    WRAM = ram.size()
    in_stack = np.zeros(WRAM, dtype=np.int32) - 1
    copy_src = {}                                # WRAM byte -> (ROM offset in A, in B, decl index)
    for dst, ln, src, k in copies:
        for i in range(ln):
            oa = to_off(src + i)
            ob = sm.image(src + i)
            if oa is not None and ob is not None:
                copy_src[dst + i] = (oa, ob, k)
    stack_banks = {}
    for lo, hi, k, sb in stacks:
        in_stack[lo:hi + 1] = k
        stack_banks[k] = sb
    # the program that is unpacked into RAM and runs there (`overlay` in db/seeds.txt): its code holds relocated operands, so a byte of the RAM copy is explained while it is
    # still the assembled byte of its own build in both runs (a byte overwritten since is checked
    # like any other)
    boot_a = boot_b = b""
    boot_at, image = ram_program()
    bpath_b = args.boot_b or os.path.join(os.path.dirname(os.path.abspath(args.map)), "%s.bin" % image)
    if args.boot_a and os.path.exists(args.boot_a) and os.path.exists(bpath_b):
        boot_a, boot_b = open(args.boot_a, "rb").read(), open(bpath_b, "rb").read()
    boot_n = min(len(boot_a), len(boot_b))
    excl = np.zeros(WRAM, dtype=bool)
    for a, b in parse_ranges(args.exclude):
        excl[a:b + 1] = True
    wa = np.zeros(WRAM, dtype=np.uint8)
    wb = np.zeros(WRAM, dtype=np.uint8)

    def word(w, o, n):
        v = 0
        for j in range(n):
            v |= int(w[o + j]) << (8 * j)
        return v

    def check(cell, size, banks):
        """Is the value of the cell in run B the layout image of its value in run A?"""
        va, vb = word(wa, cell, size), word(wb, cell, size)
        if va == vb:
            return True
        if size == 1:                                   # low byte of a pointer, high byte gone
            return any((lambda a: a is not None and (a & 0xFF) == vb)(
                in_bank(sm.image((bk << 16) | (h << 8) | va), bk)) for bk in banks for h in range(256))
        if size == 3:
            ob = to_off(vb)
            return ob is not None and ob in (sm.image(va), sm.image_end(va))
        for bk in banks:
            for n in (sm.image((bk << 16) | va), sm.image_end((bk << 16) | va)):
                if in_bank(n, bk) == vb:
                    return True
        return False

    def stack_check(o, k):
        """A byte of stack memory: part of a long pointer whose bank byte is the same in both runs
        and whose address maps (also what a JSL pushes), of a return address of a JSR of the
        database whose image is the value in run B, of a 16-bit address in one of the region's
        declared banks (a pushed register), or a saved status byte that differs only in N/Z."""
        if (int(wa[o]) ^ int(wb[o])) & ~0x82 & 0xFF == 0:
            return "flags"
        for c in (o - 2, o - 1, o):
            if c < 0 or c + 3 > WRAM:
                continue
            va, vb = word(wa, c, 3), word(wb, c, 3)
            if va == vb or (va >> 16) != (vb >> 16):
                continue
            n = sm.image(va)
            ob = to_off(vb)
            if n is not None and ob is not None and n == ob and (va >> 16) >= M.base:
                return "long"
        for c in (o - 1, o):
            va, vb = word(wa, c, 2), word(wb, c, 2)
            if va == vb:
                continue
            for bk in M.canon_banks:
                n = sm.image((bk << 16) | va)
                if in_bank(n, bk) != vb:
                    continue
                if ((bk << 16) | va) in rets or bk in stack_banks[k]:
                    return "ret"
        # the high byte of an address in one of the region's banks whose low byte has been
        # overwritten since (7E:05C6, frame 999 of play_sword: the Huffman reader's pushed D2 stream
        # address $F152 -> $7446 one frame earlier at 7E:05CE, only $F1 -> $74 is left)
        va, vb = int(wa[o]), int(wb[o])
        for bk in stack_banks[k]:
            for lo in range(256):
                n = in_bank(sm.image((bk << 16) | (va << 8) | lo), bk)
                if n is not None and n >> 8 == vb:
                    return "hi"
        # the low byte alone of such an address, pushed by an 8-bit PHA (7E:05C5, frame 656 of
        # status_party.inp: the boot program's interrupt handler at 7E:A266 saves A with `phb / pha`
        # while A holds the low byte of the Huffman reader's D2 stream address, $1E of D2:EE1E)
        for bk in stack_banks[k]:
            for hi in range(256):
                n = in_bank(sm.image((bk << 16) | (hi << 8) | va), bk)
                if n is not None and (n & 0xFF) == vb:
                    return "lo"
        return None

    used = collections.Counter()
    bad_frames = collections.Counter()   # frame -> unexplained bytes
    bad_cells = collections.Counter()
    first = {}                       # offset -> (frame, word a, word b)
    runs_ = {}                       # offset -> [first, last] frame of the current unexplained run
    longest = {}                     # offset -> longest run of consecutive unexplained frames
    frames = max_diff = 0

    def bad(o, f, va, vb):
        bad_frames[f] += 1
        bad_cells[o] += 1
        r = runs_.get(o)
        if r is not None and r[1] == f - 1:
            r[1] = f
        else:
            r = runs_[o] = [f, f]
        longest[o] = max(longest.get(o, 0), r[1] - r[0] + 1)
        if o not in first:
            first[o] = (f, va, vb)

    # A byte of a declared cell that does not map may be a cell caught half-written at the frame end
    # (inn_save.inp frame 1727: the record copy C1:DFEC writes the word at Actor+$7A, so the low byte
    # of the +$7B pointer, and the frame ends before it writes +$7C). Such a byte is held over one
    # frame: it is explained when in both runs it keeps its value into the next frame and the cell
    # then maps.
    explained = {}                   # offset -> how its last explained difference was explained
    deferred = []                    # (offset, frame, a byte, b byte, [(cell, size, banks, k)], word a, word b)
    for (fa_, ra), (fb_, rb) in zip(read_stream(args.a), read_stream(args.b)):
        if fa_ != fb_:
            raise SystemExit("frame numbers out of step: %d / %d" % (fa_, fb_))
        for s, b in ra:
            wa[s:s + len(b)] = np.frombuffer(b, dtype=np.uint8)
        for s, b in rb:
            wb[s:s + len(b)] = np.frombuffer(b, dtype=np.uint8)
        frames = fa_
        for (o, f, ba, bb, cells, va, vb) in deferred:
            if wa[o] == ba and wb[o] == bb and any(check(c, sz, bks) for (c, sz, bks, _k) in cells):
                used["torn"] += 1
                explained[o] = "torn"
            else:
                bad(o, f, va, vb)
        deferred = []
        idx = np.flatnonzero((wa != wb) & ~excl)
        if not len(idx):
            continue
        max_diff = max(max_diff, len(idx))
        seen = {}
        for o in idx.tolist():
            ok = False
            for cell, size, banks, k in cover.get(o, ()):
                key = (cell, size, banks)       # RAM that two kinds of records share has two declarations
                if key not in seen:
                    seen[key] = check(cell, size, banks)
                    if seen[key]:
                        used[k] += 1
                if seen[key]:
                    ok = True
                    explained[o] = "cell %s" % ram.show(cell)
                    break
            if not ok and o in copy_src:
                oa, ob, k = copy_src[o]
                if wa[o] == rom_a[oa] and wb[o] == rom_b[ob]:  # still the copied ROM byte, both runs
                    used[k] += 1
                    ok = True
                    explained[o] = "copy"
            if not ok and boot_at <= o < boot_at + boot_n and wa[o] == boot_a[o - boot_at] and \
                    wb[o] == boot_b[o - boot_at]:
                used["boot"] += 1
                ok = True
                explained[o] = "boot"
            if not ok and in_stack[o] >= 0:
                r = stack_check(o, int(in_stack[o]))
                if r is not None:
                    used[int(in_stack[o])] += 1
                    ok = True
                    explained.setdefault(o, "stack")
            if not ok:
                o2 = min(o + 1, WRAM - 1)
                va, vb = int(wa[o]) | int(wa[o2]) << 8, int(wb[o]) | int(wb[o2]) << 8
                if cover.get(o):
                    deferred.append((o, fa_, int(wa[o]), int(wb[o]), [(c, sz, bks, k) for (c, sz, bks, k) in cover[o] if sz > 1], va, vb))
                else:
                    bad(o, fa_, va, vb)
    for (o, f, ba, bb, cells, va, vb) in deferred:
        bad(o, f, va, vb)
    bad_frames = sorted(bad_frames.items())
    if args.explained_out:
        # every WRAM byte whose difference was explained, as ranges: the input for the `wram_safe`
        # exclusion list of compare.py (tools/emu/wram_exclude.txt)
        with open(args.explained_out, "w", encoding="utf-8", newline="\n") as g:
            for o in sorted(explained):
                g.write("%s\t%s\n" % (ram.show(o), explained[o]))

    print("frames %d; most differing bytes in one frame %d; declarations %d (%d used)" % (
        frames, max_diff, len(dlines), len(used)))
    print("frames with unexplained bytes: %d" % len(bad_frames))
    if bad_frames:
        ws = []
        for f, _n in bad_frames:
            if ws and ws[-1][1] == f - 1:
                ws[-1][1] = f
            else:
                ws.append([f, f])
        print("  windows: " + " ".join("%d-%d" % (a, b) if b > a else str(a) for a, b in ws[:30]))
        print("unexplained bytes (WRAM offset: frames differing, longest run of consecutive frames, first"
              " frame, word at the offset a -> b, banks in which b is the layout image of a):")
        for o, n in sorted(bad_cells.items(), key=lambda t: (first[t[0]][0], t[0]))[:args.list]:
            f, w0, w1 = first[o]
            banks = [b for b in M.canon_banks if in_bank(sm.image((b << 16) | w0), b) == w1]
            print("  %s  %6d  run %-5d first %d  %04X -> %04X  %s" % (ram.show(o), n, longest[o], f, w0, w1,
                                                          " ".join("%02X" % b for b in banks) or "-"))
    if args.used:
        print("declarations that explained a difference (cell-frames):")
        for k, n in sorted(used.items(), key=lambda t: (isinstance(t[0], str), t[0] if isinstance(t[0], int) else 0)):
            print("  %6d  %s" % (n, {"boot": "boot program bytes (--boot-a / --boot-b)", "torn": "cells caught half-written at"
                                     " the frame end"}.get(k) or "\t".join(dlines[k])))
    return 1 if bad_frames else 0


# ---- deriving the declarations from the database ----------------------------------------------

def derive(args):
    from snesdis import db as dbmod
    from snesdis.trace import run as tracemod
    from snesdis.model import analysis
    from snesdis.model.ptrs import romread_lines
    from snesdis.c816 import OPS
    database = dbmod.DB()
    img = tracemod.load_image(database)
    prog = analysis.Program(img, database)
    for q in database.problems:
        if q.sev == "error":                    # such a line declares nothing: say so here too
            print("%s:%d: error: %s" % (q.file, q.line, q.msg), file=sys.stderr)

    ident = re.compile(r"[A-Za-z_@][A-Za-z0-9_@]*")

    def operand_bank(site):
        """Bank of the ROM label an immediate at `site` is written as, or None."""
        t = prog.immptr.get(site)
        if t is None:
            ent = database.operands.get(_addr(site))
            if ent is None:
                return None
            text = ent[0]
            for nm in ident.findall(text):
                lab = prog.label_by_name.get(nm)
                if lab is not None:
                    t = lab.off
                    break
            if t is None:
                return None
        r = prog.region_of(t)
        if r is None or t >= prog.n:
            return None
        return prog.run_bank(t)

    def _addr(off):
        a = prog.value(off)
        if a in database.operands or off >= M.size:
            return a
        return M.canon(off)   # code run through a mirror bank (00:84E1)

    # ROM bytes inside pointer fields / pointer tables -> (field start, size, bank of the target)
    field_at = {}
    for o, (size, t, a24) in prog.ptr_fields.items():
        if o in prog.packed:                        # its words are no address before the game has unpacked them
            continue
        for j in range(size):
            field_at[o + j] = (o, size, prog.run_bank(t))
    for to, tab in prog.table_at.items():
        ents = getattr(tab, "entries", None) or []
        size = getattr(tab, "size", 2) or 2
        for i, t in enumerate(ents):
            if t is None:
                continue
            o = to + i * size
            bank = prog.run_bank(t) if isinstance(t, int) and t < prog.n and prog.region_of(t) else None
            if bank is None:
                continue
            for j in range(size):
                field_at.setdefault(o + j, (o, size, bank))

    # runtime ROM reads of the original ROM (emulator coverage): a load whose every read lands on
    # pointer fields of one bank loads a pointer of that bank, whatever its addressing mode
    romread = {}
    if args.romread and os.path.exists(args.romread):
        for line in romread_lines(args.romread):
            if line.startswith("#"):
                continue
            c = line.rstrip("\n").split("\t")
            if len(c) != 3:
                continue
            o = to_off(int(c[0], 16))
            if o is None:
                continue
            rs = []
            for r in c[2].split(","):
                lo, _, hi = r.partition("-")
                rs.append((to_off(int(lo, 16)), to_off(int(hi or lo, 16))))
            romread[o] = (int(c[1]), rs + (romread[o][1] if o in romread else []))

    def romread_bank(site):
        ent = romread.get(site)
        if ent is None or ent[0] != 2:
            return None
        banks = set()
        for lo, hi in ent[1]:
            if lo is None or hi is None:
                return None
            f = field_at.get(lo)
            if f is None or f[0] != lo or f[1] != 2:
                return None
            for b in range(lo, hi + 1):
                g = field_at.get(b)
                if g is None:
                    return None
                banks.add(g[2])
        return frozenset(banks) if banks else None

    LOADS = {0xA9: "A", 0xA2: "X", 0xA0: "Y"}               # immediates
    STORE_REG = {}
    for op, (mn, mode) in enumerate(OPS):
        if mn in ("STA", "STX", "STY"):
            STORE_REG[op] = mn[2]
    breaks = set(prog.labels) | set(prog.routines)

    def wram_of(ins):
        a, assumed = prog.mem_address(ins)
        return None if a is None else ram.index(a)

    def record_base(ins, w):
        """For an indexed store into an of=Struct array: (array start, struct size, count, field offset)."""
        mode = OPS[ins.op][1]
        if mode not in ("ax", "ay", "alx", "dx", "dy"):
            return None
        hit = prog.ram_lookup(ram.address(w), None)
        if hit is None:
            return None
        sym, d = hit
        of = (sym.args or {}).get("of")
        st = database.structs.get(of) if of else None
        if st is None or not st.size:
            return None
        start = ram.index(sym.addr)
        count = max(1, sym.size // st.size) if getattr(sym, "size", None) else 1
        return start, st.size, count, d % st.size

    def _rom_field(ins):
        """Bank of the 2-byte pointer field a non-indexed ROM operand reads, or None."""
        a, _assumed = prog.mem_address(ins)
        if a is None or M.rom_off(a) is None:
            return None
        ro = to_off(a)
        f = field_at.get(ro) if ro is not None else None
        return f[2] if f is not None and f[0] == ro and f[1] == 2 else None

    def source(off, reg, depth=0):
        """Walk back from the store at off to the instruction that put the value into `reg`.
        -> ("imm", bank, site) | ("field", bank, site) | ("cell", wram, site) | None."""
        o = off
        steps = 0
        while steps < 24:
            ins = prog.prev_insn(o)
            if o in breaks and o != off:
                # a routine entered by falling into it from the code above (C0:F643 `lda [$00]`
                # falls into Sprite_ParseFrame C0:F645, which stores A to $10): follow that path
                lab = prog.labels.get(o)
                if ins is None or lab is None or lab.kind not in ("routine", "entry") or \
                        OPS[ins.op][0] in ("RTS", "RTL", "RTI", "JMP", "JML", "BRA", "BRL", "STP"):
                    return None
            if ins is None:
                return None
            p = ins.off
            mn, mode = OPS[ins.op]
            if mn in ("JSR", "JSL", "RTS", "RTL", "RTI", "JMP", "JML", "BRA", "BRL") or mode == "r":
                return None
            if reg == "A" and mn in ("TXA", "TYA"):
                reg = mn[1]
            elif reg == "X" and mn in ("TAX", "TYX"):
                reg = "A" if mn == "TAX" else "Y"
            elif reg == "Y" and mn in ("TAY", "TXY"):
                reg = "A" if mn == "TAY" else "X"
            elif mn in ("LDA", "LDX", "LDY") and mn[2] == reg:
                if mode in ("im", "ix", "i8"):
                    b = operand_bank(p)
                    return ("imm", b, p) if b is not None else ("raw", None, p)
                rr = romread_bank(p)
                if rr is not None:
                    return ("field", rr, p)
                a, _assumed = prog.mem_address(ins)
                if a is None:
                    return None
                ro = to_off(a)
                if ro is not None:
                    if mode in ("ax", "ay", "alx"):
                        # a table read: the banks of every field of the table (the tileset pointers
                        # CB:4000 point into CB, CC and C8; C2:A078)
                        f = field_at.get(ro)
                        if f is None or f[0] != ro:
                            return None
                        banks, q = set(), ro
                        while len(banks) < 8 and q - ro < 0x1000:
                            g = field_at.get(q)
                            if g is None or g[0] != q or g[1] != f[1]:
                                break
                            banks.add(g[2])
                            q += g[1]
                        return ("field", frozenset(banks) if len(banks) > 1 else f[2], p)
                    f = field_at.get(ro)
                    return ("field", f[2], p) if f is not None and f[0] == ro else None
                k = ram.index(a)
                if k is not None and mode in ("a", "d", "al"):
                    return ("cell", (k, 2, 0, 1), p)
                if k is not None:
                    rb = record_base(ins, k)
                    if rb is not None:
                        return ("cell", (rb[0] + rb[3], 2, rb[1], rb[2]), p)
                return None
            elif mn.startswith("LD") or mn.startswith("PL") or (mn.startswith("T") and mn.endswith(reg) and len(mn) == 3):
                if mn[-1] == reg or mn == "PL" + reg:
                    return None
            elif reg == "A" and mn in ("ADC", "SBC") and mode in ("im", "ix", "i8") and operand_bank(p) is not None:
                return ("imm", operand_bank(p), p)          # index + table base: the base is the pointer
            elif reg == "A" and mn == "ADC" and mode in ("a", "al") and _rom_field(ins) is not None:
                # offset + a base read from a pointer field (`adc f:PaletteAnim_Data` at C1:B7B3: row *
                # $1E + the table base in the first word of PaletteAnim_Data): the base is the pointer
                return ("field", _rom_field(ins), p)
            elif reg == "A" and mn in ("ADC", "SBC", "INC", "DEC", "CLC", "SEC", "REP", "SEP"):
                pass                               # pointer arithmetic / flag changes keep the pointer
            elif reg == "A" and mn in ("AND", "ORA", "EOR", "ASL", "LSR", "ROL", "ROR", "XBA", "TDC", "TSC"):
                return None
            elif reg in ("X", "Y") and mn in ("IN" + reg, "DE" + reg):
                pass
            o = p
            steps += 1
        return None

    def copy_loop(off, ins, rb):
        """`lda f:T,x / sta a:D,y / inx / inx / iny / iny / dec counter / bne` (or the same with
        X/Y swapped): a record of T copied into the struct array. Every pointer field of the ROM
        table T at offset k (mod the copy length) declares D+k."""
        o = off + ins.ln
        incs = {"X": 0, "Y": 0}
        back = None
        for _ in range(8):
            i2 = prog.insn.get(o)
            if i2 is None:
                return
            mn2, mode2 = OPS[i2.op]
            if mn2 in ("INX", "INY"):
                incs[mn2[2]] += 1
            elif mn2 in ("BNE", "BPL", "BCC") and mode2 == "r":
                v = i2.val if i2.val < 0x80 else i2.val - 0x100
                back = o + i2.ln + v
                break
            elif mn2 not in ("DEC", "DEX", "DEY", "CPX", "CPY", "CMP"):
                return
            o += i2.ln
        if back is None or incs["X"] != incs["Y"] or incs["X"] not in (1, 2):
            return
        ld = prog.prev_insn(off)
        if ld is None or ld.off != back or OPS[ld.op][0] != "LDA" or OPS[ld.op][1] not in ("alx", "ax"):
            return
        a, _ = prog.mem_address(ld)
        t0 = to_off(a) if a is not None else None
        if t0 is None:
            return
        # the copy length: `lda #n / sta z:c` before the loop, counted down by `dec z:c`
        n = None
        q = back
        for _ in range(12):
            pi = prog.prev_insn(q)
            if pi is None:
                break
            if OPS[pi.op][0] == "LDA" and OPS[pi.op][1] in ("im", "ix", "i8"):
                nxt = prog.insn.get(pi.off + pi.ln)
                if nxt is not None and OPS[nxt.op][0] == "STA":
                    n = pi.val
                    break
            q = pi.off
        if not n:
            return
        length = n * incs["X"]
        start, size_, count, field = rb
        found = collections.defaultdict(collections.Counter)
        for fo, (fsz, _t, a24) in prog.ptr_fields.items():
            if fsz == 2 and t0 <= fo < t0 + 0x10000 and prog.region_of(fo) is prog.region_of(t0):
                found[(fo - t0) % length][prog.run_bank(_t)] += 1
        here = fa(prog.value(off))
        for k, banks in found.items():
            for bank in banks:
                decls.setdefault((start + field + k, 2, size_, count), {}).setdefault(bank, (
                    "record copy at %s of %d bytes from %02X:%04X: pointer field at +$%X of the source records" % (
                        here, length, prog.run_bank(t0), t0 & 0xFFFF, k)))

    def scratch_source(load, cell, depth=0):
        """A direct-page scratch cell read at `load`: the nearest store to it before the load in the
        same straight run of code (no RTS/RTL/JMP/BRA in between), followed to its own source."""
        o = load
        for _ in range(80):
            ins = prog.prev_insn(o)
            if ins is None:
                return None
            mn, mode = OPS[ins.op]
            if mn in ("RTS", "RTL", "RTI", "JMP", "JML", "BRA", "BRL"):
                return None
            if mn in ("STA", "STX", "STY", "STZ") and mode in ("d", "a") and wram_of(ins) == cell:
                if mn == "STZ":
                    return None
                r = source(ins.off, mn[2])
                if r is not None and r[0] == "cell" and not r[1][2] and r[1][0] < 0x100 and depth < 2:
                    return scratch_source(r[2], r[1][0], depth + 1)
                return r
            o = ins.off
        return None

    decls = collections.OrderedDict()   # (cell, size, stride, count) -> {bank: evidence}
    dirty = set()                        # keys also stored from a plain number: scratch cells
    stored = set()                       # every key stored to
    bankstores = {}                      # key -> [(site, bank immediate)]
    pending = []                         # (target key, source key, site) for copies
    for off in prog.insn_offs:
        ins = prog.insn[off]
        reg = STORE_REG.get(ins.op)
        if reg is None:
            continue
        w = wram_of(ins)
        if w is None:
            continue
        rb = record_base(ins, w)
        if rb is not None:
            start, size_, count, field = rb
            key = (start + field, 2, size_, count)
        elif OPS[ins.op][1] in ("a", "d", "al"):
            key = (w, 2, 0, 1)
        else:
            continue
        if rb is not None and OPS[ins.op][1] == "ay" and reg == "A":
            copy_loop(off, ins, rb)
        stored.add(key)
        pv = prog.prev_insn(off)
        if pv is not None and OPS[pv.op][0] == "LD" + reg and OPS[pv.op][1] in ("im", "ix", "i8") and \
                pv.val in M.canon_banks and off not in breaks:
            bankstores.setdefault(key, []).append((fa(prog.value(off)), pv.val, off))
        s = source(off, reg)
        dp_src = None
        if s is not None and s[0] == "cell" and not s[1][2] and s[1][0] < 0x100:
            dp_src = s[1]
            s = scratch_source(s[2], s[1][0]) or s
        if s is None:
            continue
        here = fa(prog.value(off))
        if s[0] in ("imm", "field"):
            ev = "%s store at %s of the %s loaded at %s" % (
                s[0], here, "immediate" if s[0] == "imm" else "pointer field" + (
                    " (every runtime read)" if s[2] in romread and romread_bank(s[2]) is not None else ""),
                fa(prog.value(s[2])))
            for bk in (s[1] if isinstance(s[1], frozenset) else (s[1],)):
                decls.setdefault(key, {}).setdefault(bk, ev)
        elif s[0] == "raw":
            dirty.add(key)
        else:
            pending.append((key, s[1], here, off))
        if dp_src is not None and s[1] != dp_src:
            pending.append((key, dp_src, here, off))

    # block copies: `ldx #src / ldy #dst / lda #len-1 / mvn` from the ROM into WRAM copies every
    # pointer field of the source range to the same place in the destination
    for off in prog.insn_offs:
        ins = prog.insn[off]
        if OPS[ins.op][0] not in ("MVN", "MVP"):
            continue
        dbank, sbank = prog.img[off + 1], prog.img[off + 2]
        if dbank not in (0x7E, 0x7F):
            continue
        regs = {}
        q = off
        for _ in range(8):
            pi = prog.prev_insn(q)
            if pi is None or q in breaks and q != off:
                break
            mn = OPS[pi.op][0]
            if mn in ("LDA", "LDX", "LDY") and OPS[pi.op][1] in ("im", "ix", "i8") and mn[2] not in regs:
                regs[mn[2]] = pi.val
            q = pi.off
        if len(regs) != 3 or OPS[ins.op][0] != "MVN":
            continue
        src = to_off((sbank << 16) | regs["X"])
        if src is None:
            continue
        dst = ((dbank - 0x7E) << 16) | regs["Y"]
        here = fa(prog.value(off))
        decls[(dst, "copy", 0, regs["A"] + 1)] = {
            M.canon(src):
            "block copy at %s of $%X bytes from the ROM" % (here, regs["A"] + 1)}

    # long pointers: a cell whose byte +2 receives a ROM bank immediate (`lda #$BB / sta cell+2`) and
    # whose low word is stored too is a 24-bit pointer; the check then reads the bank from the cell
    for key, sites in bankstores.items():
        c, _sz, stride, count = key
        low = (c - 2, 2, stride, count)
        if low in stored:
            decls.setdefault((c - 2, 3, stride, count), {})[0] = "bank byte stored at %s (#$%02X)%s" % (
                sites[0][0], sites[0][1], " and %d more" % (len(sites) - 1) if len(sites) > 1 else "")

    # copies, to a fixpoint: the source is a declared cell (or the same field of a declared array)
    # that only ever receives pointers of one bank (a scratch cell also used for numbers proves nothing)
    def covers(k2, src):
        c2, _sz, stride, count = k2
        sc, _ssz, sstride, scount = src
        if sstride:                                    # a struct field: the same field declared
            return stride == sstride and c2 == sc
        return any(c2 + i * max(stride, 1) == sc for i in range(count))
    changed = True
    while changed:
        changed = False
        for key, src, here, _o in pending:
            for k2, banks in list(decls.items()):
                if k2[1] != 2 or k2 in dirty or not covers(k2, src):
                    continue
                for bank in list(banks):
                    if bank in decls.get(key, {}):
                        continue
                    decls.setdefault(key, {})[bank] = "copy store at %s of pointer cell %s%s" % (
                        here, ram.show(src[0]), " (field of a $%X-byte record array)" % src[2] if src[2] else "")
                    changed = True
    # copies of the low word of a direct-page long pointer: the bank is what the same routine
    # stores into the pointer's bank byte (`lda #$BB / sta z:p+2`)
    for key, src, here, o in pending:
        sc, _ssz, sstride, _sc = src
        if sstride or sc >= 0x100 or key in decls:
            continue
        r = prog.routine_of(o)
        if r is None:
            continue
        hits = [(site, bk) for site, bk, so in bankstores.get((sc + 2, 2, 0, 1), ()) if prog.routine_of(so) == r]
        for site, bk in hits:
            decls.setdefault(key, {}).setdefault(bk, "copy store at %s of the low word of long pointer %02X, whose"
                                                     " bank byte gets #$%02X at %s in the same routine" % (
                                                         here, sc, bk, site))
    # what a run of the original was seen to hold (emu audit)
    if args.seen:
        with open(args.seen, encoding="utf-8") as f:
            for line in f:
                if not line.startswith("#"):
                    cell, bank = line.split()
                    cell, bank = ram.parse(cell), int(bank, 16)
                    decls.setdefault((cell, 2, 0, 1), {}).setdefault(bank, "held an address of this bank in a run (%s)" % os.path.basename(args.seen))
    # seeds
    def place(a, file, line):
        i = ram.index(a)
        if i is None:
            raise SystemExit("%s:%d: %s is no RAM" % (os.path.basename(file), line, fa(a)))
        return i
    for (a, size, bank, stride, count, file, line) in database.wramptr_seeds:
        decls.setdefault((place(a, file, line), size, stride or 0, count or 1), {})[bank] = \
            "seed %s:%d" % (os.path.basename(file), line)
    for (a, b, sbanks, file, line) in database.wramstack_seeds:
        lo = place(a, file, line)
        decls[(lo, "stack", 0, place(b, file, line) - lo + 1)] = {
            bk: "seed %s:%d" % (os.path.basename(file), line) for bk in (sbanks or (0,))}
    # return addresses: the word a JSR pushes (address of its last byte) and the long one of a JSL
    rets = []
    for off in prog.insn_offs:
        ins = prog.insn[off]
        if ins.op in (0x20, 0xFC, 0x22) and off < M.size:
            rets.append(M.canon(off + ins.ln - 1))
    decls[(0, "ret", 0, len(rets))] = {0: ",".join("%06X" % r for r in sorted(rets))}
    rows = sorted(decls.items(), key=lambda t: (t[0][0], str(t[0][1])))
    with open(args.out, "w", encoding="utf-8", newline="\n") as f:
        f.write("# WRAM pointer cells derived by tools/emu/wramptr.py decl -- generated, do not edit.\n")
        f.write("# cell(WRAM offset)\tsize\tbanks\tstride\tcount\tevidence (per bank; * = also stored from a"
                " plain number)\n")
        for key, banks in rows:
            cell, size, stride, count = key
            f.write("%s\t%s\t%s\t%X\t%d\t%s%s\n" % (ram.show(cell), size, ("%06X" % next(iter(banks)) if size == "copy" else ",".join("%02X" % b for b in sorted(banks) if size != "stack" or b) or "-") if size != "ret" else "-",
                                                     stride, count, "* " if key in dirty else "",
                                                     "; ".join(("%02X: %s" if size != "copy" else "%06X: %s") % (b, e) for b, e in sorted(banks.items()))))
    print("%d pointer cells declared (%d also hold plain numbers) -> %s" % (
        len(rows), sum(1 for k in decls if k in dirty), args.out))


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[1],
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("record")
    p.add_argument("--rom", required=True)
    p.add_argument("--inputs", required=True)
    p.add_argument("--out", required=True)
    p.add_argument("--frames", type=int)
    p.add_argument("--inlog-out")
    p.add_argument("--sram", help="battery file to power on with (each run works on its own copy)")
    p.add_argument("--timeout", type=float)
    p = sub.add_parser("classify")
    p.add_argument("--a", required=True)
    p.add_argument("--b", required=True)
    p.add_argument("--map", required=True)
    p.add_argument("--decl", required=True)
    p.add_argument("--exclude")
    p.add_argument("--rom-a", default=ROM, help="ROM of run A (default: the game's ROM)")
    p.add_argument("--rom-b", help="ROM of run B (default: the built ROM next to the map)")
    p.add_argument("--boot-a", help="boot.bin of run A's build (a build that gives MATCH); with it, a byte of "
                                    "the boot program's RAM copy that is still its assembled byte in both runs is explained")
    p.add_argument("--boot-b", help="boot.bin of run B's build (default: the same file next to the map)")
    p.add_argument("--list", type=int, default=40)
    p.add_argument("--explained-out", help="write every WRAM offset whose difference was explained, with how")
    p.add_argument("--used", action="store_true", help="list the declarations that explained a difference")
    p = sub.add_parser("decl")
    p.add_argument("--out", required=True)
    p.add_argument("--seen", help="ramptr.tsv of tools/emu/audit.py: work RAM that held an address of a bank in a run of the original")
    p.add_argument("--romread", default=os.path.join(ROOT, "build", "emu", "coverage", "merged.romread.tsv"),
                   help="ROM reads of the original ROM (tools/emu/coverage.py merge); '' = static rules only")
    args = ap.parse_args(argv)
    if args.cmd == "record":
        record(args)
        return 0
    if args.cmd == "decl":
        derive(args)
        return 0
    return classify(args)

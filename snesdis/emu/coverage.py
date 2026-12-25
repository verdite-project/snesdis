"""coverage.py -- runtime observations per executed instruction address.

Importable:

    import sys; sys.path.insert(0, "tools")
    from snesdis.emu import coverage
    cov = coverage.load()                    # build/emu/coverage/merged.cov.tsv
    cov = coverage.load("build/emu/coverage/intro.cov.tsv", "other.cov.tsv")   # merged in memory
    s = cov.get(0x01E8D3)                    # Seen or None; address exactly as executed (K:PC)
    s.count                                  # times executed
    s.bytes                                  # list of bytes objects (instruction bytes as executed)
    s.flags                                  # subset of {"mx","mX","Mx","MX","E"}: upper case = 8-bit
    s.m, s.x, s.e                            # sets of observed flag values, e.g. {0, 1}
    s.d, s.d_more                            # lowest observed D values (<=16); d_more = max if more exist
    s.db, s.db_more                          # same for the data bank register
    s.sp                                     # (min S, max S)
    s.ea, s.ea_more                          # lowest observed effective addresses of a memory operand
    s.ijmp                                   # observed targets of JMP (a) / JMP (a,X) / JSR (a,X) / JML [a]
    s.rjmp                                   # RTS/RTL successors that are not the address after a call
    s.ret                                    # all distinct RTS/RTL successors
    s.sa1                                    # True: the SA-1 executed it, not the main processor
    cov.sa1                                  # what the SA-1 did, a Coverage of its own; None for a game without one
    cov.both()                               # the Seen of every address, of both processors
    cov.at_rom(0x01E8D3)                     # every Seen whose address maps to that ROM offset
    cov.addresses()                          # sorted executed addresses
    cov.rom_readers(off)                     # instruction addresses seen reading that ROM offset as data

Command line:

    python tools/emu/coverage.py merge [-o OUT] FILE...     merge .cov.tsv files (default: every
                                                            file in build/emu/coverage/ that was
                                                            recorded from baserom.sfc, into
                                                            merged.cov.tsv; runs of other ROMs
                                                            are listed and left out; runs whose
                                                            `set` header is `forced` go to
                                                            merged_forced.cov.tsv instead)
    python tools/emu/coverage.py report [--findings F]      compare with the database code map
                                                            (dbreport.py)
    python tools/emu/coverage.py sync                       add per-run files that the merged sets
                                                            do not list yet (after a crash)
    python tools/emu/coverage.py show ADDR [FILE]           print what was seen at one address
    python tools/emu/coverage.py cpu [ADDR-ADDR] [FILE]     which processor ran what (SA-1 cartridges)

File format (`*.cov.tsv`, tab separated, one line per executed address, `-` = empty):

    addr   count   bytes   flags   d   db   sp   ea   ijmp   ret

    addr   24-bit hex, K:PC as executed ($00-$3F mirrors are distinct from $C0-$FF, RAM is $7E/$7F
           or $00:0000-$1FFF as the program counter had it)
    bytes  instruction bytes, hex; several variants (RAM code that changed) joined by `|`
    flags  comma list of mx / mX / Mx / MX (M, X = 8-bit; m, x = 16-bit) and E (emulation mode)
    d, db, ea   comma list of the lowest distinct values seen (at most 16); if there were more,
           the list ends with `>HHHH`, the largest value seen
    sp     `min-max` of S at this instruction
    ijmp   targets of an indirect jump/call here (at most 2048)
    ret    for RTS/RTL: every distinct address executed next (at most 4096; interrupt entries
           excluded). `Seen.rjmp` is the subset that is NOT the address following an executed
           JSR/JSL anywhere in the loaded data, i.e. the return was used as a computed jump.
           The classification is redone on every load/merge, so returns into callers that one
           run never saw calling (a run started from a savestate) are cleared by other runs.

`*.romread.tsv` (which instruction read which ROM bytes through a memory operand):

    pc   width   ranges        ranges = `C0xxxx-C0yyyy,...` canonical addresses, inclusive;
                               width 1 or 2 = bytes per access (each access starts inside a range)

With an SA-1, what that processor did is in `*.sa1.tsv` and `*.sa1.romread.tsv` beside these, in the same form: one address
can be run by both. Its effective addresses in the I-RAM are written as 00:3000-37FF, also where the program used
00:0000-07FF; the addresses it executed are as its program counter had them.

`*.cdl` is the emulator's own code/data log, one flag byte per ROM byte (1 code, 2 data,
4 jump target, 8 subroutine entry, $10 X 8-bit, $20 M 8-bit). It also sees DMA and
block-move reads, which have no effective address in the trace.
"""
import glob
import os
import sys

import numpy as np

from snesdis import cli
from snesdis.emu.env import M, P, ROOT
COV_DIR = os.path.join(ROOT, "build", "emu", "coverage")
# environment variable <NAME>_COV_MERGED_DIR (docs/profile.md): keep the merged sets somewhere else (new runs can be merged beside
# the published files and replaces them once at the end); per-run files stay in COV_DIR
MERGED_DIR = P.env("COV_MERGED_DIR") or COV_DIR
MERGED = os.path.join(MERGED_DIR, "merged.cov.tsv")
MERGED_FORCED = os.path.join(MERGED_DIR, "merged_forced.cov.tsv")   # runs from poked (forced) states only

CAP_D = CAP_DB = CAP_EA = 16
CAP_BYTES = 8
CAP_IJMP = 2048
CAP_RET = 4096
FLAG_NAMES = ("mx", "mX", "Mx", "MX")         # index = m<<1 | x
U = np.uint64


def __getattr__(name):
    if name == "ROM_SIZE":                    # read from the mapping at the moment of use
        return M.size
    raise AttributeError(name)


def rom_offset(addr):
    """File offset of a 24-bit CPU address, or None if it is not ROM."""
    return M.rom_off(addr)


def canon(off):
    """Canonical CPU address of a ROM file offset."""
    return M.canon(off)


# ---- capped set families -----------------------------------------------------------------
def _groups(keys, shift):
    g = keys >> U(shift)
    start = np.r_[True, g[1:] != g[:-1]] if keys.size else np.zeros(0, dtype=bool)
    return g, np.flatnonzero(start)


def cap_merge(pair_arrays, max_arrays, ovf_arrays, shift, cap):
    """Union of (pc<<shift | value) arrays, keeping the `cap` lowest values per pc.
    Returns (pairs, maxv, ovf): maxv = (pc<<shift | max value) per pc, ovf = pcs with more
    than cap distinct values."""
    allp = np.unique(np.concatenate([np.asarray(p, dtype=U) for p in pair_arrays] or [np.zeros(0, dtype=U)]))
    allm = np.unique(np.concatenate([allp] + [np.asarray(p, dtype=U) for p in max_arrays]))
    g, starts = _groups(allm, shift)
    ends = np.r_[starts[1:], allm.size] - 1 if allm.size else np.zeros(0, dtype=np.int64)
    maxv = allm[ends]
    g, starts = _groups(allp, shift)
    if allp.size:
        sizes = np.diff(np.r_[starts, allp.size])
        rank = np.arange(allp.size) - np.repeat(starts, sizes)
        keep = rank < cap
        over = g[starts][sizes > cap]
        pairs = allp[keep]
    else:
        pairs, over = allp, np.zeros(0, dtype=U)
    ovf = np.unique(np.concatenate([over] + [np.asarray(o, dtype=U) for o in ovf_arrays]))
    return pairs, maxv, ovf


class Acc:
    """Mergeable accumulator of the arrays produced by traceagg.parse_chunk."""
    FAMILIES = (("bytes", 35, CAP_BYTES), ("d", 16, CAP_D), ("db", 8, CAP_DB), ("ea", 24, CAP_EA),
                ("ijmp", 24, CAP_IJMP), ("ret", 24, CAP_RET))

    def __init__(self):
        z = lambda: np.zeros(0, dtype=U)
        self.exec_k, self.exec_c = z(), z()
        for name, _, _ in self.FAMILIES:
            setattr(self, name, z())
            setattr(self, name + "_max", z())
            setattr(self, name + "_ovf", z())
        self.sp = z()
        self.romread = z()
        self.sp_pages = np.zeros(0, dtype=np.uint32)
        self.rows = 0
        self.sa1 = None                         # the same for the second processor, when there is one

    def of_sa1(self):
        if self.sa1 is None:
            self.sa1 = Acc()
        return self.sa1

    def add(self, r):
        """Merge one parse_chunk() result or another Acc."""
        get = (lambda k, d=None: r.get(k, d)) if isinstance(r, dict) else (lambda k, d=None: getattr(r, k, d))
        rows = get("rows", 0)
        if isinstance(r, Acc) and r.sa1 is not None:
            self.of_sa1().add(r.sa1)
        if not rows and not isinstance(r, Acc):
            return
        self.rows += rows
        k = np.concatenate([self.exec_k, get("exec_k")])
        c = np.concatenate([self.exec_c, get("exec_c")])
        self.exec_k, inv = np.unique(k, return_inverse=True)
        self.exec_c = np.bincount(inv, weights=c.astype(np.float64), minlength=self.exec_k.size).astype(U)
        z = np.zeros(0, dtype=U)
        for name, shift, cap in self.FAMILIES:
            p, mx, ov = cap_merge([getattr(self, name), get(name)],
                                  [getattr(self, name + "_max"), get(name + "_max", z)],
                                  [getattr(self, name + "_ovf"), get(name + "_ovf", z)], shift, cap)
            setattr(self, name, p)
            setattr(self, name + "_max", mx)
            setattr(self, name + "_ovf", ov)
        s = np.unique(np.concatenate([self.sp, get("sp")]))
        g = s >> U(16)
        if s.size:
            self.sp = s[np.r_[True, g[1:] != g[:-1]] | np.r_[g[1:] != g[:-1], True]]
        self.romread = np.unique(np.concatenate([self.romread, get("romread")]))
        self.sp_pages = np.unique(np.concatenate([self.sp_pages, get("sp_pages")]))

    # ---- text output ---------------------------------------------------------------
    def _family_dict(self, name, shift):
        arr = getattr(self, name)
        out = {}
        if arr.size:
            g, starts = _groups(arr, shift)
            mask = (1 << shift) - 1
            vals = (arr & U(mask)).tolist()
            pcs = g[starts].tolist()
            bounds = starts.tolist() + [arr.size]
            for i, pc in enumerate(pcs):
                out[pc] = vals[bounds[i]:bounds[i + 1]]
        return out

    def records(self):
        """dict addr -> Seen."""
        pcs = (self.exec_k >> U(3)).tolist()
        st = (self.exec_k & U(7)).tolist()
        cnt = self.exec_c.tolist()
        recs = {}
        for pc, s, c in zip(pcs, st, cnt):
            r = recs.get(pc)
            if r is None:
                r = recs[pc] = Seen(pc)
            r.count += c
            r.flags.add("E" if s & 4 else FLAG_NAMES[s & 3])
        fam = {name: self._family_dict(name, shift) for name, shift, _ in self.FAMILIES}
        mx = {name: {int(k) >> shift: int(k) & ((1 << shift) - 1) for k in getattr(self, name + "_max").tolist()}
              for name, shift, _ in self.FAMILIES}
        ovf = {name: set(getattr(self, name + "_ovf").tolist()) for name, _, _ in self.FAMILIES}
        spd = self._family_dict("sp", 16)
        calls = set()
        for pc, r in recs.items():
            for v in fam["bytes"].get(pc, ()):
                n = (v >> 32) & 7
                b = (v & 0xFFFFFFFF).to_bytes(4, "little")[:n]
                r.bytes.append(b)
                if b[0] in (0x20, 0x22, 0xFC):
                    calls.add((pc & 0xFF0000) | ((pc + n) & 0xFFFF))
            r.d = fam["d"].get(pc, [])
            r.d_more = mx["d"].get(pc) if pc in ovf["d"] else None
            r.db = fam["db"].get(pc, [])
            r.db_more = mx["db"].get(pc) if pc in ovf["db"] else None
            r.ea = fam["ea"].get(pc, [])
            r.ea_more = mx["ea"].get(pc) if pc in ovf["ea"] else None
            r.ijmp = fam["ijmp"].get(pc, [])
            s = spd.get(pc)
            if s:
                r.sp = (s[0], s[-1])
        for pc, r in recs.items():
            r.rjmp = [t for t in fam["ret"].get(pc, ()) if t not in calls]
            r.ret = fam["ret"].get(pc, [])
        return recs

    def write_tsv(self, path, header=()):
        """The records, and those of the SA-1 beside them."""
        if self.sa1 is not None:
            self.sa1.write_tsv(_stem(path) + ".sa1.tsv", ["processor SA-1", *header])
        recs = self.records()
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        with open(path, "w", encoding="utf-8", newline="\n") as f:
            f.write("# %s-coverage v1\n" % P.name)
            for h in header:
                f.write("# %s\n" % h)
            f.write("# rows %d\n" % self.rows)
            f.write("# sp_pages %s\n" % ",".join("%02X" % p for p in self.sp_pages.tolist()))
            f.write("#addr\tcount\tbytes\tflags\td\tdb\tsp\tea\tijmp\tret\n")
            for pc in sorted(recs):
                f.write(recs[pc].to_line() + "\n")
        return recs

    def write_romread(self, path):
        """pc, width, ranges of ROM addresses read through a memory operand."""
        if self.sa1 is not None:
            self.sa1.write_romread(_stem(path) + ".sa1.romread.tsv")
        arr = self.romread
        by = {}
        if arr.size:
            off = (arr >> U(26)).tolist()
            w = ((arr >> U(24)) & U(3)).tolist()
            pc = (arr & U(0xFFFFFF)).tolist()
            for o, ww, p in zip(off, w, pc):
                by.setdefault((p, ww), []).append(o)
        with open(path, "w", encoding="utf-8", newline="\n") as f:
            f.write("# %s-romread v1\n#pc\twidth\tranges\n" % P.name)
            for (p, ww) in sorted(by):
                f.write("%06X\t%d\t%s\n" % (p, ww, _ranges_text(sorted(by[(p, ww)]), ww)))

    @classmethod
    def from_tsv(cls, path):
        a = cls()
        ek, ec = [], []
        fam = {name: ([], [], []) for name, _, _ in cls.FAMILIES}
        sp = []
        shifts = {name: shift for name, shift, _ in cls.FAMILIES}
        pages = []

        def put(name, pc, text, width):
            if text == "-":
                return
            p, mx, ov = fam[name]
            for tok in text.split(","):
                if tok.startswith(">"):
                    ov.append(pc)
                    mx.append((pc << shifts[name]) | int(tok[1:], 16))
                else:
                    p.append((pc << shifts[name]) | int(tok, 16))

        with open(path, encoding="utf-8") as f:
            for line in f:
                if line.startswith("#"):
                    if line.startswith("# rows "):
                        a.rows = int(line.split()[2])
                    elif line.startswith("# sp_pages "):
                        t = line.split()
                        pages = [int(v, 16) for v in t[2].split(",")] if len(t) > 2 else []
                    continue
                c = line.rstrip("\n").split("\t")
                pc = int(c[0], 16)
                flags = c[3].split(",")
                n = int(c[1])
                first = True
                for fl in flags:
                    s = 4 | 3 if fl == "E" else FLAG_NAMES.index(fl)
                    ek.append((pc << 3) | s)
                    ec.append(n if first else 0)      # per-state counts are not kept in text
                    first = False
                if c[2] != "-":
                    for v in c[2].split("|"):
                        if v.startswith(">"):
                            fam["bytes"][2].append(pc)
                            continue
                        b = bytes.fromhex(v)
                        fam["bytes"][0].append((pc << 35) | (len(b) << 32) | int.from_bytes(b, "little"))
                put("d", pc, c[4], 4)
                put("db", pc, c[5], 2)
                if c[6] != "-":
                    lo, hi = c[6].split("-")
                    sp.append((pc << 16) | int(lo, 16))
                    sp.append((pc << 16) | int(hi, 16))
                put("ea", pc, c[7], 6)
                put("ijmp", pc, c[8], 6)
                put("ret", pc, c[9], 6)
        a.exec_k, inv = np.unique(np.array(ek, dtype=U), return_inverse=True)
        a.exec_c = np.bincount(inv, weights=np.array(ec, dtype=np.float64), minlength=a.exec_k.size).astype(U)
        for name, shift, cap in cls.FAMILIES:
            p, mx, ov = fam[name]
            pp, mm, oo = cap_merge([np.array(p, dtype=U)], [np.array(mx, dtype=U)], [np.array(ov, dtype=U)], shift, cap)
            setattr(a, name, pp)
            setattr(a, name + "_max", mm)
            setattr(a, name + "_ovf", oo)
        a.sp = np.unique(np.array(sp, dtype=U))
        a.sp_pages = np.unique(np.array(pages, dtype=np.uint32))
        second = path.endswith(".sa1.tsv")
        rr = path[:-4] + ".romread.tsv" if second else _stem(path) + ".romread.tsv"
        if os.path.exists(rr):
            a.romread = _load_romread(rr)
        if not second and os.path.exists(_stem(path) + ".sa1.tsv"):
            a.sa1 = cls.from_tsv(_stem(path) + ".sa1.tsv")
        return a


def _ranges_text(offs, width):
    out = []
    start = prev = None
    for o in offs:
        if start is None:
            start = prev = o
        elif o - prev <= width and o // M.bank_size == start // M.bank_size:
            prev = o
        else:
            out.append("%06X-%06X" % (canon(start), canon(prev)))
            start = prev = o
    if start is not None:
        out.append("%06X-%06X" % (canon(start), canon(prev)))
    return ",".join(out)


def _load_romread(path):
    keys = []
    with open(path, encoding="utf-8") as f:
        for line in f:
            if line.startswith("#"):
                continue
            pc, w, rng = line.rstrip("\n").split("\t")
            pc, w = int(pc, 16), int(w)
            for r in rng.split(","):
                lo, hi = (M.rom_off(int(v, 16)) for v in r.split("-"))
                for o in range(lo, hi + 1, w):
                    keys.append((o << 26) | (w << 24) | pc)
    return np.unique(np.array(keys, dtype=U))


def _list_text(vals, more, width):
    if not vals:
        return "-"
    t = ",".join("%0*X" % (width, v) for v in vals)
    if more is not None:
        t += ",>%0*X" % (width, more)
    return t


class Seen:
    """Everything observed at one executed address."""
    __slots__ = ("addr", "count", "bytes", "flags", "d", "d_more", "db", "db_more", "sp",
                 "ea", "ea_more", "ijmp", "rjmp", "ret", "sa1")

    def __init__(self, addr):
        self.addr = addr
        self.count = 0
        self.bytes = []
        self.flags = set()
        self.d, self.d_more = [], None
        self.db, self.db_more = [], None
        self.sp = None
        self.ea, self.ea_more = [], None
        self.ijmp, self.rjmp, self.ret = [], [], []
        self.sa1 = False

    @property
    def m(self):
        return {1 if f in ("Mx", "MX", "E") else 0 for f in self.flags}

    @property
    def x(self):
        return {1 if f in ("mX", "MX", "E") else 0 for f in self.flags}

    @property
    def e(self):
        return {1 if f == "E" else 0 for f in self.flags}

    @property
    def length(self):
        return len(self.bytes[0]) if self.bytes else 0

    def to_line(self):
        order = [f for f in FLAG_NAMES + ("E",) if f in self.flags]
        return "\t".join((
            "%06X" % self.addr, "%d" % self.count,
            "|".join(b.hex().upper() for b in self.bytes) or "-",
            ",".join(order) or "-",
            _list_text(self.d, self.d_more, 4), _list_text(self.db, self.db_more, 2),
            "%04X-%04X" % self.sp if self.sp else "-",
            _list_text(self.ea, self.ea_more, 6),
            _list_text(self.ijmp, None, 6),
            _list_text(self.ret, None, 6)))

    def __repr__(self):
        return "<Seen %06X x%d %s %s>" % (self.addr, self.count, "|".join(b.hex() for b in self.bytes), ",".join(sorted(self.flags)))


class Coverage:
    def __init__(self, acc):
        self.acc = acc
        self.recs = acc.records()
        self._by_off = None
        self._readers = None
        self.sa1 = Coverage(acc.sa1) if acc.sa1 is not None else None
        for r in self.sa1.recs.values() if self.sa1 else ():
            r.sa1 = True

    def both(self):
        return list(self.recs.values()) + (list(self.sa1.recs.values()) if self.sa1 else [])

    def get(self, addr):
        return self.recs.get(addr)

    def addresses(self):
        return sorted(self.recs)

    def at_rom(self, addr_or_off):
        off = addr_or_off if addr_or_off < M.size else rom_offset(addr_or_off)
        if self._by_off is None:
            self._by_off = {}
            for r in self.both():
                o = rom_offset(r.addr)
                if o is not None:
                    self._by_off.setdefault(o, []).append(r)
        return self._by_off.get(off, [])

    def rom_readers(self, addr_or_off):
        """Instruction addresses seen starting a data access at this ROM byte."""
        off = addr_or_off if addr_or_off < M.size else rom_offset(addr_or_off)
        arr = self.acc.romread
        lo = np.searchsorted(arr, U(off) << U(26))
        hi = np.searchsorted(arr, U(off + 1) << U(26))
        return sorted({int(v) & 0xFFFFFF for v in arr[lo:hi].tolist()} | set(self.sa1.rom_readers(off) if self.sa1 else ()))

    def executed_rom_bytes(self):
        """bytearray(ROM size): 1 = first byte of an executed instruction, 2 = operand byte."""
        k = bytearray(M.size)
        for r in self.both():
            o = rom_offset(r.addr)
            if o is None or not r.bytes:
                continue
            n = max(len(b) for b in r.bytes)
            for i in range(1, n):
                if o + i < M.size and k[o + i] == 0:
                    k[o + i] = 2
            k[o] = 1
        return k


def processors(cov):
    """[(first address, last address, "main" / "SA-1" / "both", instructions)]: the ROM that ran, cut where the processor
    changes. Instructions at most 4 bytes apart are one range."""
    who = {}
    for r in cov.both():
        o = rom_offset(r.addr)
        if o is not None and r.bytes:
            w = who.setdefault(o, [0, 0])
            w[0] |= 2 if r.sa1 else 1
            w[1] = max(w[1], r.length)
    out = []
    for o in sorted(who):
        bits, n = who[o]
        if out and out[-1][2] == bits and o - out[-1][1] <= 4 and canon(o) >> 16 == canon(out[-1][0]) >> 16:
            out[-1][1], out[-1][3] = o + n - 1, out[-1][3] + 1
        else:
            out.append([o, o + n - 1, bits, 1])
    return [(canon(a), canon(b), ("main", "SA-1", "both")[bits - 1], n) for a, b, bits, n in out]


def load(*paths):
    if not paths:
        paths = (MERGED,)
    acc = Acc()
    for p in paths:
        acc.add(Acc.from_tsv(p))
    return Coverage(acc)


def rom_sha1(path):
    import hashlib
    with open(path, "rb") as f:
        return hashlib.sha1(f.read()).hexdigest()


def header(path):
    """The `# key value` lines at the top of a .cov.tsv as a dict."""
    out = {}
    with open(path, encoding="utf-8") as f:
        for line in f:
            if not line.startswith("# "):
                break
            k, _, v = line[2:].rstrip("\n").partition(" ")
            out[k] = v
    return out


def base_rom_files(base_rom=None, out=MERGED, want_set="legit"):
    """(.cov.tsv files in build/emu/coverage/ recorded from the base ROM in set `want_set`, the others).

    Other tools run rebuilt ROMs through run.py --trace too, and addresses in a ROM whose
    code has moved mean something else, so a merge must not mix them. A file belongs to the
    base ROM when its `rom_sha1` header equals the SHA-1 of the ROM (files written
    before that header existed: when its `rom` header is its file name). A file's set is its
    `set` header (`legit` when absent): runs from states poked beyond the game's own
    mechanisms are `forced` and are merged only into merged_forced.cov.tsv."""
    base_rom = base_rom or P.rom_path
    want = rom_sha1(base_rom) if os.path.exists(base_rom) else None
    keep, skip = [], []
    for p in sorted(glob.glob(os.path.join(COV_DIR, "*.cov.tsv"))):
        if os.path.abspath(p) == os.path.abspath(out):
            continue
        h = header(p)
        if "merged" in h:
            skip.append(p)
        elif h.get("set", "legit") != want_set:
            skip.append(p)
        elif "rom_sha1" in h:
            (keep if h["rom_sha1"] == want else skip).append(p)
        else:
            (keep if h.get("rom") == os.path.basename(base_rom) else skip).append(p)
    return keep, skip


def _stem(path):
    return os.path.splitext(os.path.splitext(path)[0])[0]


def _replace(src, dst, tries=60):
    """os.replace, retried: a reader that has the file open makes the rename fail on Windows."""
    import time
    for i in range(tries):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            time.sleep(0.5)
    os.replace(src, dst)


def _write_set(acc, cdl, out, sources):
    """Write OUT (.cov.tsv), its .romread.tsv and .cdl under temporary names, then rename all
    three into place, so readers always see complete files."""
    tmpdir = os.path.join(os.path.dirname(os.path.abspath(out)), "tmp")
    os.makedirs(tmpdir, exist_ok=True)
    tbase = os.path.join(tmpdir, os.path.basename(_stem(out)) + ".new%d" % os.getpid())
    acc.write_tsv(tbase + ".cov.tsv", header=["merged from: " + ", ".join(sources)])
    # (the header key of that line is `merged`, which is how base_rom_files() recognises a merge)
    acc.write_romread(tbase + ".romread.tsv")
    if cdl is not None:
        cdl.tofile(tbase + ".cdl")
    ob = _stem(out)
    for ext in (".sa1.romread.tsv", ".sa1.tsv") if acc.sa1 is not None else ():
        _replace(tbase + ext, ob + ext)
    _replace(tbase + ".romread.tsv", ob + ".romread.tsv")
    if cdl is not None:
        _replace(tbase + ".cdl", ob + ".cdl")
    _replace(tbase + ".cov.tsv", out)


def merge_into(out, paths):
    """Add the given .cov.tsv files (and their .romread.tsv / .cdl) to the merged set OUT
    in place. Returns the number of distinct executed addresses afterwards."""
    acc = Acc()
    sources = []
    cdl = None
    if os.path.exists(out):
        acc.add(Acc.from_tsv(out))
        h = header(out)
        if h.get("merged"):
            sources = [t.strip() for t in h["merged"].partition(":")[2].split(",") if t.strip()]
        if os.path.exists(_stem(out) + ".cdl"):
            cdl = np.fromfile(_stem(out) + ".cdl", dtype=np.uint8)
    for p in paths:
        acc.add(Acc.from_tsv(p))
        sources.append(os.path.basename(p))
        c = _stem(p) + ".cdl"
        if os.path.exists(c):
            b = np.fromfile(c, dtype=np.uint8)
            cdl = b if cdl is None else (cdl | b)
    _write_set(acc, cdl, out, sources)
    return int(np.unique(acc.exec_k >> U(3)).size)


def merge_files(paths, out):
    acc = Acc()
    cdl = None
    for p in paths:
        acc.add(Acc.from_tsv(p))
        c = _stem(p) + ".cdl"
        if os.path.exists(c):
            b = np.fromfile(c, dtype=np.uint8)
            cdl = b if cdl is None else (cdl | b)
    _write_set(acc, cdl, out, [os.path.basename(p) for p in paths])
    return acc


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if not argv:
        print(__doc__)
        return 0
    if argv[0] == "report":
        from snesdis.emu import dbreport
        return dbreport.main(argv[1:])
    ap = cli.parser(__doc__)
    sub = ap.add_subparsers(dest="command", required=True, metavar="COMMAND")
    p = sub.add_parser("merge", help="merge .cov.tsv files (none given: every run of the original ROM)")
    p.add_argument("files", nargs="*", metavar="FILE")
    p.add_argument("-o", dest="out", metavar="OUT", default=MERGED)
    sub.add_parser("sync", help="add the runs that the merged sets do not list yet")
    p = sub.add_parser("show", help="what was seen at one address")
    p.add_argument("addr", metavar="ADDR")
    p.add_argument("files", nargs="*", metavar="FILE")
    p = sub.add_parser("cpu", help="which processor ran what, on an SA-1 cartridge")
    p.add_argument("range", nargs="?", metavar="ADDR-ADDR")
    p.add_argument("files", nargs="*", metavar="FILE")
    sub.add_parser("report", help="compare with the code map: the same as dbreport.py", add_help=False)
    args = ap.parse_args(argv)
    cmd = args.command
    if cmd == "merge":
        out, paths = args.out, args.files
        if paths:
            todo = [(paths, out)]
        else:
            # both sets: legit runs -> merged.cov.tsv, forced runs -> merged_forced.cov.tsv
            todo = []
            for want_set, o in (("legit", out), ("forced", MERGED_FORCED)):
                ps, skipped = base_rom_files(out=o, want_set=want_set)
                for p in skipped:
                    h = header(p)
                    if "merged" not in h and h.get("set", "legit") == want_set:
                        print("  left out (not recorded from " + P.rom_file + "): " + os.path.basename(p))
                if ps:
                    todo.append((ps, o))
        for ps, o in todo:
            acc = merge_files(ps, o)
            print("merged %d files -> %s (%d addresses, %d trace rows)" % (
                len(ps), o, np.unique(acc.exec_k >> U(3)).size, acc.rows))
    elif cmd == "sync":
        # merge every per-run file that the merged set of its kind does not list yet
        for want_set, o in (("legit", MERGED), ("forced", MERGED_FORCED)):
            have = set()
            if os.path.exists(o):
                h = header(o)
                have = {t.strip() for t in h.get("merged", "").partition(":")[2].split(",") if t.strip()}
            ps, _ = base_rom_files(out=o, want_set=want_set)
            missing = [p for p in ps if os.path.basename(p) not in have]
            if missing:
                n = merge_into(o, missing)
                print("%s: added %d files -> %d addresses" % (os.path.basename(o), len(missing), n))
            else:
                print("%s: up to date" % os.path.basename(o))
    elif cmd == "cpu":
        cov = load(*args.files)
        if cov.sa1 is None:
            print("these runs have one processor only")
            return 1
        lo, hi = (int(t.replace(":", ""), 16) for t in args.range.split("-")) if args.range else (0, 0xFFFFFF)
        for a, b, who, n in processors(cov):
            if lo <= b and a <= hi:
                print("%02X:%04X-%02X:%04X  %-5s %5d instructions" % (a >> 16, a & 0xFFFF, b >> 16, b & 0xFFFF, who, n))
    elif cmd == "show":
        cov = load(*args.files)
        a = int(args.addr.replace(":", ""), 16)
        hits = [r for r in cov.both() if r.addr == a] or cov.at_rom(a)
        if not hits:
            print("%06X: not executed" % a)
        for s in hits:
            print(s.to_line() + ("\tSA-1" if s.sa1 else ""))
            if s.rjmp:
                print("  rjmp:", ",".join("%06X" % t for t in s.rjmp))
    return 0

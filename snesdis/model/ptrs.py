"""Pointer immediates found by data flow (used by tools/dis/reloc.py -> operands.auto.txt).

An immediate is taken to be an address only when the code shows what it is used for:

  mvn      `ldx #imm` (straight-line, X not changed since) before an MVN/MVP whose source bank is
           a ROM bank: X is the source address (MVP: the last source byte). The MVN source bank
           byte is written from the same label.
  ptr      `lda/ldx/ldy #imm` stored (straight-line) to a RAM cell that some instruction uses as
           an indirect base -- `(dp)`, `(dp),y`, `[dp]`, `[dp],y`, `(dp,x)` under a known D, or
           `jmp (abs)` / `jml [abs]` -- in the same routine. The bank is the stored bank byte for a
           24-bit cell (`lda #bank / sta cell+2` within the same routine), the data bank at the uses
           for a 16-bit cell, or the bank the runtime coverage saw the uses read from.
  imm=     a routine that takes an address in A/X/Y (`immarg` in db/seeds.txt) -- already done by
           the tracer (code.txt `immptr`), not repeated here.

Each result is (site offset, expression, reason). Expressions use automatic label names
(`data_C14C06`), which the generator retargets to whatever the label is called.
"""
import bisect
import collections
import os

from snesdis import profile as gameprofile
from snesdis.c816 import OPS, TERMINATORS, to_off, canon, fa
from snesdis.mapping import M
from snesdis.model import views

IND_SHORT = ("di", "diy", "dxi")
IND_LONG = ("dil", "dily")
LD_IMM = {0xA9: "A", 0xA2: "X", 0xA0: "Y"}
ST_REG = {0x85: "A", 0x8D: "A", 0x8F: "A", 0x86: "X", 0x8E: "X", 0x84: "Y", 0x8C: "Y"}
# instructions that change a register (for the straight-line walks)
CHANGES = {
    "A": {"LDA", "PLA", "TXA", "TYA", "TDC", "TSC", "XBA", "ADC", "SBC", "AND", "ORA", "EOR", "ASL", "LSR",
          "ROL", "ROR", "INC", "DEC", "MVN", "MVP"},
    "X": {"LDX", "PLX", "TAX", "TYX", "TSX", "INX", "DEX", "MVN", "MVP"},
    "Y": {"LDY", "PLY", "TAY", "TXY", "INY", "DEY", "MVN", "MVP"},
}
STOP = {"JMP", "JML", "JSR", "JSL", "RTS", "RTL", "RTI", "BRA", "BRL", "BRK", "COP", "STP", "WAI",
        "BCC", "BCS", "BEQ", "BNE", "BMI", "BPL", "BVC", "BVS", "PLP", "REP", "SEP"}


def _auto_token(prog, o):
    k = prog.kind[o]
    if k == 1:
        pre = "sub" if o in prog.routine_set else "loc"
    else:
        pre = "data"
    return "%s_%06X" % (pre, canon(o))


def target_expr(prog, o):
    """Name+offset for image offset o: the anchor rules of analysis.anchor (instruction starts, the
    start of a typed or codec range)."""
    a, d = prog.anchor(o)
    if prog.kind[a] == 2:
        return None, None
    lab = prog.labels.get(a)
    name = lab.name if lab is not None and not lab.cheap else _auto_token(prog, a)
    return (name if d == 0 else "%s+%d" % (name, d)), prog.value(a) + d


def _is_rom_addr(prog, a24):
    o = M.rom_off(a24)
    if o is None or prog.region_of(o) is None:
        return None
    return o


def _bank_form(E, V, bank):
    """Expression whose bank byte is `bank`, naming E (value V)."""
    vb = (V >> 16) & 0xFF
    if vb == bank:
        return E
    if M.mode == "sa1":
        return views.bank_text(E, V, bank)
    for mask in M.mirror_masks:
        if (vb & mask) == bank:
            return "$%02XFFFF & (%s)" % (mask, E)
    if (vb | 0xC0) == bank:
        return "$C00000 | (%s)" % E
    if (vb | 0x80) == bank:
        return "$800000 | (%s)" % E
    if (vb & 0x3F | 0x80) == bank:
        return "$800000 | ($3FFFFF & (%s))" % E
    return None


def _bank_byte_form(E, V, val):
    vb = (V >> 16) & 0xFF
    if vb == val:
        return "^(%s)" % E if not E.replace("_", "").isalnum() else "^%s" % E
    if M.mode == "sa1":
        text = views.bank_text(E, V, val)
        return text and "^(%s)" % text
    for mask in M.mirror_masks:
        if (vb & mask) == val:
            return "^(%s) & $%02X" % (E, mask)
    for high in (0x80, 0xC0):                   # the FastROM or whole-bank view of a label that runs below $80
        if (vb | high) == val:
            return "^(%s) | $%02X" % (E, high)
    if (vb & 0x3F | 0x80) == val:                # the FastROM view of a label that runs in $C0-$FF
        return "^(%s) & $3F | $80" % E
    return None


class Finder:
    def __init__(self, prog, rc, cov=None, romread=None):
        self.p = prog
        self.rc = rc
        self.cov = cov
        self.romread = romread
        prog.routine_set = set(prog.routines)
        self.out = {}            # site -> (expr, reason)
        self.why = collections.Counter()
        self.stored = None                          # _stores: routine -> cells
        self.told = {}                              # site of a ptrimm line -> the offset it names

    def prev(self, off):
        q = self.p.prev_insn(off)
        if q is None:
            return None
        if off in self.p.labels and self.p.labels[off].kind in ("routine", "entry"):
            return None
        return q.off

    def run(self):
        self.tables = {}         # table start off -> (entries, bank, reason)
        self.first_target = {}   # table start off -> the lowest offset behind the start that an entry points at
        self.tables24 = {}       # table start off -> (entries, reason)
        self.ptrimms()
        self.jmlstubs()
        self.hookhigh()
        self.retaddr()
        self.ptrargs()
        self.mvn()
        self.ptr_cells()
        self.xcells()
        self.ybases()
        self.retptrs()
        if self.romread:
            self.banktables()
        return self.out

    # ---------------------------------------------------------------- tables at a bank start (runtime)
    def banktables(self):
        """`lda f:$D00000,x` with a 16-bit index is either a table at the start of bank D0 indexed by an
        offset, or a pointer held in X. The emulator's ROM read log decides: if every address the
        instruction was seen to read lies inside the object that starts at the bank start, it is a table
        reference and follows the label."""
        p = self.p
        ends = sorted(set([o for o in p.labels] + [e for (_a, e) in p._ranges] + [a for (a, _e) in p._ranges]))
        for off in p.insn_offs:
            ins = p.insn[off]
            mode = OPS[ins.op][1]
            if mode not in ("alx", "ax", "ay") or ins.x or (ins.val & 0xFFFF) >= 0x10:
                continue
            if mode == "alx":
                bank = ins.val >> 16
            else:
                db = self.rc.db.get(off)
                if db is None or db[0] != "const":
                    continue
                bank = db[1]
            if bank not in M.canon_banks:
                continue
            start = to_off(bank << 16)
            reads = self.romread.get(p.run_addr(off)) if hasattr(p, "run_addr") else None
            if reads is None:
                reads = self.romread.get(canon(off))
            if not reads or start is None:
                continue
            reg = p.region_of(start)
            if reg is None:
                continue
            i = bisect.bisect_right(ends, start)
            end = min(ends[i] if i < len(ends) else reg.offend, reg.offend)
            lo = min(a for a, _b in reads)
            hi = max(b for _a, b in reads)
            if not (start <= to_off(lo) and to_off(hi) < end):
                continue
            E, V = target_expr(p, to_off((bank << 16) | (ins.val & 0xFFFF)))
            if E is None:
                continue
            self.add(off, E if mode == "alx" else self._low(off, E, V),
                     "banktable runtime reads %s-%s, inside the object at %s" % (fa(lo), fa(hi), fa(bank << 16)))

    def add(self, site, expr, reason):
        if site not in self.out:
            self.out[site] = (expr, reason)
            self.why[reason.split()[0]] += 1

    def _low(self, site, E, V):
        """The 16-bit immediate at site as the lower half of the address of E (value V)."""
        return views.word(E, V, self.p.insn[site].val & 0xFFFF) or ".loword(%s)" % E

    def ptrimms(self):
        """`ptrimm <site> bank=BB` lines (db/seeds.txt): the immediate is an address in bank BB. bank=@<site>: the
        bank is the immediate there, which then follows the same label."""
        p = self.p
        for (a, bank, less, f, line) in p.db.ptrimms:
            o = to_off(a)
            ins = p.insn.get(o) if o is not None else None
            if ins is None or ins.ln != 3:
                p.problem("error", "ptrimm %s: not a 16-bit immediate" % fa(a), f, line)
                continue
            half = None
            if isinstance(bank, tuple):
                half = p.insn.get(to_off(bank[1]))
                if half is None or OPS[half.op][1] not in ("im", "ix") or half.val > 0xFF:
                    p.problem("error", "ptrimm %s: no immediate with a bank at %s" % (fa(a), fa(bank[1])), f, line)
                    continue
                bank = half.val
            t = _is_rom_addr(p, (bank << 16) | (ins.val + less) & 0xFFFF)
            if t is None and bank in (0x7E, 0x7F):
                # an address inside a program that runs in RAM (the boot overlay): it moves with
                # that program's own layout
                t = to_off((bank << 16) | ins.val)
                if t is not None and (t < M.size or p.region_of(t) is None):
                    t = None
            E, V = target_expr(p, t) if t is not None else (None, None)
            text = views.word(E, V, ins.val, less) if E is not None else None
            if text is None:
                p.problem("error", "ptrimm %s: $%02X%04X is not a ROM address with a label" % (fa(a), bank, ins.val), f, line)
                continue
            self.add(o, text, "ptrimm, %s:%d" % (os.path.basename(f), line))
            self.told[o] = t
            bf = _bank_byte_form(E, V, bank) if half is not None else None
            if bf is not None:
                self.add(half.off, bf, "ptrimm bank, %s:%d" % (os.path.basename(f), line))

    def jmlstubs(self):
        """A JML instruction built in RAM: `lda #$5C / sta cell`, `lda #lo16 / sta cell+1`,
        `lda #bank / sta cell+3` in one routine (the NMI/IRQ trampolines at $0100: Menu_Nmi installed at
        C0:2890). The 16-bit immediate is a code address and the bank immediate its bank byte."""
        p = self.p
        stores = collections.defaultdict(list)       # routine -> [(cell, ld insn, size)]
        for off in p.insn_offs:
            ins = p.insn[off]
            reg = ST_REG.get(ins.op)
            if reg is None:
                continue
            ld = p.prev_insn(off)
            if ld is None or LD_IMM.get(ld.op) != reg:
                continue
            c = self._cell(ins, off)
            if c is not None:
                stores[p.routine_of(off)].append((c, ld))
        for r, lst in stores.items():
            for (c, ld) in lst:
                if ld.ln != 3:
                    continue
                op = [l for (cc, l) in lst if cc == c - 1 and (l.val & 0xFF) == 0x5C and l.ln == 2]
                bk = [l for (cc, l) in lst if cc == c + 2 and l.ln == 2]
                if not op or len(bk) != 1:
                    continue
                b = bk[0].val & 0xFF
                t = to_off((b << 16) | ld.val)
                if t is None or t >= p.n or p.kind[t] != 1:
                    continue
                E, V = target_expr(p, t)
                if E is None:
                    continue
                self.add(ld.off, self._low(ld.off, E, V), "jml stub: address of the JML built at $%04X" % (c - 1))
                bf = _bank_byte_form(E, V, bk[0].val)
                if bf is not None:
                    self.add(bk[0].off, bf, "jml stub: bank of the JML built at $%04X" % (c - 1))

    # ---------------------------------------------------------------- upper two bytes of a stored code address
    def hookhigh(self):
        """`ldx #low : lda #upper16 : sta cell+1 : stx cell` (any order, one straight line): the tracer has
        the low word (`hook`, code.txt immptr); the other immediate is bits 8-23 of the same address."""
        p = self.p
        for site, target in p.immptr.items():
            t = p.value(target)
            loads, stores = {}, {}                  # register -> (offset, value); operand of a store -> (offset, value)
            off = site
            for _ in range(4):                      # the pair may start before the low word
                q = self.prev(off)
                if q is None or OPS[p.insn[q].op][0] in STOP:
                    break
                off = q
            for _ in range(12):
                ins = p.insn.get(off)
                if ins is None or OPS[ins.op][0] in STOP and off > site:
                    break
                if ins.op in LD_IMM and ins.ln == 3:
                    loads[LD_IMM[ins.op]] = (off, ins.val)
                elif ins.op in ST_REG and ST_REG[ins.op] in loads:
                    stores[ins.val & 0xFFFF] = loads[ST_REG[ins.op]]
                off += ins.ln
            cell = next((c for c, (o, _v) in stores.items() if o == site), None)
            if cell is None or stores.get(cell + 1, (None, None))[1] != t >> 8 & 0xFFFF:
                continue
            E, V = target_expr(p, target)
            if E is not None and V == t:
                self.add(stores[cell + 1][0], ".loword((%s) >> 8)" % E, "upper two bytes of the code address stored at $%04X" % cell)

    # ---------------------------------------------------------------- pushed return addresses
    def retaddr(self):
        """`pea imm` / `lda #imm : pha` with imm+1 the start of a labelled instruction in the bank the
        code runs in, or `pea imm : jml [hook]` with imm+1 the instruction after the jump: a return address pushed for a later RTS/RTL (the value is label-1).
        The same through X or Y only when the RTS, or a jump through a pointer, follows and imm+1 is the instruction after it."""
        p = self.p
        for off in p.insn_offs:
            ins = p.insn[off]
            if ins.op == 0xF4:
                pass
            elif ins.op in (0xA9, 0xA2, 0xA0) and ins.ln == 3:
                n = p.insn.get(off + 3)
                if n is None or n.op != {0xA9: 0x48, 0xA2: 0xDA, 0xA0: 0x5A}[ins.op]:
                    continue
            else:
                continue
            t = to_off((p.run_bank(off) << 16) | ((ins.val + 1) & 0xFFFF))
            if t is None or t >= p.n or p.kind[t] != 1 or t not in p.insn:
                continue
            jump = p.insn.get(off + ins.ln)         # `pea next-1 : jml [hook]`: a call through a pointer, no label needed
            called = ins.op == 0xF4 and jump is not None and OPS[jump.op][0] in ("JMP", "JML") and jump.off + jump.ln == t
            if ins.op != 0xF4:                      # `ldy #next-1 : phy : pha : rts`: the RTS calls what A holds; `ldx #next-1 : phx : jmp (cell)`
                q, last = off + ins.ln, None
                for _ in range(8):
                    last = p.insn.get(q)
                    if last is None or OPS[last.op][0] in STOP - {"REP", "SEP"}:
                        break
                    q += last.ln
                called = last is not None and last.op in (0x60, 0x6B, 0x6C, 0xDC) and last.off + last.ln == t
                jump = last if called else jump
            if not called and (t not in p.labels or ins.op in (0xA2, 0xA0)):
                continue                            # `ldx #$0002 : phx` saves a count far more often
            E, V = target_expr(p, t)
            if E is None:
                continue
            self.add(off, ".loword(%s-1)" % E, "retaddr pushed for RTS/RTL, $%04X+1 is %s" % (
                ins.val, "the instruction after the jump" if called else "a labelled instruction"))

    # ---------------------------------------------------------------- pointer arguments (ptrarg)
    def ptrargs(self):
        """At calls of a routine declared `ptrarg <routine> X bank=A.lo` (db/seeds.txt): the last
        `ldx #imm` before the call (straight line) is the address, the bank is the low (high) byte of
        the last immediate that set A (`lda #imm` / `ora #imm`)."""
        p = self.p
        decl = {}
        for (a, reg, bank, _f, _l) in p.db.ptrargs:
            o = to_off(a)
            if o is not None:
                decl[o] = (reg, bank)
        if not decl:
            return
        for off in p.insn_offs:
            ins = p.insn[off]
            if ins.op not in (0x20, 0x22, 0x4C, 0x5C, 0x80, 0x82) or ins.tgt not in decl:
                continue
            reg, bank = decl[ins.tgt]
            cellarg = int(reg[1:], 16) if reg.startswith("$") else None
            cell = lambda i, at, want: self._cell(i, at) == want or want < 0x100 and OPS[i.op][1] == "d" and i.val == want and \
                self.rc.d.get(at, ("unknown",))[0] != "const"      # where D is not known the line is taken by its word
            ldop = {"X": 0xA2, "Y": 0xA0, "A": 0xA9}.get(reg)
            # the call itself, and (one level) the branches into it: `ldx #a / cmp / beq L` ... `L: jsl`
            starts = [off] + [site for (site, kind) in p.refs.get(off, ()) if kind in ("branch", "jump")]
            for start in starts:
                q = start
                ldop = {"X": 0xA2, "Y": 0xA0, "A": 0xA9}.get(reg)
                src = None
                aimm = None
                for _ in range(12):
                    q = self.prev(q)
                    if q is None:
                        break
                    pi = p.insn[q]
                    mn = OPS[pi.op][0]
                    if cellarg is not None:
                        # the bank in A: the last immediate that set A before the call
                        # (C7:5E3B `ldx #$FE00 / stx uiDmaSource / lda #$CC / jsl Menu_DmaVramFar`)
                        if bank.startswith("A.") and aimm is None:
                            if pi.op in (0xA9, 0x09):
                                aimm = pi
                                continue
                            if mn in CHANGES["A"] and mn != "XBA":
                                break
                        if src is None and ST_REG.get(pi.op) and cell(pi, q, cellarg):
                            ld = p.prev_insn(q)
                            # (`adc #base / sta cell`: the immediate is the base)
                            if ld is None or (LD_IMM.get(ld.op) != ST_REG[pi.op] and (ld.op != 0x69 or ST_REG[pi.op] != "A")) or ld.ln != 3:
                                break
                            src = ld
                            if not bank.startswith("A."):
                                break
                            q = ld.off
                        elif mn in STOP - {"REP", "SEP"}:
                            break
                        continue
                    if src is None and pi.op == ldop and pi.ln == 3:
                        src = pi
                    elif src is None and reg in ("X", "Y") and mn == "TA" + reg:
                        ldop = 0x69                        # `adc #base / tay`: the immediate is the base
                    elif src is None and (mn in CHANGES["A"] if ldop == 0x69 else reg in ("X", "Y", "A") and mn in CHANGES[reg]):
                        break                              # the register (or the A it is a copy of) comes from somewhere else
                    elif aimm is None and pi.op in (0xA9, 0x09) and bank.startswith("A."):
                        aimm = pi
                    elif aimm is None and mn in CHANGES["A"] and mn != "XBA" and bank.startswith("A."):
                        break
                    if src is not None and (aimm is not None or not bank.startswith("A.")):
                        break
                    if mn in STOP and not (mn == "REP" or mn == "SEP" and not pi.val & 0x10):
                        break                              # (a change of the width of A leaves the registers as they are)
                if src is None:
                    continue
                if bank.startswith("A."):
                    if aimm is None:
                        continue
                    v = aimm.val
                    b = (v & 0xFF) if bank == "A.lo" else (v >> 8)
                    if aimm.ln == 2:
                        if bank == "A.hi":
                            continue
                        b = aimm.val
                elif bank.startswith("$"):
                    # the bank is the immediate last stored to that register (`lda #bb : sta $4374`)
                    cellw = int(bank[1:], 16)
                    b = None
                    q = start                          # not the call: this way into it has its own bank
                    for _ in range(40):
                        q = self.prev(q)
                        if q is None or p.insn[q].op in TERMINATORS:
                            break
                        pi = p.insn[q]
                        if pi.op in ST_REG and (cell(pi, q, cellw) or OPS[pi.op][1] == "a" and pi.val == cellw):
                            ld = p.prev_insn(q)
                            if ld is not None and LD_IMM.get(ld.op) == ST_REG[pi.op] and (ld.ln == 2 or ld.val < 0x100):
                                b = ld.val & 0xFF
                                bsite = ld
                            break
                    if b is None:
                        continue
                elif bank == "DB":
                    db = self.rc.db.get(off)
                    if db is None or db[0] != "const":
                        p.problem("warning", "ptrarg: the data bank at the call at %s is not known; `ptrimm` for the "
                                  "constant at %s says it" % (fa(canon(off)), fa(canon(src.off))))
                        continue
                    b = db[1]
                else:
                    b = int(bank, 16)
                o = _is_rom_addr(p, (b << 16) | src.val)
                if o is None:
                    continue
                E, V = target_expr(p, o)
                if E is None:
                    continue
                self.add(src.off, self._low(src.off, E, V), "ptrarg %s of the call at %s" % (reg, fa(canon(off))))
                if bank.startswith("$"):
                    bf = _bank_byte_form(E, V, b)
                    if bf is not None:
                        self.add(bsite.off, bf, "ptrarg bank (DMA source bank register) of the call at %s" % fa(canon(off)))
                bf = _bank_byte_form(E, V, b) if bank.startswith("A.") else None
                if bf is not None:
                    if " " in bf:
                        bf = "(%s)" % bf
                    if aimm.ln == 2:
                        expr = bf
                    elif bank == "A.lo":
                        expr = "$%04X | %s" % (aimm.val & 0xFF00, bf) if aimm.val & 0xFF00 else bf
                    else:
                        expr = "(%s << 8) | $%02X" % (bf, aimm.val & 0xFF)
                    self.add(aimm.off, expr, "ptrarg bank of the call at %s" % fa(canon(off)))

    # ---------------------------------------------------------------- MVN / MVP
    def mvn(self):
        p = self.p
        for off in p.insn_offs:
            ins = p.insn[off]
            if ins.op not in (0x54, 0x44):
                continue
            src = ins.val >> 8
            # find ldx #imm in straight line
            q = off
            x = added = None
            for _ in range(16):
                q = self.prev(q)
                if q is None:
                    break
                pi = p.insn[q]
                mn = OPS[pi.op][0]
                if pi.op == 0xA2 and pi.ln == 3:
                    x = pi
                    break
                if mn == "TAX":
                    # `clc / adc #base / tax`: the immediate is the base of the source (C0:09CE)
                    ai = p.prev_insn(q)
                    ci = p.prev_insn(ai.off) if ai is not None else None
                    if ai is not None and ai.op == 0x69 and ai.ln == 3 and ci is not None and OPS[ci.op][0] == "CLC":
                        x = ai
                        added = self._rom_word(ci)
                    break
                if mn in CHANGES["X"] or mn in STOP:
                    break
            if x is None:
                continue
            a24 = (src << 16) | (x.val if added is None else added)
            o = _is_rom_addr(p, a24)
            if o is None:
                continue
            E, V = target_expr(p, o)
            if E is None:
                continue
            what = "source" if ins.op == 0x54 else "source end"
            if added is None:
                self.add(x.off, self._low(x.off, E, V), "mvn %s of %s" % (what, fa(canon(off))))
            bf = _bank_form(E, V, src)
            if bf is not None:
                self.add(off, "%s,$%02X0000" % (bf, ins.val & 0xFF), "mvn bank of %s" % fa(canon(off)))

    def _rom_word(self, clc):
        """`lda pointer / clc / adc #n`, where `pointer` is one word of the ROM: that word, else None. The word is the address then,
        and n a distance from it; a table's base would be added to an index."""
        ins = self.p.prev_insn(clc.off)
        if ins is None or ins.m or OPS[ins.op] not in (("LDA", "a"), ("LDA", "al")) or ins.tgt is None or ins.tgt >= M.size:
            return None
        return int.from_bytes(self.p.img[ins.tgt:ins.tgt + 2], "little")

    # ---------------------------------------------------------------- stored pointers
    def _cell(self, ins, off):
        """RAM cell (16-bit address in bank 0/7E) an instruction stores to / uses, or None."""
        mode = OPS[ins.op][1]
        if mode in ("d",) + IND_SHORT + IND_LONG:
            d = self.rc.d.get(off)
            if d is None or d[0] != "const":
                return None
            return (d[1] + ins.val) & 0xFFFF
        if mode in ("a", "ai", "ail"):
            if mode == "a" and 0x4300 <= ins.val < 0x4380:
                return ins.val                        # DMA registers: the same in every bank below $40
            if mode == "a":
                db = self.rc.db.get(off)
                if db is None or db[0] != "const" or db[1] not in (0x00, 0x7E) and db[1] >= 0x40:
                    return None
                if ins.val >= 0x2000 and db[1] != 0x7E:
                    return None
                return ins.val if ins.val < 0x2000 or db[1] == 0x7E else None
            return ins.val
        if mode == "al":
            b = ins.val >> 16
            if b == 0x7E or (b < 0x40 and (ins.val & 0xFFFF) < 0x2000):
                return ins.val & 0xFFFF
            if (b < 0x40 or 0x80 <= b < 0xC0) and 0x4300 <= (ins.val & 0xFFFF) < 0x4380:
                return ins.val & 0xFFFF               # DMA registers written with long addressing (C2:19D8 sta f:A1TL7)
        return None

    def _adc_base_cell(self, off, ins, uses):
        """`... / adc #base / sta cell` where cell is a long pointer whose bank byte is one immediate:
        the immediate is the base of a table indexed by the computed offset, when it is exactly a
        labelled data object (SetupObj_LoadColorSet C2:1155 `adc #$1000` = Pal_Sprites, bank $C8)."""
        p = self.p
        nx = p.insn.get(off + ins.ln)
        if nx is None or ST_REG.get(nx.op) != "A" or nx.m:
            return
        cell = self._cell(nx, off + ins.ln)
        r = p.routine_of(off)
        u = uses.get(r)
        if cell is None or not u or ("l",) not in u.get(cell, ()):
            return
        bank, bsite, bval = self._near_bank_store(off, cell + 2)
        if bank is None:
            bank, bsite, bval = self._bank_store(r, cell + 2)
        if bank is None:
            return
        o = _is_rom_addr(p, (bank << 16) | ins.val)
        if o is None or p.kind[o] != 0 or o not in p.labels:
            return
        E, V = target_expr(p, o)
        if E is not None:
            self.add(off, self._low(off, E, V), "ptr24 table base added to an offset, stored to [%s] (bank $%02X)" % (
                "$%04X" % cell, bank))

    def ptr_cells(self):
        p = self.p
        # uses of cells as indirect bases, per routine
        uses = collections.defaultdict(lambda: collections.defaultdict(set))   # routine -> cell -> {("s", DB) | ("l",)}
        for off in p.insn_offs:
            ins = p.insn[off]
            mode = OPS[ins.op][1]
            if mode in IND_SHORT or mode in IND_LONG or ins.op in (0x6C, 0x7C, 0xDC, 0xFC):
                if ins.op in (0x7C, 0xFC, 0xD4):
                    continue                          # (abs,x): a table in the program bank; pei only pushes the cell
                c = self._cell(ins, off)
                if c is None:
                    continue
                r = p.routine_of(off)
                if mode in IND_LONG or ins.op == 0xDC:
                    uses[r][c].add(("l",))
                elif ins.op == 0x6C:
                    uses[r][c].add(("s", p.run_bank(off)))
                else:
                    db = self.rc.db.get(off)
                    banks = set()
                    if db is not None and db[0] == "const":
                        banks.add(db[1])
                    if self.cov is not None:
                        for s in self.cov.at_rom(off):
                            for e in (s.ea or ()):
                                banks.add(e >> 16)
                    uses[r][c].add(("s", tuple(sorted(banks))))
        # DMA source address registers A1TnL/A1TnH/A1Bn are laid out like a long pointer
        for r_ in set(p.routine_of(o) for o in p.insn_offs):
            for ch in range(8):
                uses[r_][0x4302 + 16 * ch].add(("l",))
        # a cell may be filled in one routine and dereferenced in a callee: add the database-wide uses
        # of long pointer cells, and of short ones whose every use has the same single bank
        glob = collections.defaultdict(set)
        for r_, cu in uses.items():
            for c, ks in cu.items():
                glob[c] |= ks
        gextra = {}
        numbers = gameprofile.current().number_cells      # ... unless routines also take plain numbers there
        for c, ks in glob.items():
            if c in numbers:
                continue
            if ("l",) in ks:
                gextra[c] = {("l",)}
            else:
                banks = set()
                for k in ks:
                    banks.update(k[1] if isinstance(k[1], tuple) else (k[1],))
                if len(banks) == 1:
                    gextra[c] = {("s", tuple(banks))}
        allr = set(p.routine_of(o) for o in p.insn_offs)
        elsewhere = set()                    # (routine, cell) used as a pointer only by other routines
        for r_ in allr:
            cu = uses[r_]
            for c, ks in gextra.items():
                if c not in cu:
                    cu[c] = ks
                    elsewhere.add((r_, c))
        self.ptr_table_loads(uses)
        self.ptr24_table_loads()
        for off in p.insn_offs:
            ins = p.insn[off]
            reg = LD_IMM.get(ins.op)
            if ins.op == 0x69 and ins.ln == 3 and ins.val >= 0x100:
                # `clc / adc #base / tax`, X then indexes a bank-start read: the immediate is the base
                # of a table (C7:5F39 adc #$5FA7 -> C7:6D44 lda f:$C70000,x)
                pi = p.prev_insn(off)
                if pi is not None and OPS[pi.op][0] == "CLC":
                    ib = self._index_base(off + ins.ln, "A", branches=False)
                    if ib is not None:
                        o = _is_rom_addr(p, (ib[0] << 16) | ins.val)
                        if o is not None and p.kind[o] == 0:
                            E, V = target_expr(p, o)
                            if E is not None:
                                self.add(off, self._low(off, E, V), "xptr adc base, then the index of %s" % fa(canon(ib[1])))
                                continue
                if not ins.m:
                    self._adc_base_cell(off, ins, uses)
                continue
            if reg is None or ins.ln != 3:
                continue
            r = p.routine_of(off)
            if reg in ("X", "Y") and not ins.x and ins.val >= 0x100:
                # (an index below $100 is a table index, not a pointer: C3:0083 ldx #$0000 into
                # lda f:Sound_UploadSources,x)
                ib = self._index_base(off + ins.ln, reg)
                if ib is not None:
                    o = _is_rom_addr(p, (ib[0] << 16) | ins.val)
                    if o is not None:
                        E, V = target_expr(p, o)
                        if E is not None:
                            self.add(off, self._low(off, E, V), "xptr %s holds the address, used as the index of %s" % (
                                reg, fa(canon(ib[1]))))
                            continue
            u = uses.get(r)
            if not u:
                continue
            # forward straight-line walk to the store of that register
            q = off + ins.ln
            cell = None
            based = False
            for _ in range(10):
                ni = p.insn.get(q)
                if ni is None or p.kind[q] != 1:
                    break
                if q in p.labels and p.labels[q].kind in ("routine", "entry"):
                    break
                mn = OPS[ni.op][0]
                if ST_REG.get(ni.op) == reg and ((reg == "A" and not ni.m) or (reg != "A" and not ni.x)):
                    cell = self._cell(ni, q)
                    break
                if reg == "A" and mn == "ADC" and OPS[ni.op][1] != "im" and not based:
                    # LDA #base / CLC / ADC offset / STA cell: the immediate is the base of the pointer
                    pi = p.insn.get(self.prev(q))
                    if pi is not None and OPS[pi.op][0] == "CLC":
                        based = True
                        q += ni.ln
                        continue
                if mn in CHANGES[reg] or mn in STOP:
                    break
                q += ni.ln
            if cell is None or cell not in u:
                continue
            if (r, cell) in elsewhere and not self._leaves(q, r, cell):
                continue                          # the cell is overwritten before another routine could use it as a pointer
            kinds = u[cell]
            if ("l",) in kinds:
                bank, bsite, bval = self._near_bank_store(off, cell + 2)
                if bank is None:
                    bank, bsite, bval = self._bank_store(r, cell + 2)
                if bank is None:
                    continue
                a24 = (bank << 16) | ins.val
                o = _is_rom_addr(p, a24)
                if o is None or self.told.get(off, o) != o:
                    continue                          # a `ptrimm` line names another bank: the store found is not of this pointer
                E, V = target_expr(p, o)
                if E is None:
                    continue
                self.add(off, self._low(off, E, V), "ptr24 %s to %s, used by [%s]" % (
                    "base (+ADC offset)" if based else "low word", fa(canon(off)), "$%04X" % cell))
                bf = _bank_byte_form(E, V, bval) if bsite is not None else None
                if bf is not None:
                    self.add(bsite, bf, "ptr24 bank byte of the pointer at %s" % fa(canon(off)))
            else:
                banks = set()
                for k in kinds:
                    if k[0] == "s":
                        banks.update(k[1] if isinstance(k[1], tuple) else (k[1],))
                if len(banks) != 1:
                    continue
                a24 = (banks.pop() << 16) | ins.val
                o = _is_rom_addr(p, a24)
                if o is None:
                    continue
                E, V = target_expr(p, o)
                if E is None:
                    continue
                self.add(off, self._low(off, E, V), "ptr16 stored to $%04X, used as (%s) at a known data bank" % (cell, "$%04X" % cell))

    def _leaves(self, q, r, cell):
        """Can the value that the instruction at q stores in `cell` be there when code outside the routine r runs?
        False when every path overwrites the cell first: `stx $00`, a transfer that reads $00, `stx $00`."""
        p = self.p
        work, seen = [q + p.insn[q].ln], set()
        while work:
            o = work.pop()
            if o in seen:
                continue
            seen.add(o)
            ins = p.insn.get(o)
            if ins is None or len(seen) > 400 or p.routine_of(o) != r:
                return True
            mn, mode = OPS[ins.op]
            if mn in ("STA", "STX", "STY", "STZ") and mode in ("d", "a", "al") and self._cell(ins, o) == cell and \
                    not (ins.x if mn in ("STX", "STY") else ins.m):
                continue
            if mode == "r":
                work.append(ins.tgt)
                if mn == "BRA":
                    continue
            elif mn in STOP and mn not in ("REP", "SEP", "PLP"):
                return True
            work.append(o + ins.ln)
        return False

    def _stored_before(self, load, cell):
        """The stores that give `cell` its value at `load`, followed back through branches, calls and callers; None when another could too.
        A scratch cell has many meanings: what other code stores there does not come here."""
        p = self.p
        out, work, seen = set(), [load], set()
        while work:
            off = work.pop()
            if off in seen:
                continue
            seen.add(off)
            if len(seen) > 400:
                return None
            kinds = p.refs.get(off, ())
            entry = off in p.routine_set
            before = p.prev_insn(off)
            if before is not None and before.op in TERMINATORS:
                before = None
            if any(kind not in ("data", "branch", "jump", "call") for (_site, kind) in kinds) or before is None and all(kind == "data" for (_site, kind) in kinds):
                return None                             # reached in a way nobody knows
            if entry and all(kind == "data" for (_site, kind) in kinds):
                return None
            for site, kind in kinds:
                if kind != "data":
                    work.append(site)                   # the jump or call itself changes nothing
            if before is None:
                continue
            ins, off = before, before.off
            mn, mode = OPS[ins.op]
            if mn in ("JSR", "JSL") and (ins.tgt is None or self._stores(ins.tgt) & {None, cell, cell + 1}) or mn in ("COP", "BRK", "MVN", "MVP"):
                return None
            if mn in ("STA", "STX", "STY", "STZ"):
                c = self._cell(ins, off)
                if c == cell:
                    if ins.m and mn in ("STA", "STZ") or ins.x and mn in ("STX", "STY"):
                        return None
                    out.add(off)
                    continue
                if c in (cell - 1, cell + 1):
                    return None
            work.append(off)
        return frozenset(out)

    def _stores(self, routine):
        """The cells a routine and what it calls store to; None among them: also calls that nobody knows."""
        p = self.p
        if self.stored is None:
            self.stored, self.callees = collections.defaultdict(set), collections.defaultdict(set)
            for off in p.insn_offs:
                ins, r = p.insn[off], p.routine_of(off)
                mn, mode = OPS[ins.op]
                if mn in ("STA", "STX", "STY", "STZ"):
                    c = self._cell(ins, off)
                    if c is not None:
                        self.stored[r].add(c)
                elif mn in ("JSR", "JSL", "JMP", "JML", "BRL", "BRA") or mode == "r":
                    if ins.tgt is None:
                        self.stored[r].add(None)
                    elif p.routine_of(ins.tgt) != r:
                        self.callees[r].add(p.routine_of(ins.tgt))
                if ins.op not in TERMINATORS and p.routine_of(off + ins.ln) != r:
                    self.callees[r].add(p.routine_of(off + ins.ln))
        out, work, seen = set(), [p.routine_of(routine)], set()
        while work:
            r = work.pop()
            if r not in seen:
                seen.add(r)
                out |= self.stored[r]
                work += self.callees[r]
        return out

    def xcells(self):
        """RAM cells whose value is later loaded into X/Y (`ldx cell`, `lda cell / tax`) and used as the
        index of a bank-start operand (`lda $0000,x` under DB=$C7): the cell holds a pointer into that
        bank, so a 16-bit immediate stored to it (`lda #imm / sta cell`, `... adc #base / sta cell`) is a
        pointer (C0:28D0 `adc #$780A / sta menuLayoutPtr`, read at C0:23DB/C0:244D)."""
        p = self.p
        LD_CELL = {0xAE: "X", 0xA6: "X", 0xAC: "Y", 0xA4: "Y", 0xAD: "A", 0xA5: "A", 0xAF: "A"}
        cells = {}
        for off in p.insn_offs:
            ins = p.insn[off]
            reg = LD_CELL.get(ins.op)
            if reg is None or (ins.x if reg != "A" else ins.m):
                continue
            c = self._cell(ins, off)
            if c is None:
                continue
            ib = self._index_base(off + ins.ln, reg, branches=False)
            if ib is None:
                continue
            cells.setdefault(c, set()).add((*ib, self._stored_before(off, c)))
        for off in p.insn_offs:
            if off in self.out:
                continue
            ins = p.insn[off]
            if ins.ln != 3 or ins.val < 0x100:
                continue
            if ins.op in LD_IMM:
                reg = LD_IMM[ins.op]
            elif ins.op == 0x69 and not ins.m:
                reg = "A"
            else:
                continue
            if (ins.x if reg != "A" else ins.m):
                continue
            q = off + ins.ln
            cell = None
            for _ in range(4):
                ni = p.insn.get(q)
                if ni is None or p.kind[q] != 1:
                    break
                if ST_REG.get(ni.op) == reg:
                    cell = self._cell(ni, q)
                    break
                if OPS[ni.op][0] in CHANGES[reg] or OPS[ni.op][0] in STOP:
                    break
                q += ni.ln
            uses = cells.get(cell)
            before = p.prev_insn(off)
            if ins.op == 0x69 and before is not None and OPS[before.op][0] == "CLC" and self._rom_word(before) is not None:
                continue
            if not uses or len(set(b for (b, _s, _f) in uses)) != 1:
                continue
            reached = sorted((b, s) for (b, s, feeds) in uses if feeds is None or q in feeds)
            if not reached:
                continue                  # the index always comes from somewhere else
            bank, site = reached[0]
            o = _is_rom_addr(p, (bank << 16) | ins.val)
            if o is None or p.kind[o] != 0:
                continue                  # the cell is read as data: a value pointing into code is not this
            E, V = target_expr(p, o)
            if E is None:
                continue
            self.add(off, self._low(off, E, V), "xcell stored to $%04X, which indexes %s" % (cell, fa(canon(site))))

    def ybases(self):
        """`ldy #imm / lda [cell],y` where the long pointer in `cell` holds only a computed offset (its low
        word is never loaded from an immediate anywhere, its bank byte is one ROM bank stored as an
        immediate): the immediate in Y is the base of the table (C0:4860 builds weaponRecordPtr =
        $D0 : index * 12 from the multiplier, C0:48DC `ldy #$1000` = Stats_Weapons, C0:456D `ldy #$100B`
        = Stats_Weapons + $0B)."""
        p = self.p
        banks = collections.defaultdict(set)      # cell -> banks stored to cell+2 as immediates
        immlow = set()                            # cells whose low word is loaded from an immediate
        for off in p.insn_offs:
            ins = p.insn[off]
            reg = ST_REG.get(ins.op)
            if reg is None:
                continue
            c = self._cell(ins, off)
            if c is None:
                continue
            ld = p.prev_insn(off)
            while ld is not None and ST_REG.get(ld.op) == reg:
                ld = p.prev_insn(ld.off)          # `lda #$D0 / sta $CB / sta $C8 / sta $C5 / sta $C2`
            if ld is not None and LD_IMM.get(ld.op) == reg:
                if ld.ln == 2 or not (ld.val >> 8):
                    banks[c - 2].add(ld.val & 0xFF)
                    banks[c - 1].add(None)        # a byte at cell+1 is not a bank byte of cell-1
                if ld.ln == 3:
                    immlow.add(c)
        for off in p.insn_offs:
            ins = p.insn[off]
            if ins.op != 0xA0 or ins.ln != 3 or ins.val < 0x100 or off in self.out:
                continue
            q = off + ins.ln
            site = None
            for _ in range(8):
                ni = p.insn.get(q)
                if ni is None or p.kind[q] != 1:
                    break
                if OPS[ni.op][1] == "dily":
                    site = (q, ni)
                    break
                if OPS[ni.op][0] in CHANGES["Y"] or OPS[ni.op][0] in STOP:
                    break
                q += ni.ln
            if site is None:
                continue
            c = self._cell(site[1], site[0])
            bs = banks.get(c)
            if c is None or c in immlow or not bs or len(bs) != 1 or None in bs:
                continue
            b = next(iter(bs))
            o = _is_rom_addr(p, (b << 16) | ins.val)
            if o is None or p.kind[o] != 0:
                continue
            E, V = target_expr(p, o)
            if E is None:
                continue
            self.add(off, self._low(off, E, V), "ybase table base in Y, [$%04X] holds an offset (bank $%02X)" % (c, b))

    def retptrs(self):
        """`lda #imm / [clc|sec] / rts` returning an address in the code's bank inside a range of the
        set-up object codec (the action-list choosers of the object code return e.g. `lda #$D0AA`,
        an action list at C2:D0AA, to the code that starts the action)."""
        p = self.p
        starts = {}
        for (o, e, _a) in p.assets:
            starts[o] = e
        assets = sorted(p.assets, key=lambda t: t[0])
        lo_list = [t[0] for t in assets]
        for off in p.insn_offs:
            ins = p.insn[off]
            if ins.op != 0xA9 or ins.ln != 3 or ins.val < 0x100 or off in self.out:
                continue
            q = off + ins.ln
            ok = False
            for _ in range(3):
                ni = p.insn.get(q)
                if ni is None or p.kind[q] != 1:
                    break
                mn = OPS[ni.op][0]
                if mn in ("RTS", "RTL"):
                    ok = True
                    break
                if mn not in ("CLC", "SEC", "REP", "SEP"):
                    break
                q += ni.ln
            if not ok:
                continue
            o = _is_rom_addr(p, (p.run_bank(off) << 16) | ins.val)
            if o is None or p.kind[o] != 0:
                continue
            i = bisect.bisect_right(lo_list, o) - 1
            if i < 0 or not (assets[i][0] <= o < assets[i][1]) or "/setup/" not in str(getattr(assets[i][2], "path", "")):
                continue
            E, V = target_expr(p, o)
            if E is None:
                continue
            self.add(off, self._low(off, E, V), "retptr returned address of a labelled codec object")

    def _cell_bank(self, r, cell, kinds):
        """Bank a pointer in `cell` points into, from its uses in routine r, or None."""
        if ("l",) in kinds:
            bank, _bs, _bv = self._bank_store(r, cell + 2)
            return bank
        banks = set()
        for k in kinds:
            if k[0] == "s":
                banks.update(k[1] if isinstance(k[1], tuple) else (k[1],))
        return banks.pop() if len(banks) == 1 else None

    def ptr24_table_loads(self):
        """`lda/adc f:T,x` (16-bit) followed by `lda f:T+2,x` (8-bit): T holds 24-bit pointers (the bank
        byte may lack the $C0 bit; the code ORs it in)."""
        p = self.p
        for off in p.insn_offs:
            ins = p.insn[off]
            if ins.op not in (0xBF, 0x7F) or ins.m:
                continue
            q = off + ins.ln
            pair = None
            for _ in range(8):
                ni = p.insn.get(q)
                if ni is None or p.kind[q] != 1 or OPS[ni.op][0] in STOP - {"REP", "SEP", "PLP"}:
                    break
                if ni.op == 0xBF and ni.m and ni.val == ins.val + 2:
                    pair = ni
                    break
                q += ni.ln
            if pair is None:
                continue
            to = _is_rom_addr(p, ins.val)
            if to is None:
                continue
            reg = p.region_of(to)
            lim = reg.offend
            for (a, e) in p._ranges:
                if a <= to < e:
                    lim = min(lim, e)
            taken = [(a, a + 2 * t[0]) for a, t in self.tables.items()] + \
                    [(a, a + 3 * t[0]) for a, t in self.tables24.items() if a != to]
            o, n = to, 0
            base = M.base if gameprofile.current().bank_without_base else 0
            hi = p.img[to + 2] & M.base
            while o + 3 <= lim:
                if o != to and o in p.labels:
                    break
                if any(a < o + 3 and o < e for (a, e) in taken):
                    break
                v = p.img[o] | (p.img[o + 1] << 8) | (p.img[o + 2] << 16)
                t = _is_rom_addr(p, v | base << 16)
                if t is None or (v >> 16) & M.base != hi or p.kind[t] == 2:
                    break
                n += 1
                o += 3
            if n:
                self.tables24[to] = (n, "loaded at %s/%s as address and bank" % (fa(canon(off)), fa(canon(pair.off))))

    def ptr_table_loads(self, uses):
        """`lda table,x` (16-bit) whose value is stored to a pointer cell: the table holds pointers."""
        p = self.p
        for off in p.insn_offs:
            ins = p.insn[off]
            if ins.op not in (0xBF, 0xBD, 0xB9) or ins.m:
                continue
            if ins.op == 0xBF:
                base = ins.val
            else:
                db = self.rc.db.get(off)
                if db is None or db[0] != "const":
                    continue
                base = (db[1] << 16) | ins.val
            to = _is_rom_addr(p, base)
            if to is None:
                continue
            r = p.routine_of(off)
            ib = self._index_base(off + ins.ln, "A")
            if ib is not None:
                self._table(to, ib[0], "loaded at %s, used as the index of %s" % (fa(canon(off)), fa(canon(ib[1]))))
                continue
            u = uses.get(r)
            if not u:
                continue
            q = off + ins.ln
            cell = None
            for _ in range(10):
                ni = p.insn.get(q)
                if ni is None or p.kind[q] != 1:
                    break
                mn = OPS[ni.op][0]
                if ST_REG.get(ni.op) == "A" and not ni.m:
                    cell = self._cell(ni, q)
                    break
                if mn in CHANGES["A"] or mn in STOP:
                    break
                q += ni.ln
            if cell is None or cell not in u:
                continue
            # the bank byte stored on the path that follows this load wins over the routine-wide
            # store (C1:E7A2 / C1:E7AE: `lda #$C9 / bra` and `lda #$CA` merge into one `sta cell+2`)
            bank = self._path_bank_store(q, cell + 2) if ("l",) in u[cell] else None
            if bank is None:
                bank = self._cell_bank(r, cell, u[cell])
            if bank is None:
                continue
            self._table(to, bank, "loaded at %s into pointer $%04X" % (fa(canon(off)), cell))

    def _path_bank_store(self, q, cell):
        """Walk forward from q (following BRA/BRL, stopping at other control flow) tracking immediates
        loaded into A/X/Y; -> the low byte stored to `cell` by the first store to it, or None."""
        p = self.p
        imm = {}
        for _ in range(24):
            ni = p.insn.get(q)
            if ni is None or p.kind[q] != 1:
                return None
            mn = OPS[ni.op][0]
            if ni.op in (0x80, 0x82) and ni.tgt is not None:
                q = ni.tgt
                continue
            if ni.op in LD_IMM:
                imm[LD_IMM[ni.op]] = ni.val & 0xFF
            elif ni.op in ST_REG and self._cell(ni, q) == cell:
                return imm.get(ST_REG[ni.op])
            elif ni.op in (0x64, 0x9C) and self._cell(ni, q) == cell:
                return 0
            else:
                for reg in ("A", "X", "Y"):
                    if mn in CHANGES[reg]:
                        imm.pop(reg, None)
                if mn in STOP - {"REP", "SEP"}:
                    return None
            q += ni.ln
        return None

    def _index_base(self, q, reg, branches=True):
        """Follow a value in `reg` through TAX/TAY to an indexed load whose operand is a bank start
        (`lda f:$C80000,x`, `lda $0000,y` under DB=$C8): -> (bank, site) or None. Follows BRA/BRL and
        both edges of conditional branches (they do not change the register: C2:BF94 `ldx #$FFC8 /
        cmp / bcs` to the read at C2:BFDB), at most 24 instructions per path, first find wins."""
        p = self.p
        work = [(q, reg, False, 0)]
        seen = set()
        while work:
            q, reg, called, steps = work.pop()
            while steps < 24:
                if (q, reg) in seen:
                    break
                seen.add((q, reg))
                steps += 1
                ni = p.insn.get(q)
                if ni is None or p.kind[q] != 1:
                    break
                mn, mode = OPS[ni.op]
                if reg == "A" and mn in ("TAX", "TAY"):
                    reg = mn[2]
                elif reg in ("X", "Y") and mn in ("JSR", "JSL") and mode in ("a", "al") and not called:
                    # into the callee (once): the index register is an argument (C1:B1C0 -> C1:B1D0)
                    tgt = to_off(ni.val if mode == "al" else (p.run_bank(q) << 16) | ni.val)
                    if tgt is None:
                        break
                    called = True
                    q = tgt
                    continue
                elif branches and ni.op in (0x80, 0x82) and ni.tgt is not None:
                    q = ni.tgt
                    continue
                elif branches and mode == "r" and ni.tgt is not None:
                    work.append((ni.tgt, reg, called, steps))
                elif mn in ("PHX", "PHY", "PHA", "PHP", "CLC", "SEC", "REP", "SEP") and mn not in CHANGES.get(reg, ()):
                    pass
                elif reg in ("X", "Y") and mode in ("alx", "ax", "ay") and \
                        ((mode in ("alx", "ax") and reg == "X") or (mode == "ay" and reg == "Y")) and (ni.val & 0xFFFF) < 0x10:
                    if mode == "alx":
                        bank = ni.val >> 16
                    else:
                        db = self.rc.db.get(q)
                        if db is None or db[0] != "const":
                            break
                        bank = db[1]
                    if _is_rom_addr(self.p, (bank << 16) | 0x8000) is None and bank < 0x40:
                        break
                    return bank, q
                elif mn in CHANGES.get(reg, ()) or mn in STOP:
                    break
                q += ni.ln
        return None

    def _table(self, to, bank, why):
        """Entries of a ptr16 table at image offset `to` into `bank`: while plausible."""
        p = self.p
        reg = p.region_of(to)
        lim = reg.offend
        for (a, e) in p._ranges:
            if a <= to < e:
                lim = min(lim, e)
        o = to
        n = 0
        bad = 0
        lowest = None                     # a table ends before the first thing it points at
        while o + 2 <= lim:
            if lowest is not None and o >= lowest:
                break
            if o != to and o in p.labels and not (
                    p.labels[o].auto and p.labels[o].name.startswith("data_") and lowest is not None):
                break
            if any(p.kind[i] for i in (o, o + 1)):
                break
            v = p.img[o] | (p.img[o + 1] << 8)
            if v in (0x0000, 0xFFFF):
                if bad == 8:
                    break
                bad += 1
            else:
                t = _is_rom_addr(p, (bank << 16) | v)
                if t is None:
                    break
                if t > to and M.bank_of(t) == M.bank_of(to) and (lowest is None or t < lowest):
                    lowest = t
                bad = 0
            n += 1
            o += 2
        n -= bad
        if n > 0:
            old = self.tables.get(to)
            if old is None or old[0] < n:
                self.tables[to] = (n, bank, why)
                self.first_target[to] = lowest

    def _near_bank_store(self, off, cell):
        """The bank byte stored to `cell` by `ld? #b : st? cell` within 16 instructions after (then
        before) `off`, straight line: -> (bank, site of the immediate, value) or (None,)*3."""
        p = self.p
        pairs = {0x85: 0xA9, 0x8D: 0xA9, 0x8F: 0xA9, 0x86: 0xA2, 0x8E: 0xA2, 0x84: 0xA0, 0x8C: 0xA0}
        def check(q):
            ins = p.insn[q]
            if ins.op in (0x64, 0x9C) and self._cell(ins, q) == cell:
                return 0, None, 0                     # stz: bank 0
            if ins.op in pairs and self._cell(ins, q) == cell:
                ld = p.prev_insn(q)
                if ld is not None and ld.op == pairs[ins.op]:
                    if ld.ln == 3 and ld.val >> 8:
                        return False      # a 16-bit word with a high byte: not a bank (C2:C1EC ldx #$4000)
                    return ld.val & 0xFF, ld.off, ld.val
                return False
            return None
        q = off
        for _ in range(16):
            ni = p.insn.get(q)
            if ni is None or p.kind[q] != 1:
                break
            r = check(q)
            if r is False:
                break
            if r:
                return r
            if OPS[ni.op][0] in STOP - {"REP", "SEP"}:
                break
            if ni.op in (0x8C, 0x8D, 0x8E, 0x8F) and ni.val & 0xFFFF == 0x420B:
                break                                 # the transfer starts: a later bank is for the next one
            q += ni.ln
        q = off
        for _ in range(16):
            q = self.prev(q)
            if q is None:
                break
            r = check(q)
            if r is False:
                break
            if r:
                return r
            if OPS[p.insn[q].op][0] in STOP - {"REP", "SEP"}:
                break
        return None, None, None

    def _bank_store(self, r, cell):
        """`lda #b / sta cell` in routine r: -> (bank, site of the immediate, immediate value)."""
        p = self.p
        i = bisect.bisect_left(p.insn_offs, r)
        found = None
        while i < len(p.insn_offs):
            off = p.insn_offs[i]
            if p.routine_of(off) != r:
                break
            ins = p.insn[off]
            if ins.op in (0x85, 0x8D, 0x8F, 0x86, 0x8E, 0x84, 0x8C) and self._cell(ins, off) == cell:
                want_ld = {0x85: 0xA9, 0x8D: 0xA9, 0x8F: 0xA9, 0x86: 0xA2, 0x8E: 0xA2, 0x84: 0xA0, 0x8C: 0xA0}[ins.op]
                qi = self.p.prev_insn(off)
                q = qi.off if qi is not None else None
                if off in p.refs:
                    # a branch target: the immediate before it is only one of the paths (C0:CC91,
                    # `ldx #$CD / inx ... ldx #$CC` merging into `stx $1F`)
                    return None, None, None
                if q is not None and p.insn[q].op == want_ld and not (p.insn[q].ln == 3 and p.insn[q].val >> 8):
                    v = p.insn[q].val
                    b = v & 0xFF
                    if found is not None and found[0] != b:
                        return None, None, None
                    found = (b, q, v)
            i += 1
        return found if found else (None, None, None)


def romread_lines(path):
    """The lines of a ROM read log of the emulator (NAME.romread.tsv), and of the one beside it for the SA-1 (NAME.sa1.romread.tsv)."""
    second = path[:-len(".romread.tsv")] + ".sa1.romread.tsv" if path.endswith(".romread.tsv") else ""
    for p in [path] + [second] * os.path.isfile(second):
        with open(p, encoding="utf-8") as f:
            yield from f


def load_romread(path):
    """Emulator ROM read log (tools/emu, NAME.romread.tsv): canonical pc -> [(lo, hi)] of ROM addresses."""
    out = collections.defaultdict(list)
    for line in romread_lines(path):
        if line.startswith("#"):
            continue
        pc, _w, rng = line.rstrip("\n").split("\t")
        o = to_off(int(pc, 16))
        if o is None:
            continue
        for r in rng.split(","):
            lo, hi = (int(v, 16) for v in r.split("-"))
            out[canon(o)].append((lo, hi))
    return out


def load_coverage(root):
    path = os.path.join(root, "build", "emu", "coverage", "merged.cov.tsv")
    if not os.path.isfile(path):
        return None
    try:
        from snesdis.emu import coverage
        return coverage.load(path)
    except Exception:
        return None

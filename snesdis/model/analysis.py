"""Program model built from the ROM image and the database.

    prog = Program(img, database)

decodes every instruction of the code map, resolves control-flow and data references to
labels, finds routine boundaries, decides which labels can be cheap locals, assigns final
names and builds the symbol table used to check database expressions.

Everything here is deterministic and never raises on database content: whatever cannot be
used is recorded in `prog.problems` and the raw form is emitted instead.
"""
import bisect
import collections
import os
import re

WORD_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
import re

from snesdis import c816
from snesdis.model import cpu, packed, services, views
from snesdis import profile as gameprofile
from snesdis.c816 import OPS, OPLEN, TERMINATORS, COND_BRANCH, to_off, canon, fa
from snesdis.mapping import IRAM, IRAM_SIZE, M
from snesdis.db import Problem, IDENT_RE
from snesdis import expr as exprmod
from snesdis import hardware

AUTO_RE = re.compile(r"^(sub|loc|data|ram)_([0-9A-F]{6})$")
AUTO_TOKEN_RE = re.compile(r"\b(sub|loc|data|ram)_([0-9A-F]{6})\b")
DP_MODES = frozenset(("d", "dx", "dy", "di", "dxi", "diy", "dil", "dily"))
ABS_MODES = frozenset(("a", "ax", "ay"))
LONG_MODES = frozenset(("al", "alx"))
GLOBAL_KINDS = ("routine", "entry", "data", "table")
PREFIX = {"routine": "sub", "entry": "loc", "local": "loc", "data": "data", "table": "data"}


class Insn:
    __slots__ = ("off", "op", "ln", "m", "x", "val", "tier", "tgt")


class Lab:
    """A label at an image offset. `cheap` labels are emitted as @name."""
    __slots__ = ("off", "name", "kind", "cheap", "auto", "exported")

    @property
    def text(self):
        return "@" + self.name if self.cheap else self.name


class Program:
    def __init__(self, img, database):
        self.img = img
        self.db = database
        self.problems = []
        self.n = len(img) - 16
        self.kind = bytearray(len(img))        # 0 data, 1 opcode, 2 operand byte
        self.insn = {}                         # off -> Insn
        self.refs = {}                         # target off -> [(site off, kind)]
        self.table_at = {}                     # table start off -> Table (with .entries)
        self.immptr = {}                       # site off -> target off
        self.immptr_slot = {}                  # site off -> slot operand the address is stored to (immarg)
        self._setup_regions()
        self._decode()
        self._contexts()
        self._ram_index()
        self._override_labels()
        self._find_refs()
        self._data_defs()
        self._find_routines()
        self._local_scopes()
        self._assign_labels()
        self.service_calls = services.find_calls(self)       # offset of a COP or BRK that calls a declared service -> services.Call
        self._frames()
        self._symbols()

    # ------------------------------------------------------------------ regions
    def problem(self, sev, msg, file=None, line=0):
        self.problems.append(Problem(sev, file, line, msg))

    def _setup_regions(self):
        regs = []
        for r in self.db.regions:
            o = to_off(r.start)
            if o is None:
                self.problem("error", "modules.txt: %s is not in the ROM or an overlay" % fa(r.start), None, r.line)
                continue
            r.off = o
            r.offend = o + (r.end - r.start)
            if o < M.size:
                r.delta = ((r.run << 16) | (r.start & 0xFFFF)) - o
            else:
                r.delta = r.start - o
            regs.append(r)
        regs.sort(key=lambda r: r.off)
        self.regions = regs
        self._reg_offs = [r.off for r in regs]
        # every ROM byte must belong to exactly one region
        pos = 0
        for r in regs:
            if r.off >= M.size:
                break
            if r.off != pos:
                self.problem("error", "modules.txt: ROM %s-%s is not covered by any range" % (fa(canon(pos)), fa(r.start)))
            pos = r.offend
        if pos != M.size:
            self.problem("error", "modules.txt: ROM is not covered from %s" % fa(canon(pos)))

    def region_of(self, off):
        i = bisect.bisect_right(self._reg_offs, off) - 1
        if i >= 0:
            r = self.regions[i]
            if off < r.offend:
                return r
        return None

    def value(self, off):
        """Run address of an image offset (the value a label there has)."""
        r = self.region_of(off)
        return off + r.delta if r else None

    # ------------------------------------------------------------------ decode
    def _decode(self):
        img, kind, insn = self.img, self.kind, self.insn
        for c in self.db.code:
            off = to_off(c.start)
            if off is None:
                self.problem("error", "code range %s is not in the image" % fa(c.start))
                continue
            end = off + (c.end - c.start)
            m, x = c.m, c.x
            o = off
            while o < end:
                op = img[o]
                ln = OPLEN[op][m * 2 + x]
                if o + ln > end or any(kind[o + i] for i in range(ln)):
                    self.problem("error", "code range %s-%s does not decode cleanly at %s" % (
                        fa(c.start), fa(c.end), fa(canon(o))))
                    break
                ins = Insn()
                ins.off, ins.op, ins.ln, ins.m, ins.x, ins.tier = o, op, ln, m, x, c.tier
                ins.val = int.from_bytes(img[o + 1:o + ln], "little")
                ins.tgt = None
                insn[o] = ins
                kind[o] = 1
                for i in range(1, ln):
                    kind[o + i] = 2
                if op == 0xC2:
                    if ins.val & 0x20: m = 0
                    if ins.val & 0x10: x = 0
                elif op == 0xE2:
                    if ins.val & 0x20: m = 1
                    if ins.val & 0x10: x = 1
                o += ln
        self.insn_offs = sorted(insn)

    def insn_start(self, off):
        """Offset of the instruction that contains `off`, or None."""
        for back in range(4):
            if off - back >= 0 and self.kind[off - back] == 1:
                return off - back if off - back + self.insn[off - back].ln > off else None
            if self.kind[off - back] == 0:
                return None
        return None

    def prev_insn(self, off):
        """The instruction that ends exactly at `off`, or None."""
        if off == 0 or self.kind[off - 1] == 0:
            return None
        s = self.insn_start(off - 1)
        return self.insn[s] if s is not None and s + self.insn[s].ln == off else None

    # ------------------------------------------------------------------ register context
    def _contexts(self):
        self.ctx = {"D": {}, "DB": {}, "WIN": {}, "cpu": {}, "X": {}, "Y": {}, "scope": {}}
        offs = self.insn_offs
        # generated contexts (context.auto.txt) first, then the hand-written ones widest first,
        # so a hand-written range always wins and a narrower range overrides the range around it
        for c in sorted(self.db.contexts, key=lambda c: (not getattr(c, "auto", False), -(c.end - c.start))):
            o = to_off(c.start)
            if o is None:
                self.problem("error", "context range %s is not in the image" % fa(c.start), c.file, c.line)
                continue
            e = o + (c.end - c.start)
            lo, hi = bisect.bisect_left(offs, o), bisect.bisect_left(offs, e)
            for key, raw in c.regs.items():
                if key == "scope":
                    self._scope_value(raw, c, self.ctx["scope"], lo, hi)
                    continue
                val = self._ctx_value(key, raw, c)
                if val is None:
                    continue
                tab = self.ctx[key]
                for i in range(lo, hi):
                    tab[offs[i]] = val

    def _scope_value(self, raw, c, tab, lo, hi):
        """scope=a | scope=a,b (searched in that order) | scope=+a[,b] (pushed in front of the scopes
        the wider ranges give) | scope=?. Stored per instruction as a tuple, innermost first."""
        offs = self.insn_offs
        if raw in ("?", "none", "unknown"):
            names, push = (), False
        else:
            push = raw.startswith("+")
            names = tuple(raw[1:].split(",") if push else raw.split(","))
            if not all(IDENT_RE.match(n) for n in names):
                self.problem("error", "context scope=%s: want scope=name[,name...] or scope=+name[,name...]" % raw,
                             c.file, c.line)
                return
        for i in range(lo, hi):
            o = offs[i]
            tab[o] = names + tuple(n for n in tab.get(o, ()) if n not in names) if push else names

    def _ctx_value(self, key, raw, c):
        if raw in ("?", "none", "unknown"):
            return ("unknown",)
        if key == "cpu":
            return cpu.WORDS.get(raw)
        if key in ("X", "Y", "D") and ("|" in raw or ":" in raw or raw in ("ptr", "offset")):
            return self._view_value(key, raw, c)
        if key == "D" and raw.startswith("frame"):
            # D=frame / D=frame-$0D: the direct page is the routine's stack frame (D = S at entry + k)
            try:
                k = raw[5:]
                return ("frame", -c816.parse_num(k[1:]) if k.startswith("-") else (c816.parse_num(k[1:]) if k else 0))
            except ValueError:
                pass
        if key in ("D", "DB", "WIN"):
            try:
                v = c816.parse_num(raw)
                if key != "D" and not 0 <= v <= 0xFF:
                    raise ValueError
                if key == "D" and not 0 <= v <= 0xFFFF:
                    raise ValueError
                return ("const", v)
            except ValueError:
                pass
        if IDENT_RE.match(raw) and key not in ("DB", "WIN"):
            if raw not in self.db.structs:
                self.problem("error", "context %s=%s: no such struct" % (key, raw), c.file, c.line)
                return None
            return ("struct", raw)
        self.problem("error", "context %s=%s: bad value" % (key, raw), c.file, c.line)
        return None

    def _view_value(self, key, raw, c):
        """X=/Y=/D= as a list of views tried left to right (docs/database.md, "Register context"):
        `Struct`, `Struct:view[:view]` (a struct with the fields of those views), `ptr` (the register
        holds an address: the operand is a plain displacement, printed as a number) and `offset` (the
        register is a plain offset: the operand names the table it indexes, without of= record fields).
        -> ("views", ((kind, ...), ...), context line) or None."""
        items = []
        for part in raw.split("|"):
            if part in ("ptr", "offset"):
                if key == "D":
                    self.problem("error", "context D=%s: %s is only for X= and Y=" % (raw, part), c.file, c.line)
                    return None
                items.append((part,))
                continue
            bits = part.split(":")
            st = self.db.structs.get(bits[0])
            if st is None or not all(IDENT_RE.match(b) for b in bits):
                self.problem("error", "context %s=%s: %r is not a struct, Struct:view, ptr or offset" % (
                    key, raw, part), c.file, c.line)
                return None
            inner = [st]                    # views of the structs held in of=Struct fields count too
            for s2 in inner:
                inner += [x for x in getattr(s2, "field_of", {}).values() if x not in inner]
            for v in bits[1:]:
                if not any(v in s2.views for s2 in inner):
                    self.problem("error", "context %s=%s: struct %s has no view %r" % (key, raw, bits[0], v),
                                 c.file, c.line)
                    return None
            items.append(("struct", bits[0], tuple(bits[1:])))
        if any(it[0] != "struct" for it in items[:-1]):
            self.problem("error", "context %s=%s: ptr / offset must come last (nothing after them is tried)" % (
                key, raw), c.file, c.line)
            return None
        return ("views", tuple(items), c)

    def reg_views(self, key, off):
        """The X/Y/D context at an instruction as a tuple of view items (see _view_value), or ()."""
        v = self.ctx[key].get(off)
        if v is None:
            return ()
        if v[0] == "struct":
            return (("struct", v[1], ()),)
        if v[0] == "views":
            return v[1]
        return ()

    def record_place(self, ins, mode):
        """What the X= / Y= / D= context says about an operand (docs/database.md, "Register context"):
        -> (what, the line of the context). What: None, ("field", text), ("ptr", context), ("offset", context) or ("no field", context) for a place
        in the record that has no name. The views of the register are
        tried left to right; a struct applies when the operand is smaller than the struct and a field
        covers it. A direct-page indexed operand (`$95,x`) is a field of the record X/Y points at only
        where D = 0: with another direct page the record offset would be D + operand."""
        P, front = ins.val, ""
        if mode == "alx" and (P >> 16 == 0x7E or P >> 16 == 0x40 and M.mode == "sa1"):       # lda f:$7E0045,x: the bank, and the field at $45
            P, front = P & 0xFFFF, "$%02X0000+" % (P >> 16)     # (in $7F it is a table from the start of the bank on)
        key = None
        if mode in DP_MODES:
            d = self.ctx["D"].get(ins.off)
            if d is not None and d[0] in ("struct", "views"):
                key = "D"
        if key is None and mode in ("dx", "ax", "alx"):
            key = "X"
        if key is None and mode in ("dy", "ay"):
            key = "Y"
        if key is None:
            return None, None
        raw = self.ctx[key].get(ins.off)
        ctxline = raw[2] if raw is not None and raw[0] == "views" else None
        if key != "D" and mode in ("dx", "dy"):
            d = self.ctx["D"].get(ins.off)
            dp0 = d is not None and d == ("const", 0)
        else:
            dp0 = True
        inside = False
        for it in self.reg_views(key, ins.off):
            if it[0] == "struct":
                if not dp0:
                    continue
                st = self.db.structs[it[1]]
                if P >= st.size:
                    continue
                inside = True
                f = self.field_expr(st, P, it[2])
                if f is not None:
                    return ("field", front + f), ctxline
            else:
                return (it[0], ctxline), ctxline
        return (("no field", ctxline) if inside and key != "D" else None), ctxline

    @staticmethod
    def field_expr(st, P, views=()):
        """Struct::field[+k] for byte offset P inside a record, or None (no field covers it). Fields of
        the selected views win over the plain fields; among fields that cover P the one that starts
        last wins, and at equal starts the one listed first."""
        for group in [st.views.get(v, ()) for v in views] + [st.fields]:
            best = None
            for (o, z, name) in group:
                if o <= P < o + z and (best is None or o > best[0]):
                    best = (o, name)
            if best is not None:
                k = P - best[0]
                inner = getattr(st, "field_of", {}).get(best[1])
                if inner is not None and inner.size:
                    # a field that holds records of another struct: Outer::field[+$N]+Inner::sub
                    n, r = divmod(k, inner.size)
                    f = Program.field_expr(inner, r, views)
                    if f is not None:
                        return "%s::%s" % (st.name, best[1]) + ("+$%X" % (n * inner.size) if n else "") + "+" + f
                return "%s::%s" % (st.name, best[1]) + ("+%d" % k if k else "")
        inc = getattr(st, "include", None)
        if inc is not None and P < inc.size:
            return Program.field_expr(inc, P)
        return None

    # ------------------------------------------------------------------ RAM symbols
    @staticmethod
    def ram_key(addr24):
        """Normalise an address to its RAM identity ($7Exxxx / $7Fxxxx, or the canonical address of a
        byte of save RAM), or None if not RAM."""
        b, a = addr24 >> 16, addr24 & 0xFFFF
        if b in (0x7E, 0x7F):
            return addr24
        if (b & 0x7F) < 0x40 and a < 0x2000:
            return 0x7E0000 | a
        o = M.iram_off(addr24)
        if o is not None:
            return IRAM + o
        o = M.sram_off(addr24)
        return None if o is None else M.sram_addr(o)

    @staticmethod
    def is_work_ram(key):
        """Work RAM, or the I-RAM of an SA-1: RAM in which every address has a name, an automatic one at least."""
        return key >> 16 in (0x7E, 0x7F) or key >> 16 == 0

    @staticmethod
    def ram_value(key):
        """The value a RAM symbol is defined with: 16-bit for low RAM, 24-bit above $7E:2000 and for
        save RAM."""
        return key & 0xFFFF if 0x7E0000 <= key < 0x7E2000 else key

    def _ram_index(self):
        self.auto_ram = set()         # RAM addresses written with an automatic name (gen.py)
        self.ram_by_scope = {}        # scope -> sorted [(start, end, RamSym)]
        self.ram_syms = []            # accepted symbols, for ram.inc
        seen_names = {}
        seen_addr = {}
        self.local_syms = []          # (RamSym, private scope name, [range specs]) for in=
        for r in self.db.ram:
            args = r.args or {}
            if "in" in args:
                # in=<routine name|address|range>[,...]: visible only in that code; a private scope per line
                if r.scope is not None and not r.scope.startswith("@in:"):
                    self.problem("error", "RAM symbol %s: scope= and in= together (in= is a scope of its own)" % r.name,
                                 r.file, r.line)
                    continue
                specs = [s for s in args["in"].split(",") if s]
                if not specs:
                    self.problem("error", "RAM symbol %s: in= needs a routine name, address or range" % r.name,
                                 r.file, r.line)
                    continue
                r.scope = "@in:%s:%d" % (r.name, len(self.local_syms))
                self.local_syms.append((r, r.scope, specs))
            key = self.ram_key(r.addr)
            if key is None:
                self.problem("error", "RAM symbol %s: %s is not a RAM address" % (r.name, fa(r.addr)), r.file, r.line)
                continue
            if r.size < 1:
                self.problem("error", "RAM symbol %s: size must be at least 1" % r.name, r.file, r.line)
                continue
            if r.name in seen_names:
                o = seen_names[r.name]
                if o.addr == key and o.size == r.size and o.scope == r.scope:
                    continue          # same definition repeated in another module: fine
                self.problem("error", "RAM name %s is already used for %s" % (r.name, fa(o.addr)), r.file, r.line)
                continue
            # scope=a,b: one symbol visible in several scopes
            scopes = r.scope.split(",") if r.scope is not None and not r.scope.startswith("@in:") else [r.scope]
            if not all(s is None or IDENT_RE.match(s) or s.startswith("@in:") for s in scopes):
                self.problem("error", "RAM symbol %s: want scope=name[,name...]" % r.name, r.file, r.line)
                continue
            dup = None
            for sc in scopes:
                d0 = seen_addr.get((key, sc))
                if d0 is not None and d0.size == r.size:
                    dup = d0
            if dup is not None:
                self.problem("error", "RAM %s already named %s (this line says %s)" % (fa(key), dup.name, r.name),
                             r.file, r.line)
                continue
            of = (r.args or {}).get("of")
            if of is not None and of not in self.db.structs:
                self.problem("error", "RAM symbol %s: of=%s is not a struct" % (r.name, of), r.file, r.line)
            r.addr = key
            seen_names[r.name] = r
            self.ram_syms.append(r)
            for sc in scopes:
                seen_addr.setdefault((key, sc), r)
                self.ram_by_scope.setdefault(sc, []).append((key, key + r.size, r))
        for lst in self.ram_by_scope.values():
            lst.sort(key=lambda t: (t[0], -t[1]))
        self._ram_starts = {s: [t[0] for t in lst] for s, lst in self.ram_by_scope.items()}
        self.ram_syms.sort(key=lambda r: (r.addr, -r.size, r.name))

    def auto_ram_name(self, key):
        """Automatic symbol for a RAM address nobody named yet; recorded for ram.inc."""
        self.auto_ram.add(key)
        return "ram_%06X" % key

    def ram_lookup(self, key, scope):
        """-> (RamSym, offset inside it) for the innermost symbol containing `key`, or None.
        `scope`: None, a scope name, or a tuple of scope names searched in order (innermost first);
        the unscoped symbols are searched last."""
        if scope is None:
            order = (None,)
        elif isinstance(scope, tuple):
            order = scope + (None,)
        else:
            order = (scope, None)
        for sc in order:
            lst = self.ram_by_scope.get(sc)
            if not lst:
                continue
            i = bisect.bisect_right(self._ram_starts[sc], key) - 1
            n = 0
            while i >= 0 and n < 16:
                s, e, sym = lst[i]
                if s <= key < e:
                    return sym, key - s
                i -= 1
                n += 1
        return None

    def _override_labels(self):
        """Automatic names used in operand overrides (`.loword(sub_C25775)`) ask for a label there."""
        self.override_labels = {}
        self.override_sites = {}                     # offset -> where the lines are that name it
        for a, (text, file, line) in self.db.operands.items():
            for m in AUTO_TOKEN_RE.finditer(text):
                if m.group(1) == "ram":
                    continue
                o = to_off(int(m.group(2), 16))
                if o is not None and o < self.n and self.region_of(o) is not None and self.kind[o] != 2:
                    self.override_labels.setdefault(o, m.group(1))
                    site = to_off(a)
                    if site is not None and site < self.n:
                        self.override_sites.setdefault(o, []).append(site)

    # ------------------------------------------------------------------ references
    def ptr_bank(self, args, off):
        """The bank of the 16-bit pointers of a data line. Without `bank=` that of the program; for the vectors of an SA-1 cartridge
        bank $00, which shows them at another address."""
        if "bank" in args:
            return int(args["bank"], 16)
        return 0 if M.mode == "sa1" and M.header + 0x20 <= off < M.header + 0x40 else self.run_bank(off)

    def run_bank(self, off):
        r = self.region_of(off)
        return (off + r.delta) >> 16

    def mem_address(self, ins):
        """plain_address(), and on an SA-1 cartridge with the address that a cell has for both processors: I-RAM at $003000, BW-RAM
        at $400000. None too where the code runs on both and means two cells."""
        a, assumed = self.plain_address(ins)
        if a is None or M.mode != "sa1" or a & 0x400000 or a & 0xFFFF >= 0x8000:
            return a, assumed
        low = a & 0xFFFF
        if low < 0x2000:
            who = self.ctx["cpu"].get(ins.off, cpu.MAIN)
            if who == cpu.MAIN or who == cpu.BOTH and low >= IRAM_SIZE:
                return a, assumed
            return (IRAM + low if who == cpu.SA1 and low < IRAM_SIZE else None), assumed
        if low >= 0x6000:
            w = self.ctx["WIN"].get(ins.off)
            return (cpu.window(w[1], low) if w is not None and w[0] == "const" else None), assumed
        return a, assumed

    def seen_address(self, ins):
        """The address of an operand that means two cells, work RAM and I-RAM, in code that both processors run; else None."""
        a, _assumed = self.plain_address(ins)
        return a if a is not None and self.ctx["cpu"].get(ins.off) == cpu.BOTH and not a & 0x400000 and a & 0xFFFF < IRAM_SIZE else None

    def plain_address(self, ins):
        """Full 24-bit address a memory operand refers to, or None when it cannot be told.
        Returns (address, assumed): `assumed` is True when no DB context was declared and the
        operand was taken to be bank-0 I/O or low RAM."""
        mode = OPS[ins.op][1]
        P = ins.val
        if mode in LONG_MODES:
            return P, False
        if mode in ("ai", "ail"):
            return P, False                                  # pointer location is always in bank 0
        if mode == "axi":
            return (self.run_bank(ins.off) << 16) | P, False  # table in the program bank
        if mode in ABS_MODES:
            if ins.op in (0x20, 0x4C, 0xF4):
                return None, False
            db = self.ctx["DB"].get(ins.off)
            if db is not None:
                return ((db[1] << 16) | P, False) if db[0] == "const" else (None, False)
            if P < 0x2000 or 0x2100 <= P < 0x4400:
                return P, True
            return None, False
        if mode in DP_MODES:
            d = self.ctx["D"].get(ins.off)
            if d is not None and d[0] == "const":
                return (d[1] + P) & 0xFFFF, False
        return None, False

    def _add_ref(self, target, site, kind):
        self.refs.setdefault(target, []).append((site, kind))

    def is_displacement(self, ins):
        """The index register holds the address inside the bank, and the operand is a displacement: `lda $0000,x`
        up to $000F, and up to $00FF where the same register is used with one of those just before or behind.
        Not so with a long operand: that is how tables at the start of a bank are read."""
        mode = OPS[ins.op][1]
        if mode not in ("ax", "ay", "alx") or ins.x or (ins.val & 0xFFFF) >= 0x100:
            return False
        return (ins.val & 0xFFFF) < 0x10 or mode != "alx" and ins.off in self._far_displacements()

    def _far_displacements(self):
        if self._displaced is None:
            out = set()
            runs = {"X": [], "Y": []}

            def end(reg):
                if any(self.insn[o].val & 0xFFFF < 0x10 for o in runs[reg]):
                    out.update(runs[reg])
                runs[reg] = []
            nxt = None
            for off in self.insn_offs:
                ins = self.insn[off]
                mn, mode = OPS[ins.op]
                if off != nxt or mn in ("JSR", "JSL", "RTS", "RTL", "RTI", "JMP", "JML", "BRA", "BRL", "MVN", "MVP", "PLP", "SEP"):
                    end("X")
                    end("Y")
                nxt = off + ins.ln
                if mode in ("ax", "ay") and not ins.x and (ins.val & 0xFFFF) < 0x100:
                    runs["Y" if mode == "ay" else "X"].append(off)
                if mn in ("LDX", "TAX", "TYX", "PLX", "TSX"):
                    end("X")
                elif mn in ("LDY", "TAY", "TXY", "PLY"):
                    end("Y")
            end("X")
            end("Y")
            self._displaced = out
        return self._displaced
    def negative_index(self, ins, addr, t):
        """True for `lda $FFC8,x` with the data bank at $00-$3F or $80-$BF and a 16-bit index: the sum
        runs over into the next bank, whose low half is the same RAM, so the operand is X - $38 and
        no address. A table that really stands there (below the header) needs its line in data.txt."""
        return (OPS[ins.op][1] in ("ax", "ay") and not ins.x and (addr & 0xFFFF) >= 0xFF00
                and (addr >> 16) & 0x7F < 0x40 and t is not None
                and ((addr & 0xFFFF) >= 0xFFB0 or not any(to_off(d.start) == t for d in self.db.data)))

    def _find_refs(self):
        img = self.img
        n = self.n
        self.calls = set()
        self.neg_index = []       # instructions whose operand is a negative displacement
        self.jumps = []           # (site, target, unconditional)
        self._displaced = None
        tables = {to_off(tb.start) for tb in self.db.tables}
        for off in self.insn_offs:
            ins = self.insn[off]
            op = ins.op
            mode = OPS[op][1]
            if mode == "imp" or mode == "acc" or mode == "im" or mode == "ix" or mode == "i8":
                continue
            reg = self.region_of(off)
            pc = off + reg.delta
            t = None
            if mode == "r":
                v = ins.val
                t = to_off((pc & 0xFF0000) | ((pc + 2 + (v - 256 if v > 127 else v)) & 0xFFFF))
                kind = "jump" if op == 0x80 else "branch"
            elif mode == "rl":
                v = ins.val
                t = to_off((pc & 0xFF0000) | ((pc + 3 + (v - 65536 if v > 32767 else v)) & 0xFFFF))
                kind = "jump" if op == 0x82 else "data"
            elif op == 0x20 or op == 0x4C:
                t = to_off((pc & 0xFF0000) | ins.val)
                kind = "call" if op == 0x20 else "jump"
            elif op == 0x22 or op == 0x5C:
                t = to_off(ins.val)
                kind = "call" if op == 0x22 else "jump"
            else:
                addr, _assumed = self.mem_address(ins)
                if addr is not None:
                    t = to_off(addr)
                    kind = "data"
                    if t is not None and mode == "axi" and not ins.x and ins.val < 0x10 and t not in tables:
                        t = None            # `jmp ($0000,x)`: X holds the whole address of an entry; no table is known at the start of the bank
                    elif t is not None and t < M.size and self.is_displacement(ins):
                        # `lda $0000,x` / `lda f:$C20000,x`: X holds the whole address inside the
                        # bank; the operand is the bank start, not a reference to what is there
                        t = None
                    elif t is not None and mode in ("ax", "ay") and canon(off) not in self.db.operands and (self.record_place(ins, mode)[0] or "x")[0] == "field":
                        t = None            # `lda a:Record::field,x`: a context says that X holds the address of a record
                    elif self.negative_index(ins, addr, t):
                        self.neg_index.append(off)
                        t = None
            if t is None or t >= n or self.region_of(t) is None:
                continue
            if t >= M.size and off < M.size and (kind == "data" or self.kind[t] != 1):
                continue      # ROM code touching RAM that a RAM-resident program also occupies: plain RAM
            ins.tgt = t
            self._add_ref(t, off, kind)
            if kind == "call":
                self.calls.add(t)
            elif kind == "jump":
                self.jumps.append((off, t, True))
            elif kind == "branch":
                self.jumps.append((off, t, False))
        # jump tables found by the tracer; tables that share a tail are merged into one run
        self.table_targets = set()
        self.table_places = set()                    # targets that are no routines (`codetable ... entry`)
        self.table_starts = set()
        merged = []
        for tb in sorted(self.db.tables, key=lambda t: (to_off(t.start) or 0, -t.end)):
            o = to_off(tb.start)
            if o is None or (tb.end - tb.start) % tb.size:
                self.problem("error", "bad jump table %s" % fa(tb.start))
                continue
            e = o + (tb.end - tb.start)
            if any(self.kind[i] for i in range(o, e)):
                self.problem("error", "jump table %s overlaps code" % fa(tb.start))
                continue
            if merged and o < merged[-1][1]:
                m = merged[-1]
                if (o - m[0]) % tb.size or (tb.size, tb.bank, tb.minus1) != (m[2].size, m[2].bank, m[2].minus1):
                    self.problem("error", "jump table %s overlaps the one at %s out of step" % (fa(tb.start), fa(m[2].start)))
                    continue
                m[1] = max(m[1], e)
                m[3] = m[3] or tb.call
                self.table_starts.add(o)
                continue
            merged.append([o, e, tb, tb.call])
            self.table_starts.add(o)
        named = {o for (s0, e0, size, *_more) in self.db.ptrfields if size == 2 and to_off(s0) is not None
                 for o in range(to_off(s0), to_off(s0) + e0 - s0, size)} if merged else ()
        for (o, e, tb, call) in merged:
            ents = []
            for i in range(o, e, tb.size):
                w = img[i] | (img[i + 1] << 8)
                bank = tb.bank if tb.size == 2 else img[i + 2]
                # a zero word is an empty entry, not a pointer to the routine at bank offset 0, unless a `ptrfield` line says so; so is $FFFF
                empty = w == 0xFFFF or w == 0 and i not in named
                t = to_off((bank << 16) | (w + tb.minus1) & 0xFFFF) if not empty else None
                if t is not None and (t >= n or self.region_of(t) is None):
                    t = None
                ents.append(t)
                if t is not None:
                    self._add_ref(t, i, "table")
                    if self.kind[t] == 1:
                        (self.table_targets if tb.func else self.table_places).add(t)
                        if call:
                            self.calls.add(t)
            tb.entries = ents
            tb.end = tb.start + (e - o)
            self.table_at[o] = tb
        # immediates that hold the low word of a code address (tracer)
        for ip in self.db.immptrs:
            s, t = to_off(ip.site), to_off(ip.target)
            if s is None or t is None or s not in self.insn:
                self.problem("error", "bad immptr %s" % fa(ip.site))
                continue
            ins = self.insn[s]
            if OPS[ins.op][1] not in ("im", "ix") or ins.ln != 3 or self.value(t) is None \
                    or views.word("", self.value(t), ins.val, ip.minus1) is None:
                self.problem("error", "immptr %s does not match the instruction" % fa(ip.site))
                continue
            self.immptr[s] = t
            if getattr(ip, "slot", None) is not None:
                self.immptr_slot[s] = ip.slot
            self._add_ref(t, s, "ptr")
            if self.kind[t] == 1:
                (self.table_targets if ip.func else self.table_places).add(t)

    # ------------------------------------------------------------------ typed data and assets
    ELEM = {"bytes": 1, "words": 2, "longs": 3, "ptr16": 2, "ptr24": 3, "text": 1, "asset": 1, "fill": 1}

    def _data_defs(self):
        kind = self.kind
        self.datadefs = []            # accepted DataDef, with .off / .offend / .entries set as attributes in args
        self.data_at = {}             # start off -> DataDef
        taken = []                    # (off, end) of accepted ranges and tracer tables
        for o, tb in self.table_at.items():
            taken.append((o, o + (tb.end - tb.start)))
        def clash(o, e):
            for (a, b) in taken:
                if o < b and a < e:
                    return True
            return False
        for d in self.db.data:
            o = to_off(d.start)
            if o is None or o >= self.n:
                self.problem("error", "data %s: not in the ROM or an overlay" % fa(d.start), d.file, d.line)
                continue
            e = o + (d.end - d.start)
            reg = self.region_of(o)
            if reg is None or e > reg.offend:
                self.problem("error", "data %s-%s crosses a source-file boundary" % (fa(d.start), fa(d.end)), d.file, d.line)
                continue
            if any(kind[i] for i in range(o, e)):
                self.problem("error", "data %s-%s overlaps traced code" % (fa(d.start), fa(d.end)), d.file, d.line)
                continue
            if d.type in ("ptr16", "ptr24"):
                # a pointer table typed by hand replaces the jump tables the tracer found inside it
                for to in [t for t in self.table_at if o <= t < e]:
                    tb = self.table_at[to]
                    if to + (tb.end - tb.start) <= e:
                        taken.remove((to, to + (tb.end - tb.start)))
                        del self.table_at[to]
            if clash(o, e):
                self.problem("error", "data %s-%s overlaps another data definition or a jump table" % (
                    fa(d.start), fa(d.end)), d.file, d.line)
                continue
            if d.type == "struct":
                st = self.db.structs.get(d.args.get("of", ""))
                if st is None or st.size < 1:
                    self.problem("error", "data %s: struct needs of=<StructName>" % fa(d.start), d.file, d.line)
                    continue
                size = st.size
            else:
                size = self.ELEM[d.type]
            if (e - o) % size:
                self.problem("error", "data %s-%s: length is not a multiple of %d" % (fa(d.start), fa(d.end), size),
                             d.file, d.line)
                continue
            ents = None
            if d.type in ("ptr16", "ptr24"):
                try:
                    bank = self.ptr_bank(d.args, o)
                except ValueError:
                    self.problem("error", "data %s: bad bank" % fa(d.start), d.file, d.line)
                    continue
                code = d.args.get("to") == "code"
                ents = []
                for i in range(o, e, size):
                    v = int.from_bytes(self.img[i:i + size], "little")
                    t = to_off(v if size == 3 else (bank << 16) | v)
                    if t is not None and (t >= self.n or self.region_of(t) is None):
                        t = None
                    ents.append(t)
                    if t is not None:
                        self._add_ref(t, i, "table" if code else "data")
                        if code and kind[t] == 1:
                            self.table_targets.add(t)
            d.args["_off"], d.args["_end"], d.args["_size"], d.args["_ents"] = o, e, size, ents
            taken.append((o, e))
            self.datadefs.append(d)
            self.data_at[o] = d
        self.assets = []
        for a in self.db.assets:
            o = to_off(a.start)
            if o is None or o >= M.size:
                self.problem("error", "asset %s: %s" % (fa(a.start), "not a ROM address" if o is None else
                             "lies in a packed program (`overlay`); its packing plug-in brings edits in"), a.file, a.line)
                continue
            e = o + (a.end - a.start)
            reg = self.region_of(o)
            if reg is None or e > reg.offend:
                self.problem("error", "asset %s-%s crosses a source-file boundary of db/modules.txt; ignored" % (
                    fa(a.start), fa(a.end)), a.file, a.line)
                continue
            if any(kind[i] for i in range(o, e)):
                self.problem("error", "asset %s-%s overlaps traced code; ignored" % (fa(a.start), fa(a.end)), a.file, a.line)
                continue
            if clash(o, e):
                self.problem("error", "asset %s-%s overlaps another asset, data definition or jump table; ignored" % (
                    fa(a.start), fa(a.end)), a.file, a.line)
                continue
            taken.append((o, e))
            self.assets.append((o, e, a))
        self.assets.sort(key=lambda t: t[0])
        # pointer fields (data.auto.txt): inside untyped data or codec ranges, not in code/typed data
        profile = gameprofile.current()
        # typed ranges and codec ranges: a reference into the middle is written as start+offset
        self._ranges = sorted([(d.args["_off"], d.args["_end"]) for d in self.datadefs] +
                              [(o, e) for (o, e, _a) in self.assets])
        self._range_starts = [t[0] for t in self._ranges]
        self.ptr_fields = {}          # off -> (size, target off, address the value names)
        self.field_ends = {}          # off of one that names the end of its target -> the length: its value is that address plus this
        self.packed = {}              # off -> form of one among them that does not hold the address itself (packed.Form)
        covered = {}                  # byte -> start of the field that holds it
        typed = sorted((d.args["_off"], d.args["_end"]) for d in self.datadefs)      # no two overlap
        typed_at = [o for o, _e in typed]
        ends = self.db.ptr_ends
        for (s0, e0, size, bank, file, line, lin) in self.db.ptrfields + services.other_banks(self):
            o0 = to_off(s0)
            if o0 is None or o0 >= self.n or (e0 - s0) % size:
                self.problem("error", "pointer field %s: bad range" % fa(s0), file, line)
                continue
            reg = self.region_of(o0)
            odd, nowhere = 0, []
            for (a, e, nfile, nline) in self.db.notptrs:
                if a < e0 and s0 < e:
                    self.problem("error", "pointer field %s-%s lies in the range of `notptr %s-%s` (%s:%d): run tools/dis/reloc.py, and if it "
                                 "stays, a `ptrfield` line or a codec says that it is a pointer" % (
                                     fa(s0), fa(e0), fa(a), fa(e), os.path.basename(nfile), nline), file, line)
            for o in range(o0, o0 + (e0 - s0), size):
                if reg is None or o + size > reg.offend or any(kind[i] for i in range(o, o + size)) or \
                        (typed and typed_at[0] <= o < typed[bisect.bisect_right(typed_at, o) - 1][1]) or o in self.table_at:
                    continue
                if any(covered.get(i, o) != o for i in range(o, o + size)):
                    odd += 1                        # out of step with a table that was read before
                    continue
                im = self.img
                v = im[o] | (im[o + 1] << 8) | ((im[o + 2] << 16) if size == 3 else 0)
                if size == 2 and v == 0xFFFF and profile.ffff_is_end:
                    continue                        # end marker / "none" ([pointers] ffff_is_end)
                a24 = v if size == 3 else (((bank if bank is not None else self.run_bank(o)) << 16) | v)
                if lin is not None:
                    a24 = packed.address(v, lin)
                length = 0
                if a24 is not None and canon(o) in ends:    # it names the end of the thing that stands in front of the address
                    last = a24 - 1 if a24 & 0xFFFF else a24 | 0xFFFF if size == 2 else a24 - 1
                    base = None if to_off(last) is None or to_off(last) >= self.n else self.thing_before(to_off(last) + 1)
                    if base is not None:
                        length = to_off(last) + 1 - base
                        a24 = last + 1 - length
                    else:
                        self.problem("warning", "pointer field %s: `end`, but nothing ends at %s; taken for a pointer to it" % (fa(canon(o)), fa(a24)), file, line)
                t = None if a24 is None else to_off(a24)
                if t is None and size == 3 and profile.bank_without_base and lin is None:
                    t = to_off(M.with_base(a24))    # a bank byte without the $C0 bits (the code ORs them in)
                if t is None or t >= self.n or self.region_of(t) is None:
                    if lin is not None:
                        nowhere.append(o)
                    continue
                if self.ptr_fields.get(o) == (size, t, a24) and self.packed.get(o) == lin:
                    continue                        # the same said by a second line
                self.ptr_fields[o] = (size, t, a24)
                self.packed.pop(o, None)
                self.field_ends.pop(o, None)
                if length:
                    self.field_ends[o] = length
                if lin is not None:
                    self.packed[o] = lin
                for i in range(o, o + size):
                    covered[i] = o
                self._add_ref(t, o, "data")
            if nowhere:
                self.problem("warning", "pointer fields %s-%s, %s: %d of them, the first at %s, name nothing in the ROM and "
                             "stay numbers" % (fa(s0), fa(e0), packed.describe(lin), len(nowhere), fa(canon(nowhere[0]))), file, line)
            if odd:
                self.problem("warning", "pointer fields %s-%s: %d of them begin inside a field of another line; left "
                             "out" % (fa(s0), fa(e0), odd), file, line)
        self.ptr_field_offs = sorted(self.ptr_fields)

    # ------------------------------------------------------------------ routines
    def falls_into(self, off):
        """True when execution can reach `off` from the instruction before it, or from the COP or BRK whose
        parameters end there (`cop` and `brk` lines)."""
        if off in self.resumed:
            return True
        p = self.prev_insn(off)
        return p is not None and p.op not in TERMINATORS

    def is_call(self, jump):
        """The JMP (a) or JML [a] stands behind a PEA or PER, or LDX # : PHX, that pushes the address of the instruction after
        it, less 1: a call through a pointer, which comes back there."""
        push = self.prev_insn(jump.off)
        if push is None:
            return False
        back = jump.off + jump.ln - 1
        if push.op == 0x62:
            return push.off + 3 + (push.val - 0x10000 if push.val > 0x7FFF else push.val) == back
        if push.op in (0xDA, 0x5A, 0x48):
            load = self.prev_insn(push.off)
            if load is None or load.ln != 3 or load.op != {0xDA: 0xA2, 0x5A: 0xA0, 0x48: 0xA9}[push.op]:
                return False
            push = load
        elif push.op != 0xF4:
            return False
        return push.val == self.value(jump.off) + jump.ln - 1 & 0xFFFF

    def _find_routines(self):
        kind = self.kind
        forced_not = set()
        R = set(t for t in self.calls if kind[t] == 1)
        R |= self.table_targets
        for (a, m, x, tier, func, *_rest) in self.db.seeds:
            o = to_off(a)
            if func and o is not None and o < self.n and kind[o] == 1:
                R.add(o)
        for a, lb in self.db.labels.items():
            o = to_off(a)
            if o is None or o >= self.n:
                continue
            if lb.kind == "routine":
                if kind[o] == 1:
                    R.add(o)
            elif lb.kind in ("entry", "local"):
                forced_not.add(o)
        # every block of code that nothing falls into and nothing references starts a routine; what goes on behind the
        # parameters of a COP or BRK is no such block, nor is what a call through a pointer returns to
        self.resumed = {to_off(a) + 2 + size for a, (size, _bank, _code) in self.db.copargs.items() if size is not None and to_off(a) is not None}
        self.resumed.update(off + self.insn[off].ln for off in self.insn_offs if self.insn[off].op in (0x6C, 0xDC) and self.is_call(self.insn[off]))
        prev = None
        for off in self.insn_offs:
            ins = self.insn[off]
            fall = prev is not None and prev.off + prev.ln == off and prev.op not in TERMINATORS
            if not fall and off not in self.refs and off not in self.resumed:
                R.add(off)
            prev = ins
        for o, pfx in self.override_labels.items():
            if pfx == "sub" and kind[o] == 1:
                R.add(o)
        R -= forced_not
        # tail calls: an unconditional jump into another routine's extent, to a place nothing falls into
        bounds = set(R) | set(self._reg_offs)
        while True:
            bs = sorted(bounds)
            add = set()
            for (site, t, uncond) in self.jumps:
                if not uncond or t in R or t in forced_not or kind[t] != 1:
                    continue
                if bisect.bisect_right(bs, site) != bisect.bisect_right(bs, t) and not self.falls_into(t):
                    add.add(t)
            if not add:
                break
            R |= add
            bounds |= add
        self.routines = sorted(R)

    def _local_scopes(self):
        """RAM symbols with in=<routine name|address|range>: their private scope is put in front of
        the scopes of every instruction in that code (a routine = its start to the next routine)."""
        names = {lb.name: a for a, lb in self.db.labels.items() if lb.name}
        accepted = set(id(r) for r in self.ram_syms)
        tab = self.ctx["scope"]
        offs = self.insn_offs
        for (r, scope, specs) in self.local_syms:
            if id(r) not in accepted:
                continue
            for spec in specs:
                try:
                    if spec in names:
                        o = to_off(names[spec])
                        e = None
                    elif "-" in spec or "+" in spec:
                        s, e = c816.parse_range(spec)
                        o = to_off(s)
                        e = None if o is None else o + (e - s)
                    else:
                        o = to_off(c816.parse_addr(spec))
                        e = None
                except ValueError:
                    o = None
                if o is None or o >= self.n or self.region_of(o) is None:
                    self.problem("error", "RAM symbol %s: in=%s is not a routine name, address or range in the code" % (
                        r.name, spec), r.file, r.line)
                    continue
                if e is None:
                    if o not in self.routines:
                        self.problem("error", "RAM symbol %s: in=%s is not the start of a routine (use a range)" % (
                            r.name, spec), r.file, r.line)
                        continue
                    e = self.routine_end(o)
                lo, hi = bisect.bisect_left(offs, o), bisect.bisect_left(offs, e)
                if lo == hi:
                    self.problem("error", "RAM symbol %s: in=%s holds no instruction" % (r.name, spec), r.file, r.line)
                for i in range(lo, hi):
                    cur = tab.get(offs[i], ())
                    tab[offs[i]] = (scope,) + tuple(x for x in cur if x != scope)

    def routine_of(self, off):
        """Start offset of the routine whose extent contains `off` (None before the first one in a file)."""
        i = bisect.bisect_right(self.routines, off) - 1
        if i < 0:
            return None
        r = self.routines[i]
        reg = self.region_of(off)
        return r if reg is not None and r >= reg.off else None

    def routine_end(self, start):
        """End (exclusive) of the code that belongs to the routine at `start`: the next routine
        start, or the end of the file."""
        i = bisect.bisect_right(self.routines, start)
        reg = self.region_of(start)
        end = reg.offend
        if i < len(self.routines) and self.routines[i] < end:
            end = self.routines[i]
        # trailing data is not part of the routine, except jump tables that follow it directly
        e = end
        while e > start + 1 and self.kind[e - 1] == 0:
            e -= 1
        while e < end and e in self.table_at:
            tb = self.table_at[e]
            e = min(end, e + (tb.end - tb.start))
        return e

    # ------------------------------------------------------------------ labels
    def thing_before(self, off):
        """The start of what ends at `off`: a codec range, a typed range, a jump table or an instruction, else the last byte. None when
        `off` lies inside one of them, so that a pointer to it names a place in it."""
        for start, end in [self._ranges[i] for i in (bisect.bisect_left(self._range_starts, off) - 1,) if i >= 0] + [
                (o, o + tb.end - tb.start) for o, tb in self.table_at.items() if o < off]:
            if off < end:
                return None
            if off == end:
                return start
        if self.kind[off - 1] in (1, 2):
            start = self.insn_start(off - 1)
            return start if start + self.insn[start].ln == off else None
        return off - 1

    def field_text(self, off):
        """The pointer field at `off` as text: (label expression, its value, the address the field names), or None."""
        _size, t, a24 = self.ptr_fields[off]
        rt = self.ref_text(t, off)
        length = self.field_ends.get(off)
        if rt is None or length is None:
            return rt and (*rt, a24)
        lab = self.labels[t]                    # a thing has its label at its start
        return "%s+%d" % (lab.text, self.end_length(t, length)), self.value(t) + length, a24 + length

    def end_length(self, _start, length):
        """The length of the thing at an offset, for a pointer to its end; a --mod build puts its own function here."""
        return length

    def anchor(self, off):
        """Labels sit on instruction starts and jump-table entries: -> (label offset, delta)."""
        k = self.kind[off]
        if k == 2:
            s = self.insn_start(off)
            return s, off - s
        rs = getattr(self, "_range_starts", None)
        if rs and k == 0:
            i = bisect.bisect_right(rs, off) - 1
            if i >= 0:
                s, e = self._ranges[i]
                if s < off < e and canon(off) not in self.db.labels:
                    # the nearest label of the database inside the range (a codec's interior label,
                    # db/assets/labels/) is the anchor: `Menu_WidgetLists_75D1+1`, not
                    # `Menu_Layouts+232`, so a reference follows an edit that moves that label
                    il = getattr(self, "_db_label_offs", None)
                    if il is None:
                        il = sorted(o for o in (to_off(a) for a in self.db.labels)
                                    if o is not None and o < self.n)
                        self._db_label_offs = il
                    j = bisect.bisect_right(il, off) - 1
                    if j >= 0 and s < il[j] < off:
                        return il[j], off - il[j]
                    return s, off - s
        return off, 0

    def _assign_labels(self):
        kind = self.kind
        dbl = {}
        for a, lb in self.db.labels.items():
            o = to_off(a)
            if o is None or o >= self.n or self.region_of(o) is None:
                self.problem("error", "label at %s: address is not in the ROM or an overlay" % fa(a), lb.file, lb.line)
                continue
            if kind[o] == 2:
                self.problem("error", "label at %s is inside an instruction" % fa(a), lb.file, lb.line)
                continue
            dbl[o] = lb
        want = {}                   # off -> kind
        rset = set(self.routines)
        for t, lst in self.refs.items():
            o, _d = self.anchor(t)
            if o in want:
                continue
            if kind[o] == 1:
                want[o] = "routine" if o in rset else "local"
            else:
                want[o] = "table" if o in self.table_starts else "data"
        for o in rset:
            want[o] = "routine"
        within = services.inside(self)
        for o in self.table_starts:
            if o not in within:
                want.setdefault(o, "table")
        for o, pfx in self.override_labels.items():
            if o not in want or want[o] == "local":
                # named from an operand expression: must be visible from anywhere
                want[o] = ("routine" if o in rset else "entry") if kind[o] == 1 else "data"
        for (o, e, a) in self.assets:
            want.setdefault(o, "data")
        for o, lb in dbl.items():
            if o in within and o not in want:
                self.problem("warning", "label %s (%s): it is a parameter of %s and nothing refers to it, so the source does not have it" % (
                    lb.name, fa(canon(o)), within[o]), lb.file, lb.line)
                continue
            want[o] = lb.kind
        # which labels can be cheap locals: every reference must come from the same scope,
        # a scope being the code between two consecutive global labels of one file
        glob = set(o for o, k in want.items() if k != "local")
        local = [o for o, k in want.items() if k == "local"]
        regstarts = self._reg_offs
        while True:
            bs = sorted(glob | set(regstarts))
            promote = []
            for o in local:
                if o in glob:
                    continue
                sc = bisect.bisect_right(bs, o)
                if any(bisect.bisect_right(bs, site) != sc for site in self.override_sites.get(o, ())):
                    promote.append(o)                # `label local`, and an operand line elsewhere names it
                    continue
                for t in (o, o + 1, o + 2, o + 3):
                    hit = False
                    for (site, _k) in self.refs.get(t, ()):
                        if self.anchor(t)[0] == o and bisect.bisect_right(bs, site) != sc:
                            hit = True
                            break
                    if hit:
                        promote.append(o)
                        break
            if not promote:
                break
            glob.update(promote)
        self.scope_bounds = sorted(glob | set(regstarts))
        # names
        labs = {}
        used = {}
        for name in hardware.BY_NAME:
            used[name] = None
        for r in self.ram_syms:
            used[r.name] = None
        for name in self.db.consts:
            used.setdefault(name, None)
        for name in self.db.structs:
            used.setdefault(name, None)
        for fs in self.db.forms.values():
            used.setdefault(fs[0].name, None)        # a macro
        cheap_used = {}
        self.cheap_names = cheap_used        # (scope, name) -> offset of a cheap local
        asset_names = {o: a for (o, e, a) in self.assets if a.args.get("label")}
        for o in sorted(want):
            k = want[o]
            lb = dbl.get(o)
            lab = Lab()
            lab.off = o
            lab.kind = k
            lab.exported = False
            lab.cheap = (k == "local" and o not in glob)
            if k == "local" and not lab.cheap:
                lab.kind = "entry"
                if lb is not None and lb.kind == "local" and lb.name:
                    self.problem("warning", "label %s (%s) is referenced from outside its scope and cannot be a cheap "
                                 "local; give it kind 'entry' and a global name" % (lb.name, fa(lb.addr)), lb.file, lb.line)
                    lb = None
            name = lb.name if lb is not None else None
            if name is None and o in asset_names and not lab.cheap:
                lb = asset_names[o]                      # label=Name of a codec manifest line
                name = lb.args["label"]
                if not IDENT_RE.match(name):
                    self.problem("error", "asset label %r is not an identifier" % name, lb.file, lb.line)
                    name = None
            if name is not None:
                m = AUTO_RE.match(name)
                if m:
                    self.problem("warning", "label %s at %s looks like an automatic name" % (name, fa(canon(o))),
                                 lb.file, lb.line)
                if lab.cheap:
                    sc = bisect.bisect_right(self.scope_bounds, o)
                    if (sc, name) in cheap_used:
                        self.problem("error", "local label %s is used twice in the same routine (%s and %s)" % (
                            name, fa(canon(cheap_used[(sc, name)])), fa(canon(o))), lb.file, lb.line)
                        name = None
                    else:
                        cheap_used[(sc, name)] = o
                elif name in used:
                    self.problem("error", "name %s at %s is already used%s" % (
                        name, fa(canon(o)), " at %s" % fa(canon(used[name])) if used[name] is not None else ""),
                        lb.file, lb.line)
                    name = None
                else:
                    used[name] = o
            lab.auto = name is None
            lab.name = name if name is not None else "%s_%06X" % (PREFIX[lab.kind], canon(o))
            labs[o] = lab
        self.labels = labs
        self.label_by_name = {l.name: l for l in labs.values() if not l.cheap}
        # exports: global labels referenced from another file
        for t, lst in self.refs.items():
            o, _d = self.anchor(t)
            lab = labs.get(o)
            if lab is None or lab.cheap or lab.exported:
                continue
            reg = self.region_of(o)
            for (site, _k) in lst:
                if not (reg.off <= site < reg.offend):
                    lab.exported = True
                    break

        # labels named in operand overrides (by name or automatic name) from another file
        for a, (text, _f, _l) in self.db.operands.items():
            site = to_off(a)
            if site is None or site >= self.n or self.region_of(site) is None:
                continue
            sreg = self.region_of(site)
            for tok in WORD_RE.findall(text):
                lab = self.label_by_name.get(tok)
                if lab is None:
                    m = AUTO_RE.match(tok)
                    if m and m.group(1) != "ram":
                        o = to_off(int(m.group(2), 16))
                        lab = labs.get(o) if o is not None else None
                if lab is None or lab.cheap or lab.exported:
                    continue
                if not (sreg.off <= lab.off < sreg.offend):
                    lab.exported = True

    def param_target(self, off):
        """What the pointer at this offset of the parameters of a call names, by a pointer field, a jump table or a typed table:
        (size, target, 24-bit address, 1 when it is the byte before the target, its packed.Form or None), or None."""
        f = self.ptr_fields.get(off)
        if f is not None:
            return f[0], f[1], f[2], 0, self.packed.get(off)
        tab = getattr(self, "_table_entries", None)
        if tab is None:
            tab = self._table_entries = {}
            for o, tb in self.table_at.items():
                for i, t in enumerate(tb.entries):
                    tab[o + i * tb.size] = (tb.size, t, tb.bank, tb.minus1)
            for d in self.datadefs:
                if d.args["_ents"] is not None:
                    bank = self.ptr_bank(d.args, d.args["_off"])
                    for i, t in enumerate(d.args["_ents"]):
                        tab[d.args["_off"] + i * d.args["_size"]] = (d.args["_size"], t, bank, 0)
        e = tab.get(off)
        if e is None or e[1] is None:
            return None
        v = int.from_bytes(self.img[off:off + e[0]], "little")
        return e[0], e[1], v if e[0] == 3 else e[2] << 16 | v, e[3], None

    def scope_of(self, off):
        return bisect.bisect_right(self.scope_bounds, off)

    # ------------------------------------------------------------------ frame locals
    def frame_spans(self, specs):
        """frames.txt code specs -> ([(start off, end off)], [bad spec]). An address is the routine that
        starts there (to the next routine start); a range is taken as written."""
        spans, bad = [], []
        for spec in specs:
            try:
                if "-" in spec or "+" in spec:
                    s, e = c816.parse_range(spec)
                    o = to_off(s)
                    e = None if o is None else o + (e - s)
                else:
                    o, e = to_off(c816.parse_addr(spec)), None
            except ValueError:
                o = None
            if o is None or o >= self.n or self.region_of(o) is None:
                bad.append((spec, "not an address or range in the code"))
                continue
            if e is None:
                if o not in self.routines:
                    bad.append((spec, "not the start of a routine (use a range)"))
                    continue
                e = self.routine_end(o)
            spans.append((o, e))
        return spans, bad

    def _frames(self):
        """frames.txt: names of stack-frame offsets. Every direct-page operand under a D=frame context
        inside a line's code whose value falls in offset..offset+size-1 is written `@name[+k]`; the name is
        defined as a cheap-local constant at the start of each cheap-local scope that uses it.
            self.frame_ref[insn off] = (FrameName, k)
            self.frame_defs[scope] = {name: (value, FrameName)}
            self.frame_uses[id(FrameName)] = number of operands
        A stack line (offset `s+N` / `s-N`) names a stack position counted from S at routine entry; its
        operands are the stack-relative ones (`$nn,s`, `($nn,s),y`) of the code whose cell, with S as
        tracked from the routine's entry (self.sdepth), lies in the position range. The constant is the
        operand for the cell's first byte, so it is defined per scope from the depth there.
            self.frame_val[insn off] = value of the constant the operand uses"""
        self.frame_ref = {}
        self.frame_defs = {}
        self.frame_uses = {}
        self.frame_val = {}
        self.sdepth = self._stack_depths()
        offs = self.insn_offs
        dctx = self.ctx["D"]
        claimed = {}                           # (insn off) -> FrameName, for overlaps
        spans_of = []
        for f in self.db.frames:
            spans, bad = self.frame_spans(f.specs)
            for (spec, why) in bad:
                self.problem("error", "frame name %s: %s is %s" % (f.name, spec, why), f.file, f.line)
            if bad:
                continue
            if f.module is not None:
                home = self.db.module_at(canon(spans[0][0]))
                if home is not None and home != f.module:
                    self.problem("warning", "frame name %s at %s belongs to module %s (move the line to "
                                 "db/modules/%s/)" % (f.name, fa(canon(spans[0][0])), home, home), f.file, f.line)
            if not re.match(r"^[a-z][A-Za-z0-9]*$", f.name):
                self.problem("warning", "frame name %s: want lowerCamelCase (written without the @)" % f.name,
                             f.file, f.line)
            spans_of.append((f, spans))
        # overlaps: two lines whose code and bytes intersect
        by_code = []
        for (f, spans) in spans_of:
            for (o, e) in spans:
                by_code.append((o, e, f))
        by_code.sort(key=lambda x: x[0])
        for i, (o, e, f) in enumerate(by_code):
            for (o2, e2, f2) in by_code[i + 1:]:
                if o2 >= e:
                    break
                if f2 is f:
                    continue
                if f2.name == f.name and (f2.off, f2.stack) != (f.off, f.stack):
                    self.problem("error", "frame name %s is given to $%02X and to $%02X (line %d) in %s-%s: one name "
                                 "per routine" % (f2.name, f2.off, f.off, f.line, fa(canon(max(o, o2))),
                                                  fa(canon(min(e, e2)))), f2.file, f2.line)
                    continue
                if f2.stack != f.stack or f2.off >= f.off + f.size or f.off >= f2.off + f2.size:
                    continue
                self.problem("error", "frame name %s overlaps %s (line %d) in %s-%s: give the two meanings "
                             "ranges that do not intersect" % (f2.name, f.name, f.line, fa(canon(max(o, o2))),
                                                                fa(canon(min(e, e2)))), f2.file, f2.line)
        bad_names = set()
        for (f, spans) in spans_of:
            for (o, e) in spans:
                for sc in range(self.scope_of(o), self.scope_of(e - 1) + 1):
                    if (sc, f.name) in self.cheap_names and id(f) not in bad_names:
                        bad_names.add(id(f))
                        self.problem("error", "frame name %s collides with the local label @%s at %s" % (
                            f.name, f.name, fa(canon(self.cheap_names[(sc, f.name)]))), f.file, f.line)
        for (f, spans) in spans_of:
            if id(f) in bad_names:
                continue
            if f.stack:
                self._stack_frame_name(f, spans, claimed)
                continue
            nframe = 0
            mixed = set()
            used = 0
            for (o, e) in spans:
                ks = set()
                lo, hi = bisect.bisect_left(offs, o), bisect.bisect_left(offs, e)
                for i in range(lo, hi):
                    io = offs[i]
                    d = dctx.get(io)
                    if d is None or d[0] != "frame":
                        continue
                    nframe += 1
                    ins = self.insn[io]
                    if OPS[ins.op][1] not in DP_MODES or not f.off <= ins.val < f.off + f.size:
                        continue
                    if io in claimed:
                        continue                   # reported as an overlap
                    claimed[io] = f
                    ks.add(d[1])
                    self.frame_ref[io] = (f, ins.val - f.off)
                    self.frame_val[io] = f.off
                    used += 1
                if len(ks) > 1:
                    mixed |= ks
            self.frame_uses[id(f)] = used
            if nframe == 0:
                self.problem("error", "frame name %s: its code holds no instruction with a D=frame context" % f.name,
                             f.file, f.line)
            elif used == 0:
                self.problem("warning", "frame name %s ($%02X) names no operand" % (f.name, f.off), f.file, f.line)
            if mixed:
                self.problem("error", "frame name %s: operands of one routine or range run on different frames (%s): "
                             "split the range" % (f.name, ", ".join("D=frame%+d" % k for k in sorted(mixed))), f.file, f.line)
        # definitions per cheap-local scope; collisions with each other and with local labels
        for io, (f, k) in sorted(self.frame_ref.items()):
            sc = self.scope_of(io)
            defs = self.frame_defs.setdefault(sc, {})
            old = defs.get(f.name)
            v = self.frame_val[io]
            if old is not None:
                if (old[1].off, old[1].stack) != (f.off, f.stack):
                    del self.frame_ref[io]             # reported above (one name per routine)
                elif old[0] != v:
                    self.problem("error", "frame name %s: the cell is reached at two stack depths in one cheap-local "
                                 "scope ($%02X,s, and $%02X,s at %s): one constant per scope; give the uses at the "
                                 "second depth a range and a name of their own" % (
                                     f.name, old[0], v, fa(canon(io))), f.file, f.line)
                    del self.frame_ref[io]
                continue
            if (sc, f.name) in self.cheap_names:      # reported above
                del self.frame_ref[io]
                continue
            defs[f.name] = (v, f)

    def _stack_depths(self):
        """{insn off: k} for every stack-relative instruction ($nn,s / ($nn,s),y) whose S is known: S = S at
        the entry of its routine + k, tracked along the flow from the routine start by regs.RegContexts
        (pushes, pulls, TSC/TCS with known adjustments; calls keep S). An instruction reached with two
        depths, after an unknown TCS/TXS, or not reached from its routine's start is left out."""
        from snesdis.model import regs
        sites = [o for o in self.insn_offs if OPS[self.insn[o].op][1] in ("sr", "sry")]
        if not sites:
            return {}
        rc = regs.RegContexts(self)
        rc._graph()
        rc.summary = {}
        by_routine = collections.defaultdict(list)
        for o in sites:
            r = self.routine_of(o)
            if r is not None:
                by_routine[r].append(o)
        out = {}
        for r, lst in by_routine.items():
            seen = collections.defaultdict(set)
            for (o, _sw), st in rc._fix(r).items():
                seen[o].add(st.s)
            for o in lst:
                ss = seen.get(o)
                if ss and len(ss) == 1 and None not in ss:
                    out[o] = next(iter(ss))
        return out

    def _stack_frame_name(self, f, spans, claimed):
        """frames.txt line with a stack position (f.stack): name the stack-relative operands of its code
        whose cell lies in f.off .. f.off+size-1 (positions from S at routine entry)."""
        offs = self.insn_offs
        nsr = used = 0
        unknown = []
        for (o, e) in spans:
            lo, hi = bisect.bisect_left(offs, o), bisect.bisect_left(offs, e)
            for i in range(lo, hi):
                io = offs[i]
                ins = self.insn[io]
                if OPS[ins.op][1] not in ("sr", "sry"):
                    continue
                nsr += 1
                k = self.sdepth.get(io)
                if k is None:
                    unknown.append(io)
                    continue
                pos = k + ins.val
                if not f.off <= pos < f.off + f.size or io in claimed:
                    continue
                claimed[io] = f
                self.frame_ref[io] = (f, pos - f.off)
                self.frame_val[io] = ins.val - (pos - f.off)
                used += 1
        self.frame_uses[id(f)] = used
        if nsr == 0:
            self.problem("error", "frame name %s: its code holds no stack-relative instruction" % f.name, f.file, f.line)
        elif used == 0:
            self.problem("warning", "frame name %s (stack position %+d) names no operand%s" % (
                f.name, f.off, " (S unknown at %s)" % " ".join(fa(canon(u)) for u in unknown[:4]) if unknown else ""),
                f.file, f.line)

    def override_refs(self):
        """{label offset: [instruction offsets]} of the labels named in operand overrides
        (operands.txt / operands.auto.txt: `.loword(Name)`, `^Name`), which prog.refs does not hold."""
        if getattr(self, "_override_refs", None) is None:
            out = {}
            for a, (text, _f, _l) in self.db.operands.items():
                site = to_off(a)
                if site is None or site >= self.n:
                    continue
                for tok in WORD_RE.findall(text):
                    lab = self.label_by_name.get(tok)
                    if lab is None:
                        m = AUTO_RE.match(tok)
                        if not m or m.group(1) == "ram":
                            continue
                        o = to_off(int(m.group(2), 16))
                    else:
                        o = lab.off
                    if o is not None:
                        out.setdefault(o, []).append(site)
            self._override_refs = out
        return self._override_refs

    # ------------------------------------------------------------------ symbols
    def _symbols(self):
        self.struct_fields = {}
        for st in self.db.structs.values():
            for (o, z, name) in st.all_fields():
                self.struct_fields["%s::%s" % (st.name, name)] = o
        self._ram_name = {r.name: self.ram_value(r.addr) for r in self.ram_syms}

    def lookup(self, name):
        """Value of a global symbol as the assembler will see it, or None."""
        lab = self.label_by_name.get(name)
        if lab is not None:
            return self.value(lab.off)
        v = self._ram_name.get(name)
        if v is not None:
            return v
        m = AUTO_RE.match(name)
        if m and m.group(1) == "ram":
            key = self.ram_key(int(m.group(2), 16))
            if key is not None and self.is_work_ram(key) and self.ram_lookup(key, None) is None:
                self.auto_ram.add(key)
                return self.ram_value(key)
        if name in hardware.BY_NAME:
            return hardware.BY_NAME[name]
        c = self.db.consts.get(name)
        if c is not None:
            return c.value
        v = self.struct_fields.get(name)
        if v is not None:
            return v
        if name.startswith(".sizeof("):
            st = self.db.structs.get(name[8:-1])
            return st.size if st else None
        return None

    def ref_text(self, target, site):
        """Expression for a reference from `site` to image offset `target`: (text, value) or None."""
        o, d = self.anchor(target)
        lab = self.labels.get(o)
        if lab is None:
            return None
        if lab.cheap and self.scope_of(site) != self.scope_of(o):
            return None
        text = lab.text if d == 0 else "%s+%d" % (lab.text, d)
        return text, self.value(o) + d

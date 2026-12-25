"""Loader for the plain-text database under db/ (see docs/database.md).

The loader never raises on bad content: a line it cannot use is skipped and recorded in
`DB.problems`, so a typo in one module cannot break the build. `tools/lint.py`
prints the problems.
"""
import bisect
import glob
import os
import re

from snesdis import profile as gameprofile
from snesdis.c816 import SOFT_INTERRUPTS, TRAPS, parse_addr, parse_end, parse_num, parse_range, fa, to_off
from snesdis.model import packed, services
from snesdis.model.services import Service

ROOT = gameprofile.current().root
DBDIR = gameprofile.current().db_dir            # <NAME>_DB in the environment: try changes on a copy

LABEL_KINDS = ("routine", "entry", "local", "data", "table")
DATA_TYPES = ("bytes", "words", "longs", "ptr16", "ptr24", "struct", "text", "asset", "fill")
COMMENT_TAGS = ("head", "pre", "eol")

IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
# hand-written files of a module directory, in load order
MODULE_FILES = ("trace.txt", "labels.txt", "comments.txt", "data.txt", "operands.txt", "context.txt",
                "ram.txt", "structs.txt", "consts.txt", "frames.txt")


class Problem:
    __slots__ = ("sev", "file", "line", "msg")

    def __init__(self, sev, file, line, msg):
        self.sev, self.file, self.line, self.msg = sev, file, line, msg

    def __str__(self):
        loc = os.path.relpath(self.file, ROOT).replace("\\", "/") if self.file else "db"
        if self.line:
            loc += ":%d" % self.line
        return "%s: %s: %s" % (loc, self.sev, self.msg)


class Region:
    """One line of db/modules.txt: a contiguous range assembled into one source file."""
    __slots__ = ("start", "end", "module", "path", "run", "image", "line", "off", "offend", "delta", "segment",
                 "fixed")

    def __repr__(self):
        return "Region(%s-%s %s %s run=%02X)" % (fa(self.start), fa(self.end), self.module, self.path, self.run)


class Label:
    # codec: None, or the codec whose db/assets/labels/<codec>/labels.txt gave the label (module None)
    __slots__ = ("addr", "kind", "name", "module", "file", "line", "codec")


class DataDef:
    __slots__ = ("start", "end", "type", "args", "module", "file", "line")


# names ca65 takes as registers / address-size prefixes: never usable as a bare symbol
CA65_RESERVED = frozenset(("a", "x", "y", "s"))     # register names ca65 will not take as symbols (tested with ca65 2.18)


class Context:
    __slots__ = ("start", "end", "regs", "module", "file", "line", "auto")


class RamSym:
    __slots__ = ("addr", "size", "name", "args", "scope", "module", "file", "line")


class Struct:
    # fields: [(offset, size, name)] always visible; views: {view: [(offset, size, name)]} fields that are
    # used only where a context selects the view (X=Struct:view), for unions (docs/database.md, "Structs")
    # include: Struct whose fields name the offsets this one does not (same layout from offset 0)
    # field_of: {field name: Struct} fields that hold records of another struct (`of=Struct` on the field line)
    __slots__ = ("name", "size", "fields", "views", "module", "file", "line", "include", "field_of")

    def all_fields(self):
        """Every field, plain and of every view: [(offset, size, name)]."""
        out = list(self.fields)
        for v in sorted(self.views):
            out += self.views[v]
        return out


class FrameName:
    """A name for a stack-frame offset (frames.txt): specs = [address or range token], off, size, name,
    note (the text after `#`, copied into the source). stack: False for a direct-page offset under
    D=frame (off = the operand as written), True for a stack-relative cell (`s-3`: off = the position
    counted from S at routine entry, the operand `$nn,s` at an instruction where S = entry + k is
    position k + nn)."""
    __slots__ = ("specs", "off", "size", "name", "note", "module", "file", "line", "stack")


class Const:
    __slots__ = ("name", "value", "group", "module", "file", "line")


class Asset:
    __slots__ = ("start", "end", "path", "args", "codec", "file", "line")


class CodeRange:
    __slots__ = ("start", "end", "m", "x", "tier", "module")


class Table:
    __slots__ = ("start", "end", "site", "sites", "call", "module", "bank", "m", "x", "entries", "minus1", "size", "func")


class ImmPtr:
    """An immediate operand that is the low word of a code address (found by the tracer)."""
    __slots__ = ("site", "target", "module", "slot", "minus1", "func", "regs", "cpu")


class Kept:
    """What the line says about an address that the program keeps: cpu, the processor that goes there."""
    __slots__ = ("func", "regs", "cpu")

    def __init__(self, cpu=None):
        self.func, self.regs, self.cpu = True, {}, cpu

    def text(self):
        """What the tracer notes behind an address that goes this way."""
        return ("" if self.func else " entry") + "".join(" %s=$%0*X" % (k, 4 if k == "D" else 2, v) for k, v in sorted(self.regs.items())) + (
            " cpu=" + self.cpu if self.cpu else "")


class ImmArg(Kept):
    """An `immarg` line: a routine that puts a register into a slot for code addresses."""
    __slots__ = ("routine", "reg", "slot", "m", "x", "bank", "minus1")


def _lines(path, keep_hash=False):
    """Yield (lineno, text) for non-blank, non-comment lines. A '#' starts a comment at the
    start of a line or after whitespace (unless keep_hash, where only whole-line comments count)."""
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            raw = f.read().splitlines()
    except OSError:
        return
    for n, line in enumerate(raw, 1):
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        if not keep_hash:
            i = s.find(" #")
            j = s.find("\t#")
            cut = min(k for k in (i, j, len(s)) if k >= 0)
            s = s[:cut].rstrip()
            if not s:
                continue
        yield n, s


def _kv(tokens):
    """Split tokens into (positional, {key: value})."""
    pos, kv = [], {}
    for t in tokens:
        if "=" in t and not t.startswith("="):
            k, v = t.split("=", 1)
            kv[k] = v
        else:
            pos.append(t)
    return pos, kv


def _kv_note(tokens):
    """_kv for a line whose `note=` field runs to the end of the line: tokens from the one that
    starts with `note=` on are the note's words (kv["note"]), never fields (`note=named in= by`)."""
    for i, t in enumerate(tokens):
        if t.startswith("note="):
            pos, kv = _kv(tokens[:i])
            kv["note"] = " ".join([t[5:]] + list(tokens[i + 1:])).strip()
            return pos, kv
    return _kv(tokens)


def parse_mx(tok):
    """m8 / m16 / x8 / x16 -> ('m', 1) ..."""
    t = tok.lower()
    if t in ("m8", "a8"):
        return "m", 1
    if t in ("m16", "a16"):
        return "m", 0
    if t in ("x8", "i8"):
        return "x", 1
    if t in ("x16", "i16"):
        return "x", 0
    return None


class DB:
    def __init__(self, dbdir=DBDIR, load_code=True):
        self.dir = dbdir
        self.problems = []
        self.regions = []
        self.overlays = []          # (ram_start, codec, rom_addr)
        self.overlay_copies = {}    # rom_addr -> [addresses of more copies of the packed bytes]
        self.seeds = []             # (addr, m, x, tier, as_func, module, file, line, order)
        self.extra = {}             # module -> [(path, modules.txt path, line)]
        self.nobranch = set()
        self.noexit = set()
        self.mxforce = {}           # run address -> (m or None, x or None): `setmx` lines
        self.preserve = set()
        self.returns = {}           # run address of a routine -> (m, x) at its return: `returns` lines
        self.skipcall = set()
        self.tablelen = {}          # site addr -> count
        self.notcode = []           # (start, end)
        self.anybank = []           # (start, end): code that runs in more than one bank
        self.services = {}          # (opcode of COP or BRK, its second byte or None for any) -> [Service]: `cop` and `brk` lines
        self.service_lines = {}     # (such a key, condition) -> (file, line)
        self.forms = {}             # (opcode of COP or BRK, its second byte) -> [services.Form]: db/services.txt
        self.copargs = {}           # address of a COP or BRK -> (parameter bytes, None when it does not come back behind them;
                                    # program bank; [(address, size, bank of a word)] of the code addresses among them): code.txt
        self.param_ranges = []      # [(start, end)] of the parameter bytes behind them
        self.immslots = []          # (start, end, operand, m, x, minus1): stores of code addresses
        self.ptr_ends = set()       # addresses of pointers that name the end of what stands in front of their target (`end`)
        self.ptrfield_seeds = []    # (addr, size, bank, file, line, base bank of a packed pointer (model/packed.py) or None) from `ptrfield`
        self.notptrs = []           # (start, end, file, line): no table of pointers is guessed there
        self.fillers = []           # (start, end, file, line): unused space, whatever its bytes look like
        self.units = []             # (start, end, file, line): ranges that move only as one piece
        self.aligns = []            # (start, end, n, file, line): ranges that move only by multiples of n
        self.ptrargs = []           # (routine, register, bank spec, file, line): data pointers passed in a register
        self.ptrimms = []           # (site, bank, minus1, file, line): immediates that are addresses, by hand
        self.wramptr_seeds = []     # (RAM address, size, bank, stride, count, file, line): pointer cells in
                                    # WRAM by hand (tools/emu/wramptr.py decl; not used by the build)
        self.wramstack_seeds = []   # (first RAM address, last RAM address, (banks), file, line): stack memory
        self.hooks = []             # (RAM cell, m, x, minus1): 24-bit cells that hold the address of code
        self.immargs = []           # [ImmArg]
        self.codetables = []        # (start, end, bank, m, x, minus1, (site, ...), file, line, bytes of an entry, targets are routines?): tables of code addresses by hand
        self.inlinetables = {}      # routine -> (m, x, site of its jump or None): it jumps through a table of words behind each call
        self.ijumps = []            # (site, slot or None, [targets], file, line): indirect jump targets
        self.entries = []           # (addr, {"D": v, "DB": v}, file, line): asserted entry states
        self.copfields = []         # pointer fields among those parameters
        self.code = []
        self.tables = []
        self.immptrs = []
        self.labels = {}
        self.comments = {}          # addr -> {tag: [lines]}
        self.data = []
        self.operands = {}          # addr -> (expr, file, line)
        self.contexts = []
        self.seed_cpu = {}          # address of a seed -> "sa1" or "main"
        self.cell_cpu = {}          # cell of a `hook` line -> the same
        self.immslot_cpu = {}       # (range, operand) of an `immslot` line -> the same
        self.windows = {}           # "sa1" or "main" -> block of BW-RAM at $6000 where the flow does not tell it (cpu.txt)
        self.ram = []
        self.structs = {}
        self.consts = {}
        self.frames = []            # FrameName: frame-relative direct-page names (frames.txt)
        self.assets = []
        self.asset_cmds = []        # (codec, command, file, line)
        self._load_modules()
        self._load_services(os.path.join(dbdir, "services.txt"))
        self._load_trace_file(os.path.join(dbdir, "seeds.txt"), None)
        self._load_cpu(os.path.join(dbdir, "cpu.txt"))
        loaders = {"trace.txt": self._load_trace_file, "labels.txt": self._load_labels,
                   "comments.txt": self._load_comments, "data.txt": self._load_data,
                   "operands.txt": self._load_operands, "context.txt": self._load_context,
                   "ram.txt": self._load_ram, "structs.txt": self._load_structs,
                   "consts.txt": self._load_consts, "frames.txt": self._load_frames}
        assert set(loaders) == set(MODULE_FILES)
        for mod in self.module_names():
            d = os.path.join(dbdir, "modules", mod)
            self._load_trace_file(os.path.join(d, "trace.txt"), mod)
            self._load_trace_file(os.path.join(d, "seeds.auto.txt"), mod)
            if load_code:
                self._load_code(os.path.join(d, "code.txt"), mod)
                # generated by tools/dis/reloc.py; lower priority than the hand-written files
                self._load_context(os.path.join(d, "context.auto.txt"), mod, auto=True)
            for name in MODULE_FILES[1:]:
                loaders[name](os.path.join(d, name), mod)
            for (xpath, mpath, mline) in self.extra.get(mod, ()):
                if not os.path.isfile(xpath):
                    self.problem("warning", mpath, mline, "extra file %s does not exist" % os.path.relpath(
                        xpath, self.dir).replace("\\", "/"))
                    continue
                loaders[os.path.basename(xpath)](xpath, mod)
        services.merge(self)
        for mod in self.extra:
            if mod not in self.module_names():
                self.problem("error", self.extra[mod][0][1], self.extra[mod][0][2], "extra: no module %r" % mod)
        # database-wide symbol files (shared by every module)
        # generated pointer fields (tools/dis/reloc.py): words/longs inside data -- also inside codec
        # ranges -- that the generator writes as label references
        self.ptrfields = []         # (start, end, size 2|3, bank or None, file, line, packed.Form or None)
        if load_code:
            for mod in self.module_names():
                path = os.path.join(dbdir, "modules", mod, "data.auto.txt")
                for n, s in _lines(path):
                    t = s.split()
                    nxt = t[1] if len(t) > 1 and t[1].startswith("+") else None
                    rg = self._range(t[0], path, n, nxt)
                    if rg is None:
                        continue
                    pos, kv = _kv(t[2:] if nxt else t[1:])
                    ends = pos[1:] == ["end"] and pos.pop() == "end"
                    try:
                        form = packed.options(kv)
                        if pos not in (["ptr16"], ["ptr24"]) or form is not None and (pos == ["ptr16"] or "bank" in kv):
                            raise ValueError
                    except ValueError:
                        self.problem("error", path, n, "want: <range> ptr16|ptr24 [end] [bank=BB], or ptr24 [end] [lin=BB|base=BB [org=$8000]] [flags=MASK]")
                        continue
                    if ends:
                        self.ptr_ends.update(range(rg[0], rg[1], int(pos[0][3:]) // 8))
                    self.ptrfields.append((rg[0], rg[1], 2 if pos[0] == "ptr16" else 3, int(kv["bank"], 16) if "bank" in kv else None, path, n, form))
        self.ptrfields = self.copfields + self.ptrfields
        # generated operand expressions (tools/dis/reloc.py): used where no hand-written override is
        self.operands_auto = set()
        if load_code:
            for mod in self.module_names():
                path = os.path.join(dbdir, "modules", mod, "operands.auto.txt")
                for n, s in _lines(path):
                    t = s.split(None, 1)
                    if len(t) != 2:
                        continue
                    a = self._addr(t[0], path, n)
                    if a is not None and a not in self.operands:
                        self.operands[a] = (t[1].split("  #")[0].strip(), path, n)
                        self.operands_auto.add(a)
        g = os.path.join(dbdir, "global")
        self._load_ram(os.path.join(g, "ram.txt"), None)
        self._load_structs(os.path.join(g, "structs.txt"), None)
        self._load_consts(os.path.join(g, "consts.txt"), None)
        for f in (f for fs in self.forms.values() for f in fs[:1] if f.name in self.consts):
            c = self.consts[f.name]
            if c.value != f.n:
                self.problem("error", c.file, c.line, "constant %s: services.txt:%d gives this name to number $%02X" % (f.name, f.line, f.n))
        for st in self.structs.values():         # resolve include=Struct
            if isinstance(st.include, str):
                inc = self.structs.get(st.include)
                if inc is None or inc is st:
                    self.problem("error", st.file, st.line, "struct %s: include=%s is not another struct" % (st.name, st.include))
                st.include = inc
            for fname, (oname, fline) in list(st.field_of.items()):
                inner = self.structs.get(oname)
                if inner is None or inner is st:
                    self.problem("error", st.file, fline, "struct %s: field %s of=%s is not another struct" % (
                        st.name, fname, oname))
                    del st.field_of[fname]
                else:
                    st.field_of[fname] = inner
        for path in sorted(glob.glob(os.path.join(dbdir, "assets", "*.txt"))):
            self._load_assets(path)
        self._load_codec_labels()
        self.code.sort(key=lambda c: c.start)
        self.tables.sort(key=lambda t: t.start)
        self.data.sort(key=lambda d: d.start)
        self._region_starts = [r.start for r in self.regions]

    # ------------------------------------------------------------------ helpers
    def problem(self, sev, file, line, msg):
        self.problems.append(Problem(sev, file, line, msg))

    def module_names(self):
        seen = []
        for r in self.regions:
            if r.module not in seen:
                seen.append(r.module)
        extra = []
        md = os.path.join(self.dir, "modules")
        if os.path.isdir(md):
            for n in sorted(os.listdir(md)):
                if n not in seen and os.path.isdir(os.path.join(md, n)):
                    extra.append(n)
        return seen + extra

    def region_at(self, addr):
        i = bisect.bisect_right(self._region_starts, addr) - 1
        if i >= 0 and self.regions[i].start <= addr < self.regions[i].end:
            return self.regions[i]
        return None

    def module_at(self, addr):
        r = self.region_at(addr)
        return r.module if r else None

    def _addr(self, tok, file, line):
        try:
            return parse_addr(tok)
        except ValueError:
            self.problem("error", file, line, "bad address %r (want BB:AAAA; RAM is 7E:AAAA)" % tok)
            return None

    def _range(self, tok, file, line, nxt=None):
        try:
            s, e = parse_range(tok, nxt)
        except ValueError:
            self.problem("error", file, line, "bad range %r" % tok)
            return None
        if e <= s:
            self.problem("error", file, line, "empty or reversed range %r" % tok)
            return None
        return s, e

    # ------------------------------------------------------------------ files
    def _load_modules(self):
        path = os.path.join(self.dir, "modules.txt")
        for n, s in _lines(path):
            t = s.split()
            if t[0] == "extra":
                # extra <module> <file under db/> ...: more database files of that module
                if len(t) < 3 or not IDENT_RE.match(t[1]):
                    self.problem("error", path, n, "want: extra <module> <file under db/> ...")
                    continue
                for rel in t[2:]:
                    if os.path.basename(rel) not in MODULE_FILES or ".." in rel.replace("\\", "/").split("/"):
                        self.problem("error", path, n, "extra file %r: the file name must be one of %s" % (
                            rel, ", ".join(sorted(MODULE_FILES))))
                        continue
                    self.extra.setdefault(t[1], []).append((os.path.join(self.dir, rel), path, n))
                continue
            if len(t) < 3:
                self.problem("error", path, n, "want: <range> <module> <file> [run=BB]")
                continue
            rg = self._range(t[0], path, n)
            if rg is None:
                continue
            pos, kv = _kv(t[1:])
            fixed = "fixed" in pos
            pos = [x for x in pos if x != "fixed"]
            if len(pos) != 2 or not IDENT_RE.match(pos[0]):
                self.problem("error", path, n, "want: <range> <module> <file> [run=BB] [fixed]")
                continue
            r = Region()
            r.start, r.end = rg
            r.module, r.path = pos
            r.line = n
            r.fixed = fixed
            r.image = kv.get("image", "rom")
            try:
                r.run = int(kv["run"], 16) if "run" in kv else (r.start >> 16)
            except ValueError:
                self.problem("error", path, n, "bad run bank %r" % kv["run"])
                continue
            if (r.start >> 16) != ((r.end - 1) >> 16):
                self.problem("error", path, n, "range crosses a bank")
                continue
            self.regions.append(r)
        self.regions.sort(key=lambda r: r.start)
        for a, b in zip(self.regions, self.regions[1:]):
            if b.start < a.end:
                self.problem("error", path, b.line, "range overlaps the one on line %d" % a.line)

    def _load_trace_file(self, path, mod):
        for n, s in _lines(path):
            t = s.split()
            cmd = t[0].lower()
            cpu = next((w[4:] for w in t if w.startswith("cpu=")), None)
            if cpu is not None and cmd in ("seed", "hook", "immslot"):
                t = [w for w in t if not w.startswith("cpu=")]
                if cpu not in ("sa1", "main"):
                    self.problem("error", path, n, "want: cpu=sa1 or cpu=main")
                    continue
            if cmd == "seed" and len(t) >= 2:
                a = self._addr(t[1], path, n)
                if a is None:
                    continue
                m, x, tier, func = 1, 1, 1, True
                ok = True
                seq = 0
                for tok in t[2:]:
                    mx = parse_mx(tok)
                    if tok.startswith("n=") and tok[2:].isdigit():
                        seq = int(tok[2:])
                        continue
                    if mx:
                        if mx[0] == "m":
                            m = mx[1]
                        else:
                            x = mx[1]
                    elif re.match(r"^t[0-9]$", tok.lower()):
                        tier = int(tok[1])
                    elif tok.lower() == "entry":
                        func = False
                    else:
                        self.problem("error", path, n, "unknown seed field %r" % tok)
                        ok = False
                if ok:
                    self.seeds.append((a, m, x, tier, func, mod, path, n, seq))
                    if cpu:
                        self.seed_cpu[a] = cpu
            elif cmd == "preserve" and len(t) == 2:
                a = self._addr(t[1], path, n)
                if a is not None:
                    self.preserve.add(a)
            elif cmd == "returns" and len(t) == 4:
                # returns <routine> m16 x16: its caller goes on with these widths, whatever the paths say
                a = self._addr(t[1], path, n)
                mx = dict(filter(None, map(parse_mx, t[2:])))
                if len(mx) != 2:
                    self.problem("error", path, n, "want: returns <routine> m8|m16 x8|x16")
                elif a is not None:
                    self.returns[a] = (mx["m"], mx["x"])
            elif cmd in ("nobranch", "noexit") and len(t) == 2:
                a = self._addr(t[1], path, n)
                if a is not None:
                    (self.nobranch if cmd == "nobranch" else self.noexit).add(a)
            elif cmd == "setmx" and len(t) >= 3:
                # setmx <run addr> m8|m16 [x8|x16]: the tracer decodes the instruction at <addr> with this
                # state, whatever path reaches it (a width the propagation gets wrong, e.g. after a
                # fall-through that cannot happen)
                a = self._addr(t[1], path, n)
                mx = [parse_mx(tok) for tok in t[2:]]
                if a is None or None in mx or len(set(k for k, _v in mx)) != len(mx):
                    self.problem("error", path, n, "want: setmx <addr> m8|m16 [x8|x16]")
                    continue
                d = dict(mx)
                self.mxforce[a] = (d.get("m"), d.get("x"))
            elif cmd == "skipcall" and len(t) == 2:
                a = self._addr(t[1], path, n)
                if a is not None:
                    self.skipcall.add(a)
            elif cmd in SOFT_INTERRUPTS:
                # cop|brk <n>|any <parameter bytes> [code16=..] [code24=..] [ptr16=..] [ptr24=..] [list=MASK] [table=KIND]
                # [when8=V|when16=V] [end]: COP #n (BRK #n) is a
                # service of the game with parameters behind it; the lists hold the offsets of addresses among them.
                # list=: words come first, up to and with the first one that has no bit of the mask.
                # table=: behind the parameter bytes comes an address for each number from the first byte to the second.
                # when8=, when16=: only where the first byte (word) is V; a line without it is for all the others
                pos, kv = _kv(t[1:])
                try:
                    sig, size = (None if v == "any" else parse_num(v) for v in pos[:2])
                    key = SOFT_INTERRUPTS[cmd], sig
                    lists = {k: [int(v) for v in kv.get(k, "").split(",") if v] for k in ("code16", "code24", "ptr16", "ptr24")}
                    mask = parse_num(kv.pop("list", "0"))
                    table = kv.pop("table", None)
                    when = []
                    for k in [k for k in kv if k.startswith("when")]:
                        m_ = re.match(r"^when(8|16)(?:@(\d+))?$", k)
                        when.append((int(m_[1]) // 8, parse_num(kv.pop(k)), int(m_[2] or 0)) if m_ else (0, 0, 0))
                    partial = "partial" in pos
                    pos = [w for w in pos if w != "partial"]
                    ok = pos[2:] in ([], ["end"]) and not set(kv) - set(lists) and table in (None, *lists) and len(when) <= 1 and size is not None and size >= (
                        2 if table else 0) and all(n_ and 0 <= v < 1 << 8 * n_ and (o_ or size >= n_) for n_, v, o_ in when) and 0 <= mask <= 0xFFFF and (sig is None or 0 <= sig <= 0xFF) and size is not None and 0 <= size <= 0xFF and all(
                        0 <= at <= size - (3 if "24" in k else 2) for k, v in lists.items() for at in v)
                except ValueError:
                    ok = False
                when = when[0] if ok and when else None
                if not ok or key[0] in TRAPS or any(s.when == when for s in self.services.get(key, ())):
                    self.problem("error", path, n, "want, once for each number and condition, and not for a [trace] trap: cop|brk <n>|any <parameter bytes> "
                                                   "[code16=<offsets>] [code24=..] [ptr16=..] [ptr24=..] [list=<mask>] [table=code16|code24|ptr16|ptr24] "
                                                   "[when8=<first byte>|when16=<first word>] [end] [partial]")
                    continue
                self.services.setdefault(key, []).append(Service(
                    size, [(at, 2) for at in lists["code16"]] + [(at, 3) for at in lists["code24"]],
                    [(at, 2) for at in lists["ptr16"]] + [(at, 3) for at in lists["ptr24"]], "end" not in pos, mask, when, table, partial=partial))
                self.service_lines[key, when] = path, n
            elif cmd == "anybank" and len(t) >= 2:
                # anybank <range>: this code runs in more than one bank that shows it
                rg = self._range(t[1], path, n, t[2] if len(t) > 2 else None)
                if rg is not None:
                    self.anybank.append(rg)
            elif cmd == "ptrfield" and len(t) >= 3:
                # ptrfield <addr> ptr16|ptr24 [end] [bank=BB|lin=BB|base=BB [org=$8000]] [flags=MASK] [stride=N count=K]: pointer words inside data
                # (also inside codec ranges), proved from the code that reads them; tools/dis/reloc.py
                # copies them into data.auto.txt
                a = self._addr(t[1], path, n)
                pos, kv = _kv(t[2:])
                ends = pos[1:] == ["end"] and pos.pop() == "end"
                try:
                    stride = parse_num(kv.get("stride", "0"))
                    count = parse_num(kv.get("count", "1"))
                    bank, form = int(kv["bank"], 16) if "bank" in kv else None, packed.options(kv)
                    if form is not None and (pos != ["ptr24"] or "bank" in kv or "bankat" in kv):
                        raise ValueError
                    if "bankat" in kv:
                        # bankat=+N / -N: the bank is the byte at field + N (an entry's own bank byte);
                        # tools/dis/reloc.py reads it from the ROM when it writes data.auto.txt
                        bank = ("at", int(kv["bankat"].replace("$", ""), 0) if kv["bankat"][-1:].isdigit() else None)
                        if bank[1] is None or "bank" in kv:
                            raise ValueError
                except ValueError:
                    a = None
                if a is None or pos not in (["ptr16"], ["ptr24"]):
                    self.problem("error", path, n, "want: ptrfield <addr> ptr16|ptr24 [end] [bank=BB|bankat=+N] [stride=N count=K], or ptr24 [end] [lin=BB|base=BB [org=$8000]] [flags=$800000] [stride=N count=K]")
                    continue
                size = 2 if pos[0] == "ptr16" else 3
                for i in range(count):
                    if ends:
                        self.ptr_ends.add(a + i * (stride or size))
                    self.ptrfield_seeds.append((a + i * (stride or size), size, bank, path, n, form))
            elif cmd in ("unit", "filler", "notptr") and (len(t) == 1 or len(t) > 2 + (len(t) > 2 and t[2].startswith("+"))):
                self.problem("error", path, n, "want: %s <range>" % cmd)
            elif cmd == "unit":
                # unit <range>: data addressed as its start + a computed offset (a tile pool): it must
                # stay in one piece -- the generator never inserts anything inside it
                rg = self._range(t[1], path, n, *t[2:])
                if rg is not None:
                    # across a bank edge: the two ends of the banks lie side by side in the ROM, not in the addresses
                    a, b = to_off(rg[0]), to_off(rg[1] - 1)
                    self.units.append((rg[0], rg[0] + b + 1 - a if None not in (a, b) and b >= a else rg[1], path, n))
            elif cmd == "filler":
                # filler <range>: unused space nothing reads, also when it is not one run of one byte
                # (stripes of $00 and $FF with stray bits): a padded shifted build may take room there
                rg = self._range(t[1], path, n, *t[2:])
                if rg is not None:
                    self.fillers.append((rg[0], rg[1], path, n))
            elif cmd == "notptr":
                # notptr <range>: tools/dis/reloc.py takes nothing in it for a pointer because of the code that reads it
                rg = self._range(t[1], path, n, *t[2:])
                if rg is not None:
                    self.notptrs.append((rg[0], rg[1], path, n))
            elif cmd == "align":
                # align <range> <n>: the range keeps its address modulo n (a reader takes meaning from
                # the low bits of addresses inside it): a shifted or modified build moves it only by a
                # multiple of n, padding in front of it where needed
                rg = self._range(t[1], path, n) if len(t) == 3 else None
                try:
                    k = parse_num(t[2]) if len(t) == 3 else 0
                except ValueError:
                    k = 0
                if rg is None or k < 2:
                    self.problem("error", path, n, "want: align <range> <n>, n >= 2")
                    continue
                self.aligns.append((rg[0], rg[1], k, path, n))
            elif cmd == "tablelen" and len(t) == 3:
                a = self._addr(t[1], path, n)
                try:
                    cnt = parse_num(t[2])
                except ValueError:
                    self.problem("error", path, n, "bad count %r" % t[2])
                    continue
                if a is not None:
                    self.tablelen[a] = cnt
            elif cmd == "notcode" and len(t) == 2:
                rg = self._range(t[1], path, n)
                if rg:
                    self.notcode.append(rg)
            elif cmd == "immslot" and len(t) >= 3:
                rg = self._range(t[1], path, n)
                try:
                    slot = parse_num(t[2])
                except ValueError:
                    self.problem("error", path, n, "bad slot operand %r" % t[2])
                    continue
                m, x, less = 0, 0, 0
                for tok in t[3:]:
                    mx = parse_mx(tok)
                    if mx and mx[0] == "m":
                        m = mx[1]
                    elif mx:
                        x = mx[1]
                    elif tok == "minus1":
                        less = 1
                    else:
                        self.problem("error", path, n, "want: immslot <range> <operand> [m8|m16] [x8|x16] [minus1]")
                if rg:
                    self.immslots.append((rg[0], rg[1], slot, m, x, less))
                    if cpu:
                        self.immslot_cpu[rg[0], rg[1], slot] = Kept(cpu)
            elif cmd == "hook" and len(t) >= 2:
                # hook <cell> [m8|m16] [x8|x16]: a 24-bit RAM cell that holds the address of code (a JML in
                # RAM, or the operand of `jml [cell]`): a 16-bit immediate stored there together with a
                # bank byte stored at cell+2 is code, entered with the given widths (default 16). minus1: the
                # cell holds the address before the code, for a push and RTS
                try:                                   # $0125 or 7E:0125
                    a = parse_num(t[1]) if t[1].startswith("$") else parse_addr(t[1])
                except ValueError:
                    a = None
                # ptr16: only the low word is there (`jmp (cell)`); the next cell is something else
                wid = [parse_mx(tok) for tok in t[2:] if tok not in ("minus1", "ptr16")]
                if a is None or None in wid:
                    self.problem("error", path, n, "want: hook <cell> [ptr16] [m8|m16] [x8|x16] [minus1]")
                    continue
                wid = dict(wid)
                self.hooks.append((a, wid.get("m", 0), wid.get("x", 0), int("minus1" in t[2:]), "ptr16" not in t[2:]))
                if cpu:
                    self.cell_cpu[a] = cpu
            elif cmd == "ptrarg" and len(t) >= 4:
                # ptrarg <routine> X|Y|A bank=A.lo|A.hi|BB: at a call of <routine> the register holds a
                # data address whose bank is the low/high byte of A (or BB, or DB: the data bank at the call). `$cell` instead of a
                # register: the last 16-bit immediate stored to that RAM cell before the call
                a = self._addr(t[1], path, n)
                reg = t[2].upper()
                pos, kv = _kv(t[3:])
                bank = kv.get("bank", "")
                if a is None or not (reg in ("A", "X", "Y") or re.match(r"^\$([0-9A-F]{2}){1,2}$", reg)) or pos or not (bank in ("A.lo", "A.hi", "DB") or
                                                                          re.match(r"^[0-9A-Fa-f]{2}$", bank) or
                                                                          re.match(r"^\$([0-9A-Fa-f]{2}){1,2}$", bank)):
                    self.problem("error", path, n, "want: ptrarg <routine> X|Y|A|$cell bank=A.lo|A.hi|DB|BB|$addr")
                    continue
                self.ptrargs.append((a, reg, bank, path, n))
            elif cmd == "ptrimm" and len(t) >= 3:
                # ptrimm <site> bank=BB: the 16-bit operand (immediate or absolute) at <site> is an address
                # in bank BB (a pointer whose use no rule can follow; the evidence goes in the comment)
                a = self._addr(t[1], path, n)
                # minus1: a return address, the byte before the code (pushed for an RTS or RTL)
                pos, kv = _kv(t[2:])
                bank = kv.get("bank", "")
                # bank=@<address>: the bank is the immediate of the instruction there
                at = self._addr(bank[1:], path, n) if bank.startswith("@") else None
                if a is None or pos not in ([], ["minus1"]) or at is None and not re.match(r"^[0-9A-Fa-f]{2}$", bank):
                    self.problem("error", path, n, "want: ptrimm <site> bank=BB|@<address> [minus1]")
                    continue
                self.ptrimms.append((a, int(bank, 16) if at is None else ("at", at), bool(pos), path, n))
            elif cmd == "wramptr" and len(t) >= 3:
                # wramptr <RAM addr> ptr16|ptr24|ptrlo bank=BB [stride=N count=K]: a WRAM cell that holds a ROM
                # address in bank BB (ptrlo: only its low byte is left, the high byte was overwritten) (for the
                # WRAM check of shifted builds; the evidence goes in the comment)
                a = self._addr(t[1], path, n)
                pos, kv = _kv(t[3:])
                bank = kv.get("bank", "")
                try:
                    stride = parse_num(kv["stride"]) if "stride" in kv else 0
                    count = int(kv.get("count", "1"))
                except ValueError:
                    stride = count = None
                if a is None or t[2] not in ("ptr16", "ptr24", "ptrlo") or pos or not re.match(r"^[0-9A-Fa-f]{2}$", bank) or \
                        count is None or (count > 1 and not stride):
                    self.problem("error", path, n, "want: wramptr <ram addr> ptr16|ptr24|ptrlo bank=BB [stride=N count=K]")
                    continue
                self.wramptr_seeds.append((a, {"ptr16": 2, "ptr24": 3, "ptrlo": 1}[t[2]], int(bank, 16), stride, count,
                                           path, n))
            elif cmd == "wramstack" and len(t) in (2, 3) and "-" in t[1]:
                # wramstack <RAM addr>-<RAM addr> [banks=BB,BB]: stack memory (live frames and stale
                # bytes below the stack pointer); the WRAM check accepts return addresses, long
                # pointers, pushed 16-bit addresses in the listed banks and saved flags there
                lo, hi = t[1].split("-", 1)
                a, b = self._addr(lo, path, n), self._addr(hi, path, n)
                pos, kv = _kv(t[2:])
                banks = kv.get("banks", "")
                if a is None or b is None or b < a or pos or (banks and not re.match(
                        r"^[0-9A-Fa-f]{2}(,[0-9A-Fa-f]{2})*$", banks)):
                    self.problem("error", path, n, "want: wramstack <ram addr>-<ram addr> [banks=BB,BB]")
                    continue
                self.wramstack_seeds.append((a, b, tuple(int(x, 16) for x in banks.split(",") if x), path, n))
            elif cmd == "immarg" and len(t) >= 3:
                # immarg <routine> A|X|Y [slot=<operand>] [bank=A|X|Y] m16 x16 [minus1] [entry] [D=..] [DB=..]: a 16-bit
                # immediate in the register at a call of <routine>, or a jump to it, is the address of code (the routine stores
                # it into the code-pointer slot), in the caller's bank or in the bank that a second register holds. minus1: the
                # address before it. entry: a place inside a routine. D, DB: what the code there may rely on
                a = self._addr(t[1], path, n)
                reg = t[2].upper()
                pos, kv = _kv(t[3:])
                m, x = 0, 0
                breg = kv.get("bank", "").upper() or None
                bad = reg not in ("A", "X", "Y") or breg not in (None, "A", "X", "Y") or breg == reg or set(kv) - {"slot", "bank", "D", "DB", "cpu"} or \
                    kv.get("cpu", "sa1") not in ("sa1", "main")
                for tok in [w for w in pos if w not in ("minus1", "entry")]:
                    mx = parse_mx(tok)
                    if mx is None:
                        bad = True
                    elif mx[0] == "m":
                        m = mx[1]
                    else:
                        x = mx[1]
                try:
                    slot = parse_num(kv["slot"]) if "slot" in kv else None
                    state = {k: parse_num(kv[k]) for k in ("D", "DB") if k in kv}
                except ValueError:
                    bad = True
                if bad:
                    self.problem("error", path, n, "want: immarg <routine> A|X|Y [slot=<operand>] [bank=A|X|Y] m16 x16 [minus1] [entry] [D=<value>] [DB=<bank>] [cpu=sa1|main]")
                    continue
                if a is not None:
                    ia = ImmArg()
                    ia.routine, ia.reg, ia.slot, ia.m, ia.x, ia.bank = a, reg, slot, m, x, breg
                    ia.minus1, ia.func, ia.regs = int("minus1" in pos), "entry" not in pos, state
                    ia.cpu = kv.get("cpu")
                    self.immargs.append(ia)
            elif cmd == "codetable" and len(t) >= 2:
                # codetable <range> m16 x16 [bank=BB] [minus1] [site=<jump>]: every word is the address of code in the bank
                # (default: the table's own), or with minus1 the address before it, as RTS takes it.
                # site: the RTS, RTL or JMP that goes to the entries; several with commas. ptr24: three bytes each, with the bank. stride: from
                # one entry to the next, where other bytes lie between them. entry: a place inside a routine, not one of its own
                plus = len(t) > 2 and t[2].startswith("+")
                rg = self._range(t[1], path, n, t[2] if plus else None)
                pos, kv = _kv(t[3 if plus else 2:])
                mx = dict(filter(None, map(parse_mx, pos)))
                bank = kv.get("bank")
                if rg is None:
                    continue
                size = 3 if "ptr24" in pos else 2
                try:
                    step = parse_num(kv["stride"]) if "stride" in kv else size
                except ValueError:
                    step = 0
                if step < size or (rg[1] - rg[0]) % step not in (0, size) or len(mx) != 2 or \
                        [w for w in pos if parse_mx(w) is None and w not in ("minus1", "ptr24", "entry")] or \
                        set(kv) - {"bank", "site", "stride"} or (bank and (size == 3 or not re.match(r"^[0-9A-Fa-f]{2}$", bank))):
                    self.problem("error", path, n, "want: codetable <range> m8|m16 x8|x16 [bank=BB|ptr24] [stride=N] [minus1] [entry] [site=<jump>[,<jump>...]]; "
                                 "the range is a whole number of entries")
                    continue
                sites = tuple(a for a in (self._addr(w, path, n) for w in kv["site"].split(",")) if a is not None) if "site" in kv else ()
                for s, e in [rg] if step == size else [(s, s + size) for s in range(rg[0], rg[1], step)]:
                    self.codetables.append((s, e, int(bank, 16) if bank else rg[0] >> 16, mx["m"], mx["x"], int("minus1" in pos), sites, path, n,
                                            size, "entry" not in pos))
            elif cmd == "inlinetable" and len(t) >= 2:
                # inlinetable <routine> m8 x16 [site=<jump>]: a call of the routine is followed by a table of words, addresses of
                # code in the bank of the caller; the routine takes its return address as the base, jumps to one of them with
                # these widths, and never comes back. site: the jump that does it. `tablelen <the call> <n>` gives a length
                a = self._addr(t[1], path, n)
                pos, kv = _kv(t[2:])
                mx = dict(filter(None, map(parse_mx, pos)))
                if len(mx) != 2 or len(pos) != 2 or set(kv) - {"site"}:
                    self.problem("error", path, n, "want: inlinetable <routine> m8|m16 x8|x16 [site=<jump>]")
                    continue
                site = self._addr(kv["site"], path, n) if "site" in kv else None
                if a is not None:
                    self.inlinetables[a] = (mx["m"], mx["x"], site)
            elif cmd == "ijump" and len(t) >= 3:
                # ijump <site> slot=<operand> | <target> ...: targets of the JMP (abs) at <site>
                a = self._addr(t[1], path, n)
                pos, kv = _kv(t[2:])
                try:
                    slot = parse_num(kv["slot"]) if "slot" in kv else None
                    tg = [parse_addr(x) for x in pos]
                except ValueError:
                    self.problem("error", path, n, "want: ijump <site> slot=<operand> | <target> ...")
                    continue
                if a is not None:
                    self.ijumps.append((a, slot, tg, path, n))
            elif cmd == "entry" and len(t) >= 3:
                # entry <addr> D=.. DB=.. WIN=..: the routine at <addr> is entered with this state
                a = self._addr(t[1], path, n)
                pos, kv = _kv(t[2:])
                regs = {}
                try:
                    for k, v in kv.items():
                        if k not in ("D", "DB", "WIN"):
                            raise ValueError
                        regs[k] = parse_num(v)
                except ValueError:
                    self.problem("error", path, n, "want: entry <addr> D=<value> DB=<bank> [WIN=<block>]")
                    continue
                if a is not None and not pos and regs:
                    self.entries.append((a, regs, path, n))
            elif cmd == "overlay" and len(t) >= 4:
                # overlay <ram> <packing> <rom> [<rom> ...]: the other places hold the same bytes
                a = self._addr(t[1], path, n)
                src = [self._addr(w, path, n) for w in t[3:]]
                if a is not None and None not in src:
                    self.overlays.append((a, t[2], src[0]))
                    self.overlay_copies[src[0]] = src[1:]
            else:
                self.problem("error", path, n, "unknown trace line %r" % s)

    def _load_code(self, path, mod):
        for n, s in _lines(path):
            t = s.split()
            if t[0] == "code" and len(t) >= 4:
                rg = self._range(t[1], path, n)
                if rg is None:
                    continue
                c = CodeRange()
                c.start, c.end = rg
                c.m, c.x, c.tier, c.module = 1, 1, 1, mod
                for tok in t[2:]:
                    mx = parse_mx(tok)
                    if mx and mx[0] == "m":
                        c.m = mx[1]
                    elif mx:
                        c.x = mx[1]
                    elif tok.startswith("t") and tok[1:].isdigit():
                        c.tier = int(tok[1:])
                self.code.append(c)
            elif t[0] == "jumptable" and len(t) >= 2:
                rg = self._range(t[1], path, n)
                if rg is None:
                    continue
                pos, kv = _kv(t[2:])
                tb = Table()
                tb.start, tb.end = rg
                tb.module = mod
                tb.call = "call" in pos
                tb.minus1 = int("minus1" in pos)
                tb.size = 3 if "ptr24" in pos else 2
                tb.func = "entry" not in pos        # its targets are routines
                try:
                    tb.sites = tuple(parse_addr(w) for w in kv["site"].split(",")) if "site" in kv else ()
                    tb.site = tb.sites[0] if tb.sites else None
                    tb.bank = int(kv["bank"], 16) if "bank" in kv else (tb.start >> 16)
                except ValueError:
                    self.problem("error", path, n, "bad jumptable field")
                    continue
                self.tables.append(tb)
            elif t[0] == "immptr" and len(t) >= 3:
                a = self._addr(t[1], path, n)
                b = self._addr(t[2], path, n)
                if a is not None and b is not None:
                    ip = ImmPtr()
                    ip.site, ip.target, ip.module = a, b, mod
                    _, kv = _kv(t[3:])
                    ip.slot = parse_num(kv["slot"]) if "slot" in kv else None
                    ip.minus1, ip.func = int("minus1" in t[3:]), "entry" not in t[3:]
                    ip.regs = {k: parse_num(kv[k]) for k in ("D", "DB") if k in kv}
                    ip.cpu = kv.get("cpu")
                    self.immptrs.append(ip)
            elif t[0] == "copargs" and len(t) >= 3:
                a = self._addr(t[1], path, n)
                pos, kv = _kv(t[2:])
                try:
                    size, bank = int(pos[0]), int(kv.pop("bank"), 16)
                    fields = [(a + 2 + int(v), 3 if k.partition("@")[0].endswith("24") else 2, k, int(k.partition("@")[2] or "%X" % bank, 16))
                              for k, vs in kv.items() for v in vs.split(",")]
                except (ValueError, KeyError):
                    self.problem("error", path, n, "bad copargs line")
                    continue
                # the parameters stay behind their COP or BRK, and the code that is resumed behind them
                self.units.append((a, a + 2 + size + ("end" not in pos), path, n))
                self.param_ranges.append((a + 2, a + 2 + size))
                self.copargs[a] = (None if "end" in pos else size, bank, [(o, s_, b_) for (o, s_, k, b_) in fields if k.startswith("code")])
                self.copfields += [(o, o + s_, s_, b_ if s_ == 2 else None, path, n, None) for (o, s_, _k, b_) in fields]
            else:
                self.problem("error", path, n, "unknown code line %r" % s)

    def _load_services(self, path):
        """db/services.txt: the numbers of COP and BRK that call a service of the game, with names and parameters
        (docs/database.md, "Service calls"; model/services.py)."""
        named = {}
        for n, s in _lines(path):
            t = s.split()
            try:
                f = services.Form(t, path, n)
                if len(t) < 3 or f.op in TRAPS:
                    raise ValueError("a [trace] trap is no service")
            except (ValueError, KeyError, IndexError) as e:
                self.problem("error", path, n, "%s; %s" % (e, services.WANT))
                continue
            key = f.op, f.n
            old = self.forms.setdefault(key, [])
            if old and old[0].name != f.name or named.setdefault(f.name, key) != key:
                self.problem("error", path, n, "%s: a number has one name, and a name one number" % f.name)
            elif any(o.when == f.when for o in old):
                self.problem("error", path, n, "%s: a second line for the same number and condition" % f.name)
            else:
                old.append(f)
        self.forms = {k: v for k, v in self.forms.items() if v}

    def _load_labels(self, path, mod):
        for n, s in _lines(path):
            t = s.split()
            if len(t) not in (2, 3):
                self.problem("error", path, n, "want: <addr> <kind> [name]")
                continue
            a = self._addr(t[0], path, n)
            if a is None:
                continue
            if t[1] not in LABEL_KINDS:
                self.problem("error", path, n, "unknown label kind %r (one of %s)" % (t[1], ", ".join(LABEL_KINDS)))
                continue
            name = t[2] if len(t) == 3 else None
            if name is not None and not IDENT_RE.match(name):
                self.problem("error", path, n, "label name %r is not an identifier" % name)
                continue
            if name is not None and name.lower() in CA65_RESERVED and t[1] != "local":
                self.problem("error", path, n, "label name %r is a name ca65 reserves (a, x, y, s)" % name)
                continue
            if a in self.labels:
                o = self.labels[a]
                self.problem("error", path, n, "address %s already labelled at %s:%d" % (
                    fa(a), os.path.relpath(o.file, ROOT).replace("\\", "/"), o.line))
                continue
            lb = Label()
            lb.addr, lb.kind, lb.name, lb.module, lb.file, lb.line = a, t[1], name, mod, path, n
            lb.codec = None
            self.labels[a] = lb

    def _load_codec_labels(self):
        """db/assets/labels/<codec>/labels.txt (tools/formats/codeclabels.py): labels inside codec ranges.
        Lower precedence than the modules' labels.txt: an address or a name a module (or a RAM symbol,
        constant, struct, manifest label=) already has is left out with a warning."""
        taken = set(lb.name for lb in self.labels.values() if lb.name)
        taken.update(r.name for r in self.ram)
        taken.update(self.consts)
        taken.update(self.structs)
        taken.update(a.args["label"] for a in self.assets if a.args.get("label"))
        mod_labels = self.labels
        for path in sorted(glob.glob(os.path.join(self.dir, "assets", "labels", "*", "labels.txt"))):
            codec = os.path.basename(os.path.dirname(path))
            self.labels = {}
            self._load_labels(path, None)
            got, self.labels = self.labels, mod_labels
            for a, lb in sorted(got.items()):
                lb.codec = codec
                if a in mod_labels:
                    o = mod_labels[a]
                    self.problem("warning", path, lb.line, "codec label at %s: address already labelled at %s:%d "
                                 "(the module's label is used; run tools/formats/codeclabels.py write)" % (
                                     fa(a), os.path.relpath(o.file, ROOT).replace("\\", "/"), o.line))
                    continue
                if lb.name is not None and lb.name in taken:
                    self.problem("warning", path, lb.line, "codec label %s at %s: the name is already used (the label "
                                 "gets the automatic name; run tools/formats/codeclabels.py write)" % (lb.name, fa(a)))
                    lb.name = None
                mod_labels[a] = lb
                if lb.name is not None:
                    taken.add(lb.name)

    def _load_comments(self, path, mod):
        for n, s in _lines(path, keep_hash=True):
            t = s.split(None, 2)
            if len(t) < 2:
                self.problem("error", path, n, "want: <addr> head|pre|eol <text>")
                continue
            a = self._addr(t[0], path, n)
            if a is None:
                continue
            if t[1] not in COMMENT_TAGS:
                self.problem("error", path, n, "unknown comment tag %r (head, pre, eol)" % t[1])
                continue
            text = t[2] if len(t) == 3 else ""
            ent = self.comments.setdefault(a, {})
            if t[1] == "eol" and "eol" in ent:
                self.problem("warning", path, n, "second eol comment for %s (joined)" % fa(a))
            ent.setdefault(t[1], []).append(text)

    def _load_data(self, path, mod):
        for n, s in _lines(path):
            t = s.split()
            if len(t) < 2:
                self.problem("error", path, n, "want: <range> <type> [key=value ...]")
                continue
            nxt = t[1] if len(t) > 2 and t[1].startswith("+") else None
            rg = self._range(t[0], path, n, nxt)
            if rg is None:
                continue
            rest = t[2:] if nxt else t[1:]
            if not rest or rest[0] not in DATA_TYPES:
                self.problem("error", path, n, "unknown data type %r (one of %s)" % (
                    rest[0] if rest else "", ", ".join(DATA_TYPES)))
                continue
            pos, kv = _kv(rest[1:])
            wrong = [k for k in packed.OPTIONS if k in kv]
            if wrong:
                self.problem("error", path, n, "%s= belongs to a `ptrfield` line in seeds.txt; leave the range without a type" % wrong[0])
                continue
            d = DataDef()
            d.start, d.end = rg
            d.type = rest[0]
            d.args = kv
            d.args["_pos"] = pos
            d.module, d.file, d.line = mod, path, n
            self.data.append(d)

    def _load_operands(self, path, mod):
        for n, s in _lines(path):
            t = s.split(None, 1)
            if len(t) != 2:
                self.problem("error", path, n, "want: <addr> <expression>")
                continue
            a = self._addr(t[0], path, n)
            if a is None:
                continue
            if a in self.operands:
                self.problem("error", path, n, "second operand override for %s" % fa(a))
                continue
            self.operands[a] = (t[1].strip(), path, n)

    def _load_context(self, path, mod, auto=False):
        for n, s in _lines(path):
            t = s.split()
            rg = self._range(t[0], path, n)
            if rg is None:
                continue
            pos, kv = _kv(t[1:])
            if pos or not kv:
                self.problem("error", path, n, "want: <range> D=.. DB=.. X=.. Y=.. scope=..")
                continue
            bad = [k for k in kv if k not in ("D", "DB", "WIN", "X", "Y", "scope") and not (auto and k == "cpu")]
            if bad:
                self.problem("error", path, n, "unknown context register %r" % bad[0])
                continue
            c = Context()
            c.start, c.end = rg
            c.regs = kv
            c.module, c.file, c.line = mod, path, n
            c.auto = auto
            self.contexts.append(c)

    def _load_cpu(self, path):
        """<range> sa1|main|both: which processor runs this code; window sa1|main $NN: the BW-RAM it has at $6000 (docs/database.md)"""
        for n, s in _lines(path):
            t = s.split()
            if t[0] == "window" and len(t) == 3 and t[1] in ("sa1", "main") and re.match(r"^\$[0-9A-Fa-f]{1,2}$", t[2]):
                self.windows[t[1]] = parse_num(t[2])
                continue
            rg = self._range(t[0], path, n) if len(t) == 2 and t[1] in ("sa1", "main", "both") else None
            if rg is None:
                self.problem("error", path, n, "want: <range> sa1|main|both, or window sa1|main $NN")
                continue
            c = Context()
            c.start, c.end = rg
            c.regs = {"cpu": t[1]}
            c.module, c.file, c.line, c.auto = None, path, n, False
            self.contexts.append(c)

    def _load_ram(self, path, mod):
        for n, s in _lines(path):
            t = s.split()
            if len(t) < 3:
                self.problem("error", path, n, "want: <addr> <size> <name> [key=value ...]")
                continue
            a = self._addr(t[0], path, n)
            if a is None:
                continue
            try:
                size = parse_num(t[1])
            except ValueError:
                self.problem("error", path, n, "bad size %r" % t[1])
                continue
            if not IDENT_RE.match(t[2]) or t[2].lower() in CA65_RESERVED:
                self.problem("error", path, n, "RAM name %r is not usable (not an identifier or reserved by ca65)" % t[2])
                continue
            pos, kv = _kv_note(t[3:])
            r = RamSym()
            r.addr, r.size, r.name = a, size, t[2]
            r.args = dict(kv, part=True) if "part" in pos else kv
            r.scope = kv.get("scope")
            r.module, r.file, r.line = mod, path, n
            self.ram.append(r)

    def _load_frames(self, path, mod):
        """<address|range>[,<address|range>...] <offset> <size> <name> [# note] (docs/database.md, "Frame
        locals"). The code is checked by the analysis (analysis.Program._frames)."""
        for n, s in _lines(path, keep_hash=True):
            note = None
            for sep in (" #", "\t#"):
                i = s.find(sep)
                if i >= 0:
                    s, note = s[:i].rstrip(), s[i + 2:].strip() or None
                    break
            t = s.split()
            if len(t) != 4:
                self.problem("error", path, n, "want: <address|range>[,...] <offset> <size> <name> [# note]")
                continue
            specs = [x for x in t[0].split(",") if x]
            stack = t[1][:1] in ("s", "S")
            try:
                if stack:
                    if t[1][1:2] not in ("+", "-") and t[1][1:] != "0":
                        raise ValueError
                    off = (-1 if t[1][1] == "-" else 1) * parse_num(t[1][2:]) if t[1][1:] != "0" else 0
                else:
                    off = parse_num(t[1])
                size = parse_num(t[2])
            except (ValueError, IndexError):
                self.problem("error", path, n, "bad offset or size %r %r (an offset is $00-$FF, or s+N / s-N "
                             "for a stack position)" % (t[1], t[2]))
                continue
            if stack and (size < 1 or not -0x100 < off <= 0x100 - size):
                self.problem("error", path, n, "stack position %s size %d: out of range" % (t[1], size))
                continue
            if not stack and (not 0 <= off <= 0xFF or size < 1 or off + size > 0x100):
                self.problem("error", path, n, "frame offset $%X size %d: the bytes must lie in $00-$FF" % (off, size))
                continue
            if not IDENT_RE.match(t[3]) or t[3].lower() in CA65_RESERVED:
                self.problem("error", path, n, "frame name %r is not usable (not an identifier or reserved by ca65)" % t[3])
                continue
            f = FrameName()
            f.specs, f.off, f.size, f.name, f.note, f.stack = specs, off, size, t[3], note, stack
            f.module, f.file, f.line = mod, path, n
            self.frames.append(f)

    def _load_structs(self, path, mod):
        cur = None
        for n, s in _lines(path):
            t = s.split()
            if t[0] == "struct":
                if cur is not None:
                    self.problem("error", path, n, "struct %s not closed with 'end'" % cur.name)
                pos, kv = _kv(t[1:])
                if len(pos) != 1 or not IDENT_RE.match(pos[0]) or pos[0].lower() in CA65_RESERVED:
                    self.problem("error", path, n, "want: struct <Name> [size=N] (not a, x, y or s)")
                    cur = None
                    continue
                cur = Struct()
                cur.name, cur.fields, cur.views, cur.field_of = pos[0], [], {}, {}
                cur.include = kv.get("include")
                cur.module, cur.file, cur.line = mod, path, n
                try:
                    cur.size = parse_num(kv["size"]) if "size" in kv else None
                except ValueError:
                    self.problem("error", path, n, "bad struct size")
                    cur.size = None
            elif t[0] == "end":
                if cur is None:
                    self.problem("error", path, n, "'end' without struct")
                    continue
                if cur.name in self.structs:
                    self.problem("error", path, n, "struct %s defined twice" % cur.name)
                else:
                    if cur.size is None:
                        cur.size = max([o + z for (o, z, _) in cur.all_fields()] or [0])
                    self.structs[cur.name] = cur
                cur = None
            elif cur is not None:
                if len(t) < 3:
                    self.problem("error", path, n, "want: <offset> <size> <fieldName>")
                    continue
                try:
                    off, size = parse_num(t[0]), parse_num(t[1])
                except ValueError:
                    self.problem("error", path, n, "bad field offset/size")
                    continue
                if not IDENT_RE.match(t[2]) or t[2].lower() in CA65_RESERVED:
                    self.problem("error", path, n, "field name %r is not usable (not an identifier, or a name "
                                 "ca65 reserves: a, x, y, s); line skipped" % t[2])
                    continue
                _p, fkv = _kv(t[3:])
                if "of" in fkv:
                    cur.field_of[t[2]] = (fkv["of"], n)       # resolved to the Struct after loading
                view = fkv.get("view")
                if view is not None:
                    if not IDENT_RE.match(view):
                        self.problem("error", path, n, "view name %r is not an identifier; line skipped" % view)
                        continue
                    cur.views.setdefault(view, []).append((off, size, t[2]))
                else:
                    cur.fields.append((off, size, t[2]))
            else:
                self.problem("error", path, n, "field line outside struct")
        if cur is not None:
            self.problem("error", path, 0, "struct %s not closed with 'end'" % cur.name)

    def _load_consts(self, path, mod):
        for n, s in _lines(path):
            t = s.split()
            if len(t) < 2:
                self.problem("error", path, n, "want: <NAME> <value> [group]")
                continue
            if not IDENT_RE.match(t[0]) or t[0].lower() in CA65_RESERVED:
                self.problem("error", path, n, "constant name %r is not an identifier or is reserved by ca65" % t[0])
                continue
            try:
                v = parse_num(t[1])
            except ValueError:
                self.problem("error", path, n, "bad constant value %r" % t[1])
                continue
            if t[0] in self.consts:
                if self.consts[t[0]].value != v:
                    self.problem("error", path, n, "constant %s already defined with another value" % t[0])
                continue
            c = Const()
            c.name, c.value = t[0], v
            c.group = t[2] if len(t) > 2 else None
            c.module, c.file, c.line = mod, path, n
            self.consts[t[0]] = c

    def _load_assets(self, path):
        codec = os.path.splitext(os.path.basename(path))[0]
        for n, s in _lines(path):
            if s.startswith("!build"):
                self.asset_cmds.append((codec, s[len("!build"):].strip(), path, n))
                continue
            t = s.split()
            if len(t) < 3:
                self.problem("error", path, n, "want: <start> <end> <path> [label=Name]")
                continue
            try:
                start = parse_addr(t[0])
                if t[1].startswith("+"):
                    end = start + parse_num(t[1][1:])
                else:
                    e = t[1].lstrip("$")
                    end = parse_end(e) if (":" in e or len(e) >= 6) else ((start & 0xFF0000) | int(e, 16))
                    if end <= start and (end & 0xFFFF) == 0:
                        end += 0x10000
            except ValueError:
                self.problem("error", path, n, "bad asset range")
                continue
            if end <= start:
                self.problem("error", path, n, "empty or reversed asset range")
                continue
            if (start >> 16) != ((end - 1) >> 16):
                self.problem("error", path, n, "asset range crosses a bank")
                continue
            a = Asset()
            a.start, a.end, a.path = start, end, t[2]
            # key=value fields; note= runs to the end of the line
            rest = s.split(None, 3)[3] if len(t) > 3 else ""
            note = None
            if "note=" in rest:
                rest, note = rest.split("note=", 1)
            _, kv = _kv(rest.split())
            if note is not None:
                kv["note"] = note.strip()
            a.args = kv
            a.codec, a.file, a.line = codec, path, n
            self.assets.append(a)
        self.assets.sort(key=lambda a: a.start)

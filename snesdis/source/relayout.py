#!/usr/bin/env python3
"""Re-partition the database into the source layout given by db/layout.txt.

    python tools/dis/relayout.py              apply db/layout.txt (refuses on a dirty git tree)
    python tools/dis/relayout.py --check      do everything in build/relayout/, print the summary, write nothing
    python tools/dis/relayout.py --force      run on a dirty tree
    python tools/dis/relayout.py --table      print the old -> new module table of the current module map

db/layout.txt is a list of source files, each given by its first address:

    # <start>  <module>  <file under src/>  [extra modules.txt options]
    C0:0000    system    system/far_stubs.s
    C0:0412    dialogue  dialogue/engine.s

A file runs from its start to the next line's start (or to the end of the block of the old module
map it starts in). From that and the current db/modules.txt the tool writes the new db/modules.txt:
`run=`, `image=` and every other option come from the old line the file starts in, `fixed` only
when the file starts exactly where a `fixed` line starts. It then moves the database:

  * every address-keyed line of db/modules/*/ (labels, comments, data, operands, context, trace,
    code.txt, seeds.auto.txt, *.auto.txt and any other *.txt whose lines start with an address)
    goes to the directory of the module that now owns its address (trace-style files are read
    with run addresses); comment lines go with the line below them, a file's trailing comments
    with its last line, and lines from several old files are merged in address order;
  * RAM symbols, structs and constants go to the one new module whose generated source uses them
    (in=: the module of that code), to db/global/ when several modules use them, and otherwise
    stay where they were (in the successor of their old module); identical duplicates are unified;
  * docs/ and the text are not touched: tools/dis/relayout_text.py does that next (docs/modules/
    cut into the new modules, old module and file names rewritten), and tools/dis/layoutdoc.py
    writes docs/layout.md (the sequence: docs/relayout.md).

Lines of db/layout.txt that start with `module` describe a module (for docs/layout.md) and are
skipped here, and so is a comment after an entry (` # ...`: what the file holds).

The work is done on a copy in build/relayout/ first; the copy is loaded, the label list (name and
address of every label, locals included) is compared with the one before, and only then is the
copy written back. Running the tool a second time changes nothing.
"""
import argparse
import collections
import heapq
import os
import re
import shutil
import subprocess
import sys

from snesdis import c816
from snesdis.c816 import to_off, canon, fa, parse_addr, parse_range
from snesdis.mapping import IRAM, M
from snesdis import db as dbmod

ROOT = dbmod.ROOT
DB = dbmod.DBDIR
SPEC = os.path.join(DB, "layout.txt")
STAGE = os.path.join(ROOT, "build", "relayout")

SYMBOL_FILES = ("ram.txt", "structs.txt", "consts.txt")
TRACE_FILES = ("trace.txt", "seeds.auto.txt")       # <command> <address> ...; run addresses
GENERATED = ("code.txt", "seeds.auto.txt", "context.auto.txt", "operands.auto.txt", "data.auto.txt")
WORD_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
DOC_RE = re.compile(r"docs/modules/([A-Za-z_][A-Za-z0-9_]*)\.md")


def die(msg):
    print("relayout: error: " + msg)
    sys.exit(1)


def rel(p):
    return os.path.relpath(p, ROOT).replace("\\", "/")


def read_lines(path):
    with open(path, "r", encoding="utf-8") as f:
        return f.read().splitlines()


def write_text(path, text):
    """Write `text` (UTF-8, LF) when it differs from the file. -> True when written."""
    try:
        with open(path, "r", encoding="utf-8", newline="") as f:
            if f.read() == text:
                return False
    except OSError:
        pass
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
    return True


def join(lines):
    return "".join(ln + "\n" for ln in lines)


def is_comment(line, comments_file=False):
    s = line.strip()
    return not s or s.startswith("#")


# ---------------------------------------------------------------------------------- module map
class Line:
    """One entry of a module map (old db/modules.txt or the new one)."""
    def __init__(self, start, end, module, path, opts, comments=()):
        self.start, self.end, self.module, self.path, self.opts = start, end, module, path, list(opts)
        self.comments = list(comments)

    @property
    def fixed(self):
        return "fixed" in self.opts

    def text(self):
        return ("%s-%s  %-12s %-34s %s" % (fa(self.start), fa(self.end), self.module, self.path,
                                           "  ".join(self.opts))).rstrip()


def parse_module_map(path):
    """-> (header comment lines, [Line], [extra lines as token lists], other comment blocks)."""
    raw = read_lines(path)
    header, entries, extras = [], [], []
    pending = []
    seen_entry = False
    for ln in raw:
        if is_comment(ln):
            if not seen_entry:
                header.append(ln)
            else:
                pending.append(ln)
            continue
        s = ln.split("#")[0].strip() if " #" in ln or "\t#" in ln else ln.strip()
        t = s.split()
        seen_entry = True
        if t[0] == "extra":
            extras.append((pending, t))
            pending = []
            continue
        s0, e0 = parse_range(t[0])
        entries.append(Line(s0, e0, t[1], t[2], t[3:], pending))
        pending = []
    # the header is the comment block before the first entry, up to its first blank line (the
    # comments after it belong to the first entry and come from db/layout.txt, which writes
    # them again; cutting at the last blank line kept every earlier copy)
    blanks = [i for i, h in enumerate(header) if not h.strip()]
    if blanks:
        header = header[:blanks[0]]
    while header and not header[-1].strip():
        header.pop()
    return header, entries, extras


def parse_spec(path):
    """db/layout.txt -> [(start, module, file, [options], [comment lines above], line number)]."""
    out = []
    pending = []
    in_header = True                               # the file's own header is not copied
    for n, ln in enumerate(read_lines(path), 1):
        if is_comment(ln):
            if in_header and not ln.strip():
                in_header = False
                continue
            if not in_header:
                pending.append(ln)
            continue
        in_header = False
        if ln.startswith("module "):               # module description (tools/dis/layoutdoc.py)
            continue
        t = ln.split("#")[0].split() if (" #" in ln or "\t#" in ln) else ln.split()
        if len(t) < 3:
            die("%s:%d: want <start> <module> <file> [options]" % (rel(path), n))
        try:
            a = parse_addr(t[0])
        except ValueError:
            die("%s:%d: bad address %r" % (rel(path), n, t[0]))
        if not dbmod.IDENT_RE.match(t[1]):
            die("%s:%d: module %r is not an identifier" % (rel(path), n, t[1]))
        out.append((a, t[1], t[2], t[3:], pending, n))
        pending = []
    out.sort(key=lambda x: x[0])
    for x, y in zip(out, out[1:]):
        if x[0] == y[0]:
            die("%s:%d: start %s given twice" % (rel(path), y[5], fa(y[0])))
    paths = collections.Counter(x[2] for x in out)
    dup = [p for p, c in paths.items() if c > 1]
    if dup:
        die("%s: file(s) named twice: %s" % (rel(path), ", ".join(sorted(dup))))
    return out


def new_map(old, spec):
    """Combine the old module map with the spec -> [Line] of the new map, or die with the fix."""
    blocks = []                                   # contiguous runs of the old map: [start, end]
    for ln in sorted(old, key=lambda x: x.start):
        if blocks and blocks[-1][1] == ln.start:
            blocks[-1][1] = ln.end
        else:
            blocks.append([ln.start, ln.end])

    def old_at(a):
        for ln in old:
            if ln.start <= a < ln.end:
                return ln
        return None

    errors = []
    starts = set(x[0] for x in spec)
    for ln in old:
        if ln.fixed and ln.start not in starts:
            errors.append("%s starts a fixed area in db/modules.txt (%s) but no file of db/layout.txt starts "
                          "there: add a line `%s <module> <file>`" % (fa(ln.start), ln.path, fa(ln.start)))
    for b in blocks:
        if b[0] not in starts:
            errors.append("%s (start of the old map block %s-%s) has no file in db/layout.txt" % (
                fa(b[0]), fa(b[0]), fa(b[1])))
    out = []
    for i, (a, mod, path, opts, comments, n) in enumerate(spec):
        blk = next((b for b in blocks if b[0] <= a < b[1]), None)
        if blk is None:
            errors.append("db/layout.txt:%d: %s is outside the module map" % (n, fa(a)))
            continue
        e = blk[1]
        if i + 1 < len(spec) and spec[i + 1][0] < e:
            e = spec[i + 1][0]
        if (a >> 16) != ((e - 1) >> 16):
            errors.append("db/layout.txt:%d: %s %s would run to %s across a bank: add a line at %02X:0000" % (
                n, fa(a), path, fa(e), (a >> 16) + 1))
            continue
        home = old_at(a)
        base = [o for o in home.opts if o != "fixed"]
        keys = set()
        for o in base:
            keys.add(o.split("=")[0])
        for ln in old:                             # other old lines inside the new file
            if ln is home or not (a < ln.end and ln.start < e):
                continue
            if [o for o in ln.opts if o != "fixed"] != base:
                errors.append("db/layout.txt:%d: %s %s-%s spans old lines with different options (%s: %s / %s: %s): "
                              "split it at %s" % (n, path, fa(a), fa(e), home.path, " ".join(home.opts) or "-",
                                                  ln.path, " ".join(ln.opts) or "-", fa(ln.start)))
            if ln.fixed:
                errors.append("db/layout.txt:%d: %s %s-%s swallows the fixed area at %s (%s): start a file there" % (
                    n, path, fa(a), fa(e), fa(ln.start), ln.path))
        res = list(base)
        if home.fixed and home.start == a:
            res.append("fixed")
        for o in opts:                             # options written on the layout line
            k = o.split("=")[0]
            res = [x for x in res if x.split("=")[0] != k] + [o]
        out.append(Line(a, e, mod, path, res, comments))
    out.sort(key=lambda x: M.order(x.start))     # the ROM first, then the RAM programs
    if errors:
        print("relayout: db/layout.txt does not fit db/modules.txt:")
        for x in errors:
            print("  " + x)
        sys.exit(1)
    return out


def module_map_text(header, lines, extras):
    out = list(header) + [""]
    for ln in lines:
        out += ln.comments
        out.append(ln.text())
    for pending, t in extras:
        out += pending
        out.append(" ".join(t))
    return join(out)


def shares(old, new):
    """{old module: {new module: bytes}}."""
    res = collections.defaultdict(collections.Counter)
    for o in old:
        for n in new:
            lo, hi = max(o.start, n.start), min(o.end, n.end)
            if lo < hi:
                res[o.module][n.module] += hi - lo
    return res


def successors(old, new, weights=None):
    """The new module that takes over each old module's files: the one that receives most of its
    labels (`weights`: {old: {new: count}}), else most of its bytes."""
    sh = shares(old, new)
    if weights:
        sh = {m: (weights[m] if weights.get(m) else c) for m, c in sh.items()}
    succ = {}
    for m, c in sh.items():
        best = max(c.items(), key=lambda kv: (kv[1], kv[0] == m))
        succ[m] = best[0]
    for n in new:                                  # a module that already exists keeps its name
        succ[n.module] = n.module
    return succ


def print_table(old, new, weights=None):
    sh = shares(old, new)
    succ = successors(old, new, weights)
    order = []
    for o in old:
        if o.module not in order:
            order.append(o.module)
    for m in order:
        parts = ", ".join("%s %d" % kv for kv in sorted(sh[m].items(), key=lambda kv: -kv[1]))
        print("  %-12s -> %-12s (%s)" % (m, succ[m], parts))


# ---------------------------------------------------------------------------------- items
class Item:
    """An entry line (or a multi-line block) with the comment lines that belong to it."""
    __slots__ = ("key", "lines", "name", "kind", "src", "seq", "raw")

    def __init__(self, key, lines, name=None):
        self.key, self.lines, self.name = key, lines, name
        self.kind = None
        self.src = None
        self.seq = 0
        self.raw = None


def split_items(lines, keyfn, generated=False):
    """-> (header lines, [Item]). Comment lines attach to the next entry, trailing ones to the last.
    For generated files the first comment block is the file header (kept once per target file)."""
    header = []
    i = 0
    if generated:
        while i < len(lines) and is_comment(lines[i]):
            header.append(lines[i])
            i += 1
    items, pending = [], []
    for ln in lines[i:]:
        if is_comment(ln):
            pending.append(ln)
            continue
        items.append(Item(keyfn(ln), pending + [ln]))
        pending = []
    if pending:
        if items:
            items[-1].lines += pending
        else:
            items.append(Item(None, pending))       # a file of comments only
    return header, items


def addr_token(tok):
    """First address of an address / range token -> canonical address, or None."""
    t = tok.split(",")[0].split("-")[0].split("+")[0]      # frames.txt: a list of addresses / ranges
    try:
        a = parse_addr(t)
    except ValueError:
        return None
    o = to_off(a)
    return canon(o) if o is not None else None


def keyfn_for(fname):
    if fname in TRACE_FILES or fname == "code.txt":
        def k(ln):
            t = ln.split()
            return addr_token(t[1]) if len(t) > 1 else None
        return k

    def k(ln):
        t = ln.split()
        return addr_token(t[0]) if t else None
    return k


def merge_sources(sources):
    """Merge [(order, [Item])] by address, keeping each source's own order."""
    seqs = []
    for order, items in sources:
        last = -1
        seq = []
        for it in items:
            k = it.key if it.key is not None else last
            last = k
            seq.append((k, it))
        seqs.append((order, seq))
    heap = []
    for si, (order, seq) in enumerate(seqs):
        if seq:
            heap.append((seq[0][0], order, si, 0))
    heapq.heapify(heap)
    out = []
    while heap:
        k, order, si, i = heapq.heappop(heap)
        out.append(seqs[si][1][i][1])
        if i + 1 < len(seqs[si][1]):
            heapq.heappush(heap, (seqs[si][1][i + 1][0], order, si, i + 1))
    return out


# ---------------------------------------------------------------------------------- symbol files
def ram_key(a):
    b, lo = a >> 16, a & 0xFFFF
    if (b < 0x40 or 0x80 <= b < 0xC0) and lo < 0x2000:
        return 0x7E0000 | lo
    if M.iram_off(a) is not None:
        return IRAM + M.iram_off(a)
    o = M.sram_off(a)
    return a if o is None else M.sram_addr(o)


def parse_symbols(path, kind):
    """ram/consts: one Item per entry; structs: one Item per struct ... end block."""
    lines = read_lines(path)
    items, pending = [], []
    cur = None
    for ln in lines:
        s = ln.split("#")[0].strip() if (" #" in ln or "\t#" in ln or ln.strip().startswith("#")) else ln.strip()
        if kind == "structs":
            t = s.split()
            if cur is not None:
                cur.lines.append(ln)
                if t and t[0] == "end":
                    items.append(cur)
                    cur = None
                continue
            if not t:
                pending.append(ln)
                continue
            if t[0] == "struct":
                cur = Item(None, pending + [ln], t[1] if len(t) > 1 else None)
                cur.kind = "struct"
                pending = []
                continue
            items.append(Item(None, pending + [ln]))   # stray line: keep it
            pending = []
            continue
        if is_comment(ln):
            pending.append(ln)
            continue
        t = s.split()
        it = Item(None, pending + [ln])
        pending = []
        if kind == "ram" and len(t) >= 3:
            it.name = t[2]
            try:
                it.key = ram_key(parse_addr(t[0]))
            except ValueError:
                pass
            it.raw = t
        elif kind == "consts" and len(t) >= 2:
            it.name = t[0]
            it.raw = t
        items.append(it)
    if cur is not None:                            # unterminated struct: keep as it is
        items.append(cur)
    if pending:
        if items:
            items[-1].lines += pending
        else:
            items.append(Item(None, pending))
    return items


def kv_of(tokens):
    """key=value fields of a ram.txt / consts.txt line; `note=` runs to the end of the line."""
    return dbmod._kv_note(list(tokens))[1]


# ---------------------------------------------------------------------------------- the move
class Relayout:
    def __init__(self, args):
        self.args = args
        self.stats = collections.Counter()
        self.notes = []

    def run(self):
        args = self.args
        old_header, old, extras = parse_module_map(os.path.join(DB, "modules.txt"))
        spec = parse_spec(SPEC)
        new = new_map(old, spec)
        self.old, self.new = old, new
        self.by_start = sorted(new, key=lambda n: n.start)
        self.region_starts = [n.start for n in self.by_start]

        # analyse the database as it is: label list and boundary checks
        from snesdis.trace import run as tracemod
        from snesdis.model import analysis
        print("relayout: analysing the current database ...")
        db0 = dbmod.DB(DB)
        weights = collections.defaultdict(collections.Counter)
        for a, lb in db0.labels.items():
            o = to_off(a)
            m = self.module_of(canon(o)) if o is not None else None
            if m and lb.module:
                weights[lb.module][m] += 1
        self.succ = successors(old, new, weights)
        if args.table:
            print_table(old, new, weights)
            return 0
        img = tracemod.load_image(db0)
        p0 = analysis.Program(img, db0)
        self.check_boundaries(p0, old, new)
        labels0 = self.label_list(p0)

        # staging copy of db/
        if os.path.isdir(STAGE):
            shutil.rmtree(STAGE)
        sdb = os.path.join(STAGE, "db")
        shutil.copytree(DB, sdb)
        header = self.fix_header(old_header)
        new_extras = [(pending, [t[0], self.succ.get(t[1], t[1])] + t[2:]) for pending, t in extras]
        write_text(os.path.join(sdb, "modules.txt"), module_map_text(header, new, new_extras))

        mdir = os.path.join(sdb, "modules")
        old_mods = sorted(d for d in os.listdir(mdir) if os.path.isdir(os.path.join(mdir, d)))
        new_mods = []
        for n in new:
            if n.module not in new_mods:
                new_mods.append(n.module)
        self.new_mods = new_mods
        for m in old_mods:
            if m not in self.succ:
                self.succ[m] = m if m in new_mods else None
                if self.succ[m] is None:
                    die("db/modules/%s/ has no range in db/modules.txt, so there is nowhere to put it; "
                        "add it to db/layout.txt or remove it" % m)
        self.order = {}
        for i, ln in enumerate(sorted(old, key=lambda x: x.start)):
            self.order.setdefault(ln.module, i)
        for m in old_mods:
            self.order.setdefault(m, len(self.order) + 1000)
        self.move_address_files(mdir, old_mods)
        # load the moved copy: the symbol files are still where they were, which the loader does not mind
        print("relayout: analysing the moved copy ...")
        db1 = dbmod.DB(sdb)
        img1 = tracemod.load_image(db1)
        p1 = analysis.Program(img1, db1)
        labels1 = self.label_list(p1)
        if labels0 != labels1:
            a, b = set(labels0.items()), set(labels1.items())
            for x in sorted(a - b)[:20]:
                print("  lost   %s %s" % (fa(x[0]), x[1]))
            for x in sorted(b - a)[:20]:
                print("  gained %s %s" % (fa(x[0]), x[1]))
            die("the label list changed (%d lost, %d gained); nothing written" % (len(a - b), len(b - a)))
        print("relayout: label list identical (%d labels)" % len(labels1))
        from snesdis.source import gen
        g = gen.Generator(p1, None)
        files = g.generate()
        self.words = collections.defaultdict(set)
        path_mod = {"src/" + n.path: n.module for n in new}
        for path, text in files.items():
            m = path_mod.get(path)
            if m is None:
                continue
            ws = self.words[m]
            for ln in text.splitlines():
                ws.update(WORD_RE.findall(ln.split(";")[0]))
        self.db1 = db1
        self.move_symbols(sdb, mdir, old_mods)
        for m in old_mods:
            if m not in new_mods:
                d = os.path.join(mdir, m)
                left = os.listdir(d)
                if left:
                    die("internal: db/modules/%s/ still holds %s" % (m, ", ".join(left)))
                os.rmdir(d)
        for m in new_mods:
            os.makedirs(os.path.join(mdir, m), exist_ok=True)
        # final load: every entry must still be accepted
        db2 = dbmod.DB(sdb)
        p2 = analysis.Program(tracemod.load_image(db2), db2)
        if self.label_list(p2) != labels0:
            die("internal: the label list changed after moving the symbols; nothing written")
        e0 = collections.Counter(str(x.msg) for x in db0.problems + p0.problems if x.sev == "error")
        e2 = collections.Counter(str(x.msg) for x in db2.problems + p2.problems if x.sev == "error")
        if e2 - e0:
            for x in list((e2 - e0).elements())[:20]:
                print("  new error: " + x)
            die("the moved database has new loader errors; nothing written")

        self.summary(old_mods, new_mods)
        if args.check:
            print("relayout: --check: nothing written (the moved copy is in %s)" % rel(sdb))
            return 0
        # write back
        shutil.rmtree(os.path.join(DB, "modules"))
        shutil.copytree(mdir, os.path.join(DB, "modules"))
        for f in ("modules.txt",):
            shutil.copyfile(os.path.join(sdb, f), os.path.join(DB, f))
        for f in SYMBOL_FILES:
            src = os.path.join(sdb, "global", f)
            if os.path.isfile(src):
                shutil.copyfile(src, os.path.join(DB, "global", f))
        print("relayout: done. Next: python tools/dis/relayout_text.py --from HEAD (docs/modules and old "
              "names in the text); python tools/dis/trace.py; python tools/dis/reloc.py; "
              "python tools/build.py --build-dir build/<name> --write-src; python tools/lint.py; "
              "python tools/dis/layoutdoc.py --from HEAD (docs/relayout.md)")
        return 0

    # ------------------------------------------------------------------ checks
    @staticmethod
    def label_list(p):
        out = {}
        for o, lab in p.labels.items():
            reg = p.region_of(o)
            a = canon(o) if o < M.size else o + reg.delta
            out[a] = lab.text
        return out

    def check_boundaries(self, p, old, new):
        olds = set(o.start for o in old)
        routines = set(p.routines)
        bad = []
        # an 8-bit branch (BRA/Bcc) cannot reach into another file (BRL and PER can: ld65 resolves them)
        cuts = sorted(to_off(n.start) for n in new if n.start not in olds)
        import bisect
        for o in p.insn_offs:
            ins = p.insn[o]
            mode = c816.OPS[ins.op][1]
            if mode != "r":
                continue
            t = o + 2 + (ins.val - 256 if ins.val > 127 else ins.val)
            lo, hi = min(o, t), max(o, t)
            i = bisect.bisect_right(cuts, lo)
            if i < len(cuts) and cuts[i] <= hi:
                bad.append("%s: the branch at %s to %s crosses it" % (fa(canon(cuts[i])), fa(canon(o)), fa(canon(t))))
        for n in new:
            if n.start in olds:
                continue
            o = to_off(n.start)
            k = p.kind[o]
            why = None
            if k == 2:
                why = "inside an instruction"
            elif k == 1:
                if o not in routines:
                    why = "not the start of a routine"
                elif p.falls_into(o):
                    why = "the code before it falls into it"
            else:
                if o > 0 and p.kind[o - 1] != 0 and p.falls_into(o):
                    why = "the code before it falls into it"
                for d in p.db.data:
                    if d.start < n.start < d.end:
                        why = "inside the data definition at %s (%s)" % (fa(d.start), rel(d.file))
                for a in p.db.assets:
                    if a.start < n.start < a.end:
                        why = "inside the codec range %s-%s (%s)" % (fa(a.start), fa(a.end), rel(a.file))
                for t in p.db.tables:
                    if t.start < n.start < t.end:
                        why = "inside the jump table at %s" % fa(t.start)
                for (s, e, _f, _l) in p.db.units:
                    if s < n.start < e:
                        why = "inside the unit %s-%s" % (fa(s), fa(e))
            if why:
                bad.append("%s (%s): %s" % (fa(n.start), n.path, why))
        if bad:
            print("relayout: file starts that are not routine or data boundaries:")
            for b in bad:
                print("  " + b)
            sys.exit(1)

    def module_of(self, a):
        import bisect
        if a is None:
            return None
        i = bisect.bisect_right(self.region_starts, a) - 1
        if i >= 0 and self.by_start[i].start <= a < self.by_start[i].end:
            return self.by_start[i].module
        return None

    @staticmethod
    def fix_header(header):
        """The old placeholder note at the end of the header becomes a pointer to db/layout.txt."""
        out = []
        for h in header:
            if h.startswith("# Files are split at routine boundaries. Names of the form subsystem_address"):
                out += ["# Files are split at routine or table boundaries. Which file holds which range comes from",
                        "# db/layout.txt: change the layout there and run tools/dis/relayout.py (docs/database.md)."]
                continue
            if h.startswith("# placeholders: rename a file or a module here when its role is understood."):
                continue
            out.append(h)
        return out

    # ------------------------------------------------------------------ address-keyed files
    def move_address_files(self, mdir, old_mods):
        per = collections.defaultdict(list)       # (module, file) -> [(order, [Item])]
        headers = {}
        for m in old_mods:
            d = os.path.join(mdir, m)
            for fname in sorted(os.listdir(d)):
                path = os.path.join(d, fname)
                if fname in SYMBOL_FILES:
                    continue
                if not fname.endswith(".txt") or not os.path.isfile(path):
                    # not a database file: it goes with the module
                    tgt = self.succ[m]
                    if tgt != m:
                        os.makedirs(os.path.join(mdir, tgt), exist_ok=True)
                        shutil.move(path, os.path.join(mdir, tgt, fname))
                        self.stats["other files moved"] += 1
                    continue
                gen_ = fname in GENERATED
                head, items = split_items(read_lines(path), keyfn_for(fname), gen_)
                if head and (fname not in headers):
                    headers[fname] = head
                os.remove(path)
                groups = collections.defaultdict(list)
                last = self.succ[m]
                for it in items:
                    tgt = self.module_of(it.key) if it.key is not None else None
                    if tgt is None:
                        tgt = last
                    last = tgt
                    groups[tgt].append(it)
                    if tgt != m:
                        self.stats["%s lines moved" % fname] += sum(1 for x in it.lines if not is_comment(x))
                if not groups:                     # a file with a header and no entries stays with the module
                    groups[self.succ[m]] = []
                for tgt, its in groups.items():
                    per[(tgt, fname)].append((self.order[m] if m != tgt else -1, its))
        for (tgt, fname), sources in per.items():
            items = merge_sources(sources)
            out = list(headers.get(fname, [])) if fname in GENERATED else []
            for it in items:
                out += it.lines
            write_text(os.path.join(mdir, tgt, fname), join(out))

    # ------------------------------------------------------------------ symbols
    def move_symbols(self, sdb, mdir, old_mods):
        gdir = os.path.join(sdb, "global")
        kinds = {"ram.txt": "ram", "structs.txt": "structs", "consts.txt": "consts"}
        # who declares which scope (context.txt / context.auto.txt, by address)
        scope_mods = collections.defaultdict(collections.Counter)     # scope -> {module: bytes of code}
        for c in self.db1.contexts:
            sc = c.regs.get("scope")
            if sc:
                for n in self.new:
                    lo, hi = max(c.start, n.start), min(c.end, n.end)
                    if lo < hi:
                        for x in sc.lstrip("+").split(","):
                            scope_mods[x.lstrip("+")][n.module] += hi - lo
        labels_by_name = {lb.name: a for a, lb in self.db1.labels.items() if lb.name}
        # struct users from database files: of=, include=, data `struct of=`, context X=/Y=/D=
        extra_users = collections.defaultdict(set)
        for d in self.db1.data:
            if d.type == "struct" and "of" in d.args:
                extra_users[d.args["of"]].add(self.module_of(d.start))
        for c in self.db1.contexts:
            for k in ("X", "Y", "D"):
                v = c.regs.get(k)
                if v:
                    for alt in v.split("|"):
                        extra_users[alt.split(":")[0]].add(self.module_of(c.start))

        # a struct included by another one is used wherever the including struct is
        for st in self.db1.structs.values():
            inc = st.include.name if hasattr(st.include, "name") else st.include
            if inc:
                extra_users[inc] |= set(mm for mm, ws in self.words.items() if st.name in ws)
        for fname in SYMBOL_FILES:
            kind = kinds[fname]
            sources = []                           # (module or None for global, [Item])
            gpath = os.path.join(gdir, fname)
            if os.path.isfile(gpath):
                sources.append((None, parse_symbols(gpath, kind)))
            for m in old_mods:
                p = os.path.join(mdir, m, fname)
                if os.path.isfile(p):
                    sources.append((m, parse_symbols(p, kind)))
            # unify duplicates (same name; for RAM also the same address)
            first = {}
            for m, items in sources:
                keep = []
                for it in items:
                    it.src = m
                    dk = None
                    if kind == "ram" and it.name and it.key is not None:
                        dk = (it.name, it.key)
                    elif kind == "consts" and it.name:
                        dk = it.name
                    if dk is not None and dk in first:
                        f = first[dk]
                        if self.same_entry(kind, f, it):
                            extra = [x for x in it.lines if is_comment(x) and x.strip() and x not in f.lines]
                            if len(self.entry_text(it)) > len(self.entry_text(f)):
                                # keep the fuller line (more key=value fields / longer note)
                                f.lines = [x for x in f.lines if is_comment(x)] + [x for x in it.lines if not is_comment(x)]
                                f.raw = it.raw
                            f.lines = extra + f.lines
                            self.stats["duplicate %s unified" % kind] += 1
                            self.notes.append("unified %s %s (%s and %s)" % (
                                kind, it.name, f.src or "global", m or "global"))
                            continue
                    if dk is not None:
                        first[dk] = it
                    keep.append(it)
                items[:] = keep
            if kind == "consts":
                for _m, items in sources:
                    for it in items:
                        if it.raw and len(it.raw) > 2 and not it.raw[2].startswith("#"):
                            extra_users["group:" + it.raw[2]] |= self.users_of(it.name)
            # placement
            placed = collections.defaultdict(list)     # target (None = global) -> [(order, src index, Item)]
            for si, (m, items) in enumerate(sources):
                for it in items:
                    tgt = self.place(kind, it, m, scope_mods, labels_by_name, extra_users)
                    if tgt != m:
                        self.stats["%s moved" % kind] += 1
                        if tgt is None:
                            self.stats["%s to db/global" % kind] += 1
                    order = -1 if tgt == m else (self.order.get(m, -2) if m is not None else -2)
                    placed[tgt].append((order, si, it))
            for m, _items in sources:
                if m is None:
                    os.remove(gpath)
                else:
                    os.remove(os.path.join(mdir, m, fname))
            for tgt, lst in placed.items():
                lst.sort(key=lambda x: (x[0], x[1]))
                out = []
                for _o, _si, it in lst:
                    out += it.lines
                path = gpath if tgt is None else os.path.join(mdir, tgt, fname)
                write_text(path, join(out))
            if kind == "ram":
                # struct users through of=Struct follow the RAM symbol's final module
                for tgt, lst in placed.items():
                    for _o, _si, it in lst:
                        if it.raw:
                            of = kv_of(it.raw[3:]).get("of")
                            if of:
                                extra_users[of].add(tgt if tgt is not None else "*global*")
            if kind == "structs":
                pass

    @staticmethod
    def entry_text(it):
        return " ".join(x.strip() for x in it.lines if not is_comment(x))

    def same_entry(self, kind, a, b):
        if kind == "ram":
            ta, tb = a.raw, b.raw
            if ta is None or tb is None:
                return False
            try:
                if dbmod.parse_num(ta[1]) != dbmod.parse_num(tb[1]):
                    return False
            except ValueError:
                return False
            ka, kb = kv_of(ta[3:]), kv_of(tb[3:])
            for k in ("scope", "in", "of"):
                if ka.get(k) != kb.get(k):
                    return False
            return True
        if kind == "consts":
            try:
                return dbmod.parse_num(a.raw[1]) == dbmod.parse_num(b.raw[1])
            except (ValueError, IndexError, TypeError):
                return False
        return False

    def place(self, kind, it, m, scope_mods, labels_by_name, extra_users):
        """Target module of a symbol item (None = db/global/)."""
        here = self.succ.get(m, m) if m is not None else None
        if it.name is None:
            return here
        if kind == "ram" and it.raw:
            kv = kv_of(it.raw[3:])
            if "in" in kv:
                mods = set()
                for spec in kv["in"].split(","):
                    a = labels_by_name.get(spec)
                    if a is None:
                        a = addr_token(spec)
                    mm = self.module_of(a)
                    if mm:
                        mods.add(mm)
                if len(mods) == 1:
                    return mods.pop()
                if len(mods) > 1:
                    return None            # a routine-local name shared by code of two modules
                return here
        if kind == "ram" and it.raw:
            sc = kv_of(it.raw[3:]).get("scope")
            if sc:
                # a scoped name goes with the code that declares the scope (context.txt scope=); when
                # the scope covers code of several modules, with the one that holds most of it
                mods = collections.Counter()
                for x in sc.split(","):
                    mods.update(scope_mods.get(x, {}))
                if mods:
                    return max(mods.items(), key=lambda kv: (kv[1], kv[0]))[0]
        users = self.users_of(it.name)
        if kind == "structs":
            users |= set(x for x in extra_users.get(it.name, ()) if x)
        if kind == "consts" and it.raw and len(it.raw) > 2 and not it.raw[2].startswith("#"):
            # a group of constants (an enum) stays together: the users of every member count
            users = set(extra_users.get("group:" + it.raw[2], ())) or users
        if "*global*" in users:
            return None
        if len(users) > 1:
            return None
        if len(users) == 1:
            return users.pop()
        return here

    def users_of(self, name):
        return set(mm for mm, ws in self.words.items() if name in ws)

    # ------------------------------------------------------------------ docs
    def move_docs(self, old_mods):
        ddir = os.path.join(ROOT, "docs", "modules")
        if not os.path.isdir(ddir):
            return
        sh = shares(self.old, self.new)
        ranges = collections.defaultdict(list)
        for n in self.new:
            ranges[n.module].append(n)
        incoming = collections.defaultdict(list)   # new module -> [(old module, text)]
        pointers = collections.defaultdict(list)   # new module -> [old module whose notes went elsewhere]
        for m in old_mods:
            if m in self.new_mods and self.succ[m] == m:
                continue
            path = os.path.join(ddir, m + ".md")
            tgt = self.succ[m]
            for nm in sh.get(m, {}):
                if nm != tgt:
                    pointers[nm].append(m)
            if not os.path.isfile(path):
                continue
            incoming[tgt].append((m, read_lines(path)))
            os.remove(path)
            self.stats["docs merged"] += 1
        old_ranges = collections.defaultdict(list)
        for o in self.old:
            old_ranges[o.module].append(o)
        for nm in self.new_mods:
            path = os.path.join(ddir, nm + ".md")
            body = read_lines(path) if os.path.isfile(path) else []
            if not body:
                body = ["# Module `%s`" % nm, "", "Files (db/modules.txt):", ""]
                for n in ranges[nm]:
                    body.append("- `src/%s` (`%s-%s`)" % (n.path, fa(n.start), fa(n.end)))
            for om in sorted(pointers.get(nm, []), key=lambda x: self.order.get(x, 0)):
                if self.succ[om] == nm:
                    continue
                body += ["", "Part of the old module `%s` is in this module; its notes are in "
                         "`docs/modules/%s.md`." % (om, self.succ[om])]
            for om, text in sorted(incoming.get(nm, []), key=lambda x: self.order.get(x[0], 0)):
                parts = ", ".join("`%s` %s" % (k, self.fmt_ranges(k, old_ranges[om])) for k in
                                  sorted(sh[om], key=lambda k: -sh[om][k]))
                body += ["", "## Notes of the old module `%s`" % om, "",
                         "Written when the code was the placeholder module `%s` (%s); those ranges are now in %s." % (
                             om, ", ".join("`%s-%s`" % (fa(o.start), fa(o.end)) for o in old_ranges[om]), parts), ""]
                for ln in text:
                    body.append("#" + ln if ln.startswith("#") else ln)
            write_text(path, join(body))

    def fmt_ranges(self, nm, olds):
        out = []
        for n in self.new:
            if n.module != nm:
                continue
            for o in olds:
                lo, hi = max(o.start, n.start), min(o.end, n.end)
                if lo < hi:
                    out.append("`%s`" % n.path)
                    break
        return "(" + ", ".join(out) + ")"

    def repoint_doc_links(self, old_mods):
        gone = {m: self.succ[m] for m in old_mods if m not in self.new_mods}
        if not gone:
            return

        def fix(text):
            return DOC_RE.sub(lambda mo: "docs/modules/%s.md" % gone.get(mo.group(1), mo.group(1)), text)
        from snesdis.source import relayout_text
        ignored = [os.path.normcase(os.path.join(ROOT, p)) for p in relayout_text.git_ignored(ROOT)]
        targets = [os.path.join(ROOT, "CLAUDE.md")]
        for top in (os.path.join(ROOT, "docs"), DB):
            for dp, dn, fn in os.walk(top):
                if any(os.path.normcase(dp) == p or os.path.normcase(dp).startswith(p + os.sep) for p in ignored):
                    continue    # files git ignores (local notes) are not part of the tree
                for f in fn:
                    if f.endswith((".md", ".txt")) and os.path.normcase(os.path.join(dp, f)) not in ignored:
                        targets.append(os.path.join(dp, f))
        for p in targets:
            try:
                with open(p, "r", encoding="utf-8", newline="") as f:
                    t = f.read()
            except (OSError, UnicodeDecodeError):
                continue
            t2 = fix(t)
            if t2 != t:
                with open(p, "w", encoding="utf-8", newline="") as f:
                    f.write(t2)
                self.stats["doc links repointed (files)"] += 1

    # ------------------------------------------------------------------ report
    def summary(self, old_mods, new_mods):
        created = [m for m in new_mods if m not in old_mods]
        removed = [m for m in old_mods if m not in new_mods]
        print("relayout: %d source files in %d modules (was %d files)" % (len(self.new), len(new_mods), len(self.old)))
        print("  modules created: %s" % (", ".join(created) or "none"))
        print("  modules removed: %s" % (", ".join(removed) or "none"))
        for k in sorted(self.stats):
            print("  %-34s %d" % (k, self.stats[k]))
        if not self.stats:
            print("  nothing moved")
        for n in self.notes:
            print("  " + n)


def git_dirty():
    try:
        out = subprocess.run(["git", "status", "--porcelain", "--", "db", "docs", "CLAUDE.md"], cwd=ROOT,
                             capture_output=True, text=True, check=True).stdout
    except (OSError, subprocess.CalledProcessError):
        return None
    return [ln for ln in out.splitlines() if ln.strip()]


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--check", action="store_true", help="work on the copy in build/relayout/ only")
    ap.add_argument("--force", action="store_true", help="run on a dirty git tree")
    ap.add_argument("--table", action="store_true", help="print the old -> new module table and stop")
    args = ap.parse_args(argv)
    if not os.path.isfile(SPEC):
        die("no %s" % rel(SPEC))
    if not (args.check or args.table or args.force):
        dirty = git_dirty()
        if dirty is None:
            die("cannot run git status; use --force to run anyway")
        if dirty:
            print("\n".join("  " + d for d in dirty[:20]))
            die("db/, docs/ or CLAUDE.md has uncommitted changes (commit them or use --force)")
    return Relayout(args).run()

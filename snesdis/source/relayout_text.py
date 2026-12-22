#!/usr/bin/env python3
"""After tools/dis/relayout.py: rewrite the old module names in the text (and, on request, write the
docs/modules/ page of a new module).

    python tools/dis/relayout_text.py --from REV            apply (REV = the commit before the relayout)
    python tools/dis/relayout_text.py --from REV --check    print what would change, write nothing
    python tools/dis/relayout_text.py --from REV --list     print every rewritten mention (old -> new, file:line)
    python tools/dis/relayout_text.py --from REV --new-docs also write docs/modules/<m>.md for a module
                                                            that has no page yet (step 1 below)

The docs/modules/ pages are hand-written: by default step 1 is not run and no page is
written or removed. --new-docs runs it only for modules without a page; an existing page is never
overwritten and no old page is removed (step 2 still rewrites old module names in every page).

REV is a git revision whose db/modules.txt and docs/modules/ are those of the placeholder modules
(`ui_1`, `engine_3`, `module_e_2`, ...): during the final application it is HEAD, since relayout.py
leaves its result uncommitted. The new module map is the current db/modules.txt. Re-running with the
same REV gives the same result.

1. **docs/modules/ (only with --new-docs, only for modules without a page).** Every old docs/modules/<old>.md (read from REV) is cut into its sections (`##`
   headings, with everything under them) and the text before the first section. A section goes to
   the new module that owns its subject: the addresses it names (`C1:E77B`, a bank-less `E753-F403`
   in backquotes, which is read in the old module's banks) and the routines and tables it names,
   counted where they lie inside the old module's ranges, else anywhere in the ROM. A section whose
   votes are split (no module has 60 %) is cut further into paragraphs, list items and table rows,
   each placed by its own votes (none: with the block before it). Text that names nothing goes to the
   old module's successor (the new module that received most of its labels). db/relayout_docs.txt
   can force the target of a section or drop a block (see the file). Bank-less addresses in the moved
   text are written with their bank. Each new module gets docs/modules/<module>.md: a title and the
   description and file list from db/layout.txt, the moved paragraphs, then the moved sections in
   address order; sections with the same heading are merged. The docs of modules that existed
   before (boot, data, sound) keep their own text first. Old docs/modules/<old>.md files are removed.
2. **Old names in the text.** In db/ (except the layout files), docs/ (except the old -> new table
   of docs/layout.md), tools/ (except tools/snesdis/) and
   CLAUDE.md, every mention of an old module (`engine_3`, `module_e`, `object_2-4`, the modules
   `header` and `misc` in paths) and of an old source file (`engine/engine_c0d1fe.s`, the stem
   `engine_c0d1fe`, `data/bank_c8_0000.s`) is replaced by the new module or file that holds the
   thing the line talks about: the addresses and names on the same line that lie in the old
   module (or file), then those of the paragraph or database entry, then -- in db/modules/<m>/ and
   docs/modules/<m>.md -- the module <m> when it received part of the old one, then the successor
   (for a file: the new file with most of the old file's bytes).
"""
import argparse
import collections
import bisect
import os
import re
import subprocess
import sys

from snesdis import profile as gameprofile
from snesdis.c816 import to_off, canon, fa, parse_addr, parse_range
from snesdis.mapping import M

ROOT = gameprofile.current().root
OVERRIDES = os.path.join(ROOT, "db", "relayout_docs.txt")

FULL_RE = re.compile(r"(?<![0-9A-Za-z_$#])([0-9A-Fa-f]{2}):([0-9A-Fa-f]{4})(?![0-9A-Za-z])")
AUTO_RE = re.compile(r"\b(?:sub|loc|data|ptr|tbl|table|entry)_([0-9A-Fa-f]{6})\b")
SHORT_RE = re.compile(r"(?<![0-9A-Za-z_$#:+])([0-9A-F]{4})(?![0-9A-Za-z:])")
WORD_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
TICK_RE = re.compile(r"`[^`\n]*`")

SKIP_DIRS = ("tools/snesdis", "tools/ext", "build", "assets", "src", ".git")
SKIP_FILES = ("db/relayout_docs.txt", "db/layout.txt", "db/modules.txt")
TEXT_EXT = (".txt", ".md", ".py", ".inc", ".cfg", ".lua")


def die(msg):
    print("relayout_text: error: " + msg)
    sys.exit(1)


def rel(p):
    return os.path.relpath(p, ROOT).replace("\\", "/")


def git_show(rev, path):
    try:
        return subprocess.run(["git", "show", "%s:%s" % (rev, path)], cwd=ROOT, capture_output=True,
                              check=True).stdout.decode("utf-8")
    except subprocess.CalledProcessError:
        return None


def git_ls(rev, path):
    out = subprocess.run(["git", "ls-tree", "--name-only", "%s:%s" % (rev, path)], cwd=ROOT,
                         capture_output=True, text=True)
    return out.stdout.split() if out.returncode == 0 else []


def read(path):
    with open(path, "r", encoding="utf-8", newline="") as f:
        return f.read()


def write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)


# ------------------------------------------------------------------------------------ maps
class MapLine:
    __slots__ = ("start", "end", "module", "path")

    def __init__(self, start, end, module, path):
        self.start, self.end, self.module, self.path = start, end, module, path


def parse_map(text):
    out = []
    for ln in text.splitlines():
        s = ln.strip()
        if not s or s.startswith("#") or s.startswith("extra"):
            continue
        t = s.split()
        a, e = parse_range(t[0])
        out.append(MapLine(a, e, t[1], t[2]))
    return out


def parse_layout_meta(path):
    """db/layout.txt -> ({module: description}, {file: description})."""
    mods, files = {}, {}
    if not os.path.isfile(path):
        return mods, files
    for ln in read(path).splitlines():
        s = ln.strip()
        if s.startswith("module "):
            t = s.split(None, 2)
            if len(t) == 3:
                mods[t[1]] = t[2]
            continue
        if not s or s.startswith("#"):
            continue
        body, _, note = ln.partition(" #")
        t = body.split()
        if len(t) >= 3 and note.strip():
            files[t[2]] = note.strip()
    return mods, files


class Maps:
    def __init__(self, old, new, labels):
        self.old, self.new = old, new
        self.new_sorted = sorted(new, key=lambda x: x.start)
        self.new_starts = [x.start for x in self.new_sorted]
        self.labels = labels                     # name -> canonical address
        self.old_ranges = collections.defaultdict(list)
        for o in old:
            self.old_ranges[o.module].append((o.start, o.end))
        self.old_files = {o.path: o for o in old}
        self.old_stems = {os.path.splitext(os.path.basename(o.path))[0]: o for o in old}
        self.new_modules = []
        for n in new:
            if n.module not in self.new_modules:
                self.new_modules.append(n.module)
        # groups: module_e = module_e_1..3, ...
        self.groups = collections.defaultdict(list)
        for m in self.old_ranges:
            g = re.match(r"^(module_[a-z])_\d$", m)
            if g:
                self.groups[g.group(1)] += self.old_ranges[m]
        self.shares = collections.defaultdict(collections.Counter)
        for o in old:
            for n in new:
                lo, hi = max(o.start, n.start), min(o.end, n.end)
                if lo < hi:
                    self.shares[o.module][n.module] += hi - lo
        w = collections.defaultdict(collections.Counter)
        for name, a in labels.items():
            if name not in CODE_KINDS:
                continue                           # the successor is where the old module's code went
            om = self.old_module_of(a)
            nm = self.module_of(a)
            if om and nm:
                w[om][nm] += 1
        self.succ = {}
        for m, c in self.shares.items():
            src = w[m] if w.get(m) else c
            self.succ[m] = max(src.items(), key=lambda kv: (kv[1], kv[0] == m))[0]
        for g in self.groups:
            c = collections.Counter()
            for m in self.old_ranges:
                if m.startswith(g + "_"):
                    c.update(w[m] or self.shares[m])
            self.succ[g] = c.most_common(1)[0][0]
        self.old_names = sorted([m for m in self.old_ranges if m not in self.new_modules] +
                                list(self.groups), key=len, reverse=True)

    def line_of(self, a):
        if a is None:
            return None
        i = bisect.bisect_right(self.new_starts, a) - 1
        if i >= 0 and self.new_sorted[i].start <= a < self.new_sorted[i].end:
            return self.new_sorted[i]
        return None

    def module_of(self, a):
        ln = self.line_of(a)
        return ln.module if ln else None

    def old_module_of(self, a):
        for o in self.old:
            if o.start <= a < o.end:
                return o.module
        return None

    def span(self, old, new):
        """`C0:D1FE-FFB0`: from the first to the last byte of the old module that `new` received
        (several pieces when they are in different banks)."""
        parts = []
        for o in self.old:
            if o.module != old:
                continue
            for n in self.new:
                lo, hi = max(o.start, n.start), min(o.end, n.end)
                if lo < hi and n.module == new:
                    parts.append((lo, hi))
        if not parts:
            return None
        parts.sort()
        groups = []
        for lo, hi in parts:
            if groups and (groups[-1][1] >> 16) == (lo >> 16):
                groups[-1][1] = max(groups[-1][1], hi)
            else:
                groups.append([lo, hi])
        return "`, `".join(short_range(lo, hi) for lo, hi in groups)

    def ranges(self, name):
        if name in self.groups:
            return self.groups[name]
        m = re.match(r"^object_(\d)-(\d)$", name)
        if m:
            r = []
            for k in range(int(m.group(1)), int(m.group(2)) + 1):
                r += self.old_ranges.get("object_%d" % k, [])
            return r
        return self.old_ranges.get(name, [])

    def successor(self, name):
        if name in self.succ:
            return self.succ[name]
        m = re.match(r"^object_(\d)-(\d)$", name)
        if m:
            c = collections.Counter()
            for k in range(int(m.group(1)), int(m.group(2)) + 1):
                c[self.succ.get("object_%d" % k)] += 1
            return c.most_common(1)[0][0]
        return None

    # -------------------------------------------------------------- addresses named in a text
    def addresses(self, text, short_ranges=None):
        """Canonical addresses named in `text`: full addresses, automatic names, known label names,
        and (with short_ranges) bank-less 4-digit addresses in backquotes inside those ranges."""
        out = []
        for m in FULL_RE.finditer(text):
            a = canon_of(int(m.group(1) + m.group(2), 16))
            if a is not None:
                out.append(a)
        for m in AUTO_RE.finditer(text):
            a = canon_of(int(m.group(1), 16))
            if a is not None:
                out.append(a)
        for w in WORD_RE.findall(text):
            a = self.labels.get(w)
            if a is not None:
                out.append(a)
        if short_ranges:
            for t in TICK_RE.findall(text):
                for m in SHORT_RE.finditer(t):
                    a = resolve_short(int(m.group(1), 16), short_ranges)
                    if a is not None:
                        out.append(a)
        return out

    def votes(self, text, ranges, short=False):
        """-> (Counter of new modules for addresses inside `ranges`, Counter for all ROM code addresses)."""
        inside, anywhere = collections.Counter(), collections.Counter()
        for a in self.addresses(text, ranges if short else None):
            m = self.module_of(a)
            if m is None:
                continue
            if any(s <= a < e for s, e in ranges):
                inside[m] += 1
            elif M.rom_off(a) is not None and m != gameprofile.current().data_module:
                anywhere[m] += 1
        return inside, anywhere


def canon_of(a):
    if a >= 0x7E0000 and a < 0x800000:
        return a                                   # boot program / RAM: kept as it is
    o = to_off(a)
    return canon(o) if o is not None else None


def short_range(lo, hi):
    """C0:D1FE-FFB0, or C0:FFB0-C1:0000 when the end is in the next bank."""
    if ((hi - 1) >> 16) == (lo >> 16) and (hi & 0xFFFF):
        return "%s-%04X" % (fa(lo), hi & 0xFFFF)
    return "%s-%s" % (fa(lo), fa(hi))


def resolve_short(v, ranges):
    hits = set()
    for s, e in ranges:
        for b in range(s >> 16, ((e - 1) >> 16) + 1):
            a = (b << 16) | v
            if s <= a < e:
                hits.add(a)
    return hits.pop() if len(hits) == 1 else None


CODE_KINDS = set()


def load_labels(root):
    """name -> canonical address, from every labels.txt of the database (CODE_KINDS gets the names
    of routines and entries)."""
    out = {}
    for dp, _dn, fn in os.walk(os.path.join(root, "db")):
        for f in fn:
            if f != "labels.txt":
                continue
            for ln in read(os.path.join(dp, f)).splitlines():
                t = ln.split()
                if len(t) < 3 or ln.startswith("#") or t[1] == "local":
                    continue
                try:
                    a = canon_of(parse_addr(t[0]))
                except ValueError:
                    continue
                if a is not None and re.match(r"^[A-Za-z_]\w*$", t[2]):
                    out.setdefault(t[2], a)
                    if t[1] in ("routine", "entry"):
                        CODE_KINDS.add(t[2])
    return out


def pick(counter, prefer):
    if not counter:
        return None
    best = max(counter.values())
    tops = sorted(m for m, c in counter.items() if c == best)
    return prefer if prefer in tops else tops[0]


# ------------------------------------------------------------------------------------ docs
class Block:
    def __init__(self, lines, kind="text", header=None):
        self.lines, self.kind, self.header = lines, kind, header
        self.target = None
        self.tight = False                         # follows the block before it without a blank line
        self.prev = None                           # the block before it in the old doc


def md_blocks(lines):
    """Paragraphs, list items (with their indented continuation) and table rows (kind 'row', with
    the table's header rows in .header)."""
    out, cur = [], []
    gap = [True]

    def flush():
        if cur:
            b = Block(list(cur))
            b.tight = not gap[0]
            out.append(b)
            cur.clear()
            gap[0] = False
    i = 0
    fence = False
    while i < len(lines):
        ln = lines[i]
        if ln.startswith("```"):
            if not fence:
                flush()
            cur.append(ln)
            fence = not fence
            if not fence:
                flush()
            i += 1
            continue
        if fence:
            cur.append(ln)
            i += 1
            continue
        if not ln.strip():
            flush()
            gap[0] = True
            i += 1
            continue
        if ln.startswith("|"):
            flush()
            tbl = []
            while i < len(lines) and lines[i].startswith("|"):
                tbl.append(lines[i])
                i += 1
            if len(tbl) >= 3 and re.match(r"^\|[\s:|-]+\|?\s*$", tbl[1]):
                head = tbl[:2]
                for r in tbl[2:]:
                    out.append(Block([r], "row", head))
            else:
                out.append(Block(tbl))
            continue
        if re.match(r"^(\s{0,1}[-*]|\d+\.)\s", ln) and cur and not re.match(r"^(\s{0,1}[-*]|\d+\.)\s", cur[0]) \
                and not cur[-1].rstrip().endswith(":"):
            flush()
        elif re.match(r"^([-*]|\d+\.)\s", ln) and cur and re.match(r"^([-*]|\d+\.)\s", cur[0]):
            flush()
        cur.append(ln)
        i += 1
    flush()
    for a, b in zip(out, out[1:]):
        b.prev = a
    return out


def render_blocks(blocks):
    """Blocks back to lines: a blank line between blocks, table rows of one table kept together."""
    out = []
    prev = None
    for b in blocks:
        if b.kind == "row":
            if prev is not None and prev.kind == "row" and prev.header == b.header:
                out += b.lines
            else:
                if out:
                    out.append("")
                out += b.header + b.lines
        else:
            if out and not (b.tight and b.prev is prev):
                out.append("")
            out += b.lines
        prev = b
    return out


def tight_lists(blocks):
    """List items that were one list stay one list (no blank line between items)."""
    return blocks


def split_md(text):
    """-> (title line, intro lines, [(heading line, body lines)])."""
    lines = text.splitlines()
    title = None
    intro, secs = [], []
    cur = None
    fence = False
    for ln in lines:
        if ln.startswith("```"):
            fence = not fence
        if not fence and ln.startswith("# ") and title is None and not intro and cur is None:
            title = ln
            continue
        if not fence and ln.startswith("## "):
            cur = (ln, [])
            secs.append(cur)
            continue
        (cur[1] if cur else intro).append(ln)
    return title, intro, secs


LATE_RE = re.compile(r"^(not understood|not done|not covered|unknowns|left automatic|still automatic|"
                     r"bugs|original (bugs|slips|oddities)|bugs / oddities|tracer notes|code-map corrections)")


def heading_key(h):
    s = re.sub(r"^#+\s*", "", h)
    s = re.sub(r"\s*\(`[^`]*`\)\s*$", "", s)
    s = re.sub(r"\s*\([^)]*\)\s*$", "", s)
    return s.strip().lower()


def bank_short(text, ranges, maps):
    """Write bank-less 4-digit addresses in backquotes with their bank (`E753-F403` -> `C1:E753-F403`)."""
    def fix_tick(mt):
        t = mt.group(0)

        def rep(m):
            v = int(m.group(1), 16)
            a = resolve_short(v, ranges)
            if a is None:
                return m.group(0)
            st = m.start()
            if st > 0 and t[st - 1] in "-/":       # the end of a range or a list: keep it short
                return m.group(0)
            return "%02X:%s" % (a >> 16, m.group(1))
        return SHORT_RE.sub(rep, t)
    return TICK_RE.sub(fix_tick, text)


STRIP = []                                         # [(old module or *, regex, replacement)]


def load_overrides():
    """db/relayout_docs.txt -> ({(old, heading key): target}, [(old, regex)] blocks to drop)."""
    force, drop = {}, []
    if not os.path.isfile(OVERRIDES):
        return force, drop
    for n, ln in enumerate(read(OVERRIDES).splitlines(), 1):
        s = ln.strip()
        if not s or s.startswith("#"):
            continue
        t = s.split(None, 2)
        if len(t) < 3:
            die("%s:%d: want <old module> <target|drop> <heading or regex>" % (rel(OVERRIDES), n))
        if t[1] == "drop":
            drop.append((t[0], re.compile(t[2])))
        elif t[1] == "strip":
            STRIP.append((t[0], re.compile(t[2]), ""))
        elif t[1] == "replace":
            rx, _, by = t[2].partition(" => ")
            STRIP.append((t[0], re.compile(rx.strip()), by.strip()))
        else:
            force[(t[0], heading_key(t[2]))] = t[1]
    return force, drop


def build_docs(maps, rev, root, meta_mods, meta_files, report):
    force, drop = load_overrides()
    used_force = set()
    ddir = os.path.join(root, "docs", "modules")
    old_docs = {}
    for f in git_ls(rev, "docs/modules"):
        if f.endswith(".md"):
            old_docs[f[:-3]] = git_show(rev, "docs/modules/" + f)
    incoming_intro = collections.defaultdict(list)   # new module -> [(order, Block)]
    incoming = collections.defaultdict(list)         # new module -> [(sort key, heading, [Block])]
    base = {}
    order = {m: i for i, m in enumerate(sorted(maps.old_ranges, key=lambda m: min(maps.old_ranges[m])))}
    for om, text in sorted(old_docs.items(), key=lambda kv: order.get(kv[0], 999)):
        if om not in maps.old_ranges or om in maps.new_modules:
            base[om] = text                         # a module that keeps its name keeps its doc
            continue
        ranges = maps.old_ranges[om]
        succ = maps.successor(om)
        title, intro, secs = split_md(text)
        intro = [bank_short(x, ranges, maps) for x in intro]
        # the title's subject is the old module itself: it is not copied
        units = [(None, intro)] + [(bank_short(h, ranges, maps), [bank_short(x, ranges, maps) for x in b])
                                   for h, b in secs]
        for si, (head, body) in enumerate(units):
            blocks = [b for b in md_blocks(body)]
            kept = []
            for b in blocks:
                txt = "\n".join((b.header or []) + b.lines)
                if any(o in (om, "*") and rx.search(txt) for o, rx in drop):
                    report["doc blocks dropped"] += 1
                    continue
                kept.append(b)
            for b in kept:
                txt = "\n".join(b.lines)
                for o, rx, by in STRIP:
                    if o in (om, "*"):
                        txt = rx.sub(by, txt)
                b.lines = [x.rstrip() for x in txt.split("\n")]
            blocks = [b for b in kept if any(x.strip() for x in b.lines)]
            if head is not None and any(o in (om, "*") and rx.search(head) for o, rx in drop):
                report["doc sections dropped"] += 1
                continue
            if not blocks and head is None:
                continue
            key = (om, heading_key(head)) if head else (om, "*intro*")
            target = force.get(key)
            if target:
                used_force.add(key)
            whole = (head or "") + "\n" + "\n".join("\n".join(b.lines) for b in blocks)
            ins, anyw = maps.votes(whole, ranges, short=False)
            hin, hany = maps.votes(head or "", ranges)
            addrs = [a for a in maps.addresses(whole) if any(s <= a < e for s, e in ranges)]
            sortkey = min(addrs) if addrs else 1 << 30
            if target is None:
                if hin:
                    target = pick(hin, succ)
                else:
                    # votes inside the old module's ranges; names elsewhere in the ROM count only
                    # when there are a few of them and they agree
                    c = ins
                    if not c and sum(anyw.values()) >= 3:
                        c = anyw
                    if c:
                        top = pick(c, succ)
                        if c[top] >= 0.6 * sum(c.values()):
                            target = top
                        elif not ins:
                            target = succ
                    else:
                        target = succ
            if target is not None:
                for b in blocks:
                    b.target = target
            else:
                last = pick(ins or anyw, succ)
                for b in blocks:
                    bi, ba = maps.votes("\n".join(b.lines), ranges)
                    t = pick(bi or ba, last)
                    b.target = t or last
                    last = b.target
                report["doc sections split"] += 1
            tg = collections.Counter(b.target for b in blocks)
            report.decisions.append("%-11s %-45s -> %s   (votes in %s; elsewhere %s)" % (
                om, (head or "*intro*")[:45], ", ".join("%s %d" % kv for kv in tg.most_common()) or target,
                dict(ins), dict(anyw)))
            if head is None:
                for b in blocks:
                    incoming_intro[b.target].append(b)
                firsts = {}
                for b in blocks:
                    firsts.setdefault(b.target, b)
                for tgt, b in firsts.items():
                    span = maps.span(om, tgt)
                    if span and b.kind == "text":
                        b.lines[0] = "In `%s`: %s" % (span, b.lines[0])
                continue
            by = collections.OrderedDict()
            for b in blocks:
                by.setdefault(b.target, []).append(b)
            if not blocks:
                by[target or succ] = []
            for t, bl in by.items():
                ad = [a for a in maps.addresses("\n".join("\n".join(b.lines) for b in bl)) if maps.module_of(a) == t]
                incoming[t].append((min(ad) if ad else sortkey, si, head, bl))
            report["doc sections moved"] += 1
    for k in force:
        if k not in used_force:
            print("relayout_text: warning: %s: no section %r in docs/modules/%s.md" % (rel(OVERRIDES), k[1], k[0]))
    # write the new docs
    files_of = collections.defaultdict(list)
    for n in maps.new:
        files_of[n.module].append(n)
    written = {}
    for nm in maps.new_modules:
        lines = []
        if nm in base:
            title, intro, secs = split_md(base[nm])
            lines.append(title or "# Module `%s`" % nm)
            lines += intro
            sections = [(1 << 31, i, h, md_blocks(b)) for i, (h, b) in enumerate(secs)]
        else:
            d = meta_mods.get(nm)
            lines.append("# Module `%s`" % nm)
            lines.append("")
            if d:
                lines.append(d)
                lines.append("")
            lines.append("Files (ranges and contents: `docs/layout.md`):")
            lines.append("")
            for n in files_of[nm]:
                note = meta_files.get(n.path)
                lines.append("- `src/%s` (`%s-%s`)%s" % (n.path, fa(n.start), fa(n.end), (": " + note) if note else ""))
            sections = []
        if incoming_intro.get(nm):
            while lines and not lines[-1].strip():
                lines.pop()
            lines.append("")
            lines += render_blocks(incoming_intro[nm])
        merged = collections.OrderedDict()
        def late(head):                         # open questions and bugs come last
            return bool(LATE_RE.match(heading_key(head)))
        for key, si, head, bl in sections + sorted(incoming[nm], key=lambda x: (late(x[2]), x[0], x[1])):
            k = heading_key(head)
            if k in merged:
                merged[k][1].extend(bl)
            else:
                merged[k] = [head, list(bl)]
        for k, (head, bl) in merged.items():
            while lines and not lines[-1].strip():
                lines.pop()
            lines += ["", head, ""]
            lines += render_blocks(bl)
        while lines and not lines[-1].strip():
            lines.pop()
        written[os.path.join(ddir, nm + ".md")] = "\n".join(lines) + "\n"
    removed = [os.path.join(ddir, om + ".md") for om in old_docs if om not in maps.new_modules]
    return written, removed


# ------------------------------------------------------------------------------------ text rewrite
def build_name_re(maps):
    names = [re.escape(n) for n in maps.old_names if n not in ("header", "misc")]
    alt = "|".join(names + [r"object_\d-\d"])
    return re.compile(r"(?<![A-Za-z0-9_])(%s)(?![A-Za-z0-9_])(?!-\d)" % alt)


PATHMOD_RE = re.compile(r"(?<![A-Za-z0-9_./-])(header|misc)(?=/(?:[a-z_.]+\.txt|[a-z_0-9]+\.s)\b)")
OLDFILE_RE = re.compile(r"(?<![A-Za-z0-9_])(?:(?:src/)?([a-z_]+)/)?([a-z_]+?_(?:[0-9a-f]{6}|[0-9a-f]{2}_[0-9a-f]{4}))(\.s)?(?![A-Za-z0-9_])")
MODDOC_RE = re.compile(r"Module `(header|misc)`")


def file_module(path):
    """The module a database or doc file belongs to now (db/modules/<m>/..., docs/modules/<m>.md)."""
    r = rel(path)
    m = re.match(r"^db/modules/([^/]+)/", r) or re.match(r"^docs/modules/([^/]+)\.md$", r)
    return m.group(1) if m else None


def units_of(lines, is_md):
    """Index of the paragraph / database entry each line belongs to."""
    unit, u = [], 0
    for i, ln in enumerate(lines):
        if is_md:
            if not ln.strip() or ln.startswith("#"):
                u += 1
        else:
            pass
        unit.append(u)
        if not is_md and ln.strip() and not ln.lstrip().startswith("#"):
            u += 1                                 # an entry line ends its comment block
    return unit


def rewrite_text(maps, path, text, report, listing):
    lines = text.split("\n")
    is_md = path.endswith(".md")
    fmod = file_module(path)
    unit = units_of(lines, is_md)
    unit_text = collections.defaultdict(list)
    for i, ln in enumerate(lines):
        unit_text[unit[i]].append(ln)
    name_re = build_name_re(maps)

    def target_module(old, i):
        ranges = maps.ranges(old)
        succ = maps.successor(old)
        for txt in (lines[i], "\n".join(unit_text[unit[i]])):
            ins, _ = maps.votes(txt, ranges)
            if ins:
                return pick(ins, succ)
        if fmod and old in maps.shares and fmod in maps.shares[old]:
            return fmod
        if fmod and old not in maps.shares:      # a group (module_e) or a span (object_2-4)
            if any(fmod in maps.shares.get(m, {}) for m in maps.old_ranges if
                   any(r in maps.old_ranges[m] for r in ranges)):
                return fmod
        return succ

    def target_file(o, i):
        ranges = [(o.start, o.end)]
        for txt in (lines[i], "\n".join(unit_text[unit[i]])):
            for a in maps.addresses(txt):
                if o.start <= a < o.end:
                    ln = maps.line_of(a)
                    if ln:
                        return ln
        best = None
        for n in maps.new:
            ov = min(o.end, n.end) - max(o.start, n.start)
            if ov > 0 and (best is None or ov > best[0]):
                best = (ov, n)
        return best[1] if best else None

    out = []
    for i, ln in enumerate(lines):
        new = ln

        def file_rep(m):
            stem = m.group(2)
            o = maps.old_stems.get(stem)
            if o is None:
                return m.group(0)
            n = target_file(o, i)
            if n is None:
                return m.group(0)
            report["file mentions rewritten"] += 1
            listing.append("%s:%d: %s -> %s" % (rel(path), i + 1, m.group(0), n.path))
            pre = "src/" if m.group(0).startswith("src/") else ""
            return pre + n.path
        new = OLDFILE_RE.sub(file_rep, new)

        def name_rep(m):
            old = m.group(1)
            t = target_module(old, i)
            if t is None:
                return old
            report["module mentions rewritten"] += 1
            listing.append("%s:%d: %s -> %s" % (rel(path), i + 1, old, t))
            return t
        new = name_re.sub(name_rep, new)

        def path_rep(m):
            t = target_module(m.group(1), i)
            report["module mentions rewritten"] += 1
            listing.append("%s:%d: %s/ -> %s/" % (rel(path), i + 1, m.group(1), t))
            return t
        new = PATHMOD_RE.sub(path_rep, new)
        out.append(new)
    return "\n".join(out)


def git_ignored(root):
    """Paths git ignores (directories end without '/'): local files that are not part of the
    tree, such as private notes under docs/, are never rewritten or counted."""
    try:
        out = subprocess.run(["git", "-C", root, "ls-files", "--others", "--ignored", "--exclude-standard",
                              "--directory"], capture_output=True, text=True, check=True).stdout
    except (OSError, subprocess.CalledProcessError):
        return ()
    return tuple(x.rstrip("/") for x in out.splitlines() if x)


def text_targets(root):
    out = [os.path.join(root, "CLAUDE.md")]
    skip = SKIP_DIRS + git_ignored(root)
    for top in ("db", "docs", "tools"):
        for dp, dn, fn in os.walk(os.path.join(root, top)):
            r = rel(dp)
            if any(r == s or r.startswith(s + "/") for s in skip) or "__pycache__" in r:
                dn[:] = []
                continue
            for f in fn:
                p = os.path.join(dp, f)
                if f.endswith(TEXT_EXT) and rel(p) not in SKIP_FILES and rel(p) not in skip:
                    out.append(p)
    return out


def protect_layout_table(text):
    """docs/layout.md: the old -> new table keeps the old names."""
    m = re.search(r"\n## Old module names\n.*?(?=\n## |\Z)", text, re.S)
    return (text[:m.start()], m.group(0), text[m.end():]) if m else (text, "", "")


# ------------------------------------------------------------------------------------ main
class Report(collections.Counter):
    def __init__(self):
        super().__init__()
        self.decisions = []


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--from", dest="rev", required=True, help="revision with the old module map and docs")
    ap.add_argument("--check", action="store_true", help="write nothing")
    ap.add_argument("--list", action="store_true", help="print every rewritten mention")
    ap.add_argument("--new-docs", action="store_true",
                    help="write docs/modules/<m>.md for modules that have no page yet (never overwrites a page)")
    ap.add_argument("--no-docs", action="store_true", help=argparse.SUPPRESS)   # the default now; kept for old scripts
    args = ap.parse_args(argv)
    old_text = git_show(args.rev, "db/modules.txt")
    if old_text is None:
        die("no db/modules.txt at %s" % args.rev)
    old = parse_map(old_text)
    new = parse_map(read(os.path.join(ROOT, "db", "modules.txt")))
    if set(o.module for o in old) == set(n.module for n in new):
        die("db/modules.txt at %s has the same modules as the current one: run tools/dis/relayout.py first, "
            "and give --from the commit before it" % args.rev)
    maps = Maps(old, new, load_labels(ROOT))
    meta_mods, meta_files = parse_layout_meta(os.path.join(ROOT, "db", "layout.txt"))
    report = Report()
    listing = []
    changes = {}
    removed = []
    if args.new_docs and not args.no_docs:
        written, _removed = build_docs(maps, args.rev, ROOT, meta_mods, meta_files, report)
        changes.update({p: t for p, t in written.items() if not os.path.exists(p)})
    for p in sorted(set(text_targets(ROOT)) | set(changes)):
        if p in removed:
            continue
        t = changes.get(p)
        if t is None:
            try:
                t = read(p)
            except (OSError, UnicodeDecodeError):
                continue
        if rel(p) == "docs/layout.md":
            a, keep, b = protect_layout_table(t)
            t2 = rewrite_text(maps, p, a, report, listing) + keep + rewrite_text(maps, p, b, report, listing)
        else:
            t2 = rewrite_text(maps, p, t, report, listing)
        if p in changes or t2 != t:
            changes[p] = t2
    n = 0
    for p, t in sorted(changes.items()):
        try:
            same = read(p) == t
        except OSError:
            same = False
        if same:
            continue
        n += 1
        if not args.check:
            write(p, t)
    gone = [p for p in removed if os.path.isfile(p)]
    for p in gone:
        if os.path.isfile(p):
            n += 1
            if not args.check:
                os.remove(p)
    if args.list:
        print("\n".join(report.decisions))
        print("\n".join(listing))
    for k in sorted(report):
        print("  %-30s %d" % (k, report[k]))
    print("relayout_text: %d file(s) %s, %d old doc(s) removed" % (n, "would change" if args.check else "changed",
                                                                    len(gone)))
    return 0

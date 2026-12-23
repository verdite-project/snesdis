"""Services of the game that are called with COP #n or BRK #n, with their parameters behind the instruction (`db/services.txt`,
docs/database.md, "Service calls").

    cop $08 COP_IF_FLAG  flag:word,bits=FlagState,of=StoryFlag  target:code16

A line is a Form. From the forms come the `cop` lines the trace works with (service()), the calls of the program (find_calls()),
their text (Program and the generator), the macros they are written with (macros()), and the cross references.
"""
import bisect
import collections
import re

from snesdis.c816 import OPS, SOFT_INTERRUPTS, canon, fa, parse_num, to_off
from snesdis.mapping import M
from snesdis.model import packed

TYPES = {"byte": (1, False), "word": (2, False), "long": (3, False), "sbyte": (1, True), "sword": (2, True),
         "code16": (2, False), "code24": (3, False), "ptr16": (2, False), "ptr24": (3, False)}
WANT = ("want: cop|brk <n> <NAME> [when8[@N]=V|when16[@N]=V] [end] [<name>:<type>[,option...] ...], the type one of %s; docs/database.md, "
        "\"Service calls\"" % ", ".join(TYPES))
IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
MAX_LIST = 64                                       # words of a list the trace reads before it gives up
RESERVED = {"a", "x", "y", "s"} | {op[0].lower() for op in OPS}      # what ca65 does not take as the name of a macro parameter

# one `cop` or `brk` line, or what a Form says to the trace. size: parameter bytes; code, data: [(offset, size)] of the addresses among
# them; returns: does the program go on behind them; mask of a list of words in front of them, or 0; when: None or (1|2, value of the
# byte or word, its offset); table: None or its kind; none: {offset: [(low, high)]} values that are no address; banks: {offset: bank, or
# ("at", offset of the byte that holds it)} of 16-bit addresses that are not in the bank of the program; partial: the rest of the
# parameters is told to the trace by other lines
Service = collections.namedtuple("Service", "size code data returns mask when table none banks partial",
                                 defaults=(0, None, None, {}, {}, False))


class Param:
    """name, type, size, signed. addr: an address (code: of code). bank: None = that of the program, a number, or the name of the
    parameter that holds it. lin: form of a packed pointer (packed.Form). mask: a list that ends with the first word without
    these bits. table: one address for each number from the first to the second byte. groups: [(constant group, mask or None, bits?)].
    fmt: (base, digits). none: [(low, high)] values that are no address. page: high byte of the register this is the low byte of."""
    __slots__ = ("name", "type", "size", "signed", "addr", "code", "bank", "lin", "mask", "table", "groups", "fmt", "none", "page", "cache",
                 "holds")

    def __init__(self, text):
        name, _, rest = text.partition(":")
        t, *opts = rest.split(",")
        if not IDENT.match(name) or t not in TYPES:
            raise ValueError("bad parameter %r" % text)
        self.name, self.type = name, t
        self.size, self.signed = TYPES[t]
        self.addr, self.code = t[-2:] in ("16", "24"), t.startswith("code")
        self.bank = self.lin = self.page = None
        self.mask, self.table, self.groups, self.none, self.cache = 0, False, [], [], {}
        self.fmt = (10, 0) if self.signed else (16, 2 * self.size)
        self.holds = ()                             # indices of the parameters whose bank this one is
        for o in opts:
            k, eq, v = o.partition("=")
            if k in ("dec", "bin", "hex", "hex1", "hex2", "hex3", "hex4", "hex5", "hex6") and not eq:
                self.fmt = {"d": (10, 0), "b": (2, 8 * self.size), "h": (16, int(k[3:] or 2 * self.size))}[k[0]]
            elif k == "of" and IDENT.match(v):
                self.groups.append((v, None, False))
            elif k == "bits" and IDENT.match(v.split("/")[0]):
                g, _, m = v.partition("/")
                self.groups.append((g, parse_num(m) if m else None, True))
            elif k == "bank" and self.addr and self.size == 2 and re.match(r"^[0-9A-Fa-f]{2}$", v):
                self.bank = int(v, 16)
            elif k == "bankat" and self.addr and self.size == 2 and IDENT.match(v):
                self.bank = v
            elif k == "lin" and t == "ptr24" and re.match(r"^[0-9A-Fa-f]{2}$", v):
                self.lin = packed.Form(int(v, 16))
            elif k == "none" and self.addr and v:
                lo, _, hi = v.partition("-")
                self.none.append((parse_num(lo), parse_num(hi or lo)))
            elif k == "list" and t == "word":
                self.mask = parse_num(v)
            elif k == "table" and not eq and self.addr:
                self.table = True
            elif k == "page" and t == "byte":
                self.page = parse_num(v)
            else:
                raise ValueError("bad option %r of the parameter %s" % (o, name))
        if sum(1 for g in self.groups if not g[2]) > 1:
            raise ValueError("the parameter %s has more than one of=" % name)

    def is_none(self, v):
        return any(lo <= v <= hi for lo, hi in self.none)

    def bank_text(self):
        return None if self.bank is None else "bankat=%s" % self.bank if isinstance(self.bank, str) else "bank=%02X" % self.bank


class Form:
    """One line of services.txt: op, n, name, when, returns, params, file, line."""
    __slots__ = ("op", "n", "name", "when", "returns", "params", "file", "line", "has_list", "has_table", "size", "at")

    def __init__(self, words, file, line):
        self.file, self.line = file, line
        self.op, self.n, self.name = SOFT_INTERRUPTS[words[0].lower()], parse_num(words[1]), words[2]
        if not 0 <= self.n <= 0xFF or not IDENT.match(self.name):
            raise ValueError("bad number or name")
        self.when, self.returns, self.params = None, True, []
        for w in words[3:]:
            m = re.match(r"^when(8|16)(?:@(\d+))?=(\S+)$", w)
            if w == "end" and self.returns:
                self.returns = False
            elif m and self.when is None:
                self.when = (int(m[1]) // 8, parse_num(m[3]), int(m[2] or 0))
            else:
                self.params.append(Param(w))
        ps = self.params
        names = [p.name for p in ps]
        if len(set(names)) != len(names):
            raise ValueError("two parameters have the same name")
        self.has_list, self.has_table = bool(ps and ps[0].mask), bool(ps and ps[-1].table)
        if any(p.mask for p in ps[1:]) or any(p.table for p in ps[:-1]):
            raise ValueError("a list comes first, a table last")
        fixed = ps[self.has_list:len(ps) - self.has_table]
        if self.has_table and [p.size for p in fixed[:2]] != [1, 1]:
            raise ValueError("in front of a table come its first and its last number, one byte each")
        self.at, at = {}, 0                         # {name: offset behind the list}
        for p in fixed + ps[len(ps) - self.has_table:]:
            self.at[p.name] = at
            at += p.size
        self.size = sum(p.size for p in fixed)
        for p in ps:
            if isinstance(p.bank, str):
                i = names.index(p.bank) if p.bank in names else None
                if i is None or ps[i].size != 1 or ps[i].mask:
                    raise ValueError("bankat=%s is not a parameter of one byte" % p.bank)
                ps[i].holds += (names.index(p.name),)

    @property
    def text(self):
        return "%s $%02X" % ("COP" if self.op else "BRK", self.n)

    def fits(self, img, at):
        """Is the condition true for the parameters at the offset `at` (behind a list)?"""
        if self.when is None:
            return True
        n, v, o = self.when
        return int.from_bytes(img[at + o:at + o + n], "little") == v

    def service(self):
        """What the trace needs of it."""
        fixed = [p for p in self.params if not p.mask and not p.table]
        own = [p for p in fixed if p.addr and p.lin is None and (p.code or p.bank is None)]
        banks = {self.at[p.name]: ("at", self.at[p.bank]) if isinstance(p.bank, str) else p.bank for p in own if p.bank is not None}
        last = self.params[-1] if self.has_table else None
        return Service(self.size, [(self.at[p.name], p.size) for p in own if p.code], [(self.at[p.name], p.size) for p in own if not p.code],
                       self.returns, self.params[0].mask if self.has_list else 0, self.when,
                       last.type if last is not None and last.bank is None and last.lin is None else None,
                       {self.at[p.name]: p.none for p in own if p.none}, banks, False)

    def fields(self, img, at):
        """Where the parameters of a call lie: ([(index of the Param, offset)], end offset), or None when the form is not for them."""
        out, o = [], at
        ps = self.params
        if self.has_list:
            for i in range(MAX_LIST + 1):
                out.append((0, o))
                o += 2
                if not int.from_bytes(img[o - 2:o], "little") & ps[0].mask:
                    break
            else:
                return None
        head = o
        if not self.fits(img, head):
            return None
        for i, p in enumerate(ps):
            if p.table:
                for _k in range(img[head + 1] - img[head] + 1):
                    out.append((i, o))
                    o += p.size
                if img[head + 1] < img[head]:
                    return None
            elif not p.mask:
                out.append((i, o))
                o += p.size
        return out, o


def same(a, b):
    """Do two Services say the same to the trace?"""
    return a._replace(code=sorted(a.code), data=sorted(a.data), partial=False) == b._replace(code=sorted(b.code), data=sorted(b.data), partial=False)


def merge(db):
    """The forms of services.txt as `cop` and `brk` lines, next to those of the seed files (db.services). A line there for a declared
    number must say the same, or be `partial`."""
    for key, lines in db.services.items():
        for s in lines:
            forms = db.forms.get(key)
            file, line = db.service_lines[key, s.when]
            what = "%s $%02X" % ("cop" if key[0] else "brk", key[1]) if key[1] is not None else "any"
            if s.partial and not forms:
                db.problem("error", file, line, "%s is `partial`, and db/services.txt does not declare it" % what)
            elif forms and s.partial:
                whole = [f.service() for f in forms]
                if not any(s.mask == w.mask and (s.size <= w.size or w.table) and set(s.code) <= set(w.code) for w in whole):
                    db.problem("error", file, line, "%s: these are not parameters that %s (services.txt:%d) begins with" % (
                        what, forms[0].name, forms[0].line))
            elif forms and not any(same(s, f.service()) for f in forms):
                db.problem("error", file, line, "%s is declared in another way as %s (services.txt:%d): remove this line, or write `partial` when "
                           "the trace learns the rest from other lines" % (what, forms[0].name, forms[0].line))
    for key, forms in db.forms.items():
        if any(s.partial for s in db.services.get(key, ())):
            continue
        lines = db.services.setdefault(key, [])
        for f in forms:
            s = f.service()
            if not any(s.when == o.when for o in lines):
                lines.append(s)


class Call:
    """One COP or BRK with a declared number. fields: [(Param, offset)]; end: offset behind the parameters; why: None, or why it
    cannot be written as one line."""
    __slots__ = ("off", "form", "fields", "end", "why")

    def __init__(self, off, form, fields, end, why=None):
        self.off, self.form, self.fields, self.end, self.why = off, form, fields, end, why

    @property
    def args(self):
        """The fields that have an argument in the source: a bank that belongs to an address (bankat=) has none."""
        return [t for t in self.fields if not t[0].holds]


def form_at(p, off):
    """(Form, fields, end) for the COP or BRK at off; (a Form, None, None) when none of its number fits."""
    ins = p.insn[off]
    forms = p.db.forms.get((ins.op, ins.val))
    if not forms:
        return None
    for f in sorted(forms, key=lambda f: f.when is None):
        got = f.fields(p.img, off + 2)
        if got is not None:
            return f, got[0], got[1]
    return forms[0], None, None


def other_banks(p):
    """Pointer fields the trace does not write into code.txt: data addresses in another bank than that of the program, and packed ones.
    As database.ptrfields: [(start, end, size, bank, file, line, lin)]."""
    want = {key for key, fs in p.db.forms.items() if any(q.addr and not q.code and (q.bank is not None or q.lin is not None) for f in fs for q in f.params)}
    out = []
    for off in p.insn_offs if want else ():
        ins = p.insn[off]
        if (ins.op, ins.val) not in want:
            continue
        f, fields, end = form_at(p, off)
        if fields is None or end > p.n or any(p.kind[off + 2:end]):
            continue
        at = {f.params[i].name: o for i, o in fields}
        for i, o in fields:
            q = f.params[i]
            if not q.addr or q.code or q.bank is None and q.lin is None:
                continue
            v = int.from_bytes(p.img[o:o + q.size], "little")
            if q.is_none(v):
                continue
            bank = p.img[at[q.bank]] if isinstance(q.bank, str) else q.bank
            s = canon(o)
            if q.size == 3 or to_off(bank << 16 | v) is not None:
                out.append((s, s + q.size, q.size, bank, f.file, f.line, q.lin))
    return out


def inside(p):
    """{offset: name of the service} of the parameters of the calls that can be one line: no place for a label of its own."""
    out = {}
    if p.db.forms:
        for off in p.insn_offs:
            if p.insn[off].op in (0x00, 0x02):
                got = form_at(p, off)
                if got and got[1] is not None and got[2] > off + 2 and not any(p.kind[off + 2:got[2]]) and got[2] <= p.region_of(off).offend:
                    out.update(dict.fromkeys(range(off + 2, got[2]), got[0].name))
    return out


def bad_pointer(p, o, sizes):
    """Is there a pointer at o that the declared parameters, {offset: (size, lin)}, cannot hold?"""
    t = p.param_target(o)
    return t is not None and sizes.get(o) != (t[0], t[4])


def find_calls(p):
    """{offset of a COP or BRK: Call} of a Program whose labels and pointer fields are known."""
    out = {}
    if not p.db.forms:
        return out
    kind, labels = p.kind, p.labels
    starts = set(to_off(a[0]) for a in p.db.aligns)
    codec = [(o, e) for (o, e, _a) in p.assets]             # by offset; no two overlap
    codec_at = [o for o, _e in codec]
    for off in p.insn_offs:
        ins = p.insn[off]
        if ins.op not in (0x00, 0x02):
            continue
        got = form_at(p, off)
        if got is None:
            continue
        form, fields, end = got
        if fields is None:
            out[off] = Call(off, form, (), off + 2, "no line of its number fits what follows it")
            continue
        c = out[off] = Call(off, form, [(form.params[i], o) for i, o in fields], end)
        if end == off + 2:
            continue
        reg = p.region_of(off)
        sizes = {o: (q.size, q.lin) for q, o in c.fields}
        if len(form.params) and form.has_list and form.has_table:
            c.why = "a list and a table together have no macro"
        elif end > reg.offend:
            c.why = "the parameters run over the edge of the file"
        elif any(kind[off + 2:end]):
            c.why = "code begins inside the parameters"
        elif any(o in labels or o in starts for o in range(off + 2, end)):
            c.why = "a label lies inside the parameters"
        elif any(bad_pointer(p, o, sizes) for o in range(off + 2, end)):
            c.why = "a pointer inside them is not where the declaration has an address, or not of its size"
        elif codec and codec_at[0] < end and codec[bisect.bisect_left(codec_at, end) - 1][1] > off + 2:
            c.why = "a codec range lies inside the parameters"
    return out


def arg_name(name):
    return name + "_" if name.lower() in RESERVED else name


def _row(p, arg):
    if p.holds:
        return "    .byte ^(%s)" % arg
    if p.lin is not None:
        return "    packedptr %s, $%02X" % (arg, p.lin.base)
    if p.size == 1:
        return "    .byte .lobyte(%s)" % arg if p.signed else "    .byte %s" % arg
    if p.size == 2:
        return "    .addr .loword(%s)" % arg if p.addr else "    .word .loword(%s)" % arg if p.signed or p.mask else "    .word %s" % arg
    return "    .faraddr %s" % arg


def _shape(form, n):
    """The parameters of a call with n arguments as [(Param, index of its argument)], or None. A bank that another parameter names
    (bankat=) has no argument of its own."""
    ps = _params(form, n + sum(1 for p in form.params if p.holds))
    if ps is None:
        return None
    index, i = {}, 0
    for k, p in enumerate(ps):
        if not p.holds:
            index[k] = i
            i += 1
    for k, p in enumerate(ps):
        if p.holds:
            index[k] = index[ps.index(form.params[p.holds[0]])]
    return [(p, index[k]) for k, p in enumerate(ps)]


def _params(form, n):
    fixed = [p for p in form.params if not p.mask and not p.table]
    more = n - len(fixed)
    if form.has_list or form.has_table:
        if more < form.has_list + form.has_table:
            return None
        if form.has_list and form.has_table:
            return None                             # which of them are the list is not to be seen: see macros()
        return form.params[:1] * more + fixed if form.has_list else fixed + form.params[-1:] * more
    return fixed if more == 0 else None


def _bytes(ps):
    return [(q.size, q.addr, q.lin, i) for q, i in ps]


def macros(forms, longest):
    """Lines of services.inc. forms: {(op, n): [Form]}; longest: {(op, n): the most arguments of a call}."""
    out = ["; Calls of the game's services (db/services.txt): COP #n or BRK #n and the parameters behind it."]
    for key in sorted(forms, key=lambda k: (-k[0], k[1])):
        fs = forms[key]
        bodies = {}                                 # number of arguments -> [(Form, parameters)]
        for f in fs:
            fixed = sum(1 for q in f.params if not (q.holds or q.mask or q.table))
            top = max(longest.get(key, 0), fixed + 8) if f.has_list or f.has_table else fixed
            for n in range(fixed, top + 1):
                ps = _shape(f, n)
                if ps is not None and _bytes(ps) not in [_bytes(b[1]) for b in bodies.get(n, ())]:
                    bodies.setdefault(n, []).append((f, ps))
        most = max(bodies, default=0)
        names = []
        one = len(bodies) == 1 and len(bodies[most]) == 1
        if one:
            names = [arg_name(q.name) for q, _i in bodies[most][0][1] if not q.holds]
        else:
            names = ["p%d" % (i + 1) for i in range(most)]
        out += ["", *(["; %s" % signature(f) for f in fs] if not one else []), ".macro %s %s" % (fs[0].name, ", ".join(names)) if names else ".macro %s" % fs[0].name,
                "    .byte $%02X, $%02X" % key]
        if one:
            out += [_row(q, names[i]) for q, i in bodies[most][0][1]]
        else:
            word = ".if"
            for n in sorted(bodies):
                alts = sorted(bodies[n], key=lambda b: b[0].when is None)
                for k, (f, ps) in enumerate(alts):
                    cond = ".paramcount = %d" % n
                    if k + 1 < len(alts):           # as many arguments as another form: the condition tells them apart
                        at, i = 0, 0
                        while f.when and at < f.when[2]:
                            at += ps[i][0].size
                            i += 1
                        cond = "(.paramcount = %d) .and ((%s) = $%02X)" % (n, names[ps[i][1]], f.when[1]) if f.when else cond
                    out.append("    %s %s" % (word, cond))
                    out += ["    " + _row(q, names[i]) for q, i in ps]
                    word = ".elseif"
            out += ["    .else", '        .error "%s: wrong number of parameters"' % fs[0].name, "    .endif"]
        out.append(".endmacro")
    return out


def signature(f):
    """`COP_X count, target` with what the parameters are, for people."""
    def one(p):
        return p.name + (".." if p.mask or p.table else "")
    cond = "" if f.when is None else "   when the %s%s is $%0*X" % (
        "byte" if f.when[0] == 1 else "word", " at %d" % f.when[2] if f.when[2] else "", 2 * f.when[0], f.when[1])
    return "%s %s%s%s" % (f.name, ", ".join(one(p) for p in f.params if not p.holds), cond, "" if f.returns else "   (does not go on)")


def group_table(db):
    """{group: ({value: name}, OR of the values)} of the constants (consts.txt)."""
    out = {}
    for c in db.consts.values():
        if c.group:
            g = out.setdefault(c.group, [{}, 0])
            g[0].setdefault(c.value, c.name)
            g[1] |= c.value
    return out


def number(v, fmt):
    base, digits = fmt
    if base == 10:
        return "%d" % v
    if base == 2:
        return "%%%s" % bin(v)[2:].zfill(digits)
    return "$%0*X" % (digits, v)


def split_value(v, p, groups):
    """The value of a parameter by its groups: [(group, value of that part, bits?)] in the order of the options."""
    masks = {}
    for g, m, bits in p.groups:
        if bits:
            masks[g] = groups[g][1] if m is None and g in groups else m or 0
    rest = v
    for m in masks.values():
        rest &= ~m
    return [(g, v & masks[g] if bits else rest, bits) for g, _m, bits in p.groups], rest


def value_text(v, p, groups):
    """A plain parameter as constants of its groups and, for what has no name, a number."""
    if p.signed and v >> 8 * p.size - 1:
        v -= 1 << 8 * p.size
    if not p.groups or v < 0:
        return number(v, p.fmt)
    parts, rest = split_value(v, p, groups)
    out = []
    for g, part, bits in parts:
        names = groups[g][0] if g in groups else {}
        if part in names:
            out.append(names[part])                 # also the name for "none of them"
        elif not bits:
            out.append(number(part, p.fmt))
        else:
            for c in sorted(names, key=lambda c: (-bin(c).count("1"), c)):
                if c and part & c == c:
                    out.append(names[c])
                    part &= ~c
            if part:
                out.append(number(part, p.fmt))
    if rest and all(g[2] for g in p.groups):
        out.append(number(rest, p.fmt))
    return " | ".join(out) or number(0, p.fmt)


def uses_of(p, group, value):
    """Calls with a parameter that holds this value of a constant group: [Call]. For a group of bits: those that have the bits."""
    groups = group_table(p.db)
    want = {key for key, fs in p.db.forms.items() if any(g[0] == group for f in fs for q in f.params for g in q.groups)}
    out = []
    for c in p.service_calls.values():
        if (c.form.op, c.form.n) in want and any(
                g == group and (part == value or bits and value and part & value == value)
                for q, o in c.fields if q.groups and not (q.addr and p.param_target(o))
                for g, part, bits in split_value(int.from_bytes(p.img[o:o + q.size], "little"), q, groups)[0]):
            out.append(c)
    return out


def unnamed_values(p, calls):
    """Values of `of=` groups without a constant: {(group, value): [Call]}."""
    groups = group_table(p.db)
    out = {}
    for c in calls:
        for q, o in c.fields:
            if not q.groups or q.addr and p.param_target(o):
                continue
            for g, part, bits in split_value(int.from_bytes(p.img[o:o + q.size], "little"), q, groups)[0]:
                if not bits and part not in groups.get(g, ({}, 0))[0]:
                    out.setdefault((g, part, q.fmt), []).append(c)
    return out


def lint(p):
    """-> [(severity, file, line, text)]: what services.txt names and nothing defines, calls that are not written as one line,
    addresses that stay numbers."""
    out = []
    groups = set(c.group for c in p.db.consts.values())
    used = {}
    for fs in p.db.forms.values():
        for f in fs:
            for q in f.params:
                for g, _m, bits in q.groups:
                    if g not in groups:
                        used.setdefault(g, []).append((f, bits))
    for g, fs in used.items():                      # numbers without names yet, but the same in several services: fine
        if len(fs) == 1 or any(bits for _f, bits in fs):
            out.append(("warning", fs[0][0].file, fs[0][0].line, "%s: no constant has the group %s (consts.txt)" % (fs[0][0].name, g)))
    raw, plain = {}, {}
    for c in p.service_calls.values():
        if c.why:
            raw.setdefault((c.form.name, c.why), []).append(c)
            continue
        for q, o in c.fields:
            if q.addr and p.param_target(o) is None:
                a = address(p, q, c, o)
                if a is not None and to_off(a) is not None and to_off(a) < M.size:
                    plain.setdefault((c.form, q.name), []).append(o)
    for (name, why), cs in sorted(raw.items()):
        out.append(("warning", None, 0, "%s: %d call(s) are written as bytes, because %s: %s%s" % (
            name, len(cs), why, ", ".join(fa(canon(c.off)) for c in cs[:6]), " ..." if len(cs) > 6 else "")))
    for (f, name), os_ in sorted(plain.items(), key=lambda kv: (kv[0][0].line, kv[0][1])):
        out.append(("warning", f.file, f.line, "%s: %d address(es) in %s stay numbers and do not follow a move (none= in services.txt for values "
                    "that are no address, else a ptrfield line): %s%s" % (f.name, len(os_), name, ", ".join(fa(canon(o)) for o in os_[:6]),
                                                                       " ..." if len(os_) > 6 else "")))
    return out


def address(p, q, c, o):
    """The 24-bit address a parameter names by its declaration, or None (packed pointers, none=)."""
    v = int.from_bytes(p.img[o:o + q.size], "little")
    if q.is_none(v) or q.lin is not None:
        return None
    if q.size == 3:
        return v
    if isinstance(q.bank, str):
        return next(p.img[i] for (r, i) in c.fields if r.name == q.bank) << 16 | v
    return (p.run_bank(c.off) if q.bank is None else q.bank) << 16 | v

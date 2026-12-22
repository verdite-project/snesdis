"""SPC700 assembler (ca65 has no SPC700 target, so the sound driver uses this).

    python tools/spc700/asm.py SOURCE.s -o OUT.bin [--sym OUT.sym] [--lst OUT.lst]

Source syntax follows ca65 where it can, with the usual Sony SPC700 mnemonics
(destination first):

    ; comment
    NAME = expr                 constant (also used for RAM variables and registers)
    Label:                      global label
    @local:                     cheap local label, visible between two global labels
    .org expr                   set the address; the first one is the load address, a later one goes forward and
                                fills up to it: .org expr, fill  ($00 without fill)
    .byte e, e, ...             bytes
    .word e, e, ...             16-bit little-endian words   (.addr is the same)
    .res n [, fill]             n filler bytes
    .include "file.s"           relative to the including file
    .assert expr, "message"     checked after the last pass; expr may compare: a <= b, a = b

    mov a, #$12     mov a, var     mov a, var+x     mov a, [ptr]+y     mov a, [ptr+x]
    mov a, (x)      mov (x)+, a    set1 flags.3     bbs flags.BIT_NAME, target
    mov1 c, addr.5  and1 c, /addr.5                 tcall 4     pcall $12

Direct page or absolute: like ca65, an operand that can be either is assembled as a
direct-page operand when its value is known when the line is read (every symbol in it
defined earlier) and fits in a byte; otherwise it is absolute.  "a:expr" forces the
absolute form.  The "<" (low byte) and ">" (high byte) operators are available, so a
page-1 variable used after SETP is written "<var".

Expressions: $hex, %binary, decimal, symbols, + - * / & | ^ << >> ~ unary - < >, ( ).
In .assert also = <> < > <= >=, which bind weaker than all others and give 1 or 0.
"""
import argparse
import os
import re
import sys

from snesdis.spc700.opcodes import OPCODES, SWAPPED, placeholders

RESERVED = {"a", "x", "y", "ya", "sp", "psw", "c"}


class AsmError(Exception):
    pass


# ----------------------------------------------------------------------------------------
# expressions

_TOKEN = re.compile(r"\s*(?:(\$[0-9A-Fa-f]+)|(%[01]+)|(\d+)|(@?[A-Za-z_][A-Za-z0-9_]*)|(<<|>>|<>|<=|>=|[-+*/&|^~<>=()]))")


class Unknown(Exception):
    """A symbol in the expression is not defined (yet)."""


def tokenize(text):
    pos = 0
    out = []
    text = text.strip()
    while pos < len(text):
        m = _TOKEN.match(text, pos)
        if not m:
            raise AsmError("bad expression: %r" % text)
        pos = m.end()
        if m.group(1):
            out.append(("n", int(m.group(1)[1:], 16)))
        elif m.group(2):
            out.append(("n", int(m.group(2)[1:], 2)))
        elif m.group(3):
            out.append(("n", int(m.group(3))))
        elif m.group(4):
            out.append(("s", m.group(4)))
        else:
            out.append(("o", m.group(5)))
    return out


class Parser:
    """Recursive-descent expression evaluator over a token list."""

    def __init__(self, toks, lookup, compare=False):
        self.t, self.i, self.lookup = toks, 0, lookup
        self.top = self.p_compare if compare else self.p_or

    def peek(self):
        return self.t[self.i] if self.i < len(self.t) else (None, None)

    def take(self, *ops):
        k, v = self.peek()
        if k == "o" and v in ops:
            self.i += 1
            return v
        return None

    def parse(self):
        v = self.top()
        if self.i != len(self.t):
            raise AsmError("unexpected %r in expression" % (self.peek()[1],))
        return v

    def _bin(self, sub, ops):
        v = sub()
        while True:
            o = self.take(*ops)
            if not o:
                return v
            r = sub()
            if o == "+":
                v += r
            elif o == "-":
                v -= r
            elif o == "*":
                v *= r
            elif o == "/":
                v //= r
            elif o == "&":
                v &= r
            elif o == "|":
                v |= r
            elif o == "^":
                v ^= r
            elif o == "<<":
                v <<= r
            elif o == ">>":
                v >>= r

    # only in .assert: elsewhere < and > are the byte operators
    def p_compare(self):
        v = self.p_or()
        o = self.take("=", "<>", "<", ">", "<=", ">=")
        if o:
            r = self.p_or()
            v = int({"=": v == r, "<>": v != r, "<": v < r, ">": v > r, "<=": v <= r, ">=": v >= r}[o])
        return v

    def p_or(self):
        return self._bin(self.p_xor, ("|",))

    def p_xor(self):
        return self._bin(self.p_and, ("^",))

    def p_and(self):
        return self._bin(self.p_shift, ("&",))

    def p_shift(self):
        return self._bin(self.p_add, ("<<", ">>"))

    def p_add(self):
        return self._bin(self.p_mul, ("+", "-"))

    def p_mul(self):
        return self._bin(self.p_unary, ("*", "/"))

    def p_unary(self):
        o = self.take("-", "~", "<", ">")
        if o == "-":
            return -self.p_unary()
        if o == "~":
            return ~self.p_unary()
        if o == "<":
            return self.p_unary() & 0xFF
        if o == ">":
            return (self.p_unary() >> 8) & 0xFF
        k, v = self.peek()
        if k == "n":
            self.i += 1
            return v
        if k == "s":
            if v in RESERVED:
                raise AsmError("register name %r used as a value" % v)
            self.i += 1
            return self.lookup(v)
        if self.take("("):
            v = self.top()
            if not self.take(")"):
                raise AsmError("missing )")
            return v
        raise AsmError("bad expression")


# ----------------------------------------------------------------------------------------
# instruction templates

def _compile_templates():
    """mnemonic -> list of (opcode, regex, kinds) ordered most-literal first."""
    table = {}
    for op, (mnem, tmpl) in enumerate(OPCODES):
        kinds = placeholders(tmpl)
        rx = ""
        i = 0
        n = 0
        t = tmpl.replace(" ", "")
        while i < len(t):
            if t[i] == "%":
                rx += "(?P<o%d>.+)" % n
                n += 1
                i += 2
            else:
                rx += re.escape(t[i])
                i += 1
        literal = len(t) - 2 * len(kinds)
        table.setdefault(mnem, []).append((op, re.compile("^" + rx + "$"), kinds, literal))
    for mnem in table:
        table[mnem].sort(key=lambda e: (-e[3], e[0]))
    return table


TEMPLATES = _compile_templates()

_SIZE = {"d": 1, "a": 2, "i": 1, "r": 1, "m": 2, "u": 1}


def split_args(text):
    """Split on commas that are outside quotes/parentheses."""
    out, depth, cur, quote = [], 0, "", False
    for ch in text:
        if ch == '"':
            quote = not quote
        if not quote:
            if ch in "([":
                depth += 1
            elif ch in ")]":
                depth -= 1
            elif ch == "," and depth == 0:
                out.append(cur.strip())
                cur = ""
                continue
        cur += ch
    if cur.strip():
        out.append(cur.strip())
    return out


class Line:
    __slots__ = ("file", "no", "text", "scope", "pc", "kind", "data")


class Assembler:
    def __init__(self):
        self.symbols = {}
        self.lines = []          # statements, in order
        self.org = None
        self.pc = None
        self.scope = ""
        self.asserts = []
        self.out = bytearray()

    # -- symbols ------------------------------------------------------------------------
    def _key(self, name, scope):
        return scope + name if name.startswith("@") else name

    def define(self, name, value, scope, where):
        if name in RESERVED:
            raise AsmError("%s: %r is a register name" % (where, name))
        k = self._key(name, scope)
        if k in self.symbols:
            raise AsmError("%s: symbol %r defined twice" % (where, name))
        self.symbols[k] = value

    def lookup_in(self, scope):
        def lookup(name):
            k = self._key(name, scope)
            if k not in self.symbols:
                raise Unknown(name)
            return self.symbols[k]
        return lookup

    def evaluate(self, text, scope, compare=False):
        return Parser(tokenize(text), self.lookup_in(scope), compare).parse()

    # -- pass 1 -------------------------------------------------------------------------
    def read(self, path):
        base = os.path.dirname(os.path.abspath(path))
        with open(path, "r", encoding="utf-8") as f:
            for no, raw in enumerate(f, 1):
                where = "%s:%d" % (os.path.basename(path), no)
                text = raw.split(";", 1)[0].rstrip() if '"' not in raw else self._strip_comment(raw)
                text = text.strip()
                if not text:
                    continue
                try:
                    self._statement(text, where, base)
                except AsmError as e:
                    raise AsmError("%s: %s" % (where, e)) from None

    @staticmethod
    def _strip_comment(raw):
        out, quote = "", False
        for ch in raw:
            if ch == '"':
                quote = not quote
            if ch == ";" and not quote:
                break
            out += ch
        return out.rstrip()

    def _need_pc(self):
        if self.pc is None:
            raise AsmError("no .org before the first output")

    def _add(self, where, kind, data, size):
        ln = Line()
        ln.file, ln.text, ln.scope, ln.pc, ln.kind, ln.data = where, None, self.scope, self.pc, kind, data
        self.lines.append(ln)
        self.pc += size

    def _statement(self, text, where, base):
        # labels (several may precede a statement on one line)
        while True:
            m = re.match(r"^(@?[A-Za-z_][A-Za-z0-9_]*):\s*", text)
            if not m:
                break
            self._need_pc()
            name = m.group(1)
            if not name.startswith("@"):
                self.scope = name
            self.define(name, self.pc, self.scope if name.startswith("@") else "", where)
            text = text[m.end():]
            if not text:
                return
        m = re.match(r"^(@?[A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.+)$", text)
        if m:
            try:
                v = self.evaluate(m.group(2), self.scope)
            except Unknown as e:
                raise AsmError("constant uses undefined symbol %s" % e) from None
            self.define(m.group(1), v, self.scope, where)
            return
        parts = text.split(None, 1)
        word = parts[0].lower()
        rest = parts[1].strip() if len(parts) > 1 else ""
        if word.startswith("."):
            self._directive(word, rest, where, base)
            return
        if word not in TEMPLATES:
            raise AsmError("unknown mnemonic %r" % parts[0])
        self._need_pc()
        self._instruction(word, rest, where)

    def _directive(self, word, rest, where, base):
        if word == ".org":
            args = split_args(rest)
            at, fill = (self.evaluate(a, self.scope) for a in (args + ["0"])[:2]) if 1 <= len(args) <= 2 else (None, 0)
            if at is None:
                raise AsmError(".org needs an address, and perhaps a filler byte")
            if self.org is None:
                self.org = self.pc = at
            elif at < self.pc:
                raise AsmError(".org $%04X lies before the current address $%04X" % (at, self.pc))
            else:
                self._add(where, "f", (at - self.pc, fill), at - self.pc)
        elif word == ".include":
            m = re.match(r'^"(.+)"$', rest)
            if not m:
                raise AsmError('.include needs "file"')
            self.read(os.path.join(base, m.group(1)))
        elif word in (".byte", ".word", ".addr"):
            self._need_pc()
            args = split_args(rest)
            if not args:
                raise AsmError("%s without values" % word)
            self._add(where, "b" if word == ".byte" else "w", args, len(args) * (1 if word == ".byte" else 2))
        elif word == ".res":
            self._need_pc()
            args = split_args(rest)
            n = self.evaluate(args[0], self.scope)
            fill = self.evaluate(args[1], self.scope) if len(args) > 1 else 0
            self._add(where, "f", (n, fill), n)
        elif word == ".assert":
            args = split_args(rest)
            self.asserts.append((args[0], args[1].strip('"') if len(args) > 1 else "assertion failed",
                                 self.scope, where))
        else:
            raise AsmError("unknown directive %s" % word)

    def _instruction(self, mnem, rest, where):
        text = re.sub(r"\s+", "", rest)
        if "." in text:                      # var.BIT_NAME -> var.3 (constant defined earlier)
            def bit(m):
                try:
                    v = self.evaluate(m.group(1), self.scope)
                except Unknown:
                    raise AsmError("bit name %r must be defined before it is used" % m.group(1)) from None
                if not 0 <= v <= 7:
                    raise AsmError("bit number %r out of range" % m.group(1))
                return ".%d" % v
            text = re.sub(r"\.([A-Za-z_][A-Za-z0-9_]*)", bit, text)
        cands = []
        for op, rx, kinds, _lit in TEMPLATES[mnem]:
            m = rx.match(text)
            if not m:
                continue
            exprs = [m.group("o%d" % i) for i in range(len(kinds))]
            ok = True
            forced = []
            vals = []
            for k, e in zip(kinds, exprs):
                bit = None
                if k == "m":
                    mm = re.match(r"^(.+)\.([0-7])$", e)
                    if not mm:
                        ok = False
                        break
                    e, bit = mm.group(1), int(mm.group(2))
                f = e.startswith("a:")
                if f:
                    e = e[2:]
                try:
                    Parser(tokenize(e), lambda name: 0).parse()      # syntax only
                except AsmError:
                    ok = False
                    break
                try:
                    v = self.evaluate(e, self.scope)
                except Unknown:
                    v = None
                forced.append(f)
                vals.append((e, v, bit))
            if ok:
                cands.append((op, kinds, vals, forced))
        if not cands:
            raise AsmError("cannot assemble %r" % (mnem + " " + rest))
        chosen = None
        if len(cands) == 1:
            chosen = cands[0]
        else:
            # the candidates differ only in direct-page versus absolute operands
            dp = [c for c in cands if "a" not in c[1]]
            ab = [c for c in cands if "a" in c[1]]
            if len(dp) != 1 or len(ab) != 1 or len(cands) != 2:
                raise AsmError("ambiguous instruction %r" % (mnem + " " + rest))
            idx = ab[0][1].index("a")
            _e, v, _b = dp[0][2][idx]
            if not dp[0][3][idx] and v is not None and 0 <= v <= 0xFF:
                chosen = dp[0]
            else:
                chosen = ab[0]
        op, kinds, vals, forced = chosen
        for k, f in zip(kinds, forced):
            if f and k != "a":
                raise AsmError("a: on an operand that has no absolute form")
        self._add(where, "i", (op, kinds, [(e, b) for e, _v, b in vals]), 1 + sum(_SIZE[k] for k in kinds))

    # -- pass 2 -------------------------------------------------------------------------
    def _val(self, expr, ln):
        try:
            return self.evaluate(expr, ln.scope)
        except Unknown as e:
            raise AsmError("%s: undefined symbol %s" % (ln.file, e)) from None
        except AsmError as e:
            raise AsmError("%s: %s" % (ln.file, e)) from None

    def _byte(self, v, ln, what):
        if not -128 <= v <= 255:
            raise AsmError("%s: %s $%X does not fit in a byte" % (ln.file, what, v))
        return v & 0xFF

    def emit(self):
        out = bytearray()
        listing = []
        for ln in self.lines:
            start = len(out)
            if ln.kind == "b":
                for e in ln.data:
                    out.append(self._byte(self._val(e, ln), ln, "value"))
            elif ln.kind == "w":
                for e in ln.data:
                    v = self._val(e, ln)
                    if not -32768 <= v <= 0xFFFF:
                        raise AsmError("%s: value $%X does not fit in a word" % (ln.file, v))
                    out += bytes((v & 0xFF, (v >> 8) & 0xFF))
            elif ln.kind == "f":
                out += bytes([ln.data[1] & 0xFF]) * ln.data[0]
            else:
                op, kinds, exprs = ln.data
                size = 1 + sum(_SIZE[k] for k in kinds)
                enc = []
                for k, (e, bit) in zip(kinds, exprs):
                    v = self._val(e, ln)
                    if k == "d":
                        if not 0 <= v <= 0xFF:
                            raise AsmError("%s: direct-page operand $%X out of range (forward reference "
                                           "or missing '<'?)" % (ln.file, v))
                        enc.append(bytes([v]))
                    elif k in ("i", "u"):
                        enc.append(bytes([self._byte(v, ln, "immediate")]))
                    elif k == "a":
                        if not 0 <= v <= 0xFFFF:
                            raise AsmError("%s: address $%X out of range" % (ln.file, v))
                        enc.append(bytes((v & 0xFF, v >> 8)))
                    elif k == "r":
                        d = v - (ln.pc + size)
                        if not -128 <= d <= 127:
                            raise AsmError("%s: branch out of range (%d)" % (ln.file, d))
                        enc.append(bytes([d & 0xFF]))
                    elif k == "m":
                        if not 0 <= v <= 0x1FFF:
                            raise AsmError("%s: bit operand address $%X out of range" % (ln.file, v))
                        v |= bit << 13
                        enc.append(bytes((v & 0xFF, v >> 8)))
                if op in SWAPPED:
                    enc.reverse()
                out.append(op)
                for e in enc:
                    out += e
            listing.append((ln.pc, bytes(out[start:]), ln.file))
        for expr, msg, scope, where in self.asserts:
            try:
                ok = self.evaluate(expr, scope, True)
            except Unknown as e:
                raise AsmError("%s: undefined symbol %s in .assert" % (where, e)) from None
            except AsmError as e:
                raise AsmError("%s: %s" % (where, e)) from None
            if not ok:
                raise AsmError("%s: %s" % (where, msg))
        self.out = out
        return bytes(out), listing


def assemble(path):
    """Assemble a source file.  Returns (image bytes, org, symbols dict, listing)."""
    a = Assembler()
    a.read(path)
    image, listing = a.emit()
    return image, a.org, a.symbols, listing


def main(argv=None):
    ap = argparse.ArgumentParser(description="SPC700 assembler")
    ap.add_argument("source")
    ap.add_argument("-o", "--output", required=True)
    ap.add_argument("--sym", help="write a symbol list (address name)")
    ap.add_argument("--lst", help="write an address/bytes listing")
    args = ap.parse_args(argv)
    try:
        image, org, symbols, listing = assemble(args.source)
    except AsmError as e:
        sys.exit("asm: " + str(e))
    os.makedirs(os.path.dirname(os.path.abspath(args.output)), exist_ok=True)
    with open(args.output, "wb") as f:
        f.write(image)
    if args.sym:
        with open(args.sym, "w", encoding="utf-8") as f:
            for name, v in sorted(symbols.items(), key=lambda kv: (kv[1], kv[0])):
                f.write("%04X %s\n" % (v & 0xFFFF, name))
    if args.lst:
        with open(args.lst, "w", encoding="utf-8") as f:
            for pc, raw, where in listing:
                f.write("%04X  %-24s %s\n" % (pc, raw.hex(" "), where))
    print("asm: %s -> %s, %d bytes at $%04X" % (args.source, args.output, len(image), org or 0))

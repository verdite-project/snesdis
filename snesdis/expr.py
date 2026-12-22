"""Evaluator for the small subset of ca65 expressions the database may contain.

Used to check operand overrides and symbol definitions before they reach the assembler:
an expression that does not evaluate to the bytes in the ROM is rejected by the generator
(and reported by lint) instead of breaking the build.

Grammar (ca65 precedence, highest first):
    unary  + - ~ < > ^  and the functions .loword .hiword .lobyte .hibyte .bankbyte .sizeof
    * / & (and binary ^ = xor) << >>
    + - |
Symbols may contain `::` (struct fields, scoped constants).
"""
import re

_TOK = re.compile(r"\s*(?:(\$[0-9A-Fa-f]+)|(%[01]+)|([0-9]+)|(\.[A-Za-z]+)|([A-Za-z_@][A-Za-z0-9_]*(?:::[A-Za-z_][A-Za-z0-9_]*)*)|(<<|>>|[-+*/&|^~<>(),]))")

FUNCS = {
    ".loword": lambda v: v & 0xFFFF,
    ".hiword": lambda v: (v >> 16) & 0xFFFF,
    ".lobyte": lambda v: v & 0xFF,
    ".hibyte": lambda v: (v >> 8) & 0xFF,
    ".bankbyte": lambda v: (v >> 16) & 0xFF,
}


class ExprError(Exception):
    pass


def tokenize(s):
    out = []
    pos = 0
    s = s.rstrip()
    while pos < len(s):
        m = _TOK.match(s, pos)
        if not m:
            raise ExprError("cannot parse %r at column %d" % (s, pos + 1))
        pos = m.end()
        if m.group(1):
            out.append(("num", int(m.group(1)[1:], 16)))
        elif m.group(2):
            out.append(("num", int(m.group(2)[1:], 2)))
        elif m.group(3):
            out.append(("num", int(m.group(3))))
        elif m.group(4):
            out.append(("func", m.group(4).lower()))
        elif m.group(5):
            out.append(("sym", m.group(5)))
        else:
            out.append(("op", m.group(6)))
    return out


class _Parser:
    def __init__(self, toks, lookup):
        self.t = toks
        self.i = 0
        self.lookup = lookup
        self.symbols = []

    def peek(self):
        return self.t[self.i] if self.i < len(self.t) else (None, None)

    def take(self):
        tok = self.peek()
        self.i += 1
        return tok

    def expect(self, op):
        k, v = self.take()
        if k != "op" or v != op:
            raise ExprError("expected %r" % op)

    def unary(self):
        k, v = self.take()
        if k == "num":
            return v
        if k == "sym":
            val = self.lookup(v)
            if val is None:
                raise ExprError("unknown symbol %s" % v)
            self.symbols.append(v)
            return val
        if k == "func":
            self.expect("(")
            if v == ".sizeof":
                k2, name = self.take()
                if k2 != "sym":
                    raise ExprError(".sizeof wants a name")
                val = self.lookup(".sizeof(%s)" % name)
                if val is None:
                    raise ExprError("unknown struct %s" % name)
                self.expect(")")
                return val
            if v not in FUNCS:
                raise ExprError("unsupported function %s" % v)
            val = self.sum()
            self.expect(")")
            return FUNCS[v](val)
        if k == "op":
            if v == "(":
                val = self.sum()
                self.expect(")")
                return val
            if v == "-":
                return -self.unary()
            if v == "+":
                return self.unary()
            if v == "~":
                return ~self.unary()
            if v == "<":
                return self.unary() & 0xFF
            if v == ">":
                return (self.unary() >> 8) & 0xFF
            if v == "^":
                return (self.unary() >> 16) & 0xFF
        raise ExprError("unexpected %r" % (v,))

    def term(self):
        val = self.unary()
        while True:
            k, v = self.peek()
            if k != "op" or v not in ("*", "/", "&", "^", "<<", ">>"):
                return val
            self.take()
            r = self.unary()
            if v == "*":
                val *= r
            elif v == "/":
                if r == 0:
                    raise ExprError("division by zero")
                val //= r
            elif v == "&":
                val &= r
            elif v == "^":
                val ^= r
            elif v == "<<":
                val <<= r
            else:
                val >>= r

    def sum(self):
        val = self.term()
        while True:
            k, v = self.peek()
            if k != "op" or v not in ("+", "-", "|"):
                return val
            self.take()
            r = self.term()
            if v == "+":
                val += r
            elif v == "-":
                val -= r
            else:
                val |= r


def evaluate(text, lookup):
    """Evaluate `text`; `lookup(name)` returns an int or None. Returns (value, [symbols used]).
    Raises ExprError."""
    p = _Parser(tokenize(text), lookup)
    if not p.t:
        raise ExprError("empty expression")
    val = p.sum()
    if p.i != len(p.t):
        raise ExprError("unexpected %r" % (p.t[p.i][1],))
    return val, p.symbols

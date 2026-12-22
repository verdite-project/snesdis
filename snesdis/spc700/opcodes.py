"""SPC700 opcode table shared by the disassembler (dis.py) and the assembler (asm.py).

Each of the 256 entries is (mnemonic, operand template).  The template is the operand
text of the instruction with placeholders:

    %d  direct-page address        (1 byte)
    %a  absolute address           (2 bytes, little-endian)
    %i  immediate                  (1 byte)
    %r  relative branch target     (1 byte, signed, from the next instruction)
    %m  absolute bit operand       (2 bytes: bit number in the top 3 bits, address in
                                    the low 13), written  addr.bit
    %u  PCALL page offset          (1 byte)

Operand bytes are emitted in the order the placeholders appear in the text, except for
the opcodes listed in SWAPPED, which the CPU encodes source first ("mov dst, src" with
both in the direct page, and "op dp, #imm").

Syntax is the usual Sony one (destination first) without the "!" marker on absolute
operands: like ca65, the assembler chooses the direct-page form when the value is known
to fit in a byte, and "a:" forces the absolute form.
"""

_ALU = ["or", "and", "eor", "cmp", "adc", "sbc"]

OPCODES = [None] * 256


def _set(op, mnem, tmpl=""):
    assert OPCODES[op] is None, "%02X defined twice" % op
    OPCODES[op] = (mnem, tmpl)


# columns shared by the six ALU rows ($00/$20/$40/$60/$80/$A0)
for _n, _m in enumerate(_ALU):
    _b = _n * 0x20
    _set(_b + 0x04, _m, "a, %d")
    _set(_b + 0x05, _m, "a, %a")
    _set(_b + 0x06, _m, "a, (x)")
    _set(_b + 0x07, _m, "a, [%d+x]")
    _set(_b + 0x08, _m, "a, #%i")
    _set(_b + 0x09, _m, "%d, %d")
    _set(_b + 0x14, _m, "a, %d+x")
    _set(_b + 0x15, _m, "a, %a+x")
    _set(_b + 0x16, _m, "a, %a+y")
    _set(_b + 0x17, _m, "a, [%d]+y")
    _set(_b + 0x18, _m, "%d, #%i")
    _set(_b + 0x19, _m, "(x), (y)")

# mov to memory ($C0 row) and mov to A ($E0 row)
_set(0xC4, "mov", "%d, a")
_set(0xC5, "mov", "%a, a")
_set(0xC6, "mov", "(x), a")
_set(0xC7, "mov", "[%d+x], a")
_set(0xD4, "mov", "%d+x, a")
_set(0xD5, "mov", "%a+x, a")
_set(0xD6, "mov", "%a+y, a")
_set(0xD7, "mov", "[%d]+y, a")
_set(0xE4, "mov", "a, %d")
_set(0xE5, "mov", "a, %a")
_set(0xE6, "mov", "a, (x)")
_set(0xE7, "mov", "a, [%d+x]")
_set(0xE8, "mov", "a, #%i")
_set(0xF4, "mov", "a, %d+x")
_set(0xF5, "mov", "a, %a+x")
_set(0xF6, "mov", "a, %a+y")
_set(0xF7, "mov", "a, [%d]+y")

# bit instructions, TCALL, conditional bit branches
for _n in range(8):
    _set(_n * 0x20 + 0x02, "set1", "%%d.%d" % _n)
    _set(_n * 0x20 + 0x12, "clr1", "%%d.%d" % _n)
    _set(_n * 0x20 + 0x03, "bbs", "%%d.%d, %%r" % _n)
    _set(_n * 0x20 + 0x13, "bbc", "%%d.%d, %%r" % _n)
for _n in range(16):
    _set(_n * 0x10 + 0x01, "tcall", "%d" % _n)

# shifts / inc / dec
for _b, _m in ((0x00, "asl"), (0x20, "rol"), (0x40, "lsr"), (0x60, "ror")):
    _set(_b + 0x0B, _m, "%d")
    _set(_b + 0x0C, _m, "%a")
    _set(_b + 0x1B, _m, "%d+x")
    _set(_b + 0x1C, _m, "a")
for _b, _m in ((0x80, "dec"), (0xA0, "inc")):
    _set(_b + 0x0B, _m, "%d")
    _set(_b + 0x0C, _m, "%a")
    _set(_b + 0x1B, _m, "%d+x")
    _set(_b + 0x1C, _m, "a")

for _op, _m, _t in [
    (0x00, "nop", ""), (0x0A, "or1", "c, %m"), (0x0D, "push", "psw"), (0x0E, "tset1", "%a"),
    (0x0F, "brk", ""),
    (0x10, "bpl", "%r"), (0x1A, "decw", "%d"), (0x1D, "dec", "x"), (0x1E, "cmp", "x, %a"),
    (0x1F, "jmp", "[%a+x]"),
    (0x20, "clrp", ""), (0x2A, "or1", "c, /%m"), (0x2D, "push", "a"), (0x2E, "cbne", "%d, %r"),
    (0x2F, "bra", "%r"),
    (0x30, "bmi", "%r"), (0x3A, "incw", "%d"), (0x3D, "inc", "x"), (0x3E, "cmp", "x, %d"),
    (0x3F, "call", "%a"),
    (0x40, "setp", ""), (0x4A, "and1", "c, %m"), (0x4D, "push", "x"), (0x4E, "tclr1", "%a"),
    (0x4F, "pcall", "%u"),
    (0x50, "bvc", "%r"), (0x5A, "cmpw", "ya, %d"), (0x5D, "mov", "x, a"), (0x5E, "cmp", "y, %a"),
    (0x5F, "jmp", "%a"),
    (0x60, "clrc", ""), (0x6A, "and1", "c, /%m"), (0x6D, "push", "y"), (0x6E, "dbnz", "%d, %r"),
    (0x6F, "ret", ""),
    (0x70, "bvs", "%r"), (0x7A, "addw", "ya, %d"), (0x7D, "mov", "a, x"), (0x7E, "cmp", "y, %d"),
    (0x7F, "reti", ""),
    (0x80, "setc", ""), (0x8A, "eor1", "c, %m"), (0x8D, "mov", "y, #%i"), (0x8E, "pop", "psw"),
    (0x8F, "mov", "%d, #%i"),
    (0x90, "bcc", "%r"), (0x9A, "subw", "ya, %d"), (0x9D, "mov", "x, sp"), (0x9E, "div", "ya, x"),
    (0x9F, "xcn", "a"),
    (0xA0, "ei", ""), (0xAA, "mov1", "c, %m"), (0xAD, "cmp", "y, #%i"), (0xAE, "pop", "a"),
    (0xAF, "mov", "(x)+, a"),
    (0xB0, "bcs", "%r"), (0xBA, "movw", "ya, %d"), (0xBD, "mov", "sp, x"), (0xBE, "das", "a"),
    (0xBF, "mov", "a, (x)+"),
    (0xC0, "di", ""), (0xC8, "cmp", "x, #%i"), (0xC9, "mov", "%a, x"), (0xCA, "mov1", "%m, c"),
    (0xCB, "mov", "%d, y"), (0xCC, "mov", "%a, y"), (0xCD, "mov", "x, #%i"), (0xCE, "pop", "x"),
    (0xCF, "mul", "ya"),
    (0xD0, "bne", "%r"), (0xD8, "mov", "%d, x"), (0xD9, "mov", "%d+y, x"), (0xDA, "movw", "%d, ya"),
    (0xDB, "mov", "%d+x, y"), (0xDC, "dec", "y"), (0xDD, "mov", "a, y"), (0xDE, "cbne", "%d+x, %r"),
    (0xDF, "daa", "a"),
    (0xE0, "clrv", ""), (0xE9, "mov", "x, %a"), (0xEA, "not1", "%m"), (0xEB, "mov", "y, %d"),
    (0xEC, "mov", "y, %a"), (0xED, "notc", ""), (0xEE, "pop", "y"), (0xEF, "sleep", ""),
    (0xF0, "beq", "%r"), (0xF8, "mov", "x, %d"), (0xF9, "mov", "x, %d+y"), (0xFA, "mov", "%d, %d"),
    (0xFB, "mov", "y, %d+x"), (0xFC, "inc", "y"), (0xFD, "mov", "y, a"), (0xFE, "dbnz", "y, %r"),
    (0xFF, "stop", ""),
]:
    _set(_op, _m, _t)

assert all(e is not None for e in OPCODES)

# opcodes whose two operand bytes are stored in the reverse of their text order
SWAPPED = frozenset([0x09, 0x29, 0x49, 0x69, 0x89, 0xA9, 0xFA,          # op dp(dst), dp(src)
                     0x18, 0x38, 0x58, 0x78, 0x98, 0xB8, 0x8F])         # op dp, #imm

_SIZE = {"d": 1, "a": 2, "i": 1, "r": 1, "m": 2, "u": 1}


def placeholders(tmpl):
    """Placeholder letters of a template, in text order."""
    out = []
    i = 0
    while i < len(tmpl):
        if tmpl[i] == "%":
            out.append(tmpl[i + 1])
            i += 2
        else:
            i += 1
    return out


def length(op):
    return 1 + sum(_SIZE[p] for p in placeholders(OPCODES[op][1]))


# control-flow classes used by the tracer
RET_OPS = frozenset([0x6F, 0x7F])                 # ret, reti
STOP_OPS = frozenset([0xEF, 0xFF])                # sleep, stop
JMP_ABS = 0x5F
JMP_IND_X = 0x1F
BRA = 0x2F
CALL = 0x3F

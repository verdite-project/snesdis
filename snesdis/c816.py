"""65816 opcode table, instruction lengths and the address model.

Address model
-------------
* A *ROM offset* is the file offset in the ROM (0 .. M.size - 1).
* The *canonical address* of a ROM byte is the one the database is keyed by; mapping.py has the
  bank for each mapping (HiROM: `$C00000 | offset`).
* A *run address* is the address a piece of code executes at. With HiROM, banks $00-$3F /
  $80-$BF mirror the upper half ($8000-$FFFF) of ROM banks $C0-$FF, so `$00:8004` and
  `$C0:8004` are the same ROM byte but different run addresses.
* *Overlays* are programs that run from RAM (unpacked from the ROM). Their bytes live
  after the ROM in the image (virtual offsets >= M.size) and their canonical address is
  the RAM address they run at.

The ROM size and the mapping come from the game profile. Use `M.size` where it is needed; a copy
taken at import would not follow the profile.
"""
from snesdis import profile as gameprofile
from snesdis.mapping import M

_T = """
00 BRK i8|01 ORA dxi|02 COP i8|03 ORA sr|04 TSB d|05 ORA d|06 ASL d|07 ORA dil|08 PHP imp|09 ORA im|0A ASL acc|0B PHD imp|0C TSB a|0D ORA a|0E ASL a|0F ORA al
10 BPL r|11 ORA diy|12 ORA di|13 ORA sry|14 TRB d|15 ORA dx|16 ASL dx|17 ORA dily|18 CLC imp|19 ORA ay|1A INC acc|1B TCS imp|1C TRB a|1D ORA ax|1E ASL ax|1F ORA alx
20 JSR a|21 AND dxi|22 JSL al|23 AND sr|24 BIT d|25 AND d|26 ROL d|27 AND dil|28 PLP imp|29 AND im|2A ROL acc|2B PLD imp|2C BIT a|2D AND a|2E ROL a|2F AND al
30 BMI r|31 AND diy|32 AND di|33 AND sry|34 BIT dx|35 AND dx|36 ROL dx|37 AND dily|38 SEC imp|39 AND ay|3A DEC acc|3B TSC imp|3C BIT ax|3D AND ax|3E ROL ax|3F AND alx
40 RTI imp|41 EOR dxi|42 WDM i8|43 EOR sr|44 MVP bm|45 EOR d|46 LSR d|47 EOR dil|48 PHA imp|49 EOR im|4A LSR acc|4B PHK imp|4C JMP a|4D EOR a|4E LSR a|4F EOR al
50 BVC r|51 EOR diy|52 EOR di|53 EOR sry|54 MVN bm|55 EOR dx|56 LSR dx|57 EOR dily|58 CLI imp|59 EOR ay|5A PHY imp|5B TCD imp|5C JML al|5D EOR ax|5E LSR ax|5F EOR alx
60 RTS imp|61 ADC dxi|62 PER rl|63 ADC sr|64 STZ d|65 ADC d|66 ROR d|67 ADC dil|68 PLA imp|69 ADC im|6A ROR acc|6B RTL imp|6C JMP ai|6D ADC a|6E ROR a|6F ADC al
70 BVS r|71 ADC diy|72 ADC di|73 ADC sry|74 STZ dx|75 ADC dx|76 ROR dx|77 ADC dily|78 SEI imp|79 ADC ay|7A PLY imp|7B TDC imp|7C JMP axi|7D ADC ax|7E ROR ax|7F ADC alx
80 BRA r|81 STA dxi|82 BRL rl|83 STA sr|84 STY d|85 STA d|86 STX d|87 STA dil|88 DEY imp|89 BIT im|8A TXA imp|8B PHB imp|8C STY a|8D STA a|8E STX a|8F STA al
90 BCC r|91 STA diy|92 STA di|93 STA sry|94 STY dx|95 STA dx|96 STX dy|97 STA dily|98 TYA imp|99 STA ay|9A TXS imp|9B TXY imp|9C STZ a|9D STA ax|9E STZ ax|9F STA alx
A0 LDY ix|A1 LDA dxi|A2 LDX ix|A3 LDA sr|A4 LDY d|A5 LDA d|A6 LDX d|A7 LDA dil|A8 TAY imp|A9 LDA im|AA TAX imp|AB PLB imp|AC LDY a|AD LDA a|AE LDX a|AF LDA al
B0 BCS r|B1 LDA diy|B2 LDA di|B3 LDA sry|B4 LDY dx|B5 LDA dx|B6 LDX dy|B7 LDA dily|B8 CLV imp|B9 LDA ay|BA TSX imp|BB TYX imp|BC LDY ax|BD LDA ax|BE LDX ay|BF LDA alx
C0 CPY ix|C1 CMP dxi|C2 REP i8|C3 CMP sr|C4 CPY d|C5 CMP d|C6 DEC d|C7 CMP dil|C8 INY imp|C9 CMP im|CA DEX imp|CB WAI imp|CC CPY a|CD CMP a|CE DEC a|CF CMP al
D0 BNE r|D1 CMP diy|D2 CMP di|D3 CMP sry|D4 PEI di|D5 CMP dx|D6 DEC dx|D7 CMP dily|D8 CLD imp|D9 CMP ay|DA PHX imp|DB STP imp|DC JML ail|DD CMP ax|DE DEC ax|DF CMP alx
E0 CPX ix|E1 SBC dxi|E2 SEP i8|E3 SBC sr|E4 CPX d|E5 SBC d|E6 INC d|E7 SBC dil|E8 INX imp|E9 SBC im|EA NOP imp|EB XBA imp|EC CPX a|ED SBC a|EE INC a|EF SBC al
F0 BEQ r|F1 SBC diy|F2 SBC di|F3 SBC sry|F4 PEA a|F5 SBC dx|F6 INC dx|F7 SBC dily|F8 SED imp|F9 SBC ay|FA PLX imp|FB XCE imp|FC JSR axi|FD SBC ax|FE INC ax|FF SBC alx
"""
OPS = [None] * 256
for _ent in _T.replace("\n", "|").split("|"):
    _ent = _ent.strip()
    if _ent:
        _h, _mn, _mode = _ent.split()
        OPS[int(_h, 16)] = (_mn, _mode)
assert all(OPS)

BASELEN = {"imp": 1, "acc": 1, "i8": 2, "d": 2, "dx": 2, "dy": 2, "di": 2, "dxi": 2, "diy": 2,
           "dil": 2, "dily": 2, "sr": 2, "sry": 2, "r": 2, "a": 3, "ax": 3, "ay": 3, "ai": 3,
           "axi": 3, "ail": 3, "rl": 3, "bm": 3, "al": 4, "alx": 4}

# length for each of the four (m, x) states, indexed [op][m * 2 + x]
OPLEN = []
for _op in range(256):
    _mode = OPS[_op][1]
    if _mode == "im":
        OPLEN.append((3, 3, 2, 2))
    elif _mode == "ix":
        OPLEN.append((3, 2, 3, 2))
    else:
        OPLEN.append((BASELEN[_mode],) * 4)


# opcodes the profile declares as deliberate stops ([trace] trap): one byte, nothing follows
TRAPS = set()
SOFT_INTERRUPTS = {"brk": 0x00, "cop": 0x02}
_TABLE = [(OPS[op], OPLEN[op]) for op in range(256)]


def _apply_profile(profile):
    for op in TRAPS:
        OPS[op], OPLEN[op] = _TABLE[op]
        TERMINATORS.discard(op)
    TRAPS.clear()
    for op in profile.traps:
        TRAPS.add(op)
        OPS[op], OPLEN[op] = (_TABLE[op][0][0], "imp"), (1,) * 4
        TERMINATORS.add(op)


def oplen(op, m, x):
    return OPLEN[op][m * 2 + x]


COND_BRANCH = frozenset((0x10, 0x30, 0x50, 0x70, 0x90, 0xB0, 0xD0, 0xF0))
# instructions after which execution does not continue at the next byte
TERMINATORS = set((0x60, 0x6B, 0x40, 0x4C, 0x5C, 0x80, 0x82, 0x6C, 0x7C, 0xDC))
gameprofile.on_change(_apply_profile)

OVERLAYS = []   # (start24, end24_exclusive, virtual_offset): RAM-resident code appended to the image


def to_off(addr24):
    """Run or canonical address -> image offset, or None if the address is not ROM or overlay."""
    for (s, e, vo) in OVERLAYS:
        if s <= addr24 < e:
            return vo + addr24 - s
    p = _page[(addr24 >> 13) & 0x7FF]
    return None if p < 0 else p + (addr24 & 0x1FFF)


_page = M.page


def canon(off):
    """Image offset -> canonical address (the RAM address for overlays)."""
    if off < M.size:
        return M.canon(off)
    for (s, e, vo) in OVERLAYS:
        if vo <= off < vo + (e - s):
            return s + off - vo
    raise ValueError("offset %X outside the image" % off)


def canon_addr(addr24):
    """Run address -> canonical address, or None if not ROM/overlay."""
    off = to_off(addr24)
    return None if off is None else canon(off)


def fa(addr24):
    """Format an address the way the database writes it: C0:1234."""
    return "%02X:%04X" % (addr24 >> 16, addr24 & 0xFFFF)


def parse_addr(s):
    """Parse C0:1234, C01234 or $C01234 -> int. Raises ValueError."""
    s = s.strip()
    if s.startswith("$"):
        s = s[1:]
    if ":" in s:
        b, a = s.split(":", 1)
        if not (1 <= len(b) <= 2 and 1 <= len(a) <= 4):
            raise ValueError("bad address %r" % s)
        return (int(b, 16) << 16) | int(a, 16)
    if len(s) != 6:
        raise ValueError("bad address %r (want BB:AAAA)" % s)
    return int(s, 16)


def parse_end(s):
    """parse_addr for the exclusive end of a range: also 100:0000 (or 1000000), the end of bank $FF."""
    s = s.strip().lstrip("$")
    return 0x1000000 if s in ("100:0000", "1000000") else parse_addr(s)


def parse_num(s):
    """Parse $1F, 0x1F, %0101 or decimal."""
    s = s.strip()
    if s.startswith("$"):
        return int(s[1:], 16)
    if s.startswith(("0x", "0X")):
        return int(s[2:], 16)
    if s.startswith("%"):
        return int(s[1:], 2)
    return int(s, 10)


def parse_range(s, nxt=None):
    """Parse 'C0:0000-C0:3297' (end exclusive), 'C0:0000-3297' or 'C0:0000+$3297'.
    Returns (start, end). `nxt` is an optional following token for the 'start +len' form.
    With 32 KB banks the end of a bank may be written as the first address of the next one
    (80:8000-81:8000); it is returned as the address after its last byte (81:0000)."""
    s = s.strip()
    if "+" in s:
        a, n = s.split("+", 1)
        start = parse_addr(a)
        return start, start + parse_num(n)
    if "-" in s:
        a, b = s.split("-", 1)
        start = parse_addr(a)
        b = b.strip().lstrip("$")
        if ":" in b or len(b) >= 6:
            end = parse_end(b)
        else:
            v = int(b, 16)
            end = (start & 0xFF0000) | v
            if v == 0 or end <= start:
                end += 0x10000 if v == 0 else 0
        if (end >> 16) == (start >> 16) + 1 and M.mode == "lorom" and end & 0xFFFF == 0x8000:
            end &= 0xFF0000
        return start, end
    start = parse_addr(s)
    if nxt is not None and nxt.startswith("+"):
        return start, start + parse_num(nxt[1:])
    return start, start + 1

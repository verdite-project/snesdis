"""views.py -- the two views of the ROM of an SA-1 cartridge, in the source.

Bank $C0-$FF shows 64 KB, bank $00-$3F or $80-$BF 32 KB in its upper half: $00:8000 is $C0:0000, $01:8000 is $C0:8000. A label has
its address in $C0-$FF; what an operand or a word calls by the other view is written as an expression of the label, so that it follows
the label. With every other map the two views of a byte have the same lower 16 bits, and nothing here applies.
"""
from snesdis.mapping import M

NOTE = [
    ";     .loword(Label) & $7FFF | $8000     the lower 16 bits there,",
    ";     $8000 | (Label & $7FFF) | ((Label & $1F8000) << 1) | ((Label & $200000) << 2)     the whole address"]
MARK = "& $1F8000) << 1"                    # what only low_text() writes


def low_view(v):
    """The address in $00-$3F or $80-$BF of what is at v in $C0-$FF."""
    return 0x8000 | v & 0x7FFF | (v & 0x1F8000) << 1 | (v & 0x200000) << 2


def low_text(E):
    """low_view() of a label expression. It does not begin with a parenthesis, which would be an indirect operand."""
    if not E.replace("_", "").isalnum():
        E = "(%s)" % E
    return "$8000 | (%s & $7FFF) | ((%s & $1F8000) << 1) | ((%s & $200000) << 2)" % (E, E, E)


def is_low(a24):
    """Is a24 an address of the ROM in $00-$3F or $80-$BF of an SA-1 cartridge?"""
    return M.mode == "sa1" and a24 < 0xC00000 and M.rom_off(a24) is not None


def like(a24, canonical):
    """A canonical address in the view in which a24 is written."""
    return low_view(canonical) if is_low(a24) else canonical


def bank_text(E, V, bank):
    """low_text() of the label expression E (value V) when that view has it in this bank, or None."""
    return low_text(E) if M.mode == "sa1" and V >= 0xC00000 and low_view(V) >> 16 == bank else None


def word(E, V, P, less=0):
    """The 16-bit value P that names the label expression E (value V), or with less=1 the byte before it; None when it does not."""
    if V - less & 0xFFFF == P:
        return ".loword(%s%s)" % (E, "-1" if less else "")
    if M.mode == "sa1" and V >= 0xC00000 and low_view(V) - less & 0xFFFF == P:
        return "%s.loword(%s) & $7FFF | $8000%s" % ("-1 + (" if less else "", E, ")" if less else "")
    return None

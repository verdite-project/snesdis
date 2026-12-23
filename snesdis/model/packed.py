"""Packed pointers: 24-bit values that count 32 KB banks (`ptrfield ... ptr24 lin=BB`, docs/database.md).

The value is (bank - BB) * $8000 + (address & $7FFF). Who reads it adds BB to the bank and sets bit 15 of the
address, except from bank $C0 on. So such a pointer names the upper half of a bank below $C0 (with HiROM the
mirror $80-$BF of the banks $C0-$FF), or the lower half of a bank from $C0 on, and nothing in front of bank BB.
"""

# goes into macros.inc of a game that has such pointers. The .assert is judged by the linker, in every kind of build
MACRO = r"""
; A 24-bit pointer that counts banks of 32 KB from bank `base`: (bank - base) * $8000 + (address & $7FFF).
; It can name the upper half of a bank below $C0 and the lower half of a bank from $C0 on.
.macro packedptr target, base
    .assert (.bankbyte(target) >= base) .and ((.loword(target) >= $8000) .xor (.bankbyte(target) >= $C0)), lderror, .sprintf("this pointer counts 32 KB banks from $%02X and cannot name the place its target has moved to; run= for the file of the target keeps it in its half of the bank", base)
    .faraddr (((.bankbyte(target) - base) & $1FF) << 15) | (.loword(target) & $7FFF)
.endmacro
""".strip("\n").split("\n")


def address(value, base):
    """The address the reader makes of a value; None when its bank would be above $FF."""
    bank = base + (value >> 15)
    if bank > 0xFF:
        return None
    return bank << 16 | value & 0x7FFF | (0x8000 if bank < 0xC0 else 0)


def value(a24, base):
    """The value for an address, None when the format has none."""
    bank, low = a24 >> 16, a24 & 0xFFFF
    if not base <= bank <= 0xFF or (low >= 0x8000) != (bank < 0xC0):
        return None
    return bank - base << 15 | low & 0x7FFF


def target(E, V, a24):
    """An expression for a24, which the label expression E (value V) names, perhaps in another bank that shows the same
    bytes. None when E is not that place."""
    d = a24 - V
    if d & 0xFFFF:
        return None
    if d:
        E = "%s %s $%06X" % (E, "+" if d > 0 else "-", abs(d))
    return E


def statement(E, V, a24, base):
    """The line of source for a packed pointer to a24 (target())."""
    E = target(E, V, a24)
    return E and "packedptr %s, $%02X" % (E, base)

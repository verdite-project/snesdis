"""24-bit pointers that do not hold the address itself (`ptrfield ... ptr24 lin=BB`, `base=BB`, `org=$8000`, `flags=MASK`, docs/database.md).

    lin=BB      (bank - BB) * $8000 + (address & $7FFF). Who reads it adds BB to the bank and sets bit 15 of the address,
                except from bank $C0 on. So such a pointer names the upper half of a bank below $C0 (with HiROM the mirror
                $80-$BF of the banks $C0-$FF), or the lower half of a bank from $C0 on, and nothing in front of bank BB.
                LoROM has no ROM in lower halves: there every bank is meant with its upper half
    base=BB     the address, with bank - BB in the third byte
    org=$8000   with base=: the low word counts from this address too, so the value is the distance from BB:8000. Who reads it adds both halves
    flags=MASK  these bits of the value are no part of the address: they stay as they are. Alone or with one of the others
"""
import collections
import re

from snesdis.mapping import M

# goes into macros.inc of a game that has such pointers. The .assert is judged by the linker, in every kind of build
MACRO = r"""
; A 24-bit pointer that counts banks of 32 KB from bank `base`: (bank - base) * $8000 + (address & $7FFF).
; It can name the upper half of a bank below $C0 and the lower half of a bank from $C0 on.
; `mask`: bits of it that are no part of the address, with the value `bits`.
.macro packedptr target, base, mask, bits
    .assert (.bankbyte(target) >= base) .and ((.loword(target) >= $8000) .xor (.bankbyte(target) >= $C0)), lderror, .sprintf("this pointer counts 32 KB banks from $%02X and cannot name the place its target has moved to; run= for the file of the target keeps it in its half of the bank", base)
    .ifblank mask
    .faraddr (((.bankbyte(target) - base) & $1FF) << 15) | (.loword(target) & $7FFF)
    .else
    .assert (((((.bankbyte(target) - base) & $1FF) << 15) | (.loword(target) & $7FFF)) & (mask)) = 0, lderror, .sprintf("the address of this pointer needs a bit of its flags, $%06X: it cannot name the place its target has moved to", mask)
    .faraddr (((.bankbyte(target) - base) & $1FF) << 15) | (.loword(target) & $7FFF) | (bits)
    .endif
.endmacro
""".strip("\n").split("\n")
LOROM = {"; It can name the upper half of a bank below $C0 and the lower half of a bank from $C0 on.": "; It can name the upper half of a bank, where LoROM has its ROM."}
LOROM_HALF = "((.loword(target) >= $8000) .xor (.bankbyte(target) >= $C0))", "(.loword(target) >= $8000)"
BANK_MACRO = r"""
; A 24-bit pointer with the bank counted from `base`. `mask`: bits of it that are no part of the address, with the value `bits`.
.macro bankptr target, base, mask, bits
    .assert .bankbyte(target) >= base, lderror, .sprintf("this pointer counts banks from $%02X and cannot name the place its target has moved to", base)
    .ifblank mask
    .faraddr (((.bankbyte(target) - base) & $FF) << 16) | .loword(target)
    .else
    .assert (((((.bankbyte(target) - base) & $FF) << 16) | .loword(target)) & (mask)) = 0, lderror, .sprintf("the address of this pointer needs a bit of its flags, $%06X: it cannot name the place its target has moved to", mask)
    .faraddr (((.bankbyte(target) - base) & $FF) << 16) | .loword(target) | (bits)
    .endif
.endmacro
""".strip("\n").split("\n")

ORG_MACRO = r"""
; The distance of an address from base:org, for a table in the banks from `base` on that all begin at `org`: bank and low word are counted apart.
.macro distptr target, base, org
    .assert .bankbyte(target) >= base .and .loword(target) >= org, lderror, .sprintf("this pointer counts from $%02X:%04X and cannot name the place its target has moved to", base, org)
    .faraddr (((.bankbyte(target) - base) & $FF) << 16) | ((.loword(target) - org) & $FFFF)
.endmacro
""".strip("\n").split("\n")

Form = collections.namedtuple("Form", "base lin flags org", defaults=(True, 0, 0))    # lin: banks of 32 KB
OPTIONS = ("lin", "base", "flags", "org")


def options(kv):
    """The form that options {name: text} of a line give, None without one of OPTIONS; ValueError for a mistake."""
    if not any(k in kv for k in OPTIONS):
        return None
    base, flags, org = kv.get("lin", kv.get("base", "00")), kv.get("flags", "0"), kv.get("org", "$0")
    if not re.fullmatch(r"\$[0-9A-Fa-f]{1,4}", org) or "org" in kv and ("base" not in kv or "flags" in kv or not int(org[1:], 16)):
        raise ValueError
    if "lin" in kv and "base" in kv or not re.fullmatch("[0-9A-Fa-f]{2}", base) or not re.fullmatch(r"\$[0-9A-Fa-f]{1,6}|0", flags) or flags == "0" and "flags" in kv:
        raise ValueError
    return Form(int(base, 16), "lin" in kv, int(flags.replace("$", ""), 16), int(org[1:], 16))


def read(text):
    """A form as a codec gives it, "ptr16", "ptr24" or "ptr24 lin=86 flags=$800000" -> (size, Form or None); ValueError."""
    kind, *opts = text.split()
    kv = dict(o.split("=", 1) for o in opts if "=" in o)
    if kind not in ("ptr16", "ptr24") or len(kv) != len(opts) or set(kv) - set(OPTIONS) or kind == "ptr16" and kv:
        raise ValueError
    return int(kind[3:]) // 8, options(kv)


WANT = "ptr16, ptr24, ptr24 lin=BB or ptr24 base=BB, the last three also with flags=$800000, or ptr24 base=BB org=$8000"


def form(x):
    """A Form from what a codec may give for one: the bank of lin=, or the text of the form."""
    return x if isinstance(x, Form) else Form(x) if isinstance(x, int) else read(x)[1] or Form(0, False)


def describe(f):
    """The options that make this form."""
    return " ".join((["lin=%02X" % f.base] if f.lin else ["base=%02X" % f.base] if f.base or not f.flags else []) + (["org=$%04X" % f.org] if f.org else []) + (["flags=$%06X" % f.flags] if f.flags else []))


def upper(bank):
    """Does a pointer that counts 32 KB banks mean the upper half of this bank?"""
    return bank < 0xC0 or M.mode == "lorom"


def address(value, f):
    """The address the reader makes of a value; None when its bank would be above $FF."""
    f = form(f)
    value &= ~f.flags
    bank = f.base + (value >> (15 if f.lin else 16))
    if bank > 0xFF:
        return None
    if not f.lin:
        low = (value & 0xFFFF) + f.org
        return None if low > 0xFFFF else bank << 16 | low
    return bank << 16 | value & 0x7FFF | (0x8000 if upper(bank) else 0)


def value(a24, f, bits=0):
    """The value for an address, with these flags set (`bits`, a part of flags=); None when the format has none."""
    f = form(f)
    bank, low = a24 >> 16, a24 & 0xFFFF
    if not f.base <= bank <= 0xFF or f.lin and (low >= 0x8000) != upper(bank):
        return None
    if low < f.org:
        return None
    v = bank - f.base << 15 | low & 0x7FFF if f.lin else bank - f.base << 16 | low - f.org
    return None if v & f.flags else v | bits & f.flags


def target(E, V, a24):
    """An expression for a24, which the label expression E (value V) names, perhaps in another bank that shows the same
    bytes. None when E is not that place."""
    d = a24 - V
    if d & 0xFFFF:
        return None
    if d:
        E = "%s %s $%06X" % (E, "+" if d > 0 else "-", abs(d))
    return E


def statement(E, V, a24, f, old=0):
    """The line of source for a pointer to a24 (target()) that has the flags of the value `old`."""
    f = form(f)
    E = target(E, V, a24)
    if E and f.org:
        return "distptr %s, $%02X, $%04X" % (E, f.base, f.org)
    return E and "%s %s, $%02X%s" % ("packedptr" if f.lin else "bankptr", E, f.base, ", $%06X, $%06X" % (f.flags, old & f.flags) if f.flags else "")


def macros(forms):
    """The lines of macros.inc that these forms need."""
    text = [LOROM.get(x, x).replace(*LOROM_HALF) for x in MACRO] if M.mode == "lorom" else MACRO
    return ([""] + text if any(f.lin for f in forms) else []) + ([""] + BANK_MACRO if any(not f.lin and not f.org for f in forms) else []) + (
        [""] + ORG_MACRO if any(f.org for f in forms) else [])

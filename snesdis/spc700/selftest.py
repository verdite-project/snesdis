"""Round-trip test of the SPC700 assembler and disassembler.

    python tools/spc700/selftest.py

Encodes every one of the 256 opcodes with several operand patterns, disassembles the
bytes with disasm.decode, writes the result in assembler syntax, assembles it with
asm.py and compares.  Also checks symbolic operands, "a:", "<", cheap locals and
bit names.  Prints one summary line; exit status 1 on any difference.
"""
import os
import sys
import tempfile

from snesdis import cli
from snesdis.spc700 import asm
from snesdis.spc700.disasm import decode
from snesdis.spc700.gensrc import DP_TWIN
from snesdis.spc700.opcodes import OPCODES, SWAPPED, placeholders, length

ORG = 0x0200
PATTERNS = [(0x12, 0x34), (0xFE, 0x01), (0x00, 0xFF), (0x80, 0x7F), (0x7F, 0x00)]


def build_image():
    """All opcodes x operand patterns, back to back."""
    out = bytearray()
    for op in range(256):
        for p in PATTERNS:
            n = length(op) - 1
            out.append(op)
            out += bytes(p[:n])
    return bytes(out)


def fmt(k, v, ins):
    if k in ("d", "i", "u"):
        return "$%02X" % v
    if k == "r":
        return "$%04X" % v
    if k == "a":
        return ("a:" if v < 0x100 and ins.op in DP_TWIN else "") + "$%04X" % v
    return "$%04X.%d" % (v & 0x1FFF, v >> 13)


def assemble_text(lines):
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "t.s")
        with open(path, "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
        image, _org, _syms, _lst = asm.assemble(path)
        return image


def main(argv=None):
    cli.parser(__doc__).parse_args(argv)
    image = build_image()
    lines = [".org $%04X" % ORG]
    pc = ORG
    count = 0
    while pc < ORG + len(image):
        ins = decode(image, ORG, pc)
        lines.append("        " + ins.render(fmt))
        pc += ins.size
        count += 1
    failures = 0
    out = assemble_text(lines)
    if out != image:
        failures += 1
        n = next((i for i, (x, y) in enumerate(zip(out, image)) if x != y), min(len(out), len(image)))
        print("opcode round trip differs at offset %d" % n)

    # syntax features
    src = """
BIT_A = 3
dpVar = $46
page1 = $0123
.org $0200
Start:
        mov a, dpVar            ; direct page
        mov a, a:dpVar          ; forced absolute
        mov a, later            ; forward reference: absolute
        mov a, page1+x          ; absolute,x
        setp
        mov a, <page1+x         ; direct page after SETP
        clrp
        set1 dpVar.BIT_A
        bbs dpVar.BIT_A, @skip
        mov1 c, dpVar.BIT_A
@skip:  mov dpVar, #>Table
        mov dpVar+1, #<Table
        call Sub
        jmp [Table+x]
Sub:
@skip:  dbnz y, @skip
        cbne dpVar+x, Start
        ret
Table:  .word Start, Sub
        .byte 1, %101, $FF, -1, Table - Start
        .res 3, $EA
later = $0044
"""
    want = bytes.fromhex(
        "e4 46" "e5 46 00" "e5 44 00" "f5 23 01" "40" "f4 23" "20" "62 46" "63 46 03" "aa 46 60"
        "8f 02 46" "8f 29 47" "3f 23 02" "1f 29 02"
        "fe fe" "de 46 d8" "6f"
        "00 02 23 02" "01 05 ff ff 29" "ea ea ea")
    got = assemble_text(src.strip("\n").split("\n"))
    if got != want:
        failures += 1
        print("syntax test differs:\n  got  %s\n  want %s" % (got.hex(" "), want.hex(" ")))
    swapped = sum(1 for op in SWAPPED if len(placeholders(OPCODES[op][1])) == 2)
    print("spc700 selftest: %d instructions (256 opcodes x %d operand patterns, %d with swapped "
          "operand bytes), syntax test %d bytes: %s" % (count, len(PATTERNS), swapped, len(want),
                                                       "FAIL" if failures else "ok"))
    sys.exit(1 if failures else 0)

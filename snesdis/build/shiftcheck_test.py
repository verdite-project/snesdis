#!/usr/bin/env python3
"""Self-test of the shifted-build check (tools/dis/shiftcheck.py) on a small made-up program.

    python toolkit/snesdis/build/shiftcheck_test.py        (or: shiftcheck.py selftest)     needs no ROM

The program: three pieces of bank C1 (code A, table B, code C), a codec range in bank C2, and a
program for RAM that is stored compressed in bank C3. The layout moves A behind C. The expected new
values are written out here as numbers. The good build must pass with the counts below; every damaged
build must fail for the reason named, so an accepted fault is an error of the check itself.
"""
import os
import sys
from types import SimpleNamespace as NS

from snesdis import c816
from snesdis import profile as gameprofile
from snesdis.build import shiftcheck
from snesdis.c816 import canon, oplen, to_off
from snesdis.mapping import M

# a made-up game: 2 MB HiROM, no codecs, one way of packing
gameprofile.use(gameprofile.Profile({"rom": {"name": "madeup", "sha1": "", "size": 0x200000, "map": "hirom"}}, "."))

A, B, C = 0x10000, 0x10100, 0x10200          # original offsets (C1:0000, C1:0100, C1:0200)
NEW = {A: 0xC10200, B: 0xC10000, C: 0xC10100}
CODEC, BLOB, BLOBEND = 0x20000, 0x30000, 0x30040
OV = M.size                                 # the RAM program, 7E:8000


def pack(data):
    """The packing of the made-up game: a length byte, then the bytes with every bit turned over."""
    return bytes([len(data)]) + bytes(b ^ 0xFF for b in data)


class Packing:
    fill = 0xFF

    @staticmethod
    def unpack(data, off):
        n = data[off]
        return bytes(b ^ 0xFF for b in data[off + 1:off + 1 + n]), n + 1


# offset, bytes, 16-bit A/X, database override, bytes in the moved build
CODE = [
    (A + 0x00, "200002", None, "200001"),                       # jsr C
    (A + 0x03, "220002C1", None, "220001C1"),# jsl C
    (A + 0x07, "BF0401C1", None, "BF0400C1"),                   # lda f:B+4,x
    (A + 0x0B, "BD1001", None, "BD1000"),                       # lda a:B+16,x (data bank C1)
    (A + 0x0E, "A90001", ".loword(TableB)", "A90000"),          # lda #.loword(TableB)
    (A + 0x11, "A9C100", "^TableB", "A9C100"),                  # lda #^TableB
    (A + 0x14, "F4FF01", ".loword(CodeC-1)", "F4FF00"),         # pea CodeC-1
    (A + 0x17, "BF0000C1", "^TableB << 16", "BF0000C1"),        # lda f:$C10000,x
    (A + 0x1B, "80E3", None, "80E3"),                           # bra A
    (A + 0x1D, "AD0010", None, "AD0010"),                       # lda a:ram
    (A + 0x20, "A2F000", ".loword(TableB-$10)", "A2F0FF"),      # ldx #.loword(TableB-$10): a base below B
    (C + 0x00, "4C0000", None, "4C0002"),                       # jmp A
    (OV + 0x00, "220002C1", None, "220001C1"),                  # in the RAM program: jsl C
    (OV + 0x04, "6B", None, "6B"),
]
WORDS = [(B + 0x00, 2, "typed", 0x0200, 0x0100), (B + 0x02, 2, "typed", 0x0000, 0x0200),
         (CODEC + 0x10, 2, "codec", 0x0100, 0x0000), (CODEC + 0x20, 3, "codec", 0xC10200, 0xC10100)]


def program():
    img = bytearray(M.size + 5 + 16)
    img[B + 4:B + 0x100] = bytes((i * 7 + 1) & 0xFF for i in range(0xFC))
    img[A + 0x30:A + 0x100] = b"\x5A" * 0xD0
    img[CODEC:CODEC + 0x100] = bytes((i * 5 + 3) & 0xFF for i in range(0x100))
    insn = {}
    ops = {}
    for (o, code, over, _new) in CODE:
        code = bytes.fromhex(code)
        img[o:o + len(code)] = code
        assert oplen(code[0], 0, 0) == len(code)
        insn[o] = NS(off=o, op=code[0], ln=len(code), x=0, val=int.from_bytes(code[1:], "little"), tgt=None)
        if over:
            ops[canon(o)] = (over, "", 0)
    for (o, n, _k, v, _new) in WORDS:
        img[o:o + n] = v.to_bytes(n, "little")
    img[BLOB:BLOBEND] = pack(bytes(img[OV:OV + 5])).ljust(BLOBEND - BLOB, b"\xFF")
    labels = {o: NS(off=o, text=t, name=t) for (o, t) in ((A, "CodeA"), (B, "TableB"), (C, "CodeC"))}
    p = NS(img=img, n=M.size + 5, insn=insn, insn_offs=sorted(insn), labels=labels, immptr={}, neg_index=[], table_at={},
           label_by_name={lab.name: lab for lab in labels.values()}, cheap_names={},
           value=lambda o: canon(o), run_bank=lambda o: canon(o) >> 16, ptr_bank=lambda args, o: int(args["bank"], 16) if "bank" in args else canon(o) >> 16, scope_of=lambda o: None, region_of=lambda o: 0,
           mem_address=lambda i: ((0xC10000 | i.val, False) if i.op == 0xBD else (i.val, True)),
           db=NS(operands=ops, consts={}),
           datadefs=[NS(args={"_off": B, "_end": B + 4, "_size": 2, "_ents": [C, A], "bank": "C1"})],
           packed={}, field_ends={}, ptr_fields={o: (n, to_off(v if n == 3 else 0xC10000 | v), v if n == 3 else 0xC10000 | v)
                       for (o, n, k, v, _new) in WORDS if k == "codec"})
    for i in insn.values():
        c = shiftcheck.cpu_target(p, i)
        i.tgt = to_off(c[0]) if c else None
    pieces = [(0, A, 0xC00000), (A, B, NEW[A]), (B, C, NEW[B]), (C, C + 0x100, NEW[C]),
              (C + 0x100, M.size, canon(C + 0x100)), (OV, OV + 5, 0x7E8000)]
    g = NS(pieces=pieces, sym_sites=set(o for o in insn if insn[o].ln > 1), sym_data=set(w[0] for w in WORDS), bank_at={},
           areas=[["BANK_%02X" % (0xC0 + b), 0xC00000 + (b << 16), 0x10000, "rom", 0xFF, []] for b in range(32)], _filler_ranges=lambda: [])
    return p, g


def new_off(o):
    for s in (A, B, C):
        if s <= o < s + 0x100:
            return to_off(NEW[s]) + o - s
    return o


def good(p):
    """The correctly moved ROM and the linked RAM program, from the numbers above."""
    rom = bytearray(M.size)
    for o in range(0, M.size, 0x100):
        rom[new_off(o):new_off(o) + 0x100] = p.img[o:o + 0x100]
    ov = bytearray(p.img[OV:OV + 5])
    for (o, _code, _over, new) in CODE:
        new = bytes.fromhex(new)
        if o >= OV:
            ov[o - OV:o - OV + len(new)] = new
        else:
            rom[new_off(o):new_off(o) + len(new)] = new
    for (o, n, _k, _v, new) in WORDS:
        rom[new_off(o):new_off(o) + n] = new.to_bytes(n, "little")
    rom[BLOB:BLOBEND] = pack(bytes(ov)).ljust(BLOBEND - BLOB, b"\xFF")
    return rom, ov


def run(damage=None):
    p, g = program()
    rom, ov = good(p)
    labels = {"CodeA": NEW[A], "TableB": NEW[B], "CodeC": NEW[C]}
    if damage:
        damage(NS(p=p, g=g, rom=rom, ov=ov, labels=labels))
    return shiftcheck.verify(p, g, bytes(rom), [(BLOB, BLOBEND, OV, OV + 5, bytes(ov), Packing)], labels)


def put(o, text):
    """Damage: write these bytes over the moved byte of original offset `o`."""
    def f(b):
        data = bytes.fromhex(text)
        at = new_off(o)
        assert b.rom[at:at + len(data)] != data
        b.rom[at:at + len(data)] = data
    return f


def unmapped(b):
    b.g.pieces = [(a, e, 0x7F0000 if a == C else cur) for (a, e, cur) in b.g.pieces]


def missing(b):
    b.g.pieces = [t for t in b.g.pieces if t[0] != B]


def overlapping(b):
    b.g.pieces = [(a, e, NEW[A] if a == C else cur) for (a, e, cur) in b.g.pieces]


def blob_other_program(b):
    b.rom[BLOB + 1 + 1] ^= 1                 # the packed program no longer is the linked one


def blob_tail(b):
    b.rom[BLOBEND - 1] = 0


def program_stray(b):
    b.ov[4] = 0x60                           # linked program changed outside a field, packed the same
    b.rom[BLOB:BLOBEND] = pack(bytes(b.ov)).ljust(BLOBEND - BLOB, b"\xFF")


def program_wrong(b):
    b.ov[1:4] = bytes.fromhex("0000C1")      # its jsl names TableB instead of CodeC
    b.rom[BLOB:BLOBEND] = pack(bytes(b.ov)).ljust(BLOBEND - BLOB, b"\xFF")


def program_stale(b):
    b.ov[1:4] = bytes.fromhex("0002C1")      # its jsl did not follow
    b.rom[BLOB:BLOBEND] = pack(bytes(b.ov)).ljust(BLOBEND - BLOB, b"\xFF")


def two_labels(b):
    b.p.db.operands[canon(A + 0x0E)] = (".loword(TableB+CodeC-CodeC)", "", 0)


def other_piece(b):
    """The operand is written against a label of another piece (CodeA+$100 = TableB in the original)."""
    b.p.db.operands[canon(A + 0x0E)] = (".loword(CodeA+$100)", "", 0)
    b.rom[new_off(A + 0x0F):new_off(A + 0x0F) + 2] = bytes.fromhex("0003")


def label_moved(b):
    b.labels["CodeC"] += 1


CASES = [
    ("a field names a wrong but valid label (jsr TableB)", put(A + 1, "0000"), "wrong value"),
    ("a reference that did not follow (jsr)", put(A + 1, "0002"), "wrong value"),
    ("an immediate that did not follow", put(A + 0x0F, "0001"), "wrong value"),
    ("a table entry that names the other routine", put(B, "0002"), "wrong value"),
    ("a codec pointer field off by one", put(CODEC + 0x10, "0100"), "wrong value"),
    ("a wrong bank byte in an immediate", put(A + 0x12, "C2"), "wrong value"),
    ("a wrong bank byte in a 24-bit pointer", put(CODEC + 0x22, "C2"), "wrong value"),
    ("a wrong bank in a bank-start operand", put(A + 0x1A, "C2"), "wrong value"),
    ("a return address without its -1", put(A + 0x15, "0001"), "wrong value"),
    ("a branch to a wrong place", put(A + 0x1C, "E4"), "wrong value"),
    ("a RAM operand changed", put(A + 0x1E, "0110"), "wrong value"),
    ("an operand written against a label of another piece", other_piece, "cannot be checked"),
    ("an operand with several labels", two_labels, "cannot be checked"),
    ("one stray byte in a codec range", put(CODEC + 0x40, "FF"), "unexplained change"),
    ("one stray byte in code", put(A + 0x40, "FF"), "unexplained change"),
    ("one unmapped piece", unmapped, "unmapped"),
    ("original bytes in no piece", missing, "unmapped"),
    ("two pieces on the same bytes", overlapping, "overlap"),
    ("a compressed program that is not the linked one", blob_other_program, "compressed program"),
    ("bytes after the end of the compressed stream", blob_tail, "compressed program"),
    ("a stray byte in the linked program", program_stray, "unexplained change"),
    ("a wrong label in the linked program", program_wrong, "wrong value"),
    ("a stale reference in the linked program", program_stale, "wrong value"),
    ("a label the linker put elsewhere", label_moved, "label"),
]


def main(argv=None):
    saved = list(c816.OVERLAYS)
    c816.OVERLAYS[:] = [(0x7E8000, 0x7E8005, OV)]
    bad = 0
    try:
        r = run()
        n = sum(v["changed"] for v in r.kinds.values())
        if not r.ok or n != 13 or len(r.biased) != 1:
            bad += 1
            print("FAIL the good build: %d fields changed (13 expected), %d base(s) below their table (1 expected)" % (
                n, len(r.biased)))
            for k, lst in r.fail.items():
                print("  %s: %s" % (k, lst[:4]))
        for (name, damage, reason) in CASES:
            r = run(damage)
            if r.ok or reason not in r.fail:
                bad += 1
                print("FAIL %s: %s" % (name, "accepted" if r.ok else "refused, but as: %s" % ", ".join(r.fail)))
    finally:
        c816.OVERLAYS[:] = saved
    print("shifted-build check self-test: %d case(s), %d failure(s)" % (len(CASES) + 1, bad))
    return 1 if bad else 0

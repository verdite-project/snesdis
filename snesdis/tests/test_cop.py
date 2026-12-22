"""COP as a service call of the game, with parameters behind it; and a block move from a mirror bank. Made-up ROM."""
import unittest

from snesdis.tests import toyrom

SOURCE = toyrom.SOURCE.replace("""        jsr near
""", """        jsr near
        rep #$20
.a16
        ldx #.loword(blob)
        ldy #$2000
        lda #$0007
        .byte $54, $7E, $02                         ; mvn from bank $02, a mirror of $82
        .byte $02, $10, $33                         ; service $10: one byte, a code address or 0, a data address
        .addr .loword(other), .loword(words)
        lda #$1234
        .byte $02, $10, $44
        .word $0000
        .addr .loword(words)
        .byte $02, $11                              ; service $11: a far jump
        .faraddr landing
words:  .word $0002, $0110
        .byte $02, $77                              ; never run
landing:
        sep #$20
.a8
""").replace("handler: sep #$20", """other:  inc a
        bra landing
handler: sep #$20""")
SEEDS = ("seed 00:8000 m8 x8 t1", "cop $10 5 code16=1 ptr16=3", "cop $11 3 code24=0 end")


@unittest.skipUnless(toyrom.have_toolchain(), "the assembler is not built (tools/setup.py)")
class Cop(unittest.TestCase):
    def setUp(self):
        self.game = toyrom.Game(seeds=SEEDS, source=SOURCE)
        self.addCleanup(self.game.close)

    def ok(self, want, name, *args):
        code, out = self.game.run(name, *args)
        self.assertEqual(code, 0, out)
        self.assertIn(want, out)
        return out

    def test_trace_build_move(self):
        n = self.game.names
        self.ok("operand-width conflicts 0", "trace")
        text = self.game.read("db", "modules", "far", "code.txt")
        self.assertEqual(text.count("+5 bank=81 code16=1 ptr16=3\n"), 2, text)
        self.assertEqual(text.count("+3 bank=81 code24=0 end\n"), 1, text)
        self.assertIn("code %s-" % toyrom.at(n["other"]), text)
        self.assertIn("code %s-" % toyrom.at(n["landing"]), text)
        self.assertNotIn("code %s-" % toyrom.at(n["words"]), text)
        self.ok("", "reloc")
        self.ok("lint: 0 error(s)", "lint")
        self.ok("MATCH: ", "build", "--build-dir", "build/x")
        for spec in ("rotate", "pad=16,data=16", "pad=3,data=5"):
            self.ok("SHIFTED BUILD OK", "build", "--build-dir", "build/m", "--shift", spec)
            # the parameters moved with their COP, and the addresses among them follow
            with open(self.game.root + "/build/m/toy.sfc", "rb") as f:
                rom = f.read()
            at = rom.index(b"\x02\x10\x33")
            other, words = (int.from_bytes(rom[at + k:at + k + 2], "little") for k in (3, 5))
            self.assertEqual(rom[at + 7:at + 10], b"\xA9\x34\x12")
            self.assertEqual(rom[0x8000 | other & 0x7FFF], 0x1A)
            self.assertEqual(rom[0x8000 | words & 0x7FFF:][:4], b"\x02\x00\x10\x01")

    def test_without_the_lines(self):
        self.game.write("db/seeds.txt", SEEDS[0] + "\n")
        code, out = self.game.run("trace")
        self.assertIn("not followed: the code after 1 call(s)", out)
        self.assertIn("COP $10 (1 call(s)", out)

    def test_list_in_front(self):
        """list=: words up to the first without a bit of the mask come before the other parameters."""
        source = toyrom.SOURCE.replace("three:  brk", """three:  .byte $02, $20
        .word $7001, $1002, $0003, .loword(fourth)
        rts
        .byte $02, $77
fourth: inc a
        rts
        brk""")
        game = toyrom.Game(seeds=("seed 00:8000 m8 x8 t1", "cop $20 2 code16=0 list=$7000"), source=source)
        self.addCleanup(game.close)
        code, out = game.run("trace")
        text = game.read("db", "modules", "main", "code.txt")
        self.assertIn("+8 bank=80 code16=6", text, out)
        self.assertIn("code %s-" % toyrom.at(game.names["fourth"]), text)

    def test_declared_table_goes_on_behind_bad_entries(self):
        source = toyrom.SOURCE.replace(".word .loword(one), .loword(two), .loword(three), .loword(one)",
                                       ".word .loword(one), $FFFF, .loword(two), .loword(three), .loword(last)").replace(
            "three:  brk", "three:  stp").replace("nmi:    rti", "last:   inc a\n        rts\nnmi:    rti")
        game = toyrom.Game(seeds=(), source=source)
        self.addCleanup(game.close)
        game.write("db/seeds.txt", "seed 00:8000 m8 x8 t1\ntablelen %s 5\n" % toyrom.at(0x808000 + game.rom.index(b"\xFC")))
        code, out = game.run("trace")
        self.assertIn("the entry %s was not followed" % toyrom.at(game.names["three"]), out)
        self.assertIn("code %s-" % toyrom.at(game.names["last"]), game.read("db", "modules", "main", "code.txt"), out)

    def test_bank_of_a_transfer_is_the_one_before_its_start(self):
        """Two transfers in a row: the bank that is stored behind the start of the first is not its bank."""
        source = toyrom.SOURCE.replace("""        jsr near
""", """        rep #$10
.i16
        lda #^blob
        sta a:$4304
        ldx #.loword(blob)
        stx a:$4302
        lda #$01
        sta a:$420B
        stz a:$4304
        stz a:$420B
        jsr near
""")
        game = toyrom.Game(seeds=("seed 00:8000 m8 x8 t1",), source=source)
        self.addCleanup(game.close)
        game.run("trace")
        game.run("reloc")
        text = game.read("db", "modules", "far", "operands.auto.txt")
        site = game.names["far"] - 0x810000 - 0x8000 + 0x8000 + game.rom[0x8000:].index(b"\x8E\x02\x43") - 3
        self.assertRegex(text, r"%s \.loword\(data_%06X" % (toyrom.at(0x810000 | site), game.names["blob"]))

    def test_argument_in_front_of_a_change_of_width(self):
        source = toyrom.SOURCE.replace("""        jsr near
""", """        rep #$10
.i16
        ldx #.loword(blob)
        rep #$20
        jsr near
        sep #$20
""")
        game = toyrom.Game(seeds=(), source=source)
        self.addCleanup(game.close)
        game.write("db/seeds.txt", "seed 00:8000 m8 x8 t1\nptrarg %s X bank=82\n" % toyrom.at(game.names["near"]))
        game.run("trace")
        game.run("reloc")
        self.assertIn("# ptrarg X of the call", game.read("db", "modules", "far", "operands.auto.txt"))

    PARAMETERS = """three:  .byte $02, $CE
        .word $0000                                 ; the first word is 0: 6 bytes, a data address at 4
        .word $0202, .loword(fourth)
        .byte $02, $CE
        .word $0100, $0202, $0202, $0202            ; the low byte alone is 0: 9 bytes
        .byte $02
        .byte $02, $DD, $00, 2, 2, 2, 2, 2, 2       ; 7 bytes
        .byte $02, $DD, $07, 2, 2, 2, 2             ; 5 bytes
        .byte $02, $B0, $FF
        .faraddr landing2
        .byte $02, $B0, $FE
        .byte $02, $22, 3, 5                        ; the numbers 3 to 5: three words behind the two bytes
        .addr .loword(case3), .loword(case4), .loword(case3)
        .byte $02, $22, 9, 9
        .addr .loword(case5)
        rts
case3:  inc a
        rts
case4:  dec a
        rts
case5:  tax
        rts
landing2: tay
        rts
fourth: .byte $02, $77
        brk"""
    LINES = ("cop $CE 9", "cop $CE 6 when16=0 ptr16=4", "cop $DD 7 when8=0", "cop $DD 5", "cop $B0 1", "cop $B0 4 code24=1 when8=$FF", "cop $22 2 table=code16")

    def parameters(self, lines, source=PARAMETERS):
        game = toyrom.Game(seeds=("seed 00:8000 m8 x8 t1",) + tuple(lines), source=toyrom.SOURCE.replace("three:  brk", source))
        self.addCleanup(game.close)
        code, out = game.run("trace")
        self.assertEqual(code, 0, out)
        return game, out

    def test_parameters_that_depend_on_the_first(self):
        self.game, out = self.parameters(self.LINES)
        n, text = self.game.names, self.game.read("db", "modules", "main", "code.txt")
        got = [line.split(" ", 2)[2] for line in text.splitlines() if line.startswith("copargs")]
        self.assertEqual(got, ["+6 bank=80 ptr16=4", "+9 bank=80", "+7 bank=80", "+5 bank=80", "+4 bank=80 code24=1", "+1 bank=80",
                               "+8 bank=80 code16=2,4,6", "+4 bank=80 code16=2"], out)
        # all four routines behind the last RTS are code, and nothing behind them is
        self.assertIn("code %s-%s " % (toyrom.at(n["case3"] - 1), toyrom.at(n["fourth"])), text)
        self.assertNotIn("code %s-" % toyrom.at(n["fourth"]), text)
        self.ok("", "reloc")
        self.ok("lint: 0 error(s)", "lint")
        self.ok("MATCH: ", "build", "--build-dir", "build/x")
        for spec in ("rotate", "pad=16,data=16"):
            self.ok("SHIFTED BUILD OK", "build", "--build-dir", "build/m", "--shift", spec)
            with open(self.game.root + "/build/m/toy.sfc", "rb") as f:
                rom = f.read()
            at = rom.index(b"\x02\x22\x03\x05") + 4
            words = [int.from_bytes(rom[at + i:at + i + 2], "little") for i in (0, 2, 4)]
            self.assertNotEqual(words[0], n["case3"] & 0xFFFF, spec)
            self.assertEqual([rom[w & 0x7FFF] for w in words], [0x1A, 0x3A, 0x1A], spec)

    def test_code_behind_parameters_starts_no_routine(self):
        """A script stays one routine: neither what goes on behind a COP nor the target of its branch starts another."""
        source = """three:  .byte $02, $20, $05                         ; a branch
        .addr .loword(inner)
        inc a
        .byte $02, $21, $05
        dec a
inner:  tax
        .byte $02, $20, $05
        .addr .loword(last)
        rts
last:   tay
        .byte $02, $22, $05                         ; the program does not go on behind this one
        inc a
        rts
        brk"""
        game, _out = self.parameters(("cop $20 3 code16=1", "cop $21 1", "cop $22 1 end"), source)
        game.run("reloc")
        code, out = game.run("build", "--build-dir", "build/x")
        self.assertEqual(code, 0, out)
        text = game.read("build", "x", "src", "main", "bank80.s")
        text = text[text.index("sub_%06X:" % game.names["three"]):]
        self.assertRegex(text, r"\.addr \.loword\(@loc_%06X\)\n    inc a\n" % game.names["inner"])
        self.assertIn("\n@loc_%06X:" % game.names["last"], text)
        self.assertEqual(text.count("\nsub_"), 0, text)

    def test_table_of_other_kinds_behind_a_list(self):
        """Condition and table count from behind the list; a table can hold data addresses and long ones."""
        source = """three:  .byte $02, $20
        .word $7001, $0002
        .byte 1, 2
        .addr .loword(fourth), .loword(fourth)
        .byte $02, $20
        .word $0003
        .byte 0, 0, $02
        .faraddr fourth
        rts
        .byte $02, $77
fourth: inc a
        rts
        brk"""
        game, out = self.parameters(("cop $20 2 list=$7000 table=ptr16", "cop $20 3 list=$7000 table=code24 when8=0"), source)
        text = game.read("db", "modules", "main", "code.txt")
        self.assertIn("+10 bank=80 ptr16=6,8\n", text, out)
        self.assertIn("+8 bank=80 code24=5\n", text, out)
        self.assertIn("code %s-" % toyrom.at(game.names["fourth"]), text)

    def test_no_line_fits(self):
        """Only conditions that do not hold, or a table that ends before it starts: the path stops there and the trace says so."""
        for data, line in (("$05", "cop $21 1 when8=4"), ("$05, $04", "cop $21 2 table=code16")):
            source = toyrom.SOURCE.replace("        jsr near\n", "stop:   .byte $02, $21, %s\n        jsr near\n" % data)
            game = toyrom.Game(seeds=("seed 00:8000 m8 x8 t1", line, "cop any 0"), source=source)
            self.addCleanup(game.close)
            _code, out = game.run("trace")
            self.assertRegex(out, r"%s \(m8 x\d+\): COP \$21, and no line for it in db/seeds.txt fits what follows it" % toyrom.at(game.names["stop"]))
            self.assertNotIn("copargs", game.read("db", "modules", "far", "code.txt").split("offsets\n")[-1])

    def test_bad_conditions(self):
        for line in ("cop $10 1 when16=0", "cop $10 0 when8=0", "cop $10 2 when8=256", "cop $10 2 when8=0 when16=0", "cop $10 2 when8=x", "cop $10 1 table=code16",
                     "cop $10 2 table=words", "cop $10 2 when8=1\ncop $10 3 when8=$01", "cop $10 2\ncop $10 3 when8=1\ncop $10 4"):
            self.game.write("db/seeds.txt", SEEDS[0] + "\n" + line + "\n")
            self.assertIn("once for each number and condition", self.game.run("lint")[1], line)

    def test_bad_lines(self):
        for line in ("cop $10", "cop $10 2 code24=0", "cop $10 2 code16=1", "cop $100 2", "cop $10 2 other=0", "cop $10 1\ncop $10 1"):
            self.game.write("db/seeds.txt", SEEDS[0] + "\n" + line + "\n")
            self.assertIn("parameter bytes", self.game.run("lint")[1], line)


if __name__ == "__main__":
    unittest.main()

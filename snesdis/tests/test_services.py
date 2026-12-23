"""The services a game calls with COP or BRK (db/services.txt): the trace, calls as one line of source, moved builds, operand
lines, lint and show. Made-up ROM."""
import os
import re
import unittest

from snesdis.tests import toyrom
from snesdis.tests.toyrom import at

SERVICES = """
cop $10 SRV_NUMBERS   count:byte,dec mask:byte near:sbyte far:sword size:word when:word,dec big:long bits:byte,bin short:word,hex3
cop $11 SRV_JUMP      flag:word,hex3,bits=State,of=Flag target:code16
cop $12 SRV_CALL      script:code24 back:code16,none=0-$7FFF
cop $13 SRV_SHOW      text:ptr16 other:ptr16,bank=82 long:ptr24
cop $14 SRV_SHOW_FAR  bank:byte text:ptr16,bankat=bank
cop $15 SRV_IF_FLAGS  flag:word,hex3,list=$7000,of=Flag,bits=Join target:code16
cop $16 SRV_SWITCH    first:byte,dec last:byte,dec target:code16,table
cop $17 SRV_BUTTONS   mask:word,bits=Pad
cop $18 SRV_TABLE     number:byte
cop $18 SRV_TABLE     when8=$FF number:byte lists:ptr24
cop $19 SRV_CHASE     when16=0 again:word speed:word
cop $19 SRV_CHASE     frames:word,dec speed:word,dec
cop $1A SRV_POKE      register:byte,page=$21 cell:ptr16,bank=7E store:ptr24
cop $1B SRV_PACKED    blob:ptr24,lin=80
cop $1C SRV_GO        end script:code24
cop $1D SRV_YIELD
brk $05 BRK_PRINT     text:ptr16 count:byte,dec
"""
CONSTS = """
SET         $8000 State
CLEAR       0     State
FLAG_DOOR   $012  Flag
FLAG_KEY    $013  Flag
AND_NEXT    $2000 Join
NEGATED     $8000 Join
BTN_A       $0080 Pad
BTN_B       $8000 Pad
BTN_START   $1000 Pad
"""
CALLS = r"""three:
        .byte $02, $10, 16, $F0, $FE
        .word $FFF0, $0123, 300
        .faraddr $012345
        .byte $05, $23, $01
        .byte $02, $11
        .word $8012, .loword(inner)
        .byte $02, $11
        .word $0044, .loword(inner)
        .byte $02, $12
        .faraddr handler
        .word .loword(inner)
        .byte $02, $12
        .faraddr handler
        .word $0040
inner:  .byte $02, $13
        .addr .loword(wordsA), .loword(blob)+4
        .faraddr blob
        .byte $02, $14, ^blob
        .addr .loword(blob)+2
        .byte $02, $15
        .word $2012, $A013, $8055, .loword(inner)
        .byte $02, $16, 3, 5
        .addr .loword(case3), .loword(case4), .loword(case3)
        .byte $02, $17
        .word $9081
        .byte $02, $18, $07
        .byte $02, $18, $FF
        .faraddr blob
        .byte $02, $19
        .word 0, 5
        .byte $02, $19
        .word 60, 5
        .byte $02, $1A, $05, $00, $20
        .faraddr $7E2004
        .byte $02, $1B
        .faraddr ((^blob - $80) << 15) | (.loword(blob) & $7FFF)
        .byte $00, $05
        .addr .loword(wordsB)
        .byte 7
        .byte $02, $1D
        .byte $02, $1C
        .faraddr leaves
case3:  inc a
        rts
case4:  dec a
        rts
leaves: tax
        rts
        .byte $FF, $FF"""
WANT = r"""
SRV_NUMBERS 16, \$F0, -2, -16, \$0123, 300, \$012345, %00000101, \$123
SRV_JUMP SET \| FLAG_DOOR, @(\w+)
SRV_JUMP CLEAR \| \$044, @\1
SRV_CALL Far_Handler, @\1
SRV_CALL Far_Handler, \$0040
SRV_SHOW \w+, \w+, Blob
SRV_SHOW_FAR \w+
SRV_IF_FLAGS FLAG_DOOR \| AND_NEXT, FLAG_KEY \| AND_NEXT \| NEGATED, \$055 \| NEGATED, @\1
SRV_SWITCH 3, 5, @(\w+), @\w+, @\2
SRV_BUTTONS BTN_A \| BTN_START \| BTN_B \| \$0001
SRV_TABLE \$07
SRV_TABLE \$FF, Blob
SRV_CHASE \$0000, \$0005
SRV_CHASE 60, 5
SRV_POKE <BGMODE, buffer, buffer\+\$4
SRV_PACKED Blob
BRK_PRINT \w+, 7
SRV_YIELD
SRV_GO @\w+
""".strip().split("\n")
SEEDS = ("seed 00:8000 m8 x8 t1",)


@unittest.skipUnless(toyrom.have_toolchain(), "the assembler is not built (tools/setup.py)")
class Services(unittest.TestCase):
    def game(self, calls=CALLS, services=SERVICES, seeds=(), consts=CONSTS, profile=""):
        # the BRK of the game is a service here, not a stop
        g = toyrom.Game(seeds=SEEDS + tuple(seeds), source=toyrom.SOURCE.replace("three:  brk", calls), profile=profile, ram=("7E:2000 $10 buffer",),
                        files={"db/services.txt": services, "db/modules/main/consts.txt": consts})
        self.addCleanup(g.close)
        g.write("game.toml", g.read("game.toml").replace('trap = ["BRK"]', "trap = []"))
        n = g.names
        g.write("db/modules/far/labels.txt", "%s routine Far_Handler\n" % at(n["handler"]))
        g.write("db/modules/data/labels.txt", "%s data Blob\n" % at(n["blob"]))
        self.g = g
        self.out = self.ok("", "trace")
        self.ok("", "reloc")
        return g

    def ok(self, want, name, *args):
        code, out = self.g.run(name, *args)
        self.assertEqual(code, 0, out)
        self.assertIn(want, out)
        return out

    def source(self):
        self.ok("MATCH: ", "build", "--build-dir", "build/x")
        return self.g.read("build", "x", "src", "main", "bank80.s")

    def calls(self, text):
        return [line.strip() for line in text.split("\n") if re.match(r"\s+(SRV|BRK)_", line)]

    def test_every_kind(self):
        g = self.game()
        self.assertNotIn("not followed", self.out)
        text = self.source()
        got = "\n".join(self.calls(text))
        self.assertRegex(got, "^" + "\n".join(WANT) + "$")
        self.assertNotIn(".incbin", text)
        self.assertIn("lint: 0 error(s)", self.ok("", "lint"))
        # moved: every address among the parameters follows, every number stays
        n = g.names
        for spec in ("rotate", "pad=16,data=16", "pad=3,data=5"):
            self.ok("SHIFTED BUILD OK", "build", "--build-dir", "build/m", "--shift", spec)
            with open(os.path.join(g.root, "build", "m", "toy.sfc"), "rb") as f:
                rom = f.read()

            def word(i):
                return int.from_bytes(rom[i:i + 2], "little")

            def place(a24):
                return (a24 >> 16 & 0x7F) << 15 | a24 & 0x7FFF

            i = rom.index(b"\x02\x14")
            blob = place(rom[i + 2] << 16 | word(i + 3))
            self.assertEqual(rom[blob:blob + 5], b"DE UP", spec)
            i = rom.index(b"\x02\x1B")
            blob = int.from_bytes(rom[i + 2:i + 5], "little")
            self.assertEqual(rom[blob:blob + 5], b"MADE ", spec)
            i = rom.index(b"\x02\x16")
            self.assertEqual([rom[word(i + k) & 0x7FFF] for k in (4, 6, 8)], [0x1A, 0x3A, 0x1A], spec)
            i = rom.index(b"\x00\x05", rom.index(b"\x02\x1B"))
            self.assertEqual(rom[word(i + 2) & 0x7FFF:][:4], bytes.fromhex("BC9AF0DE"), spec)
            i = rom.index(b"\x02\x12")
            self.assertEqual(rom[place(rom[i + 4] << 16 | word(i + 2)):][:2], b"\xE2\x20", spec)
        self.assertNotEqual(n["blob"], 0)

    def test_one_file_in_another_bank(self):
        """The bank byte of an address in two parameters goes with it."""
        g = self.game("three:  .byte $02, $14, ^blob\n        .addr .loword(blob)+2\n        rts\n")
        self.ok("BUILD OK", "build", "--build-dir", "build/m", "--shift", "pad=16", "--expand", "0x40000", "--move", "data/bank82.s=84")
        with open(os.path.join(g.root, "build", "m", "toy.sfc"), "rb") as f:
            rom = f.read()
        self.assertEqual(rom[rom.index(b"\x02\x14") + 2] & 0x7F, 4)
        # without its bank among the parameters it cannot
        self.game("three:  .byte $02, $13\n        .addr 0, .loword(blob)\n        .faraddr blob\n        rts\n")
        code, out = self.g.run("build", "--build-dir", "build/m", "--shift", "pad=16", "--expand", "0x40000", "--move", "data/bank82.s=84")
        self.assertNotEqual(code, 0)
        self.assertIn("its target moved to another bank, which 16 bits cannot say", out)

    def test_operand_lines(self):
        g = self.game()
        site = 0x800000 | 0x8000 + g.rom.index(b"\x02\x10\x10")
        jump = 0x800000 | 0x8000 + g.rom.index(b"\x02\x11\x44")
        far = 0x800000 | 0x8000 + g.rom.index(b"\x02\x14")
        good = "%s when=5*60, size=$0100+$23\n%s FLAG_DOOR+$32, @here\n%s Blob+1+1\n" % (at(site), at(jump), at(far))
        g.write("db/modules/main/labels.txt", "%s local here\n" % at(g.names["inner"]))
        g.write("db/modules/main/operands.txt", good)
        got = self.calls(self.source())
        self.assertEqual(got[0], "SRV_NUMBERS 16, $F0, -2, -16, $0100+$23, 5*60, $012345, %00000101, $123")
        self.assertEqual(got[2], "SRV_JUMP FLAG_DOOR+$32, @here")
        self.assertIn("SRV_SHOW_FAR Blob+1+1", got)
        for line, why in (("when=301", "is $12C in the ROM"), ("other=1", "has no parameter other"), ("1, 2", "want 9 expressions"),
                          ("size=.loword(Blob)-$7000", "")):
            g.write("db/modules/main/operands.txt", "%s %s\n" % (at(site), line))
            code, out = g.run("lint")
            self.assertNotEqual(code, 0, line)
            self.assertIn("operand override at %s" % at(site), out)
            self.assertIn(why, out)
        g.write("db/modules/main/operands.txt", "%s CLEAR | $044, %d\n" % (at(jump), g.names["inner"] & 0xFFFF))
        self.assertIn("names no label", g.run("lint")[1])

    def test_show(self):
        g = self.game()
        out = self.ok("COP $11: SRV_JUMP, 2 call(s)", "show", "SRV_JUMP")
        self.assertIn("SRV_JUMP SET | FLAG_DOOR, @", out)
        self.assertEqual(self.ok("", "show", "cop:11"), out)
        out = self.ok("FLAG_DOOR: $12 of Flag, 2 service call(s)", "show", "FLAG_DOOR")
        self.assertIn("SRV_IF_FLAGS 1, SRV_JUMP 1", out)
        self.assertIn("no constant: $44 of Flag, 1 service call(s)", self.ok("", "show", "Flag=$44"))
        self.assertIn("BTN_B: $8000 of Pad, 1 service call(s)", self.ok("", "show", "BTN_B"))
        self.assertRegex(self.ok("", "show", "--unnamed", "main"), r"(?m)^Flag +\$044 +1  80:")
        self.assertRegex(self.ok("", "show", "Blob", "--refs"), r"SRV_SHOW +in ")
        self.assertRegex(self.ok("", "show", "buffer"), r"param +SRV_POKE <BGMODE, buffer")
        self.assertRegex(self.ok("", "show", at(g.names["three"]), "--at"), r"0210\+15 +SRV_NUMBERS 16, ")

    def test_fallbacks(self):
        """A label or code inside the parameters, a pointer where none is declared: rows of numbers, and lint says so."""
        calls = """three:  .byte $02, $20, $07
inner:  .word $1234
        .byte $02, $21, $11
        .addr .loword(wordsA)
        lda a:.loword(inner)
        rts
        brk"""
        services = "cop $20 SRV_A one:byte two:word\ncop $21 SRV_B one:byte two:word\ncop $21 SRV_B when8=$44 one:byte\n"
        g = self.game(calls, services, consts="")
        g.write("db/modules/main/trace.txt", "ptrfield %s ptr16\n" % at(g.names["inner"] + 5))
        self.ok("", "reloc")
        text = self.source()
        self.assertRegex(text, r"    \.byte \$02, \$20.*\n    \.byte \$07\n\n\w+:\n    \.byte \$34, \$12\n")
        self.assertRegex(text, r"SRV_B \$11, \.loword\(\w+\)\n")          # a relocated word is no fault
        self.assertNotIn("incbin", text)
        out = self.ok("", "lint")
        self.assertIn("SRV_A: 1 call(s) are written as bytes, because a label lies inside the parameters", out)
        g = self.game(calls.replace(".addr .loword(wordsA)", ".word $1290"), services, consts="")
        self.assertIn("SRV_B $11, $1290", self.source())
        g.write("db/modules/main/trace.txt", "ptrfield %s ptr16\n" % at(g.names["inner"] + 4))
        self.ok("", "reloc")
        self.assertIn("a pointer inside them is not where the declaration has an address", self.ok("", "lint"))
        self.assertNotIn("SRV_B", self.source().replace("; SRV_B", ""))

    def test_unused_names_inside(self):
        """A label line for a parameter that nothing refers to does not break the call."""
        g = self.game()
        i = 0x808000 + g.rom.index(b"\x02\x16\x03") + 4
        g.write("db/modules/main/labels.txt", "%s data Cases\n" % at(i))
        self.assertIn("label Cases (%s): it is a parameter of SRV_SWITCH and nothing refers to it" % at(i), self.ok("", "lint"))
        self.assertTrue(any(c.startswith("SRV_SWITCH 3, 5") for c in self.calls(self.source())))

    def test_comments(self):
        g = self.game()
        i = 0x808000 + g.rom.index(b"\x02\x11\x12")
        g.write("db/modules/main/comments.txt", "%s eol the door\n%s pre is it open?\n%s eol and on\n" % (at(i), at(i), at(i + 4)))
        text = self.source()
        self.assertRegex(text, r"    ; is it open\?\n    SRV_JUMP SET \| FLAG_DOOR, @\w+ +; the door.*and on\n")

    def test_lines_that_say_it_twice(self):
        """A `cop` line of seeds.txt beside a declaration must say the same, or `partial`."""
        g = self.game()
        for line, want in (("cop $11 4 code16=2", None), ("cop $11 4", "is declared in another way as SRV_JUMP"),
                           ("cop $11 6 code16=2", "is declared in another way as SRV_JUMP"), ("cop $11 2 end partial", None)):
            g.write("db/seeds.txt", "\n".join([*SEEDS, line, ""]))
            _code, out = g.run("lint")
            (self.assertNotIn if want is None else self.assertIn)(want or "in another way", out, line)

    def test_bad_lines(self):
        g = self.game()
        for line in ("cop $10", "cop $100 X", "cop $30 X a:nothing", "cop $30 X a:byte a:byte", "cop $30 X a:word b:word,list=1", "cop $30 X a:byte,table",
                     "cop $30 X a:ptr16,bankat=b", "cop $30 X a:code16,table b:byte", "cop $30 X a:byte,of=A,of=B", "cop $30 X a:byte,color=1", "xop $30 X"):
            g.write("db/services.txt", SERVICES + line + "\n")
            code, out = g.run("lint")
            self.assertNotEqual(code, 0, line)
            self.assertRegex(out, r"services\.txt:\d+: error", line)
        g.write("db/services.txt", SERVICES + "cop $11 SRV_OTHER a:byte\n")
        self.assertIn("services.txt", g.run("lint")[1])
        g.write("db/services.txt", SERVICES)
        g.write("db/modules/main/consts.txt", CONSTS + "SRV_JUMP $12\n")
        self.assertNotEqual(g.run("lint")[0], 0)

    def test_numbers_of_other_data(self):
        """[output] numbers: data without a codec is listed in every file, up to that size of a piece."""
        for profile, listed in (("", False), ("numbers = 64\n", True)):
            g = self.game(profile=profile)                 # the last table of the profile is [output]
            self.source()
            text = g.read("build", "x", "src", "data", "bank82.s")
            self.assertEqual("incbin \"rom/" in text, not listed, text)
            self.assertEqual(".byte $4D" in text, listed, text)


if __name__ == "__main__":
    unittest.main()

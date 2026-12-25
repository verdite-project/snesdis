"""Pointers in code and data that reloc has to find, and the ones it must leave alone. Made-up games."""
import os
import re
import unittest

from snesdis.tests import test_packed, toyrom
from snesdis.tests.toyrom import at

SEEDS = ["seed 00:8000 m8 x8 t1 entry", "hook $0125 m8 x16"]
CALL = "        jsl f:far "


class Case(unittest.TestCase):
    def tearDown(self):
        if getattr(self, "g", None):
            self.g.close()

    def game(self, code="", seeds=(), data="", files={}, call="        jsr extra\n", hirom=None):
        """The toy game with a routine `extra` in bank 80 (A and X with 16 bits at its entry), and data in bank 82."""
        if hirom is None:
            source = toyrom.SOURCE.replace(CALL, "        rep #$30\n.a16\n" + call + "        sep #$20\n.a8\n" + CALL)
            source = source.replace("nmi:    rti", "nmi:    rti\n.a16\n.i16\n" + code + "\n.a8\n")
            source = source.replace('.segment "HEAD"', data + '\n.segment "HEAD"')
        else:
            source = hirom
        self.g = g = toyrom.Game(source=source, hirom=hirom is not None)
        self.n = g.names
        named = lambda s: re.sub(r"\{(\w+)\}", lambda m: at(self.n[m[1]]), s)
        g.write("db/seeds.txt", "\n".join(SEEDS[:1 if hirom else 2] + [named(s) for s in seeds]) + "\n")
        for rel, text in files.items():
            g.write(rel, named(text))
        self.ok("trace")
        return self.reloc()

    def ok(self, *args):
        code, out = self.g.run(*args)
        self.assertEqual(code, 0, out)
        return out

    def reloc(self):
        """-> {label or address: expression} of the operand lines."""
        self.said = self.ok("reloc")
        if not os.path.exists(os.path.join(self.g.root, "db", "modules", "main", "operands.auto.txt")):
            return {}
        text = self.g.read("db/modules/main/operands.auto.txt")
        return {m[1]: m[2] for m in re.finditer(r"(?m)^(\S+) (.*?)  # ", text)}

    def moved(self, *shifts):
        for i, shift in enumerate(shifts or ("rotate", "pad=16")):
            self.ok("build", "--build-dir", "build/s%d" % i, "--shift", shift)
        return self.ok("lint")


@unittest.skipUnless(toyrom.have_toolchain(), "ca65/ld65 are not installed")
class Lines(Case):
    CODE = """
extra:  pea .loword(inner-1)                        ; the RTS of `other` goes to a place inside it
        jmp other
other:  lda a:$0010
        beq inner
        inc a
inner:  sta a:$0012
        rts
"""

    def game(self, *a, **kw):
        # the pushed address is reached twice: once by the RTS, once by the branch
        return super().game(self.CODE, *a, **kw)

    def test_operand_names_a_local_label_of_another_routine(self):
        ops = self.game(files={"db/modules/main/labels.txt": "{inner} local inner\n{other} routine Test_Other\n{extra} routine Test_Extra\n"})
        self.assertEqual(ops[at(self.n["extra"])], ".loword(loc_%06X-1)" % self.n["inner"])
        self.assertIn("cannot be a cheap local", self.moved())
        src = self.g.read("build/s0/src/main/bank80.s")
        self.assertRegex(src, r"pea \.loword\(loc_%06X-1\)" % self.n["inner"])

    def test_a_generated_line_that_does_not_fit_is_an_error(self):
        self.game()
        path = "db/modules/main/operands.auto.txt"
        text = self.g.read(path)
        for new, why in ((".loword(sub_%06X)" % self.n["extra"], "but the ROM has"), (".loword(Nothing_Here)", "Nothing_Here")):
            with self.subTest(line=new):
                self.g.write(path, re.sub(r"(?m)^%s .*?  #" % at(self.n["extra"]), "%s %s  #" % (at(self.n["extra"]), new), text))
                for tool in (("lint",), ("build", "--build-dir", "build/x"), ("build", "--build-dir", "build/y", "--shift", "rotate")):
                    code, out = self.g.run(*tool)
                    self.assertEqual(code, 1, out)
                    self.assertRegex(out, r"error: generated operand line for %s does not fit.*%s.*stays a number" % (at(self.n["extra"]), why))

    def test_a_generated_line_without_an_instruction(self):
        self.game()
        path = "db/modules/main/operands.auto.txt"
        self.g.write(path, self.g.read(path) + "%s .loword(sub_%06X)  # old\n" % (at(self.n["extra"] + 1), self.n["extra"]))
        self.assertIn("no instruction with an operand starts there", self.ok("lint"))

    def test_a_ptrimm_line_without_effect_is_an_error(self):
        self.game(seeds=["ptrimm {other} bank=70"])             # save RAM
        self.assertIn("error: ptrimm %s: $700010 is not a ROM address with a label" % at(self.n["other"]), self.said)
        code, out = self.g.run("lint")
        self.assertEqual(code, 1, out)
        self.assertIn("error: ptrimm %s: the operand stays a number" % at(self.n["other"]), out)


@unittest.skipUnless(toyrom.have_toolchain(), "ca65/ld65 are not installed")
class Contexts(Case):
    """A context line that gives one of D and DB, inside a routine that knows the other."""
    CODE = """
extra:  pea $0200
        pld
        lda z:$10
        beq inner
        inc a
inner:  sta z:$12
back:   lda z:$14
        bne inner
end:    pea $0000
        pld
        rts
"""

    def known(self, *lines, seeds=()):
        """-> {label: what context.auto.txt says}, with these context lines."""
        self.game(self.CODE, seeds, files={"db/modules/main/context.txt": "".join(l + "\n" for l in lines)})
        out = {}
        for m in re.finditer(r"(?m)^(\w\w):(\w+)-\w\w:(\w+) (.*)$", self.g.read("db/modules/main/context.auto.txt")):
            for n in ("inner", "back"):
                if int(m[2], 16) <= self.n[n] & 0xFFFF < int(m[3], 16):
                    out[n] = m[4]
        return out

    def test_the_other_register_comes_from_the_flow(self):
        self.assertEqual(self.known(), {"inner": "D=$0200 DB=$80", "back": "D=$0200 DB=$80"})
        self.g.close()
        self.assertIn("D=$0200", self.known("{inner}-{back} DB=$80")["inner"])
        self.g.close()
        # two lines whose code leads to each other: the flow from the start of the routine still counts
        known = self.known("{inner}-{back} DB=$80", "{back}-{end} DB=$80")
        self.assertTrue(all("D=$0200" in known[n] for n in known), known)
        self.assertEqual(set(known), {"inner", "back"})

    def test_an_entry_point_keeps_its_doubt(self):
        """`entry` says that the code is entered there from somewhere else."""
        known = self.known(seeds=["entry {inner} DB=$80"])
        self.assertNotIn("D=", known.get("inner", ""))
        self.g.close()
        known = self.known("{inner}-{back} DB=$80", seeds=["entry {inner} DB=$80"])
        self.assertNotIn("D=", known.get("inner", ""))

    def test_code_that_nothing_else_reaches(self):
        self.game("extra:  rts\nalone:  lda z:$10\nloop:   sta z:$12\n        bne alone\n        rts\n", ["seed {alone} m16 x16 t1 entry"],
                  files={"db/modules/main/context.txt": "{alone}-{loop} DB=$80\n"})
        self.assertNotRegex(self.g.read("db/modules/main/context.auto.txt"), r"(?m)^%s-.* D=" % at(self.n["alone"]))


@unittest.skipUnless(toyrom.have_toolchain(), "ca65/ld65 are not installed")
class NoPointer(Case):
    """`notptr`: words that look like addresses to reloc, and are none."""
    CODE = """
extra:  lda f:table,x
        sta z:$30
        lda ($30)
        rts
        .a8
table:  .word .loword(wordsA), .loword(wordsB)
number: .word $8010
more:   .word .loword(wordsB), 0
"""

    def tables(self, *seeds):
        self.game(self.CODE, seeds)
        return re.findall(r"(?m)^(\S+) \+(\S+) ptr16 bank=80 +# loaded", self.g.read("db/modules/main/data.auto.txt"))

    def test_a_word_in_a_table(self):
        self.assertEqual([n for _a, n in self.tables()], ["$8"])
        self.moved()
        self.g.close()
        self.assertEqual(self.tables("notptr {number} +2"), [(at(self.n["table"]), "$4"), (at(self.n["more"]), "$2")])
        self.moved()
        with open(os.path.join(self.g.root, "build", "s1", "toy.sfc"), "rb") as f:
            self.assertEqual(f.read()[(self.n["number"] & 0x7FFF) + 16:][:2], b"\x10\x80")

    def test_a_range_that_keeps_nothing_out(self):
        self.tables("notptr {jumps} +2")
        self.assertRegex(self.said, r"seeds\.txt:3: warning: notptr .* nothing is taken for a table")

    def test_a_ptrfield_line_there(self):
        self.tables("notptr {number} +2", "ptrfield {number} ptr16")
        code, out = self.g.run("lint")
        self.assertEqual(code, 1, out)
        self.assertRegex(out, r"error: pointer field %s-.* lies in the range of `notptr" % at(self.n["number"]))

    def test_old_generated_lines(self):
        """The line is new and reloc.py has not run since."""
        self.tables()
        self.g.write("db/seeds.txt", self.g.read("db/seeds.txt") + "notptr %s +2\n" % at(self.n["number"]))
        code, out = self.g.run("build", "--build-dir", "build/x")
        self.assertEqual(code, 1, out)
        self.assertIn("run tools/dis/reloc.py", out)
        self.reloc()
        self.moved()


@unittest.skipUnless(toyrom.have_toolchain(), "ca65/ld65 are not installed")
class Constants(Case):
    """16-bit constants: which are addresses, and what a line can say about them."""

    def test_a_cell_that_only_other_routines_use_as_a_pointer(self):
        """$30 is a pointer in `reads`; in the others it is a scratch cell, except in `keeps`."""
        ops = self.game("""
extra:  jsr pushed
        jsr plain
        jsr both
        jmp keeps
reads:  ldy #$0000
        lda ($30),y
        rts
pushed: pei ($30)
        ldx #.loword(wordsA)
        stx z:$30
        lda z:$30
        sta a:$0014
        plx
        stx z:$30
        rts
plain:  ldx #.loword(wordsA)
        stx z:$30
        lda z:$30
        beq over
        sta a:$0014
over:   stz z:$30
        rts
both:   ldx #.loword(wordsA)
        stx z:$30
        lda a:$0014
        beq out
        stz z:$30
out:    rts
keeps:  ldx #.loword(wordsA)
        stx z:$30
        jmp reads
""")
        got = [n for n, off in (("pushed", 2), ("plain", 0), ("both", 0), ("keeps", 0)) if at(self.n[n] + off) in ops]
        self.assertEqual(got, ["both", "keeps"])
        self.moved()

    def test_ptrarg_with_direct_page_cells(self):
        ops = self.game("""
extra:  lda a:$0040                                 ; nothing knows where the direct page is
        tcd
low:    lda #.loword(blob+4)
        sta z:$66
high:   lda #^blob
        sta z:$68
        jsr shows
        txa
        clc
low2:   adc #.loword(blob+4)
        sta z:$66
        sep #$20
.a8
high2:  lda #^blob
        sta z:$68
        rep #$20
.a16
        jsr shows
        lda #$0000
        tcd
        rts
shows:  lda [$66]
        rts
""", seeds=["ptrarg {shows} $66 bank=$68"])
        for low, high in (("low", "high"), ("low2", "high2")):
            self.assertRegex(ops[at(self.n[low])], r"^\.loword\(data_82\w+(\+4)?\)$")
            self.assertRegex(ops[at(self.n[high])], r"^\^")
        self.moved()

    def test_ptrarg_with_a_copy_of_a(self):
        """`adc #base / tay` names an address; an `adc` whose sum went elsewhere before `lda table,x / tay` does not."""
        ops = self.game("""
extra:  txa
        clc
base:   adc #.loword(blob+4)
        tay
        lda #^blob
        jsr shows
        lda z:$20
        clc
number: adc #.loword(blob+4)                        ; by chance
        sta z:$22
        lda f:wordsA,x
        tay
bank:   lda #^blob
        jsr shows
        rts
shows:  sta z:$68
        sty z:$66
        rts
""", seeds=["ptrarg {shows} Y bank=A.lo"])
        self.assertRegex(ops[at(self.n["base"])], r"^\.loword\(data_82\w+(\+4)?\)$")
        self.assertNotIn(at(self.n["number"]), ops)
        self.assertNotIn(at(self.n["bank"]), ops)

    def test_ptrarg_with_two_ways_to_one_call(self):
        """Each way has the address and the bank of its own block."""
        ops = self.game("""
extra:  sep #$20
.a8
        lda a:$0040
        beq other
low:    ldy #.loword(blob+4)
        sty z:$66
high:   lda #^blob
        sta z:$68
        bra both
other:
low2:   ldy #.loword(wordsA)
        sty z:$66
high2:  lda #^wordsA
        sta z:$68
both:   jsr shows
        rep #$20
.a16
        rts
.a8
shows:  lda [$66]
        rts
""", seeds=["ptrarg {shows} $66 bank=$68"])
        for name, want in (("low", r"^\.loword\(data_82\w+(\+4)?\)$"), ("high", r"^\^data_82"), ("low2", r"^\.loword\(data_80\w+\)$"), ("high2", r"^\^data_80")):
            self.assertRegex(ops[at(self.n[name])], want)
        self.moved()

    def test_cells_that_take_numbers_too(self):
        """`[pointers] number_cells`: one routine takes an address in the cell, another a place on the screen."""
        code = """
extra:  lda #.loword(blob)                          ; by chance
        sta z:$66
        lda #$0082
        sta z:$68
        jsr puts
        jsr own
        rts
puts:   lda z:$66
        clc
        adc z:$68
        sta a:$0140
        rts
own:    lda #.loword(blob+4)
        sta z:$66
        lda #^blob
        sta z:$68
        lda [$66]
        rts
"""
        ops = self.game(code)
        self.assertIn(at(self.n["extra"]), ops)
        with open(os.path.join(self.g.root, "game.toml"), "a", encoding="utf-8") as f:
            f.write("\n[pointers]\nnumber_cells = [0x66]\n")
        ops = self.reloc()
        self.assertNotIn(at(self.n["extra"]), ops)
        self.assertRegex(ops[at(self.n["own"])], r"^\.loword\(data_82\w+(\+4)?\)$")
        self.moved()

    def test_an_index_that_always_comes_from_another_store(self):
        """$30 is the index of a bank, but what `counts` puts there never gets to one of these loads; `keeps` hands it to `read`."""
        code = """
extra:  jsr walks
        jsr counts
        jmp keeps
walks:  lda a:$0014
        sta z:$30
        jsr nothing
        jsr read
again:  inc z:$30
        ldx z:$30
        lda f:$820000,x
        bne again
        rts
nothing: stz z:$44
        rts
read:   ldx z:$30
        lda f:$820000,x
        rts
counts: tya
        clc
number: adc #.loword(blob)                          ; by chance
        sta z:$30
        cpy z:$30
        rts
keeps:  lda #.loword(blob)
        sta z:$30
        jmp read
"""
        ops = self.game(code)
        self.assertIn(at(self.n["keeps"]), ops)
        self.assertNotIn(at(self.n["number"]), ops)
        self.moved()
        # a call in between that may store there
        self.g.close()
        ops = self.game(code.replace("stz z:$44", "stz z:$30"))
        self.assertIn(at(self.n["number"]), ops)

    def test_a_distance_from_a_pointer_in_the_rom(self):
        """`lda pointer / clc / adc #n / tax / mvn`: the word is the address, not n."""
        ops = self.game("""
extra:  phb
        lda f:pointer
        clc
number: adc #.loword(blob)                          ; by chance
        tax
        ldy #$0200
        lda #$0003
copies: .byte $54, $7E, $82
        plb
        rts
""", data="pointer: .addr .loword(pointed)\n        .res 8, $11\npointed: .byte 1, 2, 3, 4\n", seeds=["ptrfield {pointer} ptr16"])
        self.assertNotIn(at(self.n["number"]), ops)
        self.assertEqual(ops[at(self.n["copies"])], "data_%06X,$7E0000" % self.n["pointed"])
        self.moved()

    def test_address_in_two_halves(self):
        code = """
extra:  clc
low:    adc #.loword(blob)
        sta a:$0066
        ldy #$0010
high:   lda #^blob
        sta a:$0068
        rts
"""
        ops = self.game(code, seeds=["ptrimm {low} bank=@{high}"])
        self.assertRegex(ops[at(self.n["low"])], r"^\.loword\(data_82\w+\)$")
        self.assertRegex(ops[at(self.n["high"])], r"^\^data_82\w+$")
        self.moved()
        self.g.write("db/seeds.txt", "\n".join(SEEDS + ["ptrimm %s bank=@%s" % (at(self.n["low"]), at(self.n["low"]))]) + "\n")
        self.reloc()
        self.assertIn("no immediate with a bank at", self.said)

    def test_a_store_into_the_rom_may_keep_its_address(self):
        self.game("extra:  lda #$0000\nstores: sta f:wordsB+2\n        rts\n")
        self.g.write("db/modules/main/operands.txt", "%s $%06X\n" % (at(self.n["stores"]), self.n["wordsB"] + 2))
        self.moved()
        self.assertRegex(self.g.read("build/s0/src/main/bank80.s"), r"sta f:\$%06X" % (self.n["wordsB"] + 2))
        self.assertIn("1 operand(s) pinned by a constant", self.g.read("build/s0/shift-report.txt"))

    def test_a_load_from_the_rom_may_not(self):
        self.game("extra:  lda #$0000\nstores: lda f:wordsB+2\n        rts\n")
        self.g.write("db/modules/main/operands.txt", "%s $%06X\n" % (at(self.n["stores"]), self.n["wordsB"] + 2))
        code, out = self.g.run("build", "--build-dir", "build/s0", "--shift", "rotate")
        self.assertEqual(code, 1, out)


@unittest.skipUnless(toyrom.have_toolchain(), "ca65/ld65 are not installed")
class CodeAddresses(Case):
    STATE = "state:  lda a:$0010\n        inc a\n        sta a:$0010\n        rts\n"

    def map(self):
        return self.g.read("db/modules/main/code.txt")

    def test_immslot_with_a_long_operand(self):
        self.game("extra:  lda #.loword(state)\n        sta f:$7F1000,x\n        rts\n" + self.STATE,
                  seeds=["immslot 80:8000-81:0000 $7F1000 m16 x16"])
        self.assertIn("immptr %s %s" % (at(self.n["extra"]), at(self.n["state"])), self.map())
        self.moved()

    def test_hook_whose_next_cell_is_something_else(self):
        code = "extra:  lda #.loword(state)\n        sta a:$0130\n        lda #$0082\n        sta a:$0132\n        jmp ($0130)\n" + self.STATE
        self.game(code, seeds=["hook $0130 ptr16 m16 x16"])
        self.assertIn("immptr %s %s" % (at(self.n["extra"]), at(self.n["state"])), self.map())
        self.moved()

    def test_a_hook_in_the_cell_behind_another(self):
        """Each hook's own cell counts, not its place behind the other one."""
        code = "extra:  lda #.loword(state)\n        sta a:$0130\n        lda #.loword(state2)\n        sta a:$0132\n        rts\n" + \
            self.STATE + self.STATE.replace("state:", "state2:")
        for seeds in (["hook $0130 m16 x16", "hook $0132 m16 x16"], ["hook $0132 m16 x16", "hook $0130 m16 x16"]):
            with self.subTest(seeds):
                self.game(code, seeds=seeds)
                for name in ("state", "state2"):
                    self.assertIn(" %s" % at(self.n[name]), self.map())
                self.g.close()

    def test_code_tables_of_other_forms(self):
        code = """
extra:  lda a:$0010
        asl a
        asl a
        tax
        sep #$20
.a8
        lda f:far24+2,x
        pha
        rep #$20
.a16
        lda f:far24,x
        pha
go:     rtl
far24:  .faraddr st1-1                              ; an entry of a table and a byte that is something else
        .byte 5
        .faraddr st2-1
        .byte 6
tabs:   .addr .loword(inside)
        .byte 7
        .addr $0000
        .byte 8
        .addr .loword(inside2)
        .byte 9
st1:    lda a:$0010
inside: inc a
inside2: sta a:$0012
        rtl
st2:    dec a
        rtl
"""
        self.game(code, seeds=["codetable {far24}-{tabs} m16 x16 ptr24 minus1 stride=4 site={go}", "codetable {tabs}-{st1} m16 x16 stride=3 entry"])
        text = self.map()
        self.assertIn("jumptable %s-%s site=%s ptr24 m16 x16 minus1" % (at(self.n["far24"] + 4), at(self.n["far24"] + 7), at(self.n["go"])), text)
        self.moved()
        src = self.g.read("build/s0/src/main/bank80.s")
        self.assertRegex(src, r"\.faraddr sub_%06X-1" % self.n["st1"])
        self.assertRegex(src, r"\.faraddr sub_%06X-1" % self.n["st2"])
        self.assertRegex(src, r"\.addr \.loword\(loc_%06X\)" % self.n["inside"])
        self.assertNotIn("sub_%06X" % self.n["inside2"], src)

    def test_bad_code_tables(self):
        self.game("extra:  rts\n")
        for words in ("m16 x16 stride=1", "m16 x16 ptr24", "m16 x16 ptr24 stride=4 bank=80", "m16", "m16 x16 stride=x"):
            with self.subTest(words):
                self.g.write("db/seeds.txt", "\n".join(SEEDS + ["codetable 82:8000-82:8004 " + words]) + "\n")
                _code, out = self.g.run("lint")
                self.assertIn("error: want: codetable <range>", out)


# entries of 4 bytes: the address, its bank, a kind; the second one is empty, the third is reached through the bank that shows the upper half
BANKS = r"""
.p816
.smart -
.segment "B0"
reset:  sei
        clc
        xce
        jml main
main:   rep #$30
.a16
.i16
        ldx #$1FFF
        txs
@loop:  bra @loop
nmi:    rti
.segment "LOW1"
list:   .addr .loword(upper)
        .byte $81, 1
        .addr $0000
        .byte $00, 0
        .addr .loword(lower)
        .byte $C2, 1
        .res $40, $11
.segment "B1"
        .res $40, $22
upper:  .byte "UPPER HALF"
.segment "B2"
        .res $40, $33
lower:  .byte "LOWER HALF"
""" + toyrom.HIROM_HEAD


@unittest.skipUnless(toyrom.have_toolchain(), "ca65/ld65 are not installed")
class BankAt(Case):
    def test_banks_that_show_the_upper_half(self):
        self.game(hirom=BANKS, seeds=["ptrfield {list} ptr16 bankat=+2 stride=4 count=3"], files={"db/modules.txt": test_packed.MODULES})
        text = self.g.read("db/modules/data/data.auto.txt")
        n = self.n["list"]
        self.assertIn("%s +$2 ptr16 bank=81" % at(n), text)
        self.assertIn("%s +$2 ptr16 bank=C2" % at(n + 8), text)
        self.assertNotIn(at(n + 4), text)
        self.assertRegex(self.said, r"warning: 1 field\(s\) of the bankat= line are no ROM address and stay numbers \(first: %s\)" % at(n + 4))
        self.moved("rotate")


# a table of commands: an empty entry leads to the start of the bank, where the interpreter itself is
COMMANDS = BANKS[:BANKS.index('.segment "LOW1"')].replace("@loop:  bra @loop", "        jml interp") + r"""
.segment "LOW1"
interp: lda f:$7E0010
        and #$0003
        asl a
        tax
        lda f:cmds,x
        sta f:$000020
        jmp ($0020)
cmds:   .addr $0000
        .addr .loword(one)
        .addr $0000
        .addr .loword(two)
one:    inc a
        rts
two:    dec a
        rts
.segment "B1"
        .res $40, $22
""" + toyrom.HIROM_HEAD


@unittest.skipUnless(toyrom.have_toolchain(), "ca65/ld65 are not installed")
class EmptyEntries(Case):
    def test_a_ptrfield_line_makes_zero_an_address(self):
        modules = re.sub(r"(?m)^C1:0000-C1:0010 .*\n", "", test_packed.MODULES).replace("C1:0010-", "C1:0000-")      # the bank from its start on is low1_2.s
        for more in ((), ("ptrfield {cmds} ptr16 bank=C1 stride=4 count=1",)):
            with self.subTest(more):
                self.game(hirom=COMMANDS, seeds=["codetable {cmds}-{one} m16 x16", *more], files={"db/modules.txt": modules})
                self.moved("rotate")
                src = self.g.read("build/s0/src/data/low1_2.s")
                table = re.findall(r"(?m)^    \.(word 0|addr \S+)$", src)
                self.assertEqual(len(table), 4, src)
                self.assertRegex(table[0], r"addr \.loword\(\w+_C10000\)" if more else "word 0")
                self.assertEqual(table[2], "word 0")
                self.g.close()


if __name__ == "__main__":
    unittest.main()

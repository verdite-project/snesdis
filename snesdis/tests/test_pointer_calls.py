"""Calls through a pointer in RAM, `per next-1 : jmp (cell)`: one table for several jumps, what the registers hold behind
the call, and code or tables beside them that are easily taken for one another."""
import os
import unittest

from snesdis.tests import toyrom
from snesdis.tests.test_pointers import Case, at

LINE = "codetable {tab}-{tabend} m16 x16 site={site1},{site2}"

# the same two routines are called from two places, through the same table
CALLS = """
extra:  phk
        plb
        lda a:$0010
        asl a
        tax
        lda f:tab,x
        sta z:$88
        per back1-1
site1:  jmp ($0088)
back1:  lda a:.loword(wordsA),x
        lda a:$0012
        asl a
        tax
        lda f:tab,x
        sta z:$88
        per back2-1
site2:  jmp ($0088)
back2:  lda a:.loword(wordsB),x
        rts
tab:    .addr .loword(han1), .loword(han2)
tabend:
han1:   lda a:.loword(wordsA)
        rts
han2:   lda a:.loword(wordsB)
        rts
"""


@unittest.skipUnless(toyrom.have_toolchain(), "ca65/ld65 are not installed")
class Calls(Case):
    def text(self, name):
        return self.g.read("db/modules/main/" + name)

    def label(self, name):
        return at(self.n[name])

    def test_one_table_for_two_jumps(self):
        self.game(CALLS, seeds=[LINE])
        self.assertIn("jumptable %s-%s site=%s,%s " % tuple(map(self.label, ("tab", "tabend", "site1", "site2"))), self.text("code.txt"))
        said = self.ok("dispatch")
        for site in ("site1", "site2"):
            self.assertNotRegex(said, "(?m)^" + self.label(site))
        self.moved()

    def test_an_entry_that_was_not_followed_names_the_jump(self):
        """The message gives the address of the jump as the code map does: in a bank from $80 on."""
        self.g = toyrom.Game(source=toyrom.SOURCE.replace("three:  brk ", "three:  .byte $42       ; "))
        site = at(self.g.names["jumps"] - 8)                                # jsr (jumps,x) : sep #$20 : jmp [$0125]
        self.g.write("db/seeds.txt", "seed 00:8000 m8 x8 t1\ntablelen %s 4\n" % site)
        self.assertIn("jump table of %s: the entry %s " % (site, at(self.g.names["three"])), self.g.run("trace")[1])

    def test_registers_behind_the_call(self):
        """The code behind the jump belongs to the same routine: DB there is known, and so is D."""
        self.game(CALLS, seeds=[LINE])
        text = self.text("context.auto.txt")
        inside = [tuple(int(w.replace(":", ""), 16) for w in line.split()[0].split("-")) for line in text.splitlines()
                  if not line.startswith("#") and "D=$0000" in line and "DB=$80" in line]
        for name in ("back1", "back2", "han1", "han2"):
            self.assertTrue(any(a <= self.n[name] < e for a, e in inside), name + "\n" + text)
        self.assertNotIn("sub_%06X" % self.n["back1"], self.g.read("build/s0/src/main/bank80.s") if self.moved() else "")
        self.assertNotRegex(self.ok("lint"), "%06X.*referenced by nothing" % self.n["back1"])

    def test_direct_page_of_two_halves(self):
        """`lda #$43 : xba : lda #$00 : tcd` makes D $4300."""
        self.game("""
extra:  phd
        sep #$20
.a8
        lda #$43
        xba
        lda #$00
        tcd
page:   stz z:$00
        rep #$20
.a16
        pld
        rts
""")
        self.assertRegex(self.text("context.auto.txt"), r"(?m)^%s-\S+ D=\$4300" % self.label("page"))

    def test_table_with_other_words_between(self):
        """Every second word is a number, which looks like an address in the bank; the table is a declared one."""
        self.game("""
extra:  phk
        plb
        lda a:$0010
        asl a
        asl a
        tax
        lda f:mixed,x
        sta z:$88
        per back-1
site:   jmp ($0088)
back:   rts
mixed:  .addr .loword(one1)
        .word $8020
        .addr .loword(one2)
        .word $8021
        .addr .loword(one1)
mixend: .word $8022
one1:   lda a:.loword(wordsA)
        rts
one2:   lda a:.loword(wordsB)
        rts
""", seeds=["codetable {mixed}-{mixend} m16 x16 stride=4 site={site}"])
        self.moved()
        source = self.g.read("build/s0/src/main/bank80.s")
        for n in (0x20, 0x21, 0x22):
            self.assertIn(".byte $%02X, $80" % n, source)

    def test_pointers_with_other_words_between(self):
        """Records of an address and two numbers that look like addresses of the bank; a `ptrfield` line says which are."""
        seeds = []
        for want in (7, 1):
            self.game("""
extra:  lda a:$0010
        asl a
        asl a
        asl a
        tax
load:   lda f:recs,x
        sta z:$10
        lda #$0080
        sta z:$12
        lda [$10]
        rts
recs:   .addr .loword(one1)
        .word $8020, $8021, 0
        .addr .loword(one2)
        .word $8022, $8023, 0
one1:   .word 1
one2:   .word 2
""", seeds=seeds)
            fields = [line for line in self.text("data.auto.txt").splitlines() if line.startswith((self.label("recs"), at(self.n["recs"] + 8)))]
            self.assertEqual(len(fields), 1 if want == 7 else 2, fields)
            self.assertIn("+$%X " % (2 * want), fields[0])
            seeds = ["ptrfield {recs} ptr16 bank=80 stride=8 count=2"]
            self.g.close()

    def test_handler_that_joins_a_common_way_out(self):
        """It comes there with an 8-bit A, all others with 16 bits; the way out begins with `rep #$20`."""
        self.game("""
extra:  lda #.loword(first)
        sta a:$0140
        lda #.loword(second)
        sta a:$0140
        rts
first:  lda a:$0010
out:    rep #$20
        lda #$1234
        rts
second: sep #$20
.a8
        lda a:$0011
        bne @on
        jmp out
@on:    rep #$20
.a16
        rts
""", seeds=["immslot {extra}-{first} $0140 m16 x16"])
        self.assertIn("immptr %s %s" % (at(self.n["extra"] + 6), self.label("second")), self.text("code.txt"))

    def test_code_behind_a_call_with_setmx(self):
        """What follows a call is followed when it decodes; the widths a `setmx` line gives a place in it count there."""
        self.game("""
extra:  jsr helper
        sep #$20
        bra wide
wide:   lda #$4242                                  ; with 8 bits: lda #$42 : wdm
        rep #$20
        rts
helper: rts
""", seeds=["setmx {wide} m16"])
        self.assertNotIn("not followed", self.ok("trace"))
        self.assertRegex(self.text("code.txt"), r"(?m)^code %s-\S+ m16 x16 t1" % self.label("wide"))

    def discovered(self):
        self.ok("discover")
        path = os.path.join(self.g.root, "db", "modules", "main", "seeds.auto.txt")
        return [line.split()[1] for line in self.text("seeds.auto.txt").splitlines() if line.startswith("seed")] if os.path.exists(path) else []

    def test_discover_leaves_what_is_read(self):
        """Behind a routine stands a table that it loads from by a long address, or nobody reads; the bytes decode as code."""
        for operand, want in (("levels", []), ("wordsA", ["levels"])):
            self.game("""
extra:  lda f:%s,x
        rts
levels: .byte $AD, $10, $00, $0A, $60               ; lda $0010 : asl a : rts
""" % operand)
            self.assertEqual(self.discovered(), [self.label(name) for name in want])
            self.g.close()

    def test_discover_leaves_a_declared_table(self):
        """The first word of the `codetable` begins with $60, an RTS."""
        self.game(CALLS, seeds=[LINE])
        room = 0x160 - (self.n["han1"] & 0xFF)
        self.g.close()
        self.game(CALLS.replace("han1:", "        .res %d, $FF\nhan1:" % room), seeds=[LINE])
        self.assertEqual(self.n["han1"] & 0xFF, 0x60)
        self.assertNotIn(self.label("tab"), self.discovered())

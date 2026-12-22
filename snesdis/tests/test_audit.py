"""`emu audit` on made-up traces: where an address came from, and what the database has to say about it. The trace rows
are written by hand, so neither an emulator nor a ROM is needed, only a C compiler."""
import array
import os
import subprocess
import tempfile
import unittest
from unittest import mock

from snesdis.emu import audit
from snesdis.emu import diverge
from snesdis.mapping import Mapping

HIROM = Mapping("hirom", 0x100000, mirrors=(0x80, 0x00))
TABLE, CONST, BANK = 0x42000, 0x8101, 0x8200               # file offsets; TABLE is C4:2000


def row(pc, code, a=0, x=0, y=0, ea=None, s=0x1FF0, db=0x80, p=0x00, d=0):
    b = " ".join("%02X" % v for v in code)
    t = "%06X  %-11s %02X %04X %04X %02X %04X %04X %04X" % (pc, b, p, s, d, db, a, x, y)
    return ("%-60s" % (t + (" [$%06X]" % ea if ea is not None else ""))) + "\n"


@unittest.skipUnless(audit.compiler(), "no C compiler")
class Origins(unittest.TestCase):
    def setUp(self):
        self.rom = bytearray(HIROM.size)
        self.rom[0xFFEA:0xFFEC] = b"\x00\xF0"
        self.rom[TABLE:TABLE + 4] = b"\x34\x92\x00\xA0"     # 9234, A000
        self.rom[CONST:CONST + 2] = b"\x34\x92"
        self.known = bytearray(HIROM.size)
        self.known[0x8001:0x8004] = b"\1\1\1"             # the operand of the first instruction
        self.builds = []

    def follow(self, *rows):
        with mock.patch.object(audit, "M", HIROM), tempfile.TemporaryDirectory() as d:
            config, out = os.path.join(d, "c"), os.path.join(d, "o")
            audit.write_config(config, self.rom, self.known, self.builds)
            text = "".join(rows) + row(0x80FF00, (0xEA,))      # the last row only ends the one before it
            subprocess.run([audit.program(), config, out, "-"], input=text.encode(), check=True)
            return audit.read_result(out)

    def through_ram(self):
        """lda f:C42000 : sta z:20 : lda #$008D : sta z:22 : lda [$20],y"""
        return (row(0x808000, (0xAF, 0x00, 0x20, 0xC4)), row(0x808004, (0x85, 0x20), a=0x9234, ea=0x20),
                row(0x808006, (0xA9, 0x8D, 0x00), a=0x9234), row(0x808009, (0x85, 0x22), a=0x8D, ea=0x22),
                row(0x80800B, (0xB7, 0x20), a=0x8D, y=2, ea=0x8D9236))

    def finds(self, *rows):
        return [f for f in self.follow(*rows)[2] if f.use != audit.BANK]

    def test_pointer_from_data(self):
        f, = self.finds(*self.through_ram())
        self.assertEqual((audit.USES[f.use], f.org, f.hi, f.pc, f.by, f.tmin, f.vmin), ("pointer in RAM", TABLE, TABLE + 1, 0x800B, 0x8000, 0x8D9236, 0x9234))
        with mock.patch.object(audit, "M", HIROM):
            g, = audit.group([f], self.rom)
            self.assertEqual(audit.proposal(g), ["ptrfield C4:2000 ptr16 bank=8D"])

    def test_known_address_is_no_finding(self):
        self.known[TABLE:TABLE + 2] = bytes([2 + 0xD]) * 2
        head, ran, finds, held = self.follow(*self.through_ram())
        self.assertEqual([f for f in finds if f.use != audit.BANK], [])
        self.assertEqual(held, {(0x20, 0xCD)})
        self.assertEqual(head["mismatch"], 0)
        self.assertIn(0x800B, ran)

    def test_known_in_another_bank(self):
        self.known[TABLE:TABLE + 2] = bytes([2 + 4]) * 2
        f, = self.finds(*self.through_ram())
        self.assertEqual((f.use, f.org), (audit.WRONG, TABLE))

    def test_compared_with_a_known_address(self):
        """An address that is only compared never reads anything, and a moved ROM still takes the other branch."""
        self.known[TABLE:TABLE + 2] = bytes([2 + 0xD]) * 2
        rows = (row(0x808000, (0xAF, 0x00, 0x20, 0xC4)), row(0x808004, (0x8D, 0x78, 0x12), a=0x9234, ea=0x801278),
                row(0x808100, (0xA9, 0x34, 0x92), a=0x9234), row(0x808103, (0xCD, 0x78, 0x12), a=0x9234, ea=0x801278))
        f, = self.finds(*rows)
        self.assertEqual((f.use, f.org, f.tmin), (audit.SAME, CONST, 0xCD9234))

    def test_base_plus_offset(self):
        """index + constant: the constant is the base; a base the database knows excuses the number added to it."""
        rows = (row(0x8080FE, (0xA5, 0x10), ea=0x10), row(0x808100, (0x69, 0x34, 0x92), a=0x40), row(0x808103, (0xAA,), a=0x9274),
                row(0x808104, (0xBD, 0x00, 0x00), a=0x9274, x=0x9274, ea=0x8D9274, db=0x8D))
        f, = self.finds(*rows)
        self.assertEqual((audit.USES[f.use], f.org, f.vmin), ("index", CONST, 0x9274))
        self.assertTrue(audit.base_of(f, self.rom))
        self.known[CONST:CONST + 2] = b"\1\1"
        self.assertEqual(self.finds(*rows), [])

    def test_pushed_number_is_jumped_to(self):
        f, = self.finds(row(0x808000, (0xAF, 0x02, 0x20, 0xC4)), row(0x808004, (0x48,), a=0xA000), row(0x808005, (0x60,), a=0xA000, s=0x1FEE),
                        row(0x80A001, (0xEA,)))
        self.assertEqual((audit.USES[f.use], f.org, f.tmin), ("return to it", TABLE + 2, 0x80A001))

    def test_return_address_is_no_finding(self):
        self.assertEqual(self.finds(row(0x808000, (0x20, 0x00, 0x90)), row(0x809000, (0x60,), s=0x1FEE), row(0x808003, (0xEA,))), [])

    def moved(self, cut):
        """A build in which C4:2000 up to `cut` moved by $10, the operand of the first instruction with it."""
        to = array.array("I", range(HIROM.size))
        to[TABLE:cut] = array.array("I", range(TABLE + 0x10, cut + 0x10))
        to[cut:cut + 0x10] = array.array("I", [audit.NONE] * 0x10)
        image = bytearray(self.rom)
        image[0x8001] = 0x10
        self.rom[0x8001:0x8004] = b"\x00\x20\xC4"
        image[0x8002:0x8004] = b"\x20\xC4"
        self.builds = [(image, to.tobytes())]

    def test_table_cut_from_its_base(self):
        """lda f:C42000,x with X=$10: right while the byte moves as far as the label, a fault when it was free space or stayed."""
        read = row(0x808000, (0xBF, 0x00, 0x20, 0xC4), x=0x10, ea=0xC42010)
        self.moved(TABLE + 0x20)
        self.assertEqual(self.finds(read), [])
        for cut in (TABLE + 0x10, TABLE + 0x01):               # left out; not moved
            self.moved(cut)
            f, = self.finds(read)
            self.assertEqual((f.use, f.pc, f.tmin, f.vmin), (audit.APART, 0x8000, 0xC42010, 0x2000))

    def test_moved_index_with_its_table(self):
        """The address is in the index and the operand is 0: it moves by what the word in the ROM moves by."""
        self.known[TABLE:TABLE + 2] = bytes([2 + 0xD]) * 2
        rows = (row(0x808000, (0xAF, 0x00, 0x20, 0xC4)), row(0x808004, (0xAA,), a=0x9234), row(0x808005, (0xBD, 0x02, 0x00), x=0x9234, ea=0x8D9236, db=0x8D))
        to = array.array("I", range(HIROM.size))
        to[0xD9200:0xD9300] = array.array("I", range(0xD9210, 0xD9310))
        image = bytearray(self.rom)
        self.builds = [(image, to.tobytes())]
        self.assertEqual([f.use for f in self.finds(*rows)], [audit.APART])      # the word was not moved in that build
        image[TABLE] = 0x44
        self.assertEqual(self.finds(*rows), [])

    def test_jump_table_named_by_the_index(self):
        """lda f:C42002 : tax : jsr ($0000,x): the word is the address of a jump table in the bank of the program."""
        self.rom[0xA000:0xA002] = b"\x00\x90"
        self.known[0xA000:0xA002] = b"\1\1"
        f, = self.finds(row(0x808000, (0xAF, 0x02, 0x20, 0xC4)), row(0x808004, (0xAA,), a=0xA000),
                        row(0x808005, (0xFC, 0x00, 0x00), a=0xA000, x=0xA000), row(0x809000, (0xEA,)))
        self.assertEqual((audit.USES[f.use], f.org, f.tmin, f.vmin), ("index", TABLE + 2, 0x80A000, 0xA000))

    def test_jump_built_in_ram(self):
        """lda f:C42002 : sta $7F0365 : ... : jsl $7F0364, where a JML now stands: its operand is that word."""
        f, = self.finds(row(0x808000, (0xAF, 0x02, 0x20, 0xC4)), row(0x808004, (0x8F, 0x65, 0x03, 0x7F), a=0xA000, ea=0x7F0365),
                        row(0x7F0364, (0x5C, 0x00, 0xA0, 0xC4), a=0xA000), row(0xC4A000, (0xEA,)))
        self.assertEqual((audit.USES[f.use], f.org, f.tmin), ("jump through it", TABLE + 2, 0xC4A000))

    def test_parameters_behind_a_cop(self):
        """cop #$71 : handler: lda $02,s : sta $36 : lda [$36]: the address comes from the CPU, no line is missing."""
        self.rom[0xFFE4:0xFFE6] = b"\x0F\x80"
        rows = (row(0xC48000, (0x02, 0x71), s=0x1FF7), row(0x00800F, (0xA3, 0x04), s=0x1FF3, ea=0x1FF7, a=0), row(0x008011, (0x85, 0x38), a=0xC4, s=0x1FF3, ea=0x38),
                row(0x008013, (0xA3, 0x02), a=0xC4, s=0x1FF3, ea=0x1FF5), row(0x008015, (0x85, 0x36), a=0x8002, s=0x1FF3, ea=0x36),
                row(0x008017, (0xA7, 0x36), a=0x8002, s=0x1FF3, ea=0xC48002))
        self.assertEqual(self.finds(*rows), [])

    def test_handler_returns_to_another_address(self):
        """cop #$2D with an address behind it: lda [$36] : sta $02,s : rti goes to that address."""
        self.rom[0xFFE4:0xFFE6] = b"\x0F\x80"
        self.rom[0x48002:0x48004] = b"\x40\x90"
        rows = (row(0xC48000, (0x02, 0x2D), s=0x1FF7), row(0x00800F, (0xA3, 0x04), s=0x1FF3, ea=0x1FF7, a=0), row(0x008011, (0x85, 0x38), a=0xC4, s=0x1FF3, ea=0x38),
                row(0x008013, (0xA3, 0x02), a=0xC4, s=0x1FF3, ea=0x1FF5), row(0x008015, (0x85, 0x36), a=0x8002, s=0x1FF3, ea=0x36),
                row(0x008017, (0xA7, 0x36), a=0x8002, s=0x1FF3, ea=0xC48002), row(0x008019, (0x83, 0x02), a=0x9040, s=0x1FF3, ea=0x1FF5),
                row(0x00801B, (0x40,), a=0x9040, s=0x1FF3), row(0xC49040, (0xEA,), s=0x1FF7))
        finds = self.finds(*rows)
        self.assertEqual([(f.use, f.org) for f in finds], [(audit.RETURN, 0x48002)])

    def test_interrupt_handler_at_address_0(self):
        """The IRQ vector is $0000, the start of RAM: what the interrupt pushes comes from the CPU."""
        rows = (row(0xC48000, (0xEA,), s=0x1FF7), row(0x000000, (0x40,), s=0x1FF3), row(0xC48001, (0xEA,), s=0x1FF7))
        self.assertEqual(self.finds(*rows), [])

    def test_half_of_a_return_address(self):
        """A find whose upper byte came from the CPU: the word cannot be read from the ROM."""
        f = audit.Find(audit.RETURN, 0xC48019, 0x48002, 0x80012345, audit.NONE, 0, 0, 0x849040, 0x849040, 0x9040, 0, 1)
        self.assertEqual(audit.on_rom(f), f._replace(hi=audit.NONE))
        self.assertFalse(audit.base_of(audit.on_rom(f), self.rom))
        self.assertEqual(len(audit.group([audit.on_rom(f)], self.rom)), 1)

    def test_start_of_a_bank(self):
        """ldx #$0010 : lda $0000,x in bank $CD: a number, until a moved build moves the start of that bank."""
        self.rom[CONST:CONST + 2] = b"\x10\x00"
        rows = (row(0x808100, (0xA2, 0x10, 0x00)), row(0x808103, (0xBD, 0x00, 0x00), x=0x10, ea=0xCD0010, db=0xCD))
        self.assertEqual(self.finds(*rows), [])
        to = array.array("I", range(HIROM.size))
        to[0xD0000:0xD0100] = array.array("I", range(0xD8000, 0xD8100))
        self.builds = [(self.rom, to.tobytes())]
        f, = self.finds(*rows)
        self.assertEqual((f.org, f.tmin), (CONST, 0xCD0010))
        self.assertTrue(audit.base_of(f, self.rom))

    def test_one_less(self):
        """The word an RTS takes is proposed with minus1; the code itself with a codetable."""
        rows = (row(0x808000, (0xAF, 0x02, 0x20, 0xC4)), row(0x808004, (0x48,), a=0xA000), row(0x808005, (0x60,), a=0xA000, s=0x1FEE), row(0x80A001, (0xEA,)))
        f, = self.finds(*rows)
        self.assertTrue(audit.one_less(f, self.rom))
        with mock.patch.object(audit, "M", HIROM):
            g, = audit.group([f], self.rom)
            self.assertEqual(audit.proposal(g), ["codetable C4:2002-C4:2004 m16 x16 bank=80 minus1"])

    def test_dma_source(self):
        f, = self.finds(row(0x808000, (0xAF, 0x00, 0x20, 0xC4)), row(0x808004, (0x8D, 0x02, 0x43), a=0x9234, ea=0x804302),
                        row(0x808007, (0xA9, 0x8D), a=0x9234, p=0x20), row(0x808009, (0x8D, 0x04, 0x43), a=0x928D, p=0x20, ea=0x804304),
                        row(0x80800C, (0xA9, 0x01), a=0x928D, p=0x20), row(0x80800E, (0x8D, 0x0B, 0x42), a=0x9201, p=0x20, ea=0x80420B))
        self.assertEqual((audit.USES[f.use], f.org, f.tmin), ("DMA source", TABLE, 0x8D9234))


class Report(unittest.TestCase):
    def test_rows(self):
        self.assertEqual(audit.rows_of([10, 17, 24, 31, 100]), [(10, 7, 4), (100, 0, 1)])
        self.assertEqual(audit.rows_of([4, 6]), [(4, 2, 2)])
        self.assertEqual(audit.rows_of([4, 9]), [(4, 0, 1), (9, 0, 1)])

    def test_offset_is_no_pointer(self):
        rom = b"\x04\x00\x34\x92"
        f = audit.Find(1, 0, 0, 1, audit.NONE, 0, 1, 0, 0, 0x2D91, 0, 1)
        self.assertFalse(audit.base_of(f, rom))
        self.assertTrue(audit.base_of(f._replace(org=2, hi=3, vmin=0x9236), rom))


class Diverge(unittest.TestCase):
    """A wait loop that one ROM leaves a round later is not the fault that is looked for."""
    LOOP = [(1, "CMP $0100"), (2, "BEQ")]

    def first(self, a, b):
        def lines(s):
            return lambda i: "%06X  %-12s%s A:%04X X:0000 Y:0000 S" % (s[i][0], "", s[i][1], s[i][2] if len(s[i]) > 2 else 0)
        return diverge.first([t[0] for t in a], [t[0] for t in b], {900}, lines(a), lines(b))

    def test_wait_loop(self):
        end = [(3, "RTS"), (4, "NOP")]
        self.assertIsNone(self.first(self.LOOP * 5 + end, self.LOOP * 2 + end))

    def test_interrupt_in_the_loop(self):
        nmi = [(900, "PHA"), (901, "RTI")]
        end = [(3, "RTS"), (4, "NOP")]
        self.assertIsNone(self.first(self.LOOP + nmi + self.LOOP * 3 + end, self.LOOP * 2 + end))

    def test_a_loop_that_stores_is_a_difference(self):
        loop = [(1, "STA $10"), (2, "BNE")]
        end = [(3, "RTS"), (4, "NOP")]
        self.assertEqual(self.first(loop * 5 + end, loop * 2 + end)[:2], (4, 4))

    def test_line_of_the_emulator(self):
        """The log has the address twice, and one to four code bytes in front of the mnemonic."""
        for head in ("8CCA26  8CCA26 $E6 $07     ", "8EE543  8EE543 $22 $1E $E4 $8E ", "8CCA28  8CCA28 $4A         ", "8CCA26  "):
            self.assertEqual(diverge._op(head + "INC $07    A:0087"), "INC $07    A:0087")

    CARRY = [(1, "INC $06"), (2, "BNE $8CCA28"), (3, "INC $07"), (4, "STA $0A"), (5, "RTS")]

    def test_pointer_carry(self):
        skip = [s for s in self.CARRY if s[0] != 3]
        for a, b in ((self.CARRY, skip), (skip, self.CARRY)):
            self.assertIsNone(self.first(a, b))
            self.assertIsNone(self.first(a + b, b + a))

    def test_carry_into_the_bank(self):
        three = self.CARRY[:3] + [(6, "BNE $8CCA28"), (7, "INC $08")] + self.CARRY[3:]
        self.assertIsNone(self.first(three, [s for s in self.CARRY if s[0] != 3]))

    def test_another_counter_is_a_difference(self):
        for other in ((3, "INC $20"), (3, "INC $06"), (3, "DEC $07"), (3, "INC $07,X")):
            a = self.CARRY[:2] + [other] + self.CARRY[3:]
            self.assertEqual(self.first(a, a[:2] + a[3:])[:2], (2, 2), other)


if __name__ == "__main__":
    unittest.main()

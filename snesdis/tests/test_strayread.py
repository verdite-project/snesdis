"""The parts of strayread.py, movefix.py and coverage.py seeds that need no emulator, on made-up logs and bytes."""
import types
import unittest

import numpy as np

from snesdis.emu import covseeds, movefix, strayread
from snesdis.emu.strayread import RAM


class Log(types.SimpleNamespace):
    """A made-up stream: [(place, opcode)]."""

    def __init__(self, rows):
        super().__init__(at=np.array([r[0] for r in rows]), op=np.array([r[1] for r in rows]), n=len(rows),
                         a=np.zeros(len(rows), int), x=np.array([r[2] if len(r) > 2 else 0 for r in rows]), y=np.zeros(len(rows), int),
                         s=np.array([0x1FB if 500 <= r[0] < 510 else 0x1FF for r in rows]))


STEP = [(k, 0xEA) for k in range(100, 120)]
LOOP = [(200, 0xA5), (202, 0xF0)]
HANDLER = [(500, 0xEA), (501, 0x40)]
AFTER = [(k, 0xEA) for k in range(204, 230)]


class Pairs(unittest.TestCase):
    def pairs(self, a, b):
        a, b = Log(a), Log(b)
        segs, part = strayread.pairs(a, b, {500})
        for i, j, n in segs:
            self.assertTrue((a.at[i:i + n] == b.at[j:j + n]).all())
        return segs, part, sum(n for _, _, n in segs)

    def test_interrupt_elsewhere(self):
        segs, part, n = self.pairs(STEP[:5] + HANDLER + STEP[5:], STEP[:9] + HANDLER + STEP[9:])
        self.assertIsNone(part)
        self.assertEqual(n, len(STEP) + 2)

    def test_more_rounds_of_a_waiting_loop(self):
        for x, y in ((3, 7), (7, 3)):
            a = STEP + LOOP * x + HANDLER + LOOP + AFTER
            b = STEP + LOOP * y + HANDLER + LOOP + AFTER
            segs, part, n = self.pairs(a, b)
            self.assertIsNone(part)
            self.assertGreaterEqual(n, len(STEP) + 6 + 2 + len(AFTER))

    def test_interrupt_returns_into_the_other_half_of_the_loop(self):
        a = STEP + LOOP * 3 + LOOP[:1] + HANDLER + LOOP[1:] + LOOP * 4 + AFTER
        b = STEP + LOOP * 5 + HANDLER + LOOP + AFTER
        self.assertIsNone(self.pairs(a, b)[1])
        self.assertIsNone(self.pairs(b, a)[1])
        # the log begins inside the handler
        self.assertIsNone(self.pairs(HANDLER + LOOP[1:] + LOOP + AFTER, HANDLER + LOOP + AFTER)[1])

    def test_each_interrupt_with_its_own_return(self):
        later = [(k, 0xEA) for k in range(300, 330)]
        end = HANDLER + LOOP + later
        first = HANDLER + LOOP[1:] + LOOP + AFTER
        segs, part, n = self.pairs(LOOP * 4 + first + LOOP * 3 + end, first + LOOP * 5 + end)
        self.assertIsNone(part)
        self.assertGreaterEqual(n, len(AFTER) + len(later) + 4)

    def test_another_way(self):
        _segs, part, _n = self.pairs(STEP + AFTER, STEP + [(900, 0xEA)] * 5)
        self.assertEqual(part, (len(STEP), len(STEP)))


class Follow(unittest.TestCase):
    def test_goes_on_where_both_run_the_same_again(self):
        later = [(k, 0xEA) for k in range(1000, 1200)]
        a = Log(STEP + [(700, 0xEA)] * 9 + later)
        b = Log(STEP + [(800, 0xEA)] * 40 + later)
        segs, parts = strayread.follow(a, b, {500})
        self.assertEqual(parts, [(len(STEP), len(STEP))])
        self.assertEqual(sum(n for _i, _j, n in segs), len(STEP) + len(later))
        self.assertIsNone(strayread.meet(Log(LOOP * 200), Log(LOOP * 100), 0, 0))       # a loop that waits says nothing


    def test_one_log_begins_behind_the_interrupt(self):
        frames = [HANDLER + LOOP[1:] + LOOP + [(1000 + 100 * f + k, 0xEA) for k in range(50)] + LOOP * 5 for f in range(4)]
        a = Log(LOOP[:1] + frames[0] + frames[1] + frames[2] + frames[3])
        b = Log(LOOP[1:] + LOOP * 2 + frames[1] + frames[2] + frames[3])
        segs, parts = strayread.follow(a, b, {500})
        self.assertEqual(parts, [])
        self.assertGreater(sum(n for _i, _j, n in segs), 150)


    def test_one_log_begins_some_rounds_later(self):
        work = [(300 + k, 0xEA, n) for n in range(40) for k in range(30)]
        segs, parts = strayread.follow(Log(work), Log(work[95:]), {500})
        self.assertEqual((segs[0], parts), ((95, 0, len(work) - 95), []))


class Compared(unittest.TestCase):
    def test_constant_that_is_an_address(self):
        def stream(reg, back=None):
            return types.SimpleNamespace(at=np.array([0x100, 0x103, 0x200]), op=np.array([0xE0, 0xF0, 0xEA]), p=np.zeros(3, int), db=np.zeros(3, int),
                                         operand=np.array([0x9000, 1, 0]), x=np.array([reg] * 3), back=back)
        a, b = stream(0x9000), stream(0x8FF0, lambda o: o + 0x10)
        self.assertEqual(strayread.compared(a, b, 2, 2, 0xC00200), "ptrimm C0:0100 bank=C0")
        b.back = lambda o: o
        self.assertIsNone(strayread.compared(a, b, 2, 2, 0xC00200))


class Table(unittest.TestCase):
    def test_ends_at_its_lowest_target(self):
        rom = bytearray(0x20000)                    # the test profile is HiROM with C0 as its first bank
        for k, v in enumerate((0x1010, 0x1008, 0x1020, 0x1008)):
            rom[0x11000 + 2 * k:0x11002 + 2 * k] = v.to_bytes(2, "little")
        self.assertEqual(strayread.table_at(rom, 0x11000, 0xC1, 0x11004), 4)
        self.assertIsNone(strayread.table_at(rom, 0x11000, 0xC1, 0x11003))      # not one of its words
        rom[0x11002:0x11004] = b"\x07\x10"                                      # a target inside the table
        self.assertIsNone(strayread.table_at(rom, 0x11000, 0xC1, 0x11004))


class FarTable(unittest.TestCase):
    def test_goes_on_while_the_addresses_rise(self):
        rom = bytearray(0x20000)
        for k, v in enumerate((0, 0xC18000, 0xC18100, 0xC19000, 0xC1A000, 0xC01000)):
            rom[0x1000 + 3 * k:0x1003 + 3 * k] = v.to_bytes(3, "little")
        self.assertEqual(strayread.table24_at(rom, 0x1000, 0xC1, 0x1009), (0x1003, 4))
        self.assertIsNone(strayread.table24_at(rom, 0x1000, 0xC1, 0x100A))
        self.assertIsNone(strayread.table24_at(rom, 0x1000, 0xC2, 0x1009))

    def test_bank_without_the_index(self):
        log = types.SimpleNamespace(op=[0xB7, 0xBF], y=[0x19A9, 0], x=[0, 0x84], ea=[0xC90804, 0xC51F14])
        self.assertEqual(strayread.bank_of(log, 0), 0xC8)
        self.assertEqual(strayread.bank_of(log, 1), 0xC5)


class OriginTest(unittest.TestCase):
    def test_argument_in_a_stack_frame(self):
        """ldx #$495B : phx : ... : lda [$0D],y with D on the stack, which is in page 0."""
        rows = [(0xA2, 0x495B, 0, 0x7A, 0x7A, -1), (0xDA, 0, 0x495B, 0x7A, 0x7A, -1), (0xEA, 0, 0, 0x78, 0x49, -1), (0xB7, 0x6C, 0, 0x78, 0x0D, 0xC0495B)]
        op, operand, x, s, d, ea = (np.array(c) for c in zip(*rows))
        log = types.SimpleNamespace(op=op, operand=operand, x=x, s=s, d=d, ea=ea, a=x * 0, y=x * 0, p=x * 0, n=4, at=np.arange(4) + 0x1000,
                                    pc=np.arange(4) + 0xC01000, db=x * 0 + 0xC0)
        log.src = np.where(ea < 0, -1, strayread.place(np.maximum(ea, 0)))
        self.assertEqual(strayread.Origin(log, {500}).data(3), ("imm", 0))


class Places(unittest.TestCase):
    def test_width_of_a_read(self):
        log = types.SimpleNamespace(op=[0xB1, 0xB1, 0xAE, 0xAE], p=[0x10, 0x20, 0x20, 0x10])
        self.assertEqual([strayread.Stream.width(log, i) for i in range(4)], [2, 1, 2, 1])

    def test_registers_and_low_ram_have_one_place(self):
        at = strayread.place(np.array([0x814302, 0x004302, 0x800010, 0x7E0010]))
        self.assertEqual(at[0], at[1])
        self.assertEqual(at[2], at[3])
        self.assertTrue((at >= RAM).all())


class Movefix(unittest.TestCase):
    def test_first_difference(self):
        self.assertEqual(movefix.first_difference("  video FIRST DIFFERENCE at frame 144\n  apu  FIRST DIFFERENCE at frame 30\n"), 30)
        self.assertIsNone(movefix.first_difference("RESULT: equal"))

    def test_a_place_gets_one_line(self):
        seeds = "ptrimm C0:1000 bank=C0   # read\nseed C0:2000 m8 x8 t1\n"
        self.assertEqual(movefix.new_lines(["ptrimm C0:1000 bank=C1", "ptrimm C0:2000 bank=C1", "ptrimm C0:2000 bank=C2", ""], seeds),
                         ["ptrimm C0:2000 bank=C1"])


class TableLength(unittest.TestCase):
    def test_from_the_targets_seen(self):
        rom = bytearray(0x20000)
        for k, v in enumerate((0x2000, 0xFFFF, 0x2008, 0x2010)):
            rom[0x1000 + 2 * k:0x1002 + 2 * k] = v.to_bytes(2, "little")
        rom[0x1008:0x100A] = b"\x00\x30"
        trace = types.SimpleNamespace(kind=bytearray(0x20000))
        trace.kind[0x1008] = 1                      # code behind the table
        self.assertEqual(covseeds.table_length(rom, trace, 0xC0, 0x1000, [0xC02008], set()), (4, 3))
        self.assertEqual(covseeds.table_length(rom, trace, 0xC0, 0x1000, [0xC12008], set()), (0, 0))


if __name__ == "__main__":
    unittest.main()

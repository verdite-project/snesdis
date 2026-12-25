"""The emulator tools on a cartridge with an SA-1: two processors in one trace, and RAM that is more than work RAM. The rows are written by
hand, so no emulator and no ROM is needed."""
import os
import subprocess
import tempfile
import unittest
from unittest import mock

import numpy as np

from snesdis.emu import audit, coverage, diverge, ram, run, traceagg
from snesdis.mapping import Mapping
from snesdis.tests.test_audit import HIROM

SA1 = Mapping("sa1", 0x100000, sram_size=0x2000)


def row(pc, code, s=0x1FF0, ea=None, p=0, d=0, db=0, sa1=False):
    t = "%06X  %-11s %02X%s%04X %04X %02X" % (pc, " ".join("%02X" % v for v in code), p, "+" if sa1 else " ", s, d, db)
    return "%-45s\n" % (t + (" [$%06X]" % ea if ea is not None else ""))


def parse(rows, **kw):
    main, second = traceagg.split(np.frombuffer("".join(rows).encode(), dtype=np.uint8))
    return traceagg.parse_rows(main, by_stack=True, **kw), traceagg.parse_rows(second, sa1=True, **kw)


def records(r):
    acc = coverage.Acc()
    acc.add(r)
    return coverage.Coverage(acc).recs


class Image(unittest.TestCase):
    def test_places(self):
        with mock.patch.object(ram, "M", SA1):
            self.assertEqual(ram.size(), 0x20000 + 0x800 + 0x2000)
            for a, main, second in ((0x7E0123, 0x123, None), (0x7F0000, 0x10000, None), (0x000010, 0x10, 0x20010), (0x001000, 0x1000, None),
                                    (0x003010, 0x20010, 0x20010), (0x803010, 0x20010, 0x20010), (0x400005, 0x20805, 0x20805), (0x003800, None, None), (0xC00000, None, None)):
                self.assertEqual((ram.index(a), ram.index(a, True)), (main, second), "%06X" % a)
            for i in (0, 0x1FFFF, 0x20000, 0x207FF, 0x20800, ram.size() - 1):
                self.assertEqual(ram.parse(ram.show(i)), i)
                self.assertEqual(ram.index(ram.address(i)), i)
            self.assertEqual([ram.show(i) for i in (0x100, 0x20010, 0x20805)], ["00100", "003010", "400005"])
            self.assertEqual(ram.parse("7E:0100"), 0x100)
            self.assertRaises(ValueError, ram.parse, "C00000")
            self.assertEqual(run.include_ranges([(0x100, 0x200), (0x20000, 0x20800)]), [(0, 0x100), (0x200, 0x20000), (0x20800, 0x22800)])
            w = ram.Ram(bytes(0x30) + b"\1\2" + bytes(0x1FFCE) + bytes(0x30) + b"\3\4" + bytes(0x7CE) + b"\5\6" + bytes(0x1FFE))
            self.assertEqual((len(w), len(w.iram), len(w.bwram)), (ram.size(), 0x800, 0x2000))
            self.assertEqual((w[0x30], w.iram[0x30], w.bwram[0]), (1, 3, 5))
            self.assertEqual([ram.get(w, a, 2) for a in (0x30, 0x7E0030, 0x3030, 0x400000)], [0x0201, 0x0201, 0x0403, 0x0605])
            self.assertEqual((ram.get(w, 0x30, 1, True), ram.get(w, 0x3031)), (3, 4))
            self.assertRaises(ValueError, ram.get, w, 0x006000)      # the window: which part of the BW-RAM is set at run time

    def test_without(self):
        with mock.patch.object(ram, "M", HIROM):
            self.assertEqual(ram.get(bytes(0x100) + b"\7" + bytes(0x1FEFF), 0x7E0100), 7)
            self.assertEqual((ram.size(), ram.index(0x3010), ram.parse("7E0100"), ram.show(0x1FFFF)), (0x20000, None, 0x100, "1FFFF"))


class Trace(unittest.TestCase):
    def test_taken_apart(self):
        """Each has its own E flag, and its own instruction behind a return."""
        main, second = parse([
            row(0x008000, (0x18,), p=0x30, s=0x1FF), row(0xC00100, (0xFB,), p=1, s=0x7FF, sa1=True), row(0x008001, (0xFB,), p=0, s=0x1FF),
            row(0xC00101, (0x60,), s=0x7F0, sa1=True), row(0x008002, (0x60,)), row(0xC00200, (0xEA,), s=0x7F2, sa1=True), row(0x008010, (0xEA,), s=0x1FF2)], e_init=1)
        self.assertEqual((main["e_end"], second["e_end"], main["rows"], second["rows"]), (0, 1, 4, 3))
        a, b = records(main), records(second)
        self.assertEqual((sorted(a), sorted(b)), ([0x8000, 0x8001, 0x8002, 0x8010], [0xC00100, 0xC00101, 0xC00200]))
        self.assertEqual((a[0x8002].ret, b[0xC00101].ret), ([0x8010], [0xC00200]))

    def test_interrupt_behind_a_return(self):
        """No vector says where it begins: the stack does."""
        main, second = parse([row(0x008002, (0x60,)), row(0x000008, (0x5C, 0, 0, 0xC0), s=0x1FEE),
                              row(0xC00100, (0x6B,), s=0x7F0, sa1=True), row(0x003008, (0x5C, 0, 0, 0xC0), s=0x7EF, sa1=True)])
        self.assertEqual([r["ret"].size for r in (main, second)], [0, 0])

    def test_the_same_cell(self):
        """00:0000-07FF of the SA-1 is its I-RAM; for the other processor it is work RAM."""
        rows = [row(0xC00100, (0xA5, 0x10), ea=0x10, sa1=two) for two in (False, True)] + [row(0xC00102, (0xAD, 0x10, 0x30), ea=0x3010, sa1=True),
                                                                                          row(0xC00105, (0xAF, 0x10, 0, 0x40), ea=0x400010, sa1=True)]
        a, b = (records(r) for r in parse(rows))
        self.assertEqual((a[0xC00100].ea, [b[k].ea for k in sorted(b)]), ([0x10], [[0x3010], [0x3010], [0x400010]]))

    def test_reset(self):
        """The main processor starts the SA-1 again: emulation mode without an XCE."""
        r = parse([row(0xC00100, (0xEA,), s=0x7F0, sa1=True), row(0x00FFA0, (0x78,), p=0x34, s=0x1FF, sa1=True)])[1]
        self.assertEqual(r["e_end"], 1)


class Files(unittest.TestCase):
    def acc(self):
        main, second = parse([row(0xC00100, (0xEA,)), row(0xC00100, (0xEA,), s=0x7F0, sa1=True), row(0xC00101, (0xA5, 0x10), s=0x7F0, ea=0x10, sa1=True),
                              row(0xC00200, (0xEA,)), row(0xC00104, (0xAF, 0, 1, 0xC0), s=0x7F0, ea=0xC00100, sa1=True)])
        acc = coverage.Acc()
        acc.add(main)
        acc.of_sa1().add(second)
        return acc

    def test_written_and_read(self):
        with mock.patch.object(coverage, "M", SA1), tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "a.cov.tsv")
            acc = self.acc()
            acc.write_tsv(p)
            acc.write_romread(os.path.join(d, "a.romread.tsv"))
            self.assertEqual(sorted(os.listdir(d)), ["a.cov.tsv", "a.romread.tsv", "a.sa1.romread.tsv", "a.sa1.tsv"])
            cov = coverage.load(p, p)                            # merging adds up both
            self.assertEqual((sorted(cov.recs), sorted(cov.sa1.recs)), ([0xC00100, 0xC00200], [0xC00100, 0xC00101, 0xC00104]))
            self.assertEqual((cov.recs[0xC00100].count, cov.sa1.recs[0xC00100].count), (2, 2))
            self.assertEqual([s.sa1 for s in cov.at_rom(0x100)], [False, True])
            self.assertEqual(cov.rom_readers(0x100), [0xC00104])
            self.assertEqual(coverage.processors(cov), [(0xC00100, 0xC00100, "both", 1), (0xC00101, 0xC00107, "SA-1", 2), (0xC00200, 0xC00200, "main", 1)])


@unittest.skipUnless(audit.compiler(), "no C compiler")
class Origins(unittest.TestCase):
    TABLE = 0x42000

    def setUp(self):
        self.rom = bytearray(SA1.size)
        self.rom[self.TABLE:self.TABLE + 2] = b"\x34\x92"

    def row(self, pc, code, a=0, x=0, y=0, ea=None, s=0x1FF0, p=0, sa1=False):
        t = "%06X  %-11s %02X%s%04X 0000 00 %04X %04X %04X" % (pc, " ".join("%02X" % v for v in code), p, "+" if sa1 else " ", s, a, x, y)
        return "%-60s\n" % (t + (" [$%06X]" % ea if ea is not None else ""))

    def follow(self, *rows):
        with mock.patch.object(audit, "M", SA1), tempfile.TemporaryDirectory() as d:
            config, out = os.path.join(d, "c"), os.path.join(d, "o")
            known = bytearray(SA1.size)
            known[1:4] = b"\1\1\1"                          # the operand of the instruction at C0:0000
            audit.write_config(config, self.rom, known)
            text = "".join(rows) + self.row(0xC0F000, (0xEA,)) + self.row(0xC0F000, (0xEA,), s=0x7F0, sa1=True)
            subprocess.run([audit.program(), config, out, "-"], input=text.encode(), check=True)
            head, _ran, finds, held = audit.read_result(out)
            return head, [f for f in finds if f.use != audit.BANK], held

    def test_handed_over_in_iram(self):
        """The main processor puts the word into $3010, the SA-1 reads through $10; what the main one has at $10 is another cell."""
        head, (f,), _held = self.follow(
            self.row(0xC00000, (0xAF, 0x00, 0x20, 0xC4), ea=0xC42000), self.row(0xC10000, (0xEA,), s=0x7F0, sa1=True), self.row(0xC00004, (0x8D, 0x10, 0x30), a=0x9234, ea=0x3010),
            self.row(0xC00007, (0x64, 0x10), ea=0x10), self.row(0xC10001, (0xB2, 0x10), ea=0xC09234, s=0x7F0, sa1=True))
        self.assertEqual((audit.USES[f.use], f.org, f.pc, f.tmin, head["mismatch"]), ("pointer in RAM", self.TABLE, 0x10001, 0xC09234, 0))

    def test_start_address_in_a_register(self):
        self.rom[0x11:0x13] = b"\x00\x90"
        _head, (f,), _held = self.follow(self.row(0xC00010, (0xA9, 0x00, 0x90)), self.row(0xC00013, (0x8D, 0x03, 0x22), a=0x9000, ea=0x2203))
        self.assertEqual((audit.USES[f.use], f.org, f.tmin), ("jump through it", 0x11, 0x9000))

    def test_interrupt_is_no_return(self):
        """The row behind the RTS is a handler, with S four bytes lower: no address it returned to."""
        self.assertEqual(self.follow(self.row(0xC10000, (0x60,), s=0x7E0, sa1=True), self.row(0xC00300, (0xEA,), s=0x7DE, sa1=True))[1], [])

    def test_one_stands_still(self):
        """More rows of the other processor than the queue holds."""
        many = [self.row(0xC10000 + i % 8, (0xEA,), s=0x7F0, sa1=True) for i in range(40000)]
        head, (f,), _held = self.follow(self.row(0xC00000, (0xAF, 0x00, 0x20, 0xC4), ea=0xC42000), self.row(0xC00004, (0x8D, 0x10, 0x30), a=0x9234, ea=0x3010), *many,
                                        self.row(0xC10008, (0xB2, 0x10), ea=0xC09234, s=0x7F0, sa1=True))
        self.assertEqual((f.org, head["rows"]), (self.TABLE, 40003))


class Diverge(unittest.TestCase):
    def line(self, pc, text, s, a=0, ea=None, sa1=False):
        return "%06X  %06X%s$EA             %-20s A:%04X X:0000 Y:0000 S:%04X D:0000 DB:00 P:nvmxdizc 00%s\n" % (
            pc, pc, "+" if sa1 else " ", text, a, s, " [$%06X]" % ea if ea is not None else "")

    def test_lines_of_each(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.object(diverge, "M", SA1):
            p = os.path.join(d, "l")
            with open(p, "w", encoding="utf-8") as f:
                f.write(self.line(0xC00000, "NOP", 0x1FF0) + self.line(0xC10000, "NOP", 0x7F0, sa1=True) + self.line(0x003008, "JML $C10100", 0x7EC, sa1=True)
                        + self.line(0xC00001, "PHA", 0x1FF0))
            t = diverge.Lines(p)
            self.assertEqual((len(t), t.at, len(t.second), t.second.at), (2, [0, 3], 2, [1, 2]))
            self.assertEqual((diverge.places(p), diverge.places(p, None, True)), ([0, 1], [0x10000, 1 << 24 | 0x3008]))
            self.assertEqual((diverge.entered(t.second), diverge.entered(t)), ({1 << 24 | 0x3008}, set()))
            self.assertEqual([x[2] for x in t.in_order()], [False, True, True, False])
            self.assertEqual(t.second(0)[14], " ")

    def test_stored_by_the_other(self):
        with mock.patch.object(ram, "M", SA1):
            mem = diverge.Memory(b"", bytes(ram.size()))
            self.assertEqual(mem.ram(0x3010), 0x20010)
            mem.sa1 = True
            self.assertEqual((mem.ram(0x10), mem.ram(0x1000)), (0x20010, None))


if __name__ == "__main__":
    unittest.main()

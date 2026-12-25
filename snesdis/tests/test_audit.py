"""`emu audit` on made-up traces: where an address came from, and what the database has to say about it. The trace rows
are written by hand, so neither an emulator nor a ROM is needed, only a C compiler."""
import array
import json
import os
import sys
import subprocess
import tempfile
import types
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


class Batteries(unittest.TestCase):
    def test_runs_that_fail_are_named(self):
        todo = [[sys.executable, "-c", "raise SystemExit(%d)" % c] for c in (0, 2, 0, 1)]
        audit.record_all(["a", "c"], todo[::2], 2)
        with self.assertRaisesRegex(SystemExit, r"2 of 4 run\(s\) failed: b d$"):
            audit.record_all(["a", "b", "c", "d"], todo, 3)

    def test_which_input_gets_which(self):
        with tempfile.TemporaryDirectory() as d:
            one, two = (os.path.join(d, n) for n in ("one.srm", "two.srm"))
            for f in (one, two):
                open(f, "wb").close()
            self.assertEqual(audit.batteries(["a", "b"], []), [None, None])
            self.assertEqual(audit.batteries(["a", "b"], [one]), [one, one])
            self.assertEqual(audit.batteries(["a", "b", "c"], [two, "-", one]), [two, None, one])
            for bad in ([one, two], [os.path.join(d, "missing.srm")]):
                self.assertRaises(SystemExit, audit.batteries, ["a", "b", "c"], bad)


class JobFiles(unittest.TestCase):
    """--list: which jobs are played, and from which state."""
    def files(self, d, ids=None, states=None):
        lst = os.path.join(d, "l.jsonl")
        with open(lst, "w", encoding="utf-8") as f:
            for j in ({"id": "one", "state": "made/base/party.mss", "frames": 9}, {"id": "two", "sram": "x.srm", "frames": 7},
                      {"id": "three", "state": "made/base/other.mss", "frames": 5}):
                f.write(json.dumps(j) + "\n")
        out = []
        for p in audit.job_files([lst], ids, states, d):
            with open(p, encoding="utf-8") as f:
                out.append(json.load(f))
        return out

    def test_all_as_they_are(self):
        with tempfile.TemporaryDirectory() as d:
            got = self.files(d)
            self.assertEqual([j["id"] for j in got], ["one", "two", "three"])
            self.assertEqual(got[0]["state"], "made/base/party.mss")

    def test_folder_above_the_states(self):
        """The folder that jobcmp.py takes has the states of the original in `base`."""
        with tempfile.TemporaryDirectory() as d:
            os.makedirs(os.path.join(d, "states", "base"))
            made = os.path.join(d, "states", "base", "party.mss")
            open(made, "wb").close()
            got = self.files(d, "one,three", os.path.join(d, "states"))
            self.assertEqual([j["state"] for j in got], [os.path.abspath(made), os.path.abspath(os.path.join(d, "states", "other.mss"))])

    def test_wanted_ones_from_a_folder_of_states(self):
        with tempfile.TemporaryDirectory() as d:
            got = self.files(d, "two,three", os.path.join(d, "states"))
            self.assertEqual([j["id"] for j in got], ["two", "three"])
            self.assertNotIn("state", got[0])
            self.assertEqual(got[1]["state"], os.path.join(os.path.abspath(d), "states", "other.mss"))

    def test_unknown_id(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertRaises(SystemExit, self.files, d, "one,four")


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
        return sorted((f for f in self.follow(*rows)[2] if f.use != audit.BANK), key=lambda f: (f.use, f.pc, f.org))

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

    def record(self, data_known, base_known):
        """lda f:C42000 : sec : sbc #$9234 (or its place in the table: here the same) : tax : lda $8D9234,x"""
        self.rom[TABLE:TABLE + 2] = b"\x44\x92"
        if data_known:
            self.known[TABLE:TABLE + 2] = bytes([2 + 0xD]) * 2
        if base_known:
            self.known[CONST:CONST + 2] = bytes([2 + 0xD]) * 2
        self.known[0x8106:0x8109] = bytes([2 + 0xD]) * 2 + b"\1"
        return (row(0x808000, (0xAF, 0x00, 0x20, 0xC4)), row(0x808100, (0xE9, 0x34, 0x92), a=0x9244, p=1), row(0x808103, (0xAA,), a=0x10, p=1),
                row(0x808105, (0xBF, 0x34, 0x92, 0x8D), a=0x10, x=0x10, p=1, ea=0x8D9244))

    def test_distance_from_a_base(self):
        """An index that is the difference of two addresses: right in a moved ROM when both are addresses, or it is no index."""
        for data, base, want in ((True, True, []), (True, False, [CONST]), (False, True, [TABLE]), (False, False, [CONST, TABLE])):
            with self.subTest(data=data, base=base):
                self.known[TABLE:TABLE + 2] = self.known[CONST:CONST + 2] = bytes(2)
                finds = self.finds(*self.record(data, base))
                self.assertEqual(sorted((f.use, f.org) for f in finds), [(audit.LESS, o) for o in want])
                self.assertTrue(all(audit.base_of(f, self.rom) for f in finds))

    def test_a_number_less_a_number(self):
        """The same with an offset that has nothing to do with the base of the table."""
        rows = list(self.record(False, False))
        self.known[0x8106:0x8109] = bytes([2 + 0xD]) * 2 + b"\1"
        self.rom[CONST:CONST + 2] = b"\x00\x12"
        rows[1] = row(0x808100, (0xE9, 0x00, 0x12), a=0x9244, p=1)
        self.assertEqual(self.finds(*rows), [])

    def to_ppu(self, reg):
        """lda #$9234 : sta $10 : DMA of 2 bytes from 7E:0010 to a register"""
        return (row(0x808100, (0xA9, 0x34, 0x92)), row(0x808103, (0x85, 0x10), a=0x9234, ea=0x10),
                row(0x808105, (0xA9, 0x01, reg), a=0x9234), row(0x808108, (0x8D, 0x00, 0x43), a=reg << 8 | 1, ea=0x804300),
                row(0x80810B, (0xA9, 0x10, 0x00), a=reg << 8), row(0x80810E, (0x8D, 0x02, 0x43), a=0x10, ea=0x804302),
                row(0x808111, (0xA9, 0x7E, 0x02), a=0x10), row(0x808114, (0x8D, 0x04, 0x43), a=0x027E, ea=0x804304),
                row(0x808117, (0xA9, 0x00, 0x00), a=0x027E), row(0x80811A, (0x8D, 0x06, 0x43), a=0, ea=0x804306),
                row(0x80811D, (0xA9, 0x01), a=0, p=0x20), row(0x80811F, (0x8D, 0x0B, 0x42), a=1, p=0x20, ea=0x80420B))

    def test_address_sent_to_the_video_memory(self):
        """A constant that the database takes for an address goes to the screen by DMA: the moved ROM shows something else."""
        self.assertEqual(self.finds(*self.to_ppu(0x18)), [])               # a number
        self.known[CONST:CONST + 2] = bytes([2 + 0xD]) * 2
        self.assertEqual([(f.use, f.org, f.tmin, f.pc) for f in self.finds(*self.to_ppu(0x18))],
                         [(audit.SHOWN, CONST, 0x2118, 0x811F), (audit.SHOWN, CONST + 1, 0x2118, 0x811F)])
        self.assertEqual(self.finds(*self.to_ppu(0x40)), [])               # the sound processor

    def test_address_stored_to_a_register(self):
        self.known[CONST:CONST + 2] = bytes([2 + 0xD]) * 2
        rows = (row(0x808100, (0xA9, 0x34, 0x92)), row(0x808103, (0x8D, 0x18, 0x21), a=0x9234, ea=0x802118))
        self.assertEqual([(f.use, f.org) for f in self.finds(*rows)], [(audit.SHOWN, CONST), (audit.SHOWN, CONST + 1)])

    def test_address_in_an_hdma_table(self):
        """The table is 7E:0010: one line, two bytes; then the end."""
        self.known[CONST:CONST + 2] = bytes([2 + 0xD]) * 2
        rows = (row(0x808100, (0xA9, 0x34, 0x92)), row(0x808103, (0x85, 0x11), a=0x9234, ea=0x11),
                row(0x808105, (0xA9, 0x01, 0x00), a=0x9234), row(0x808108, (0x85, 0x10), a=1, p=0x20, ea=0x10), row(0x80810A, (0x64, 0x13), p=0x20, ea=0x13)) + \
            self.to_ppu(0x0D)[2:-1] + (row(0x80811F, (0x8D, 0x0C, 0x42), a=1, p=0x20, ea=0x80420C),)
        self.assertEqual([(f.use, f.org, f.tmin) for f in self.finds(*rows)], [(audit.SHOWN, CONST, 0x210D), (audit.SHOWN, CONST + 1, 0x210D)])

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

    def test_jump_table_near_the_start_of_a_bank(self):
        """jmp ($0040,x) in a build that moved the table and its base: the operand is an address the database knows, however small."""
        to = array.array("I", range(HIROM.size))
        to[0x40:0x60] = array.array("I", range(0x7040, 0x7060))
        self.rom[0x8006:0x8008], self.rom[0x44:0x46] = b"\x40\x00", b"\x00\x90"
        self.known[0x44:0x46] = b"\2\2"
        rows = (row(0xC08005, (0x7C, 0x40, 0x00), x=4), row(0xC09000, (0xEA,)))
        self.known[0x8006:0x8008] = b"\0\0"
        image = bytearray(self.rom)
        image[0x7044:0x7046] = b"\x00\x90"
        self.builds = [(image, to.tobytes())]
        self.assertEqual([f.use for f in self.finds(*rows)], [audit.USES.index("index")])
        self.known[0x8006:0x8008] = b"\2\2"
        image[0x8006:0x8008] = b"\x40\x70"
        self.assertEqual(self.finds(*rows), [])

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

    def test_interrupt_behind_a_return_to_another_bank(self):
        """The interrupt comes behind an RTL: the handler goes back to the bank the RTL leads to, and that bank moved by another distance."""
        to = array.array("I", range(HIROM.size))
        to[0x48000:0x48010] = array.array("I", range(0x49000, 0x49010))
        image = bytearray(self.rom)
        self.builds = [(image, to.tobytes())]
        rows = (row(0xC48000, (0x6B,), s=0x1FF0), row(0x000000, (0x40,), s=0x1FEF), row(0xC08005, (0xEA,), s=0x1FF3))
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

    def test_word_of_a_packed_program(self):
        """The word was read from the bytes of an `overlay`: no `ptrfield` line for them; it counts when the source of the program lacks it."""
        head = {"rows": 0, "mismatch": 0, "loads": 0}
        f, = self.finds(*self.through_ram())
        place = "packed program ram (C4:1FF0)"

        def report(packed):
            known = types.SimpleNamespace(code=bytearray(HIROM.size), start={}, place=lambda o: "", packed=packed, prog=types.SimpleNamespace(insn={}))
            with mock.patch.object(audit, "M", HIROM):
                lines, n = audit.report(head, {}, [f], known, self.rom)
            return "\n".join(lines), n
        text, n = report([])
        self.assertEqual((n, "ptrfield C4:2000" in text), (1, True))
        text, n = report([(TABLE - 16, TABLE + 16, {0x1111}, place)])
        self.assertEqual((n, "ptrfield" in text), (1, False))
        self.assertIn(place + ": $9234 at C4:2000 is used as 8D:92", text)
        text, n = report([(TABLE - 16, TABLE + 16, {0x9234}, place)])
        self.assertEqual((n, place in text), (0, False))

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

    def test_dma_block_cut_in_a_moved_build(self):
        """lda #$9234 : sta $4302, bank $8D, 16 bytes: the start moves with its address, and all 16 bytes have to go along."""
        self.known[CONST:CONST + 2] = bytes([2 + 0xD]) * 2
        rows = (row(0x808100, (0xA9, 0x34, 0x92)), row(0x808103, (0x8D, 0x02, 0x43), a=0x9234, ea=0x804302),
                row(0x808106, (0xA9, 0x8D, 0x10), a=0x9234), row(0x808109, (0x8D, 0x04, 0x43), a=0x108D, ea=0x804304),
                row(0x80810C, (0xA9, 0x00, 0x80), a=0x108D), row(0x80810F, (0x8D, 0x00, 0x43), a=0x8000, ea=0x804300),
                row(0x808112, (0xA9, 0x01), a=0x8000, p=0x20), row(0x808114, (0x8D, 0x0B, 0x42), a=0x8001, p=0x20, ea=0x80420B))
        image = bytearray(self.rom)
        image[CONST] = 0x44
        for size, want in ((0x10, []), (0x0F, [0x8D9243]), (8, [0x8D923C])):
            with self.subTest(moved=size):
                to = array.array("I", range(HIROM.size))
                to[0xD9234:0xD9234 + size] = array.array("I", range(0xD9244, 0xD9244 + size))
                self.builds = [(image, to.tobytes())]
                self.assertEqual([(f.use, f.pc, f.tmin) for f in self.finds(*rows)], [(audit.APART, 0x8114, t) for t in want])


class Report(unittest.TestCase):
    def test_rows(self):
        self.assertEqual(audit.rows_of([10, 17, 24, 31, 100]), [(10, 7, 4), (100, 0, 1)])
        self.assertEqual(audit.rows_of([4, 6]), [(4, 2, 2)])
        self.assertEqual(audit.rows_of([4, 9]), [(4, 0, 1), (9, 0, 1)])

    def test_what_is_sent_to_the_ppu(self):
        """One paragraph for a constant, with the line that pins it, and one for a run of data."""
        rom = bytearray(0x200)
        rom[0x100:0x103] = b"\xA2\x80\xE0"
        known = mock.Mock(code=bytearray(0x200), start={0x100: (0, 0)}, prog=mock.Mock(insn={0x100: mock.Mock(ln=3)}))
        known.code[0x100:0x103] = b"\1\1\1"
        known.place = lambda o: "x"
        finds = [audit.Find(audit.SHOWN, 0x50, o, audit.NONE, audit.NONE, 0, 0, 0x2118, 0x2118, 0x7E0123, 7, 1) for o in (0x40, 0x41, 0x42, 0x101, 0x102)]
        with mock.patch.object(audit, "M", HIROM):
            rows = audit.shown_rows(finds, known, rom)
        self.assertEqual([len(r) for r in rows], [1, 2])
        self.assertIn("C0:0040-C0:0042", rows[0][0])
        self.assertIn("by way of 7E:0123 to $2118", rows[1][0])
        self.assertIn("C0:0100 $E080", rows[1][1])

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

    def test_wait_loop_with_an_address_in_a_register(self):
        """The registers have to be the same behind the loop, but for one that nobody changed since both were at the same place."""
        end = [(3, "RTS"), (4, "NOP")]

        def at(s, y, y_end):
            return lambda i: "%06X  %s A:0000 X:0000 Y:%04X S" % (s[i][0], s[i][1], y if s[i][0] < 3 else y_end)
        a, b = self.LOOP * 5 + end, self.LOOP * 2 + end
        for y_end, same in ((0x9010, True), (0x9011, False)):
            for p, q, f, g in ((a, b, at(a, 0x9234, 0x9234), at(b, 0x9010, y_end)), (b, a, at(b, 0x9234, 0x9234), at(a, 0x9010, y_end))):
                with self.subTest(y_end=y_end, longer=len(p) > len(q)):
                    r = diverge.first([t[0] for t in p], [t[0] for t in q], {900}, f, g)
                    self.assertEqual(r is None, same)

    def test_interrupt_in_the_loop(self):
        nmi = [(900, "PHA"), (901, "RTI")]
        end = [(3, "RTS"), (4, "NOP")]
        self.assertIsNone(self.first(self.LOOP + nmi + self.LOOP * 3 + end, self.LOOP * 2 + end))

    def test_a_loop_that_stores_is_a_difference(self):
        loop = [(1, "STA $10"), (2, "BNE")]
        end = [(3, "RTS"), (4, "NOP")]
        self.assertEqual(self.first(loop * 5 + end, loop * 2 + end)[:2], (4, 4))

    def test_a_shift_of_the_accumulator_stores_nothing(self):
        """lda $4212 : lsr : bcs -. The same with a cell is a store."""
        end = [(4, "RTS"), (5, "NOP")]
        for op, same in (("LSR", True), ("LSR $10", False)):
            with self.subTest(op=op):
                loop = [(1, "LDA $4212"), (2, op), (3, "BCS")]
                self.assertEqual(self.first(loop * 5 + end, loop * 2 + end), None if same else (6, 6, mock.ANY))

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


class Picture(unittest.TestCase):
    """The same instructions in both ROMs, and another byte on the screen."""
    ROM = bytes.fromhex("A234928610" "E220" "A9018D0B42" "8F182100" "E610" "54007E" "C230" "8D1821" "EA")
    #                    8000   8003   8005   8007 8009     800C       8010   8012     8015   8017     801A

    def line(self, pc, text, a=0, x=0, y=0, p=0x00, ea=None):
        return "%06X  %06X $00 $00         %-20s A:%04X X:%04X Y:%04X S:01FF D:0000 DB:80 P:nvmxdizc %02X%s" % (
            pc, pc, text, a, x, y, p, " [$%06X]" % ea if ea is not None else "")

    def memory(self, wram=b""):
        rom = bytearray(HIROM.size)
        rom[0x8000:0x8000 + len(self.ROM)] = self.ROM
        m = diverge.Memory(rom, wram.ljust(0x20000, b"\0"))
        m.io[:7], m.known[:7] = bytes((0, 0x18, 0x10, 0, 0x7E, 2, 0)), b"\1" * 7
        return m

    def play(self, lines, **kw):
        with mock.patch.object(diverge, "M", HIROM):
            m = self.memory(**kw)
            for i, text in enumerate(lines):
                m.step(i, text)
        return m

    def frames(self, word):
        return [self.line(0x808000, "LDX #$%04X" % word), self.line(0x808003, "STX $10", x=word, ea=0x10), self.line(0x808005, "SEP #$20"),
                self.line(0x808007, "LDA #$01", p=0x20), self.line(0x808009, "STA $420B", a=1, p=0x20, ea=0x80420B)]

    def test_constant_sent_by_dma(self):
        a, b = self.play(self.frames(0x9234)), self.play(self.frames(0xA234))
        self.assertEqual(a.sent, [(4, 0x2118, [(0x34, 0x7E0010, 1), (0x92, 0x7E0011, 1)])])
        places = list(range(5))
        self.assertEqual(diverge.other_picture(a.sent, b.sent, places, places), (a.sent[0], b.sent[0], 1))
        self.assertIsNone(diverge.other_picture(a.sent, a.sent, places, places))
        self.assertIsNone(diverge.other_picture(a.sent, b.sent, places, places[::-1]))       # not the same instruction

    def test_registers_set_before_the_log(self):
        """A transfer whose bank was set before the log began is left out, not read from bank 0; once it is set the transfer counts."""
        with mock.patch.object(diverge, "M", HIROM):
            m = self.memory()
            m.known[4] = 0
            m.dma(0, 1, False)
            self.assertEqual(m.sent, [])
            m.put(1, 0x4304, 0x7E)
            m.dma(2, 1, False)
            self.assertEqual([t[:2] for t in m.sent], [(2, 0x2118)])

    def test_what_was_there_before(self):
        m = self.play(self.frames(0)[2:], wram=b"\0" * 16 + b"\x55\x66")
        self.assertEqual(m.sent, [(2, 0x2118, [(0x55, 0x7E0010, None), (0x66, 0x7E0011, None)])])

    def test_other_ways(self):
        """inc of the cell, a block move into it, a direct store of a word."""
        m = self.play([self.line(0x808010, "INC $10", p=0x20, ea=0x10), self.line(0x808012, "MVN", x=0x9000, y=0x11),
                       self.line(0x808017, "STA $2118", a=0x1234, ea=0x802118)], wram=b"\0" * 16 + b"\xFF\x66")
        self.assertEqual((m.wram[0x10], m.by[0x10], m.wram[0x11], m.by[0x11]), (0, 0, 0, 1))
        self.assertEqual(m.sent, [(2, 0x2118, [(0x34, None, 2), (0x12, None, 2)])])

    def test_hdma_table(self):
        """Two lines on their own, then one byte for five lines."""
        m = self.memory(bytes((0x82, 1, 2, 5, 3, 0)))
        m.io[0x10:0x18], m.known[0x10:0x18] = bytes((0, 0x0D, 0, 0, 0x7E, 0, 0, 0)), b"\1" * 8
        with mock.patch.object(diverge, "M", HIROM):
            m.store(7, 0x80420C, 2, 1)
        self.assertEqual([[t[0] for t in s[2]] for s in m.sent], [[1, 2, 3]])


if __name__ == "__main__":
    unittest.main()

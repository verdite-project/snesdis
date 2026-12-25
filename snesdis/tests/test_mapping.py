"""Address conversion for every cartridge mapping, on made-up ROMs: python -m unittest snesdis.tests.test_mapping"""
import os
import sys
import unittest

from snesdis import hardware, mapping
from snesdis.mapping import Mapping, MapError, fold

MB = 0x100000

# (mapping, size, canonical bank) -> [(CPU address, file offset or None)]
TABLES = {
    ("hirom", 2 * MB, 0xC0): [
        (0xC00000, 0), (0xC07FFF, 0x7FFF), (0xC0FFFF, 0xFFFF), (0xC10000, 0x10000), (0xDFFFFF, 0x1FFFFF),
        (0xE00000, 0), (0xFFFFFF, 0x1FFFFF), (0x400000, 0), (0x5FFFFF, 0x1FFFFF), (0x7DFFFF, 0x1DFFFF),
        (0x008000, 0x8000), (0x00FFFF, 0xFFFF), (0x1F8000, 0x1F8000), (0x3FFFFF, 0x1FFFFF), (0x808000, 0x8000),
        (0xBFFFFF, 0x1FFFFF), (0x007FFF, None), (0x800000, None), (0x3F0000, None), (0x7E0000, None),
        (0x7FFFFF, None), (0x7E8000, None)],
    ("hirom", 3 * MB, 0xC0): [
        (0xC00000, 0), (0xEFFFFF, 0x2FFFFF), (0xF00000, 0x200000), (0xFFFFFF, 0x2FFFFF), (0x2F8000, 0x2F8000),
        (0x308000, 0x208000), (0xBFFFFF, 0x2FFFFF), (0x6FFFFF, 0x2FFFFF), (0x700000, 0x200000)],
    ("hirom", 4 * MB, 0xC0): [
        (0xC00000, 0), (0xFFFFFF, 0x3FFFFF), (0x3FFFFF, 0x3FFFFF), (0x7DFFFF, 0x3DFFFF), (0x7E0000, None)],
    ("hirom", MB // 2, 0x40): [(0x400000, 0), (0x47FFFF, 0x7FFFF), (0x480000, 0), (0xC00000, 0), (0x088000, 0x8000)],
    ("lorom", MB, 0x80): [
        (0x808000, 0), (0x80FFFF, 0x7FFF), (0x818000, 0x8000), (0x9FFFFF, 0xFFFFF), (0xA08000, 0), (0x008000, 0),
        (0x01FFFF, 0xFFFF), (0x807FFF, None), (0x000000, None), (0x700000, None), (0x7E8000, None), (0xFFFFFF, 0xFFFFF)],
    ("lorom", 3 * MB // 2, 0x80): [
        (0x808000, 0), (0xAFFFFF, 0x17FFFF), (0xB08000, 0x100000), (0xBFFFFF, 0x17FFFF), (0xC08000, 0)],
    ("lorom", 4 * MB, 0x80): [(0xFF8000, 0x3F8000), (0xFFFFFF, 0x3FFFFF), (0x7DFFFF, 0x3EFFFF), (0x7F8000, None)],
    ("lorom", 0x8000, 0x00): [(0x008000, 0), (0x00FFFF, 0x7FFF), (0x018000, 0), (0x808000, 0)],
    ("exhirom", 5 * MB, 0xC0): [
        (0xC00000, 0), (0xFFFFFF, 0x3FFFFF), (0x808000, 0x8000), (0xBFFFFF, 0x3FFFFF), (0x400000, 0x400000),
        (0x4FFFFF, 0x4FFFFF), (0x500000, 0x400000), (0x008000, 0x408000), (0x00FFC0, 0x40FFC0), (0x007FFF, None),
        (0x7E0000, None)],
    ("exhirom", 6 * MB, 0xC0): [
        (0x5FFFFF, 0x5FFFFF), (0x600000, 0x400000), (0x3FFFFF, 0x5FFFFF), (0x1F8000, 0x5F8000)],
}

# file offset -> canonical address
CANON = {
    ("hirom", 3 * MB, 0xC0): [(0, 0xC00000), (0x12345, 0xC12345), (0x2FFFFF, 0xEFFFFF)],
    ("lorom", MB, 0x80): [(0, 0x808000), (0x7FFF, 0x80FFFF), (0x8000, 0x818000), (0xFFFFF, 0x9FFFFF)],
    ("lorom", 0x8000, 0x00): [(0, 0x008000), (0x7FFF, 0x00FFFF)],
    ("exhirom", 5 * MB, 0xC0): [(0, 0xC00000), (0x3FFFFF, 0xFFFFFF), (0x400000, 0x400000), (0x4FFFFF, 0x4FFFFF)],
}


def make(key, **kw):
    mode, size, base = key
    return Mapping(mode, size, canonical=base, **kw)


class Boundaries(unittest.TestCase):
    def test_tables(self):
        for key, rows in TABLES.items():
            m = make(key)
            for a, off in rows:
                self.assertEqual(m.rom_off(a), off, "%s %06X" % (key, a))

    def test_canon(self):
        for key, rows in CANON.items():
            m = make(key)
            for off, a in rows:
                self.assertEqual(m.canon(off), a, "%s %X" % (key, off))

    def test_round_trip(self):
        for key in TABLES:
            m = make(key)
            for off in list(range(0, m.size, 0x1000)) + [m.size - 1]:
                self.assertEqual(m.rom_off(m.canon(off)), off, "%s %X" % (key, off))
            self.assertRaises(ValueError, m.canon, m.size)
            self.assertEqual(len(m.canon_banks) * m.bank_size, m.size)

    def test_array_equals_scalar(self):
        try:
            import numpy as np
        except ImportError:
            self.skipTest("numpy is not installed")
        addr = np.array([b << 16 | a for b in range(256) for a in (0, 0x1FFF, 0x2000, 0x7FFF, 0x8000, 0xFFFF)],
                        dtype=np.uint32)
        for key in TABLES:
            m = make(key)
            ok, off = m.rom_off_array(addr)
            for a, k, o in zip(addr.tolist(), ok.tolist(), off.tolist()):
                self.assertEqual(o if k else None, m.rom_off(a), "%s %06X" % (key, a))

    def test_order(self):
        m = make(("exhirom", 5 * MB, 0xC0))
        self.assertEqual(sorted([0x7E0000, 0x400000, 0xC00000, 0xFFFFFF], key=m.order),
                         [0xC00000, 0xFFFFFF, 0x400000, 0x7E0000])


class Banks(unittest.TestCase):
    def test_mirrors(self):
        m = make(("hirom", 3 * MB, 0xC0), mirrors=(0x80, 0x00))
        self.assertEqual(m.run_banks(0x18000), [0xC1, 0x81, 0x01])
        self.assertEqual(m.run_banks(0x10000), [0xC1])               # a lower half has no mirror
        self.assertEqual(m.bank_of_run(0x18000, 0x81), 0x818000)
        self.assertIsNone(m.bank_of_run(0x10000, 0x81))
        m = make(("lorom", MB, 0x80), mirrors=(0x00,))
        self.assertEqual(m.run_banks(0x8000), [0x81, 0x01])
        self.assertEqual(m.canon_bank(0x01), 0x81)
        self.assertIsNone(m.canon_bank(0x7E))

    def test_whole_bank(self):
        m = make(("hirom", 2 * MB, 0xC0))
        self.assertTrue(m.whole_bank(0xC0) and m.whole_bank(0x40))
        self.assertFalse(m.whole_bank(0x00) or m.whole_bank(0x80) or m.whole_bank(0x7E))
        self.assertTrue(make(("lorom", MB, 0x80)).whole_bank(0x00))

    def test_header(self):
        for key, h in ((("hirom", MB, 0xC0), 0xFFC0), (("lorom", MB, 0x80), 0x7FC0),
                       (("exhirom", 5 * MB, 0xC0), 0x40FFC0)):
            self.assertEqual(make(key).header, h)
            self.assertEqual(make(key).vectors, h + 0x24)


class SaveRam(unittest.TestCase):
    def test_hirom(self):
        m = make(("hirom", 2 * MB, 0xC0), sram_size=0x2000)
        for a, off in ((0x306000, 0), (0x307FFF, 0x1FFF), (0x316000, 0), (0xB06000, 0), (0x206000, 0),
                       (0x305FFF, None), (0x308000, None), (0x706000, None), (0x006000, None)):
            self.assertEqual(m.sram_off(a), off, "%06X" % a)
        self.assertEqual(m.sram_addr(0x10), 0x306010)

    def test_hirom_32k(self):
        m = make(("hirom", 2 * MB, 0xC0), sram_size=0x8000)
        self.assertEqual([m.sram_off(b << 16 | 0x6000) for b in (0x30, 0x31, 0x33, 0x34)], [0, 0x2000, 0x6000, 0])
        self.assertEqual(m.sram_addr(0x7FFF), 0x337FFF)

    def test_lorom(self):
        m = make(("lorom", MB, 0x80), sram_size=0x2000)
        for a, off in ((0x700000, 0), (0x701FFF, 0x1FFF), (0x702000, 0), (0xF00000, 0), (0x708000, None),
                       (0x7E0000, None), (0x6F0000, None)):
            self.assertEqual(m.sram_off(a), off, "%06X" % a)
        self.assertEqual(m.sram_addr(5), 0x700005)

    def test_none(self):
        self.assertIsNone(make(("hirom", 2 * MB, 0xC0)).sram_off(0x306000))


class Sa1(unittest.TestCase):
    def test_rom(self):
        m = Mapping("sa1", 4 * MB)
        for a, off in ((0xC00088, 0x88), (0xFFFFFF, 4 * MB - 1), (0x008000, 0), (0x00FF90, 0x7F90), (0x018002, 0x8002), (0x208000, MB),
                       (0x808000, 2 * MB), (0xBFFFFF, 4 * MB - 1), (0x006000, None), (0x408000, None), (0x7E8000, None)):
            self.assertEqual(m.rom_off(a), off, "%06X" % a)
        self.assertEqual((m.canon(0x7FC0), m.header, m.canon_banks[0], m.canon_banks[-1]), (0xC07FC0, 0x7FC0, 0xC0, 0xFF))
        self.assertEqual(m.run_banks(0x8002), [0xC0])

    def test_bwram(self):
        m = Mapping("sa1", 4 * MB, sram_size=0x8000)
        self.assertEqual([m.sram_off(a) for a in (0x400000, 0x407FFF, 0x006000, 0x700000)], [0, 0x7FFF, None, None])
        self.assertEqual(m.sram_addr(5), 0x400005)

    def test_header(self):
        m = Mapping("sa1", MB)
        rom = bytearray(MB)
        rom[0x7FD5], rom[0x7FD6] = 0x23, 0x35
        mapping.check_header(rom, m)

    def test_registers(self):
        try:
            hardware.use(True)
            self.assertEqual((hardware.REGS[0x2220], hardware.BY_NAME["CFR"]), ("CXB", 0x2301))
        finally:
            hardware.use(False)
        self.assertNotIn(0x2220, hardware.REGS)


class Sizes(unittest.TestCase):
    def test_fold(self):
        self.assertEqual([fold(o * MB // 2, 3 * MB // 2) // (MB // 2) for o in range(4)], [0, 1, 2, 2])
        self.assertEqual([fold(o * MB, 5 * MB) // MB for o in range(8)], [0, 1, 2, 3, 4, 4, 4, 4])
        self.assertEqual([fold(o * MB, 7 * MB) // MB for o in range(8)], [0, 1, 2, 3, 4, 5, 6, 6])

    def test_refused(self):
        for mode, size in (("hirom", 5 * MB), ("exhirom", 4 * MB), ("lorom", 0x8200), ("sdd1", MB), ("sa1", 8 * MB), ("hirom", 0)):
            self.assertRaises(MapError, Mapping, mode, size)
        self.assertRaises(MapError, Mapping, "hirom", 4 * MB, canonical=0x40)    # $7E/$7F are RAM

    def test_checksum(self):
        m = make(("hirom", 2 * MB, 0xC0))
        rom = bytearray(3 * MB)
        rom[0], rom[2 * MB], rom[3 * MB - 1] = 1, 10, 100
        self.assertEqual(m.checksum(rom), 1 + 2 * 110)                # the third megabyte counts twice
        self.assertEqual(m.checksum(rom[:2 * MB]), 1)


class Files(unittest.TestCase):
    def rom(self, mode, kind, key=("lorom", MB, 0x80)):
        m = make(key)
        rom = bytearray(m.size)
        rom[m.header + 0x15], rom[m.header + 0x16] = mode, kind
        return rom, m

    def test_copier_header(self):
        mapping.refuse_copier_header(bytes(0x8000))
        with self.assertRaisesRegex(MapError, "copier header"):
            mapping.refuse_copier_header(bytes(0x8200))

    def test_header(self):
        for mode, kind in ((0x20, 0), (0x30, 2)):
            mapping.check_header(*self.rom(mode, kind))
        with self.assertRaisesRegex(MapError, "profile says lorom"):
            mapping.check_header(*self.rom(0x21, 0))

    def test_coprocessors(self):
        for mode, kind, chip in ((0x20, 0x03, "DSP"), (0x20, 0x15, "SuperFX"), (0x20, 0x34, "SA-1"),
                                 (0x32, 0x43, "S-DD1"), (0x20, 0xF3, "custom")):
            with self.assertRaisesRegex(MapError, chip):
                mapping.check_header(*self.rom(mode, kind))


if __name__ == "__main__":
    unittest.main()

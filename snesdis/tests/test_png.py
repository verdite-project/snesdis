"""PNG files that an editor, a full disk or a broken download left behind"""
import os
import struct
import tempfile
import unittest
import zlib

from snesdis.codec import png


class Damaged(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.dir.name, "a.png")
        self.pixels = bytes((x * 7 + y) % 16 for y in range(24) for x in range(16))
        png.write(self.path, 16, 24, self.pixels, [(i, i, i) for i in range(16)], {"k": "v"})
        with open(self.path, "rb") as f:
            self.good = f.read()

    def tearDown(self):
        self.dir.cleanup()

    def put(self, data):
        with open(self.path, "wb") as f:
            f.write(data)

    def test_whole(self):
        self.assertEqual(png.read(self.path)[:3], (16, 24, self.pixels))

    def test_cut_anywhere(self):
        """A cut file gives its pixels (only the end mark or a checksum is gone) or an error that names it, never another one."""
        refused = 0
        for n in range(len(self.good)):
            self.put(self.good[:n])
            try:
                self.assertEqual(png.read(self.path)[2], self.pixels)
            except ValueError as e:
                refused += 1
                self.assertIn("a.png", str(e))
        self.assertGreater(refused, len(self.good) - 40)

    def test_too_few_rows(self):
        i = self.good.index(b"IDAT")
        n = struct.unpack(">I", self.good[i - 4:i])[0]
        rows = zlib.decompress(self.good[i + 4:i + 4 + n])
        self.put(self.good[:i - 4] + png._chunk(b"IDAT", zlib.compress(rows[:-5])) + png._chunk(b"IEND", b""))
        with self.assertRaisesRegex(ValueError, "a.png: .*cut off"):
            png.read(self.path)


if __name__ == "__main__":
    unittest.main()

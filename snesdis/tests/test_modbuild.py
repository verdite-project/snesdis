"""Builds with --mod: what becomes of the pointers in an edited codec range; and what a failed build leaves. Made-up ROM."""
import os
import unittest

from snesdis.model import packed
from snesdis.tests import toyrom
from snesdis.tests.test_packed import SOURCE as PACKED

# bank C3: three ranges of one codec, one behind the other. In them $F0 is a word pointer into the bank, $F1 a packed
# pointer from bank $80, $F2 a word pointer into the range itself; every other byte stands for itself
SOURCE = PACKED[:PACKED.index('.segment "B3"')] + r"""
.segment "B3"
one:    .byte $F0
        .addr .loword(goal)
        .byte 1, 2, 3, 4, 5, $F1
        pk $81, upper
        .byte 6, 7, 8, 9, $F2
        .addr .loword(one_in)
        .byte 10, 11, 12, 13
one_in: .byte 14, 15, 16, 17
two:    .byte $F0
        .addr .loword(two_in)
        .byte $F0
        .addr .loword(one_in)
        .byte 20, 21, 22, 23
two_in: .byte 24, 25, 26, 27, 28, 29, 30, 31
three:  .byte 33, 34, 35, 36
        .res $100, $77
goal:   .byte "GOAL"
        .res $100, $88
        .res $8000, $FF
""" + toyrom.HIROM_HEAD
NAMES = ("one", "two", "three")

CODEC = '''
import os, sys
rom = open("toy-original.sfc", "rb").read()
tree = os.environ.get("TOY_ASSETS", "")
os.makedirs(sys.argv[1] + "/assets/bytes", exist_ok=True)
for name, a, b in %r:
    data, edit = rom[a:b], os.path.join(tree, name + ".txt")
    if os.path.isfile(edit):
        data = bytes.fromhex(open(edit).read())
    open(sys.argv[1] + "/assets/bytes/" + name + ".bin", "wb").write(data)
'''
PLUGIN = '''
import os
from snesdis.codec import registry
from snesdis.model import packed

RANGES = %r


def fields(data, start):
    """[(offset, address the bytes name, form, in the range itself?)]"""
    out, i = [], 0
    while i < len(data):
        n = {0xF0: 2, 0xF1: 3, 0xF2: 2}.get(data[i], 0)
        v = int.from_bytes(data[i + 1:i + 1 + n], "little")
        if n:
            out.append((i + 1, packed.address(v, 0x80) if n == 3 else 0xC30000 | v, "ptr24 lin=80" if n == 3 else "ptr16", data[i] == 0xF2))
        i += 1 + n
    return out


class Bytes(registry.Codecs):
    def pointer_fields(self, rom):
        return [(0xC00000 | a + at, t, name, form) for name, a, b in RANGES for at, t, form, _own in fields(rom[a:b], a)]


class Told(Bytes):
    def edited_fields(self, codec, address, data, tree):
        assert codec == "bytes" and os.path.isdir(tree)
        out = [(at, (address, t - address) if own else t, form) for at, t, form, own in fields(data, address)]
        return %s


CODECS = %s()
'''


@unittest.skipUnless(toyrom.have_toolchain(), "the assembler is not built (tools/setup.py)")
class Mod(unittest.TestCase):
    source = SOURCE

    @classmethod
    def setUpClass(cls):
        cls.game = g = toyrom.Game(["seed 00:8000 m8 x8 t1 entry", "ptrfield C1:0000 ptr24 lin=80 count=4"], source=cls.source, hirom=True,
                                   profile='[plugins]\ncodecs = "plugin.py"\n')
        ends = [g.names[n] & 0x3FFFFF for n in NAMES]
        cls.ranges = list(zip(NAMES, ends, ends[1:] + [ends[-1] + 4]))
        cls.old = {n: g.rom[a:b] for n, a, b in cls.ranges}
        g.write("codec.py", CODEC % (cls.ranges,))
        cls.plugin("Told")
        g.write("db/assets/bytes.txt", "!build {python} codec.py {build}\n" + "".join(
            "%s %s {build}/assets/bytes/%s.bin label=%s\n" % (toyrom.at(0xC00000 | a), toyrom.at(0xC00000 | b), n, n.capitalize()) for n, a, b in cls.ranges))
        for cmd in ("trace", "reloc"):
            code, out = g.run(cmd)
            assert code == 0, out

    @classmethod
    def tearDownClass(cls):
        cls.game.close()

    @classmethod
    def plugin(cls, name, result="out"):
        cls.game.write("plugin.py", PLUGIN % (cls.ranges, result, name))

    def mod(self, code=0, want="MOD BUILD OK", **edits):
        for n in NAMES:
            self.game.write("edited/%s.txt" % n, bytes(edits.get(n, self.old[n])).hex())
        got, out = self.game.run("build", "--build-dir", "build/mod", "--mod", "--assets", "edited")
        self.assertEqual(got, code, out)
        self.assertRegex(out, want)
        path = os.path.join(self.game.root, "build", "mod", "toy.sfc")
        self.assertEqual(os.path.isfile(path), code == 0)
        if code:
            return out
        with open(path, "rb") as f:
            self.rom = f.read()
        self.starts, o = {}, self.ranges[0][1]
        for n in NAMES:
            self.starts[n] = o
            o += len(edits.get(n, self.old[n]))
        return out

    def word(self, name, at):
        o = self.starts[name] + at
        return self.rom[0x30000 | int.from_bytes(self.rom[o:o + 2], "little"):]

    def far(self, name, at):
        o = self.starts[name] + at
        return self.rom[packed.address(int.from_bytes(self.rom[o:o + 3], "little"), 0x80) & 0x3FFFFF:]

    def two_edits(self):
        """One byte more in front of the second pointer, two more in front of the third, which goes into the range."""
        b = self.old["one"]
        own = (int.from_bytes(b[17:19], "little") + 3).to_bytes(2, "little")
        return b[:4] + b"\x99" + b[4:14] + b"\x98\x97" + b[14:17] + own + b[19:]


class Told(Mod):
    def tearDown(self):
        self.plugin("Told")

    def test_edits_on_both_sides(self):
        out = self.mod(one=self.two_edits())
        self.assertNotIn("warning: One", out)
        self.assertTrue(self.word("one", 1).startswith(b"GOAL"))
        self.assertTrue(self.far("one", 10).startswith(b"UPPER"))
        self.assertTrue(self.word("one", 20).startswith(bytes((14, 15, 16, 17))))
        self.assertTrue(self.word("two", 1).startswith(bytes((24, 25))))

    def test_new_and_deleted_pointers(self):
        g, b = self.game, self.old["one"]
        lower = packed.value(g.names["lower"], 0x80).to_bytes(3, "little")
        own = ((g.names["three"] & 0xFFFF) + 13).to_bytes(2, "little")
        self.mod(one=b"\x99" + b, two=self.old["two"][:3] + self.old["two"][6:], three=b"\x98\xF1" + lower + b"\xF0" + b[1:3] + b"\xF2" + own + b"\x97\x96LAST")
        self.assertTrue(self.word("two", 1).startswith(bytes((24, 25))))
        self.assertTrue(self.far("three", 2).startswith(b"LOWER"))
        self.assertTrue(self.word("three", 6).startswith(b"GOAL"))
        self.assertTrue(self.word("three", 9).startswith(b"LAST"))

    def test_the_target_may_be_in_an_edited_range(self):
        """An address of the original follows its byte; (start, offset) counts in the new bytes."""
        self.mod(one=self.two_edits(), two=b"\x55\x56" + self.old["two"])
        self.assertTrue(self.word("two", 6).startswith(bytes((14, 15, 16, 17))))

    def test_mistakes_of_a_codec(self):
        for result, says in (("[(at + 1, *f) for at, *f in out]", "but the bytes there hold"), ("out[1:]", "leaves out the pointer at C3:0001"),
                             ("[(at, t, 'ptr32') for at, t, _f in out]", "unknown form"), ("out + out[:1]", "inside another pointer"),
                             ("[(900, 0xC30000)]", "outside its"), ("[(1, (0xC30002, 0))]", "no codec range starts there"),
                             ("[(1, (address, 900))]", "has only 30 bytes"), ("[(1, 0x7E0000)]", "not in the ROM")):
            with self.subTest(result):
                self.plugin("Told", result)
                self.mod(code=1, want=says, one=self.two_edits())

    def test_no_label_there(self):
        b = bytearray(self.old["one"])
        b[1:3] = ((self.game.names["goal"] & 0xFFFF) + 0x20).to_bytes(2, "little")
        self.mod(code=1, want=r"the pointer at \+\$1 goes to C3:\w+, where the source has no label", one=b)


class Compared(Mod):
    """A codec that does not say it."""
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.plugin("Bytes")

    def test_a_pointer_between_two_edits_is_an_error(self):
        self.mod(code=1, want="the pointer field at C3:0009 .* lies in the edited part; its new position is unknown", one=self.two_edits())
        # also one that goes into the codec's own ranges
        b = self.old["one"]
        self.mod(code=1, want="the pointer field at C3:0011 .* lies in the edited part", one=b[:13] + b"\x99" + b[13:22] + b"\x98" + b[22:])

    def test_new_bytes_are_named(self):
        b = self.old["two"]
        out = self.mod(two=b + b"\x99")
        self.assertRegex(out, r"warning: Two .*1 byte\(s\) longer, and the codec bytes does not say where pointers are")

    def test_a_grown_range_over_the_start_of_the_next(self):
        """One grows by 12 in front of its inner label; its own pointer to it then names an address where Two was."""
        b = self.old["one"]
        own = (int.from_bytes(b[17:19], "little") + 12).to_bytes(2, "little")
        long = b[:17] + own + b[19:21] + bytes(12) + b[21:]
        out = self.mod(one=long)
        self.assertTrue(self.word("one", 17).startswith(bytes((14, 15, 16, 17))))
        self.assertRegex(out, r"warning: One .*: 1 edited pointer\(s\), the first holding C3:0023, could go to One, now longer, or to Two; taken for One")
        # the unedited pointer of Two to its own label, whose address lies in the new part of One, still goes there
        self.assertTrue(self.word("two", 1).startswith(bytes((24, 25))))
        # a pointer that went to neither and now holds such an address
        self.mod(code=1, want=r"error: One .*: an edited pointer holds C3:0023, .* cannot tell which is meant", one=b[:1] + own + long[3:])


class TwoCodecs(Mod):
    """The same ranges, the last two from another codec: a pointer from one codec into the changed range of another."""
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.plugin("Bytes")
        g, lines = cls.game, cls.game.read("db/assets/bytes.txt").splitlines()
        g.write("db/assets/bytes.txt", "\n".join([lines[0], lines[1]]) + "\n")
        g.write("db/assets/other.txt", "\n".join([lines[0], lines[2], lines[3]]) + "\n")

    def test_a_place_behind_the_old_end(self):
        b, two = self.old["one"], self.old["two"]
        to = lambda n: ((self.game.names["two"] + n) & 0xFFFF).to_bytes(2, "little")
        longer = two + b"NEW TEXT"
        inside = b[:1] + to(len(two)) + b[3:]
        # Two grew, and the pointer that went to GOAL holds an address that is both in its new part and the start of Three
        self.mod(code=1, want=r"error: One .*: an edited pointer holds C3:\w+, .* place in Two, now longer, and one in Three: .*cannot tell", one=inside, two=longer)
        # without the growth, and into the old part of the longer one, there is no doubt
        self.mod(one=inside)
        self.assertTrue(self.word("one", 1).startswith(self.old["three"]))
        self.mod(one=b[:1] + to(10) + b[3:], two=longer)
        self.assertTrue(self.word("one", 1).startswith(two[10:]))

    def test_the_pointer_was_in_that_range_before(self):
        b, two = self.old["one"], self.old["two"]
        long = b[:17] + (int.from_bytes(b[17:19], "little") + 12).to_bytes(2, "little") + b[19:21] + bytes(12) + b[21:]
        own = (int.from_bytes(two[4:6], "little") + 12).to_bytes(2, "little")
        self.mod(one=long, two=two[:4] + own + two[6:])
        self.assertTrue(self.word("two", 4).startswith(bytes((14, 15, 16, 17))))


class FullBank(Mod):
    """Bank C3 has no free byte: a range that grows needs what another one gave up."""
    source = SOURCE.replace("        .res $8000, $FF", "        .res $10000 - (* - one), $88")

    @classmethod
    def plugin(cls, name, result="out"):
        super().plugin(name, result)
        cls.game.write("plugin.py", cls.game.read("plugin.py").replace("class Bytes(registry.Codecs):", "class Bytes(registry.Codecs):\n    def padding(self, codec):\n        return 0xEE\n"))

    def grown(self, n):
        return self.old["two"] + bytes((0x55,)) * n

    def test_no_room(self):
        self.mod(code=1, want="has no room: .* need 3 more byte", two=self.grown(3))

    def test_a_shorter_range_gives_its_padding(self):
        """`three` lost 3 of its 4 bytes: two of them are what `two` needs, the third stays padding."""
        out = self.mod(two=self.grown(2), three=self.old["three"][:1])
        self.assertRegex(out, r"BANK_C3 .*from ranges that got shorter: Three 2")
        o = self.starts["three"]
        self.assertEqual(self.rom[o:o + 6], self.old["three"][:1] + b"\xEE" + b"\x77" * 4)
        self.assertEqual(self.rom[o - 2:o], b"\x55\x55")
        self.assertTrue(self.word("one", 1).startswith(b"GOAL"))
        self.assertTrue(self.far("one", 9).startswith(b"UPPER"))
        self.assertEqual(self.rom[0x3FFFF], 0x88)

    def test_a_shorter_range_in_front(self):
        b = self.old["one"]
        short = b[:16] + b"\xF2" + (int.from_bytes(b[17:19], "little") - 4).to_bytes(2, "little") + b[23:]
        out = self.mod(one=short, two=self.grown(4))
        self.assertRegex(out, r"One 4")
        self.starts = {"one": self.starts["one"], "two": self.starts["one"] + len(short)}
        self.assertTrue(self.word("one", 17).startswith(bytes((14, 15, 16, 17))))
        self.assertTrue(self.word("two", 1).startswith(bytes((24, 25))))

    def test_not_enough(self):
        out = self.mod(code=1, want="has no room", two=self.grown(5), three=self.old["three"][:1])
        self.assertIn("need 2 more byte(s)", out)

    def test_nothing_moves_without_need(self):
        self.mod(three=self.old["three"][:1])
        o = self.ranges[2][1]
        self.assertEqual(self.rom[o:o + 5], self.old["three"][:1] + b"\xEE" * 3 + b"\x77")


class Unit(Mod):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        n = cls.game.names
        cls.game.write("db/seeds.txt", cls.game.read("db/seeds.txt") + "unit %s-%s\n" % (toyrom.at(n["one"]), toyrom.at(n["three"] + 4)))

    def test_only_the_last_thing_may_change_its_size(self):
        self.mod(three=self.old["three"] + b"MORE")
        self.assertEqual(self.rom[self.starts["three"]:self.starts["three"] + 8], self.old["three"] + b"MORE")
        self.assertTrue(self.word("one", 1).startswith(b"GOAL"))
        self.mod(code=1, want="inside the unit", two=self.old["two"] + b"MORE")


class Outputs(Mod):
    """A build that fails leaves nothing that a comparison could take for its result."""
    def files(self):
        return {f for f in os.listdir(os.path.join(self.game.root, "build", "s")) if f.startswith(("toy", "shift"))}

    def build(self, code, want, *args):
        got, out = self.game.run("build", "--build-dir", "build/s", *args)
        self.assertEqual(got, code, out)
        self.assertRegex(out, want)
        return out

    def test_failures_after_a_good_build(self):
        good = {"toy.sfc", "toy.map", "toy.labels", "shift-map.tsv", "shift-report.txt", "shift-fields.tsv"}
        for case, code, want, args in (("the command", 1, "rotate=N moves by", ("--shift", "rotate=1")),
                                       ("the codec", 1, "MOD BUILD FAILED: no asset tree", ("--mod", "--assets", "nowhere")),
                                       ("a normal build", 0, "MATCH: build/s/toy.sfc", ())):
            with self.subTest(case):
                self.build(0, "SHIFTED BUILD OK: build/s/toy.sfc", "--shift", "rotate")
                self.assertEqual(self.files(), good)
                self.build(code, want, *args)
                self.assertEqual({f for f in self.files() if not f.endswith((".map", ".labels"))}, set() if code else {"toy.sfc"})

    def test_a_rom_that_did_not_pass_has_another_name(self):
        seeds = self.game.read("db", "seeds.txt")
        self.addCleanup(self.game.write, "db/seeds.txt", seeds)
        self.build(0, "SHIFTED BUILD OK", "--shift", "rotate")
        self.game.write("db/seeds.txt", seeds + "nonsense\n")
        out = self.build(1, "BUILD NOT OK: 1 database error", "--shift", "rotate")
        self.assertIn("only kept as build/s/toy.unchecked.sfc", out)
        self.assertTrue({"toy.unchecked.sfc", "shift-map.unchecked.tsv"} <= self.files())
        self.assertFalse({"toy.sfc", "shift-map.tsv"} & self.files())
        self.game.write("db/seeds.txt", seeds)
        self.build(1, "SHIFTED BUILD NOT SHIFTED: build/s/toy.unchecked.sfc", "--shift", "pad=16,areas=BANK_00")
        self.assertFalse({"toy.sfc", "shift-map.tsv"} & self.files())
        self.build(0, "SHIFTED BUILD OK", "--shift", "rotate")
        self.assertFalse({"toy.unchecked.sfc", "shift-map.unchecked.tsv"} & self.files())


if __name__ == "__main__":
    unittest.main()

"""Builds with --mod: what becomes of the pointers in an edited codec range; and what a failed build leaves. Made-up ROM."""
import os
import re
import subprocess
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from snesdis.build import modbuild, shiftcheck
from snesdis.emu.wramptr import ShiftMap
from snesdis.mapping import Mapping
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


def setUpModule():
    """The made-up game is HiROM; the game whose check runs these tests may be another."""
    patch = mock.patch.object(packed, "M", Mapping("hirom", 0x40000, mirrors=(0x80, 0x00)))
    patch.start()
    unittest.addModuleCleanup(patch.stop)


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


class Places(Mod):
    """An edited tree where the build empties directories: refused, and every file of it is still there."""

    def refused(self, tree, build, want, *more):
        for n in NAMES:
            self.game.write("%s/%s.txt" % (tree, n), "aa bb")
        for mode in ((), ("--mod",)):
            code, out = self.game.run("build", "--build-dir", build, *mode, "--assets", tree, *more)
            self.assertNotEqual(code, 0, out)
            self.assertRegex(out, want)
            self.assertEqual([self.game.read(*tree.split("/"), n + ".txt") for n in NAMES], ["aa bb"] * 3)

    def test_the_directory_the_build_writes(self):
        self.refused("build/clash/assets", "build/clash", "the build empties")

    def test_inside_of_it(self):
        self.refused("build/deep/assets/mine", "build/deep", "the build empties")

    def test_around_it(self):
        """The build empties only its own part of such a tree."""
        text = bytes(self.old["one"]).hex()
        self.game.write("build/around/one.txt", text)
        code, out = self.game.run("build", "--build-dir", "build/around", "--mod", "--assets", "build/around")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.game.read("build", "around", "one.txt"), text)

    def test_the_fresh_extraction(self):
        self.refused("build/fresh/fresh-assets", "build/fresh", "the build empties")

    def test_clean(self):
        self.refused("build/clean/edited", "build/clean", "--clean would delete", "--clean")

    def test_the_game_as_build_directory(self):
        self.refused("edited", ".", "must not hold the game")

    def test_beside_it(self):
        self.game.write("build/beside/edited/one.txt", bytes(self.old["one"]).hex())
        code, out = self.game.run("build", "--build-dir", "build/beside", "--mod", "--assets", "build/beside/edited")
        self.assertEqual(code, 0, out)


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

    def test_a_form_that_the_original_does_not_have(self):
        """The bank counted from $C0, with a flag: only the edit has such a pointer."""
        self.plugin("Told", "out + [(27, 0xC30000 | int.from_bytes(data[1:3], 'little'), 'ptr24 base=C0 flags=$800000')] * (data[0] == 0xF0 and data[-1] == 0x83)")
        b = self.old["one"]
        self.mod(one=b + b[1:3] + b"\x83")
        at = self.starts["one"] + len(b)
        self.assertEqual(self.rom[at + 2], 0x83)
        self.assertTrue(self.rom[0x30000 | int.from_bytes(self.rom[at:at + 2], "little"):].startswith(b"GOAL"))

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


class MixedFiller(Mod):
    """A full bank with 64 unused bytes of many values in the middle, which a `filler` line names."""
    source = SOURCE.replace("        .res $8000, $FF", "        .res $10000 - (* - one), $88").replace(
        "        .res $100, $77\n", "        .res $80, $77\nold:    .repeat 64, i\n        .byte (i * 37 + 1) & $FF\n        .endrepeat\nused:   .res $40, $77\n")

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        n = cls.game.names
        cls.game.write("db/seeds.txt", cls.game.read("db/seeds.txt") + "filler %s-%s\n" % (toyrom.at(n["old"]), toyrom.at(n["used"])))

    def grown(self, n, *shift):
        two, old = self.old["two"] + bytes((0x55,)) * n, self.game.names["old"] & 0x3FFFFF
        self.mod(two=two)
        self.assertEqual(self.rom[old + n:old + 64], self.game.rom[old:old + 64 - n])     # the last ones are left out
        self.assertEqual(self.rom[old + 64:0x40000], self.game.rom[old + 64:0x40000])
        self.assertTrue(self.word("one", 1).startswith(b"GOAL"))

    def test_room_in_the_middle_of_a_bank(self):
        for n in (1, 40, 63):
            with self.subTest(n):
                self.grown(n)
        self.mod(code=1, want=r"has no room: .* need 64 more byte\(s\); free: 0 at the end of the area \+ 63 in padding runs", two=self.old["two"] + b"\x55" * 64)

    def test_moved_too(self):
        self.mod(two=self.old["two"] + b"\x55" * 40)
        for spec in ("rotate", "shuffle=1"):
            with self.subTest(spec):
                got, out = self.game.run("build", "--build-dir", "build/mod", "--mod", "--assets", "edited", "--shift", spec)
                self.assertEqual(got, 0, out)
                self.assertIn("SHIFTED BUILD OK", out)


class Steps(unittest.TestCase):
    def test_at_the_same_time(self):
        """Two steps that wait for each other end only when both run; the answers come in the order of the manifests."""
        wait = "import os,sys,time; a,b=sys.argv[1:]; open(a,'w').close(); t=time.time()\nwhile not os.path.exists(b) and time.time()-t<float(os.environ['LIMIT']): time.sleep(.01)\nsys.exit(0 if os.path.exists(b) else 'alone')"
        for steps, limit, want in ((2, "60", [("one", 0, []), ("two", 0, []), ("bad", 3, [])]), (1, "0.3", [("one", 1, ["alone"]), ("two", 0, []), ("bad", 3, [])])):
            with self.subTest(steps), tempfile.TemporaryDirectory() as d, mock.patch.object(modbuild.P, "codec_steps", steps):
                script = os.path.join(d, "wait.py").replace("\\", "/")
                with open(script, "w") as f:
                    f.write(wait)
                a, b = (os.path.join(d, n).replace("\\", "/") for n in "ab")
                cmds = [("one", "{python} %s %s %s" % (script, a, b), "", 1), ("two", "{python} %s %s %s" % (script, b, a), "", 2), ("bad", "{python} -c 'raise SystemExit(3)'", "", 3)]
                got = modbuild.run_steps(SimpleNamespace(asset_cmds=cmds), os.path.join(modbuild.ROOT, "build", "x"), dict(os.environ, LIMIT=limit), 100)
                self.assertEqual(got, want)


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


TAMPER = '''
import sys
from snesdis.build import build, shiftcheck
real = shiftcheck.verify


def verify(prog, g, built, overlays=(), labels=None):
    o = (labels[sys.argv[1]] & 0x3FFFFF) + int(sys.argv[2])
    return real(prog, g, built[:o] + bytes([built[o] ^ 1]) + built[o + 1:], overlays, labels)


shiftcheck.verify = verify
sys.exit(build.main(sys.argv[3:]))
'''


class Moved(Mod):
    """--mod with --shift: the changed game, moved."""
    specs = "rotate", "shuffle=1", "pad=16,data=16"

    def tearDown(self):
        self.plugin("Told")

    def shifted(self, spec, code=0, want="SHIFTED BUILD OK", **edits):
        for n in NAMES:
            self.game.write("edited/%s.txt" % n, bytes(edits.get(n, self.old[n])).hex())
        got, out = self.game.run("build", "--build-dir", "build/mod", "--mod", "--assets", "edited", "--shift", spec)
        self.assertEqual(got, code, out)
        self.assertRegex(out, want)
        self.assertEqual(os.path.isfile(os.path.join(self.game.root, "build", "mod", "shift-map.tsv")), code == 0)
        if code == 0:
            with open(os.path.join(self.game.root, "build", "mod", "toy.sfc"), "rb") as f:
                self.rom = f.read()
            self.starts = {n: modbuild.read_labels(os.path.join(self.game.root, "build", "mod", "toy.labels"))["__mod_%06X" % (0xC00000 | a)] & 0x3FFFFF for n, a, _b in self.ranges}
            sm = ShiftMap(os.path.join(self.game.root, "build", "mod", "shift-map.tsv"))
            self.assertEqual({n: sm.off(a) for n, a, _b in self.ranges}, self.starts)       # where an edited range begins
            new = sorted((at, at + e - a) for a, e, at in sm.pieces)
            self.assertFalse([p for p, q in zip(new, new[1:]) if p[1] > q[0]])
        return out


class Shifted(Moved):
    """`one` holds all three kinds of pointer."""

    def test_the_pointers_go_to_the_same_things(self):
        three = b"\x98\xF1" + packed.value(self.game.names["lower"], 0x80).to_bytes(3, "little") + b"\xF0" + self.old["one"][1:3] + b"LAST"
        for spec in self.specs:
            with self.subTest(spec):
                out = self.shifted(spec, one=self.two_edits(), two=self.old["two"] + b"MORE", three=three)
                self.assertRegex(out, r"3 changed codec range\(s\), %d byte\(s\)" % (len(self.two_edits()) + len(self.old["two"]) + 4 + len(three)))
                self.assertRegex(out, r"\n  edited +7 +[1-7] +[1-7] ")
                self.assertNotEqual([self.starts[n] for n in NAMES], [a + d for (_n, a, _b), d in zip(self.ranges, (0, 3, 7))])
                self.assertTrue(self.word("one", 1).startswith(b"GOAL"))
                self.assertTrue(self.far("one", 10).startswith(b"UPPER"))
                self.assertTrue(self.word("one", 20).startswith(bytes((14, 15, 16, 17))))
                self.assertTrue(self.word("two", 1).startswith(bytes((24, 25))))
                self.assertTrue(self.word("two", 4).startswith(bytes((14, 15, 16, 17))))
                self.assertEqual(self.rom[self.starts["two"] + len(self.old["two"]):][:4], b"MORE")
                self.assertTrue(self.far("three", 2).startswith(b"LOWER"))
                self.assertTrue(self.word("three", 6).startswith(b"GOAL"))

    def test_a_shorter_range(self):
        b = self.old["one"]
        short = b[:16] + b"\xF2" + (int.from_bytes(b[17:19], "little") - 4).to_bytes(2, "little") + b[23:]
        for spec in self.specs:
            with self.subTest(spec):
                self.shifted(spec, one=short, two=self.old["two"] + b"\x60")
                self.assertTrue(self.word("one", 17).startswith(bytes((14, 15, 16, 17))))
                self.assertTrue(self.word("two", 4).startswith(bytes((14, 15, 16, 17))))
                self.assertEqual(self.rom[self.starts["three"]:][:4], self.old["three"])

    def test_nothing_changed(self):
        for spec in self.specs:
            with self.subTest(spec):
                self.shifted(spec)
                rom = self.rom
                self.assertEqual(self.game.run("build", "--build-dir", "build/s", "--shift", spec)[0], 0)
                with open(os.path.join(self.game.root, "build", "s", "toy.sfc"), "rb") as f:
                    self.assertEqual(f.read(), rom)

    def test_a_wrong_byte_is_found(self):
        """In a pointer of a changed range, beside it, in one that did not change, and behind them all."""
        self.game.write("tamper.py", TAMPER)
        for name, at, says in (("one", 1, r"wrong value.*the pointer at \+\$1 of One"), ("one", 10, r"wrong value.*the pointer at \+\$A of One"),
                               ("one", 4, r"unexplained change.*\+\$4 of One: the codec has \$99"), ("two", 1, "wrong value"),
                               ("two", 7, "unexplained change"), ("three", 0, "unexplained change"), ("three", -1, "unexplained change")):
            for spec in ("rotate", "shuffle=1"):
                with self.subTest((name, at, spec)):
                    self.shifted(spec, one=self.two_edits(), three=self.old["three"] + b"\x01")
                    start = next(a for n, a, _b in self.ranges if n == name)
                    env = dict(os.environ, GAME_PROFILE=self.game.root, PYTHONPATH=os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), PYTHONIOENCODING="utf-8")
                    p = subprocess.run([sys.executable, "tamper.py", "__mod_%06X" % (0xC00000 | start), str(at), "--build-dir", "build/mod", "--mod",
                                        "--assets", "edited", "--shift", spec], env=env, cwd=self.game.root, capture_output=True, text=True, encoding="utf-8")
                    out = p.stdout + p.stderr
                    self.assertEqual(p.returncode, 1, out)
                    self.assertIn("SHIFTED BUILD FAILED", out)
                    self.assertRegex(re.sub(r"\s+", " ", out), says)

    def test_a_pointer_the_codec_does_not_tell(self):
        """It is a number then: the build says that it cannot know."""
        self.plugin("Bytes")
        self.shifted("rotate", want=r"warning: Two .*does not say where pointers are", two=self.old["two"] + b"\xF0" + self.old["one"][1:3])

    def test_only_the_new_size_moves_something(self):
        self.shifted("rotate,areas=BANK_00", code=1, want="NOTHING MOVED: this ROM has the layout of --mod alone", one=self.two_edits())

    def test_what_does_not_go_together(self):
        for spec in ("rotate=16", "shuffle=1,keep=16"):
            self.shifted(spec, code=2, want="do not go with --mod")


# two ranges of one codec side by side: the last word of each is the address of its end. $F3 in front of a word, $F4 in front of a packed one
ENDS = SOURCE[:SOURCE.index("one:    .byte $F0")] + r"""
one:    .byte $F0
        .addr .loword(goal)
        .byte 1, 2, 3, $F3
        .addr .loword(two)
two:    .byte $F4
        pk $C3, three
        .byte $F3
        .addr .loword(three)
        .byte 20, 21, 22, 23
three:  .byte 33, 34, 35, 36
tail:   .addr .loword(tail), .loword(goal)
        .res $100, $77
goal:   .byte "GOAL"
        .res $100, $88
        .res $8000, $FF
""" + toyrom.HIROM_HEAD
ENDS_PLUGIN = '''
from snesdis.codec import registry

RANGES = %r


def fields(data, start, address):
    out, i = [], 0
    while i < len(data):
        n = {0xF0: 2, 0xF3: 2, 0xF4: 3}.get(data[i], 0)
        v = int.from_bytes(data[i + 1:i + 3], "little")
        if n:
            out.append((start + i + 1, 0xC30000 | v if data[i] == 0xF0 else (address, len(data)), "ptr24 lin=80" if n == 3 else "ptr16"))
        i += 1 + n
    return out


class Bytes(registry.Codecs):
    def pointer_fields(self, rom):
        return [(at, t, name, form) for name, a, b in RANGES for at, t, form in fields(rom[a:b], 0xC00000 | a, 0xC00000 | a)]


class Told(Bytes):
    def edited_fields(self, codec, address, data, tree):
        return fields(data, 0, address)


CODECS = %s()
'''


class Ends(Moved):
    """Words that name the end of the range they stand in, not what stands behind it."""
    source = ENDS

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.tail = cls.game.names["tail"] & 0x3FFFFF
        cls.game.write("db/seeds.txt", cls.game.read("db/seeds.txt") + "ptrfield %s ptr16 end\nptrfield %s ptr16\n" % (toyrom.at(0xC00000 | cls.tail), toyrom.at(0xC00000 | cls.tail + 2)))
        for cmd in ("trace", "reloc"):
            code, out = cls.game.run(cmd)
            assert code == 0, out

    @classmethod
    def plugin(cls, name, result=None):
        cls.game.write("plugin.py", ENDS_PLUGIN % (cls.ranges, name))

    def longer(self, name, more):
        """A range with bytes put in front of its last four, and its ends in their new place."""
        old, a = self.old[name], next(a for n, a, _b in self.ranges if n == name)
        b = bytearray(old[:4] + more + old[4:] if name == "one" else old[:-4] + more + old[-4:])
        end = (a + len(b) & 0xFFFF).to_bytes(2, "little")
        if name == "one":
            b[-2:] = end
        else:
            b[1:4], b[5:7] = packed.value(0xC00000 | a + len(b), 0x80).to_bytes(3, "little"), end
        return bytes(b)

    def ends(self, **edits):
        size = {n: len(edits.get(n, self.old[n])) for n in NAMES}
        end = {n: self.starts[n] + size[n] for n in NAMES}
        word = lambda o: 0x30000 | int.from_bytes(self.rom[o:o + 2], "little")
        self.assertEqual(word(end["one"] - 2), end["one"])
        self.assertEqual(word(self.starts["two"] + 5), end["two"])
        self.assertEqual(packed.address(int.from_bytes(self.rom[self.starts["two"] + 1:][:3], "little"), 0x80) & 0x3FFFFF, end["two"])
        tail = self.rom.index(b"\x77" * 0x100) - 4
        self.assertEqual(word(tail), end["three"])
        self.assertEqual(self.rom[word(tail + 2):][:4], b"GOAL")
        self.assertEqual(self.rom[word(self.starts["one"] + 1):][:4], b"GOAL")
        return end

    def test_the_source(self):
        code, out = self.game.run("build", "--build-dir", "build/plain")
        self.assertEqual(code, 0, out)
        self.assertRegex(self.game.read("db/modules/data/data.auto.txt"), r"ptr16 end bank=C3 +# one")
        text = "".join(self.game.read(os.path.relpath(os.path.join(d, f), self.game.root)) for d, _s, fs in os.walk(os.path.join(self.game.root, "build", "plain")) for f in fs if f.endswith(".s"))
        for name in ("one", "two", "three"):
            self.assertIn(".loword(%s+%d)" % (name.capitalize(), len(self.old[name])), text)

    def test_a_gap_behind_the_range(self):
        for spec in self.specs:
            with self.subTest(spec):
                self.shifted(spec)
                end = self.ends()
        self.assertGreater(self.starts["two"], end["one"])          # pad

    def test_a_range_that_grows(self):
        edits = {"one": self.longer("one", b"\x99\x98"), "two": self.longer("two", b"MORE"), "three": self.old["three"] + b"LAST!"}
        for name in ("Told", "Bytes"):
            self.plugin(name)
            for some in (edits, {"one": edits["one"]}, {"two": edits["two"]}, {"three": edits["three"]}):
                for spec in (None, *self.specs):
                    with self.subTest((name, sorted(some), spec)):
                        self.shifted(spec, **some) if spec else self.mod(**some)
                        self.ends(**some)

    def test_no_place(self):
        """An offset that is not in the range, and `end` where nothing ends."""
        self.plugin("Told")
        good = self.game.read("plugin.py")
        self.game.write("plugin.py", good.replace("(address, len(data))", "(address, len(data) + 1)"))
        self.assertIn("is no place in a codec range", self.game.run("reloc")[1])
        self.game.write("plugin.py", good)
        seeds = self.game.read("db/seeds.txt")
        try:
            self.game.write("db/seeds.txt", seeds.replace("ptrfield %s ptr16\n" % toyrom.at(0xC00000 | self.tail + 2), "ptrfield %s ptr16 end 7\n" % toyrom.at(0xC00000 | self.tail + 2)))
            self.assertIn("want: ptrfield", self.game.run("lint")[1])
        finally:
            self.game.write("db/seeds.txt", seeds)


class Map(unittest.TestCase):
    """shiftcheck.Layout with a changed range: 16 bytes at $30010, 4 more in the middle of them; it moved to $F00000."""
    def setUp(self):
        a = SimpleNamespace(o=0x30010, e=0x30020, new=bytes(20))
        plan = SimpleNamespace(changed={(a.o, a.e): a}, new_offset=lambda a, o: o - a.o + (4 if o >= a.o + 8 else 0), same_codec=lambda a, site: a if site == 7 else None)
        self.lay = shiftcheck.Layout([(0x30000, 0x30020, 0xEFFFF0), (0x30020, 0x30030, 0xF00020)], lambda o: 0xC00000 | o, plan)

    def test_places(self):
        self.assertEqual(self.lay.pieces, [(0x30000, 0x30010, 0xEFFFF0), (0x30020, 0x30030, 0xF00020)])
        for o, new in ((0x3000F, 0xEFFFFF), (0x30010, 0xF00000), (0x30017, 0xF00007), (0x30018, 0xF0000C), (0x30020, 0xF00020), (0x30030, None)):
            self.assertEqual(self.lay.new(o), new, hex(o))
        self.assertEqual(self.lay.delta(0x30018), self.lay.delta(0x30010) + 4)
        self.assertEqual(self.lay.delta(0x30018, 7), self.lay.delta(0x30010))         # the codec's own pointer counts in the new bytes

    def test_a_bank_byte_beside_the_address(self):
        """Both name something in the changed range, so both name its new bank, however far each moved in it."""
        def pairs(bank):
            fields = [shiftcheck.Field(100, 101, 2, "imm16", 0x30018, 0xC30018, "addr"), shiftcheck.Field(105, 106, 1, "imm-bank", bank, 0xC00000 | bank, "bank")]
            return shiftcheck.bank_pairs(fields, self.lay, ())
        self.assertEqual(pairs(0x30010), {101})
        self.assertEqual(pairs(0x30000), set())


class ShiftedFullBank(FullBank):
    def test_padding_and_growth_share_the_room(self):
        self.mod(two=self.grown(2), three=self.old["three"][:1])
        for spec, area in (("shuffle=1", "SHIFTED BUILD OK"), ("rotate", "SHIFTED BUILD OK"), ("pad=16,data=16", "BANK_C3 +no room")):
            with self.subTest(spec):
                got, out = self.game.run("build", "--build-dir", "build/mod", "--mod", "--assets", "edited", "--shift", spec)
                self.assertEqual(got, 0, out)
                self.assertRegex(out, area)
                self.assertRegex(out, "from ranges that got shorter: Three 2")


class Maps(Mod):
    """--mod alone: a shift map where something moved, none where every byte is at its place."""
    def test_the_map_of_a_modified_build(self):
        name, a, _b = self.ranges[0]
        for case, new, there in (("same size", bytes([self.old[name][0]]) + self.old[name][1:], False), ("longer", self.old[name] + bytes([4] * 5), True)):
            with self.subTest(case):
                for n in NAMES:
                    self.game.write("edited/%s.txt" % n, (new if n == name else self.old[n]).hex())
                got, out = self.game.run("build", "--build-dir", "build/m", "--mod", "--assets", "edited")
                self.assertEqual(got, 0, out)
                path = os.path.join(self.game.root, "build", "m", "shift-map.tsv")
                self.assertEqual(os.path.isfile(path), there, out)
        sm = ShiftMap(path)
        with open(os.path.join(self.game.root, "build", "m", "toy.sfc"), "rb") as f:
            rom = f.read()
        self.assertEqual(sm.off(a), a)
        for n, at, end in self.ranges[1:]:
            self.assertEqual(sm.off(at), at + 5)
            self.assertEqual(rom[at + 5], self.old[n][0])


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


class Columns(unittest.TestCase):
    """`Label+2` follows its byte, and `2+Label` is always two bytes behind the label."""

    def plan(self, new):
        lab = SimpleNamespace(name="Records", off=0x100)
        prog = mock.Mock(labels={0x100: lab}, label_by_name={"Records": lab}, ptr_field_offs=[], ptr_fields={})
        prog.anchor = lambda o: (0x100, o - 0x100)
        a = modbuild.ModAsset(prog, 0x100, 0x108, SimpleNamespace(codec="bytes", file=os.path.join(modbuild.ROOT, "x"), line=1), "x.bin", bytes(range(8)), new)
        a.align()
        plan = modbuild.ModPlan(prog)
        plan.changed[a.o, a.e] = a
        return plan

    def test_the_first_record_got_longer(self):
        plan = self.plan(bytes([0, 9, 9, 9]) + bytes(range(2, 8)))
        with mock.patch.object(modbuild, "snes", lambda o: "%06X" % o):
            self.assertEqual(plan.remap_expr("Records+5", 0), "Records+7")
            self.assertEqual(plan.remap_expr(".loword(5+Records)", 0), ".loword(5+Records)")
            self.assertEqual(plan.errors, [])
            plan.remap_expr("Records+1", 0)
        self.assertRegex(plan.errors[0], r"Records\+1 points into the edited part; .* write 1\+Records in operands.txt")


if __name__ == "__main__":
    unittest.main()

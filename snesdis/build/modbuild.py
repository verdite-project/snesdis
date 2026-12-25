"""Modified builds: `python tools/build.py --mod` (docs/database.md).

The default build accepts a codec's output only when it is byte-identical to the ROM range it
replaces. A modified build takes the asset tree as it is: an edited range may differ in content
and in size. Everything after a range that grew or shrank moves (the linker lays out each memory
area in order), and every reference that the database knows as symbolic follows it.

What this module adds to the normal build:

* `resolve()`: runs the codec build steps with <NAME>_MOD=1 and <NAME>_ASSETS=<asset tree>, accepts
  every built file, and records which ranges differ from the ROM (`ModAsset`).
* `ModPlan.plan()` (called by the generator once the layout is known): for each changed range
  works out where the bytes the database points at ended up in the new binary (the offset map),
  checks that size changes happen only where things may move (not in a `fixed` file, not inside
  a `unit`), and that the area has room for the growth (free space at the end of the area, then
  padding runs inside it, as the shifted build does).
* While generating: the changed range is written as `.incbin` of the new file with its labels and
  pointer fields at their new positions; references into a changed range (`Label+N`) are written
  with the new offset.
* `finish()`: the SNES header checksum, the report.

A change that cannot be built correctly is an error naming the range, the area and the numbers;
the build never writes a ROM it knows to be wrong.
"""
import os
import re
import subprocess
import shlex
import sys
from concurrent.futures import ThreadPoolExecutor

from snesdis.codec import registry as codecreg
from snesdis import profile as gameprofile
from snesdis.c816 import fa, canon, to_off
from snesdis.build import overlays
from snesdis.mapping import M
from snesdis.model import packed, views
from snesdis.source.gen import FREE, far_statement

COMPLEMENT = 0x1C           # checksum complement and checksum in the header ($00:FFDC, $00:FFDE)

P = gameprofile.current()
ROOT = P.root


class ModError(Exception):
    pass


def snes(off):
    return fa(canon(off))


# ---------------------------------------------------------------------------------------------
# codec outputs

def codec_env(assets_dir):
    env = dict(os.environ)
    env[P.var("MOD")] = "1"
    env[P.var("ASSETS")] = assets_dir
    return env


def default_env(assets_dir=None):
    """Environment of the codec steps of a normal build: never a modified one; the asset tree
    is assets/ unless build.py --assets names another."""
    env = dict(os.environ)
    env.pop(P.var("MOD"), None)
    env.pop(P.var("ASSETS"), None)
    if assets_dir:
        env[P.var("ASSETS")] = assets_dir
    return env


def run_steps(database, build_dir, env, timeout):
    """Run the `!build` steps of the codecs, as many at a time as [output] codec_steps says. -> [(codec, exit code, its lines) or
    (codec, None, why it could not run)] in the order of the manifests"""
    rel_build = os.path.relpath(build_dir, ROOT).replace("\\", "/")

    def run(step):
        codec, cmd = step[:2]
        cmdline = cmd.replace("{build}", rel_build).replace("{python}", sys.executable.replace("\\", "/"))
        try:
            r = subprocess.run(shlex.split(cmdline), cwd=ROOT, capture_output=True, text=True, timeout=timeout, env=env)
        except (OSError, subprocess.TimeoutExpired, ValueError) as e:
            return codec, None, str(e)
        return codec, r.returncode, (r.stderr or r.stdout).strip().splitlines()
    with ThreadPoolExecutor(P.codec_steps) as pool:
        return list(pool.map(run, database.asset_cmds))


def select_tree(build_dir, assets_dir, mod):
    """The codec outputs in <build>/assets are cached by some codecs (by modification time):
    when the asset tree or the kind of build changes, start from an empty output directory."""
    stamp = os.path.join(build_dir, "mod-assets.txt")
    key = ("mod " if mod else "") + os.path.normcase(os.path.abspath(assets_dir))
    try:
        with open(stamp, encoding="utf-8") as f:
            last = f.read().strip()
    except OSError:
        last = None
    if last != key:
        import shutil
        shutil.rmtree(os.path.join(build_dir, "assets"), ignore_errors=True)
        with open(stamp, "w", encoding="utf-8", newline="\n") as f:
            f.write(key + "\n")


def resolve(prog, build_dir, assets_dir, quiet, packed=None):
    """Run the codec build steps on `assets_dir` and take every built file as it is.
    -> (asset_files {(off, end): include path}, ModPlan)."""
    select_tree(build_dir, assets_dir, True)
    errors = []
    for codec, code, said in run_steps(prog.db, build_dir, codec_env(assets_dir), 900):
        if code is None:
            errors.append("codec %s: build step could not run: %s" % (codec, said))
        elif code != 0:
            errors.append("codec %s: build step failed (exit %d):\n        %s" % (codec, code, "\n        ".join(said[-8:])))
    if errors:
        raise ModError("\n".join(errors))
    img = prog.img
    out = {}
    plan = ModPlan(prog)
    reg = codecreg.current()
    slots = {o for v in overlays.of(prog) for o in v.places}
    for (o, e, a) in prog.assets:
        if "{build}" in a.path:
            inc = a.path.replace("\\", "/").replace("{build}/", "")
            full = os.path.join(build_dir, inc)
        else:
            inc = a.path.replace("\\", "/")
            full = os.path.join(ROOT, inc)
        try:
            with open(full, "rb") as f:
                data = f.read()
        except OSError:
            raise ModError("%s:%d: %s was not built (range %s-%s)" % (
                os.path.relpath(a.file, ROOT), a.line, a.path, snes(o), snes(e)))
        old = bytes(img[o:e])
        if o in slots:
            # the slot of a program that runs from RAM is filled by build.py from the assembled program. It is as long as the
            # file the codec made; after a first pass in which the program did not fit, as long as the packed program
            out[(o, e)] = inc
            blob = (packed or {}).get(o)
            if blob is not None and len(blob) != len(data):
                data = bytes(blob)
                with open(full, "wb") as f:
                    f.write(data)
            if len(data) != e - o:
                plan.add(ModAsset(prog, o, e, a, inc, old, data))
            continue
        fill = reg.padding(a.codec)
        pad = max(0, e - o - len(data)) if fill is not None else 0
        if pad:
            data = data + bytes([fill]) * pad
            with open(full, "wb") as f:
                f.write(data)
        out[(o, e)] = inc
        if data != old:
            plan.add(ModAsset(prog, o, e, a, inc, old, data))
            plan.changed[(o, e)].pad = pad
    plan.codec_label_corr(assets_dir)
    plan.ask_codecs(assets_dir)
    return out, plan


# ---------------------------------------------------------------------------------------------
# one changed range

def packed_end(size, address, form):
    """The value of a pointer to this address."""
    return address & 0xFFFF if size == 2 else address if form is None else packed.value(address, form)


class ModAsset:
    def __init__(self, prog, o, e, man, inc, old, new):
        self.p = prog
        self.o, self.e = o, e
        self.man = man
        self.inc = inc
        self.old, self.new = old, new
        self.delta = len(new) - len(old)
        self.pad = 0                # bytes at the end that only fill the range up (Codecs.padding)
        lab = prog.labels.get(o)
        self.name = lab.name if lab is not None else "data_%06X" % canon(o)
        self.window = None          # (start, old end, new end) of the part that differs
        self.corr = {}              # old offset -> new offset, from the codec's own pointers
        self.corr_bad = set()       # offsets for which those pointers disagree
        self.fields = []            # [(new pos, field off, kind, text or None)]
        self.told = None            # what the codec says about the pointers of the new bytes (Codecs.edited_fields)
        self.raw_edited = []        # pointer fields whose value the edit changed (written raw)

    def where(self):
        return "%s (%s-%s, %s:%d)" % (self.name, snes(self.o), snes(self.e),
                                      os.path.relpath(self.man.file, ROOT).replace("\\", "/"), self.man.line)

    # the offset map --------------------------------------------------------------------------
    def align(self):
        """Common prefix and suffix of the old and new bytes, ignoring the bytes of the range's
        pointer fields (their values change when what they point at moves)."""
        p = self.p
        old, new = self.old, self.new
        lo, ln = len(old), len(new)
        mask = bytearray(lo)
        for x in self._field_offs():
            size = p.ptr_fields[x][0]
            for i in range(x - self.o, min(lo, x - self.o + size)):
                mask[i] = 1
        n = min(lo, ln)
        i = 0
        while i < n and (old[i] == new[i] or mask[i]):
            i += 1
        pre = i
        k = 0
        while k < n - pre and (old[lo - 1 - k] == new[ln - 1 - k] or mask[lo - 1 - k]):
            k += 1
        self.window = (pre, lo - k, ln - k)
        if lo == ln and pre == lo:
            self.window = (lo, lo, ln)

    def pos(self, x):
        """New position of the byte at old offset x (relative), or None inside the edited part."""
        a, b, _nb = self.window
        if x < a:
            return x
        if x >= b:
            return x + self.delta
        if self.delta == 0 and not self.relaid():
            return x        # same size and nothing points elsewhere than before: edited in place
        return None

    def relaid(self):
        """True when the range's own pointers show that its contents moved inside it."""
        return any(k != v for k, v in self.corr.items())

    def ref(self, x):
        """New offset of an old target offset x (relative): the range's own pointers first."""
        if x == len(self.old):
            return len(self.new)
        if x in self.corr:
            return self.corr[x]
        if x == 0 and self.man.codec in codecreg.current().whole:
            return 0        # one picture or stream: its start is the start, whatever its first bytes are
        return self.pos(x)

    def _field_offs(self):
        import bisect
        fo = self.p.ptr_field_offs
        return fo[bisect.bisect_left(fo, self.o):bisect.bisect_left(fo, self.e)]

    def export(self, o):
        """A pointer of the edited range names the label at o: another file may be the first to do so."""
        lab = self.p.labels.get(o)
        if lab is not None and not lab.cheap and self.p.region_of(o) is not self.p.region_of(self.o):
            lab.exported = True

    def plan_fields(self, plan, errors, warns):
        """Positions of the pointer fields in the new bytes, and what each becomes.

        A pointer that the codec wrote into its own ranges (this one or another range of the same
        manifest) holds an address in the new layout of those ranges: it becomes `Label+N` of the
        range it points into, with N taken from the value. A pointer to anything else holds an
        address in the original layout: it becomes a reference to that original target, which
        follows the link like every other reference."""
        p = self.p
        self.align()
        if self.told is not None:
            self.told_fields(plan, errors)
            return
        if self.delta > 0 and self._field_offs():
            warns.append("%s: %d byte(s) longer, and the codec %s does not say where pointers are in its edited bytes (Codecs.edited_fields): "
                         "a pointer that is new there is written as a number" % (self.where(), self.delta, self.man.codec))
        for x in self._field_offs():
            size, t, a24 = p.ptr_fields[x]
            rel = x - self.o
            np_ = self.pos(rel)
            np2 = self.pos(rel + size - 1)
            own = plan.same_codec(self, t)
            length = p.field_ends.get(x)
            if np_ is None or np2 is None or np2 != np_ + size - 1:
                errors.append("%s: the pointer field at %s (to %s) lies in the edited part; its new "
                              "position is unknown (the codec %s can say it: Codecs.edited_fields; or edit on one side of the "
                              "pointer only)" % (self.where(), snes(x), snes(t), self.man.codec))
                continue
            oldv = self.old[rel:rel + size]
            newv = self.new[np_:np_ + size]
            v = int.from_bytes(newv, "little")
            # the address the codec meant, read the way the original value is read
            a24n = v if size == 3 else ((a24 & 0xFF0000) | v)
            if x in p.packed:
                a24n = packed.address(v, p.packed[x])
            tn = None if a24n is None else to_off(a24n)
            if tn is None and size == 3 and P.bank_without_base and x not in p.packed:
                tn = to_off(M.with_base(a24n))
            if newv == oldv and own is None:
                self.fields.append((np_, x, "ext", None))
                continue
            if length is not None:              # the end of another thing: of a range of this codec in its new length
                n = plan.new_length(t) if own is not None else None
                if newv == oldv and n is None or n is not None and packed_end(size, a24 + n, p.packed.get(x)) == v:
                    self.export(t)
                    self.fields.append((np_, x, "ext", None) if n is None else (np_, x, "tgt", (t, n, a24 + n)))
                    continue
            if tn is None or tn >= p.n or p.region_of(tn) is None or (size == 2 and v == 0xFFFF):
                self.fields.append((np_, x, "raw", newv))
                if newv != oldv and x in p.packed:
                    errors.append("%s: the edited pointer at %s, $%06X, names nothing in the ROM with %s" % (
                        self.where(), snes(x), v, packed.describe(p.packed[x])))
                elif newv != oldv:
                    self.raw_edited.append(x)
                continue
            b = plan.new_range(self, tn, t, newv != oldv)
            if b is None and newv != oldv:
                # a codec that changed a pointer into another codec's changed range got the new
                # address from that codec (the tables codec asks the anim codec for its labels)
                b = plan.changed_new_layout(self, tn, t)
            if b is not None:
                bo, blen = b
                nrel = tn - bo
                if 0 <= nrel <= blen:
                    self.export(bo)
                    self.fields.append((np_, x, "tgt", (bo, nrel, a24n)))
                    self.note_move(plan, bo, t, nrel)
                    continue
            self.export(p.anchor(tn)[0])
            self.fields.append((np_, x, "sym", (tn, a24n)))
        self.fields.sort()
        for x in self.raw_edited:
            warns.append("%s: the pointer at %s was edited to a value that is not a ROM address; it is "
                         "written as built" % (self.where(), snes(x)))


    @staticmethod
    def note_move(plan, start, t, n):
        """A pointer that named image offset t now names byte n of the range at start: so that byte went there."""
        tb = plan.changed_at(start)
        if tb is not None and tb.o <= t < tb.e:
            if tb.corr.get(t - tb.o, n) != n:
                tb.corr_bad.add(t - tb.o)
            tb.corr[t - tb.o] = n

    def told_fields(self, plan, errors):
        """The fields as the codec gives them. Kind "told": (size, packed.Form or None, address the new bytes
        name, (start, offset in the new bytes) or None for a place of the original)."""
        p = self.p
        taken = {}
        a, b, _nb = self.window
        kept = {self.pos(x - self.o): p.ptr_fields[x][1] for x in self._field_offs() if (x - self.o < a or x - self.o >= b) and x not in p.field_ends}
        for (at, target, *form) in sorted(self.told, key=lambda f: f[0]):
            form = form[0] if form else "ptr16"
            what = "%s: the codec %s names a pointer (%s) at +$%X" % (self.where(), self.man.codec, form, at)
            try:
                size, base = packed.read(form)
            except ValueError:
                errors.append("%s: unknown form (want %s)" % (what, packed.WANT))
                continue
            if not 0 <= at <= len(self.new) - size or any(i in taken for i in range(at, at + size)):
                errors.append("%s, which is outside its %d bytes or inside another pointer" % (what, len(self.new)))
                continue
            taken.update((i, at) for i in range(at, at + size))
            place = None
            if isinstance(target, tuple):
                so, n = to_off(target[0]), target[1]
                length = plan.new_length(so)
                if length is None or not 0 <= n <= length:
                    errors.append("%s to %s+$%X, but %s" % (what, fa(target[0]), n, "no codec range starts there" if length is None else
                                                             "that range has only %d bytes" % length))
                    continue
                place, address = (so, n), target[0] + n
            else:
                address = target
                if to_off(target) is None or to_off(target) >= p.n or p.region_of(to_off(target)) is None:
                    errors.append("%s to %s, which is not in the ROM" % (what, fa(target)))
                    continue
            v = int.from_bytes(self.new[at:at + size], "little")
            if size == 2:
                named, ok = address, v == address & 0xFFFF
            else:
                named = v if base is None else packed.address(v, base)
                o = None if named is None else to_off(named)
                if o is None and base is None and P.bank_without_base:
                    o = to_off(M.with_base(v))
                ok = o is not None and o == to_off(address)
                if not ok and base is not None and not any(
                        to_off(b << 16 | address & 0xFFFF) == to_off(address) and packed.value(b << 16 | address & 0xFFFF, base) is not None for b in range(256)):
                    named, ok = address, True               # no value in the layout of the original: the link may find one
            if not ok:
                errors.append("%s to %s, but the bytes there hold $%0*X" % (what, fa(address), 2 * size, v))
                continue
            self.export(place[0] if place else p.anchor(to_off(target))[0])
            if place and at in kept:
                self.note_move(plan, place[0], kept[at], place[1])
            self.fields.append((at, None, "told", (size, base, named, place)))
        for x in self._field_offs():
            size = p.ptr_fields[x][0]
            n = self.pos(x - self.o)
            if n is not None and n not in taken and self.new[n:n + size] == self.old[x - self.o:x - self.o + size]:
                errors.append("%s: the codec %s leaves out the pointer at %s, whose bytes did not change (now at +$%X)" % (
                    self.where(), self.man.codec, snes(x), n))


# ---------------------------------------------------------------------------------------------
# the plan for the whole build

class ModPlan:
    def __init__(self, prog):
        self.p = prog
        self.changed = {}           # (off, end) -> ModAsset
        self.errors = []
        self.warns = []
        self.unsure = {}            # changed range -> [(what a pointer of it holds, start of the range taken, of the one not taken)]
        self.undecided = []         # [(changed range, what a pointer holds, starts of the two ranges)]
        self.area_growth = {}       # area name -> bytes
        self.area_room = {}         # area name -> (trailing free, padding taken)
        self.freed = {}             # area name -> [(name of a range that got shorter, bytes of its padding given up)]
        self._starts = []

    def add(self, a):
        self.changed[(a.o, a.e)] = a

    def told_forms(self):
        """The forms of the pointers that the codecs tell of: an edit may bring in one that the original does not have."""
        return {val[1] for a in self.changed.values() for (_at, _x, kind, val) in a.fields if kind == "told" and val[1] is not None}

    def codec_label_corr(self, assets_dir):
        """Where the labels of a codec's text went in the edited tree: the codec assembles its texts
        from `assets_dir` and from the ROM (codecreg.Codecs.text_labels, which also gives the labels of
        db/assets/labels/), and every text label found in both gives old offset -> new offset in the
        changed range that holds it. This places the interior labels (and references to them) of an
        edited layout, also inside the edited part."""
        reg = codecreg.current()
        rom = P.read_rom() if self.changed else None
        for c in sorted(set(a.man.codec for a in self.changed.values())):
            old = reg.text_labels(c, rom)
            new = reg.text_labels(c, rom, assets_dir) if old else {}
            for src, oa in old.items():
                o, na = to_off(oa), new.get(src)
                a = self.containing(o) if o is not None else None
                if a is None or a.man.codec != c or na is None or to_off(na) is None:
                    continue
                rel = to_off(na) - a.o
                if 0 <= rel <= len(a.new):
                    a.corr[o - a.o] = rel

    def ask_codecs(self, assets_dir):
        """What the codecs say about the pointers of the changed ranges."""
        reg = codecreg.current()
        for a in self.changed.values():
            a.told = reg.edited_fields(a.man.codec, canon(a.o), a.new, assets_dir)

    def new_length(self, o):
        """Bytes of the codec range that starts at image offset o, in this build; or None."""
        for (s, e, _man) in self.p.assets:
            if s == o:
                return len(self.changed[(s, e)].new) if (s, e) in self.changed else e - s
        return None

    def new_range(self, a, off, old, edited):
        """The codec range of `a`'s manifest that a pointer of `a` names -> (start, length), or None. off: what the pointer
        holds, an address in the codec's new layout, where every range has its old start and changed ranges their new
        length; so behind the old end of a range that grew it can also be in the next one. Then the range the pointer went
        to before (image offset old) decides; without that it is an error. A place in the codec's own ranges goes before one
        in the new part of another codec's range, unless the pointer went there before."""
        found = self.same_codec(a, off, new_layout=True)
        over = [(c.o, len(c.new)) for c in self.changed.values() if c.e <= off <= c.o + len(c.new) and c.delta > 0]
        if not over or not edited:
            return found
        for o, n in over:
            if o <= old < self.changed_at(o).e or old == self.changed_at(o).e and off == o + n:
                if found and found[0] != o:
                    self.unsure.setdefault(a, []).append((off, o, found[0]))
                return o, n
        over = [o for o, _n in over if self.changed_at(o).man.file == a.man.file]
        if found and over and found[0] not in over and not found[0] <= old < found[0] + found[1]:
            self.undecided.append((a, off, over[-1], found[0]))
        return found

    def same_codec(self, a, off, new_layout=False):
        """The codec range of `a`'s manifest that holds image offset `off` -> (start, length), or
        None. With new_layout, changed ranges have their new length; the last one that starts before `off` counts
        (new_range)."""
        import bisect
        if not hasattr(self, "_asset_starts"):
            self._assets = sorted(self.p.assets, key=lambda t: t[0])
            self._asset_starts = [t[0] for t in self._assets]
        i = bisect.bisect_right(self._asset_starts, off) - 1
        if i < 0:
            return None
        o, e, man = self._assets[i]
        if man.file != a.man.file:
            return None
        c = self.changed.get((o, e))
        ln = len(c.new) if (c is not None and new_layout) else e - o
        if o <= off < o + ln or (new_layout and off == o + ln):
            return (o, ln)
        return None

    def changed_new_layout(self, a, off, old):
        """The changed range of another codec that an edited pointer of `a` names -> (start, new length), or None. off: what
        the pointer holds. Behind the old end of a range that grew, the same number is also the original address of
        what follows, so the place the pointer went to before (image offset old) decides, as in new_range."""
        def thing(o):
            for (s, e, _man) in self.p.assets:
                if s <= o < e:
                    return s
            return self.p.anchor(o)[0]
        lst = [c for c in self.changed.values() if c.o <= off <= c.o + len(c.new)]
        over = [c for c in lst if c.e <= off and c.delta > 0]
        for c in over:
            if c.o <= old < c.e or old == c.e and off == c.o + len(c.new):
                return c.o, len(c.new)
        rest = [c for c in lst if c not in over]
        if over and thing(old) != thing(off):
            self.undecided.append((a, off, over[-1].o, thing(off)))
        inside = [c for c in rest if off < c.e] or rest
        return (inside[0].o, len(inside[0].new)) if inside else None

    def changed_at(self, off):
        for (o, e), a in self.changed.items():
            if o == off:
                return a
        return None

    def containing(self, off):
        for (o, e), a in self.changed.items():
            if o <= off < e:
                return a
        return None

    # called by gen.Generator._prepare after plan_layout ---------------------------------------
    def plan(self, g):
        p = self.p
        self._give_up_padding(g)
        # two passes: the first collects the codec's own pointers (which say whether a range was
        # laid out anew), the second places the fields with that knowledge
        for a in self.changed.values():
            a.plan_fields(self, [], [])
        self.unsure, self.undecided = {}, []
        for a in self.changed.values():
            a.fields, a.raw_edited = [], []
            a.plan_fields(self, self.errors, self.warns)
        name = lambda o: p.labels[o].name if o in p.labels else snes(o)
        for a, off, one, two in self.undecided:
            self.errors.append("%s: an edited pointer holds %s, which is a place in %s, now longer, and one in %s: the build cannot tell which is "
                               "meant (Codecs.edited_fields can say it)" % (a.where(), snes(off), name(one), name(two)))
        for a, lst in self.unsure.items():
            off, one, two = lst[0]
            self.warns.append("%s: %d edited pointer(s), the first holding %s, could go to %s, now longer, or to %s; taken for %s, where they "
                              "went before (Codecs.edited_fields can say it)" % (a.where(), len(lst), snes(off), name(one), name(two), name(one)))
        for a in self.changed.values():
            for k in a.corr_bad:
                a.corr.pop(k, None)
        for a in self.changed.values():
            # labels inside a changed range must have a known new position
            import bisect
            lo = g.lab_offs
            for L in lo[bisect.bisect_right(lo, a.o):bisect.bisect_left(lo, a.e)]:
                if a.ref(L - a.o) is None:
                    self.errors.append("%s: label %s at %s lies in the edited part; its new position "
                                       "is unknown" % (a.where(), p.labels[L].name, snes(L)))
        self._check_room(g)
        # every reference into a changed range follows the offset map
        orig = self.ref_text = p.ref_text
        plan = self

        def ref_text(target, site):
            rt = orig(target, site)
            if rt is None or not plan.changed:
                return rt
            o_lab, d = p.anchor(target)
            a = plan.containing(o_lab)
            if a is None:
                return rt
            if plan.same_codec(a, site) is not None:
                return rt           # a pointer the codec wrote: already in its new layout
            n = plan.remap(a, o_lab, d, "reference from %s" % snes(site))
            if n is None:
                return rt
            lab = p.labels[o_lab]
            return (lab.text if n == 0 else "%s+%d" % (lab.text, n)), rt[1]
        p.ref_text = ref_text

        def end_length(start, length):
            a = plan.changed_at(start)
            return len(a.new) if a is not None and len(a.old) == length else length
        p.end_length = end_length

    def place(self, a, o_lab, d):
        """Where a changed range has its label at image offset o_lab, and what is d bytes behind it: -> new offsets, or None."""
        r0 = o_lab - a.o
        n0 = a.ref(r0) if r0 else 0
        n1 = a.ref(r0 + d)
        if n1 is None and n0 is not None and d > 0 and \
                a.old[r0:r0 + d + 1] == a.new[n0:n0 + d + 1]:
            # inside the edited part, but the label was placed (an interior codec label) and the
            # bytes from it up to the target are unchanged: the target moved with its label
            # (`ldy #.loword(Menu_WidgetLists_75D1+1)` after an edit earlier in Menu_Layouts)
            n1 = n0 + d
        return n0, n1

    def new_offset(self, a, o):
        """Where a reference from outside to the byte at image offset o of a changed range goes: its new offset there, or None."""
        o_lab, d = self.p.anchor(o)
        return 0 if o == a.o else a.ref(o - a.o) if o_lab < a.o else self.place(a, o_lab, d)[1]

    def remap(self, a, o_lab, d, what):
        n0, n1 = self.place(a, o_lab, d)
        if n0 is None or n1 is None:
            name = self.p.labels[o_lab].name
            self.errors.append("%s: %s to %s+%d points into the edited part; its new position is unknown%s" % (
                a.where(), what, name, d, " (for a column of records write %d+%s in operands.txt: always %d behind the label)" % (d, name, d) if d else ""))
            return None
        return n1 - n0

    TOKEN = re.compile(r"(?<![\w.:@$])([A-Za-z_]\w*)(?:\+(\$[0-9A-Fa-f]+|0x[0-9A-Fa-f]+|\d+))?(?![\w:(])")

    def remap_expr(self, text, site):
        """An operand expression `Label+N` whose label is in a changed range: the new N."""
        if not self.changed:
            return text
        p = self.p

        def sub(m):
            lab = p.label_by_name.get(m.group(1))
            if lab is None:
                return m.group(0)
            o_lab = lab.off
            a = self.containing(o_lab)
            if a is None:
                return m.group(0)
            ds = m.group(2)
            d = 0 if ds is None else int(ds[1:], 16) if ds.startswith("$") else int(ds, 0)
            n = self.remap(a, o_lab, d, "operand at %s" % snes(site))
            if n is None:
                return m.group(0)
            return m.group(1) if n == 0 else "%s+%d" % (m.group(1), n)
        return self.TOKEN.sub(sub, text)

    # room --------------------------------------------------------------------------------------
    def _give_up_padding(self, g):
        """A shorter file is filled up to the size of its range, so nothing behind it moves. When something else in the
        area got longer than the free end holds, that padding is room: as much of it as is needed is left out."""
        units = [(uo, uo + ue - us) for (us, ue, _f, _l) in self.p.db.units for uo in (to_off(us),) if uo is not None]
        for area in g.areas:
            files = [r for r in area[5] if not getattr(r, "fixed", False)]
            lst = [a for a in self.changed.values() if any(r.off <= a.o < r.offend for r in files)]
            lack = sum(a.delta for a in lst) - g.end_room(area)
            for a in sorted(lst, key=lambda a: (-a.pad, a.o)):
                if lack <= 0:
                    break
                if any(uo < a.e and a.o < ue and a.e != ue for (uo, ue) in units):
                    continue                                # inside a unit nothing moves
                k = min(a.pad, lack, len(a.new) - max(a.corr.values(), default=0))
                if k > 0:
                    a.new = a.new[:-k]
                    a.delta -= k
                    lack -= k
                    self.freed.setdefault(area[0], []).append((a.name, k))

    def _check_room(self, g):
        p = self.p
        area_of = {}
        for area in g.areas:
            for r in area[5]:
                area_of[r.off] = area
        growth = {}
        first = {}
        for a in sorted(self.changed.values(), key=lambda a: a.o):
            if a.delta == 0:
                continue
            reg = p.region_of(a.o)
            area = area_of[reg.off]
            if getattr(reg, "fixed", False):
                self.errors.append(
                    "%s: size change of %+d bytes in area %s, but the file %s is `fixed` in db/modules.txt "
                    "(its contents are addressed by computed offsets, see the comment there): an edit "
                    "here must keep the range at %d bytes" % (a.where(), a.delta, area[0], reg.path, len(a.old)))
                continue
            bad = False
            for (us, ue, uf, ul) in p.db.units:
                uo = to_off(us)
                # (the last thing in a unit may change its size: nothing in the unit comes behind it)
                if uo is not None and uo < a.e and a.o < uo + (ue - us) and a.e != uo + (ue - us):
                    self.errors.append("%s: size change of %+d bytes inside the unit %s-%s (%s:%d), which is "
                                       "addressed by computed offsets and moves only as one piece" % (
                                           a.where(), a.delta, fa(us), fa(ue), os.path.relpath(uf, ROOT), ul))
                    bad = True
            if bad:
                continue
            growth[area[0]] = growth.get(area[0], 0) + a.delta
            first.setdefault(area[0], a)
        for area in g.areas:
            name = area[0]
            if name not in growth:
                continue
            need = growth[name]
            trailing = g.end_room(area)
            taken = 0
            if need > trailing:
                # padding runs inside the area, the ones after the first changed range first
                fills = padding_runs(g, area, first[name].o)
                for (_after, _neg, fo, fe) in fills:
                    if trailing + taken >= need:
                        break
                    k = min(fe - fo - 1, need - trailing - taken)
                    if k > 0:
                        g.shrink[fo] = k
                        taken += k
            self.area_growth[name] = need
            self.area_room[name] = (trailing, taken)
            if need > trailing + taken:
                items = ", ".join("%s %+d" % (a.name, a.delta) for a in self.changed.values()
                                  if a.delta and area_of[p.region_of(a.o).off][0] == name)
                self.errors.append(
                    "area %s has no room: the changed ranges (%s) need %d more byte(s); free: %d at the end of "
                    "the area + %d in padding runs = %d" % (name, items, need, trailing, taken, trailing + taken))
            self.warns += g.area_notes(area, need > trailing)

    # emission ----------------------------------------------------------------------------------
    @staticmethod
    def marker_name(off):
        return "__mod_%06X" % canon(off)

    def marker(self, off):
        """An exported symbol at the start of every codec range: the label file says where each
        range ended up."""
        n = self.marker_name(off)
        return "    .export %s\n%s = *" % (n, n)

    def emit_asset(self, g, s, e, inc, out, state):
        a = self.changed[(s, e)]
        p = self.p
        import bisect
        events = {}
        lo = g.lab_offs
        for L in lo[bisect.bisect_right(lo, s):bisect.bisect_left(lo, e)]:
            n = a.ref(L - s)
            if n is not None:
                events.setdefault(n, [[], None])[0].append(L)
        for (np_, x, kind, val) in a.fields:
            events.setdefault(np_, [[], None])[1] = (x, kind, val)
        g._data_label(s, out, state)
        cur = 0
        ln = len(a.new)
        for pos in sorted(events):
            labs, fld = events[pos]
            if pos > cur:
                out.append((None, '    .incbin "%s", $%X, $%X' % (inc, cur, pos - cur)))
                cur = pos
            for L in labs:
                g._data_label(L, out, state)
            if fld is None:
                continue
            x, kind, val = fld
            size = val[0] if kind == "told" else p.ptr_fields[x][0]
            text = None
            if kind == "told":
                text = self.told_text(a, pos, val)
                out.append((None, text))
                cur = pos + size
                continue
            if kind == "ext":
                g._ptr_field(x, out)
                cur = pos + size
                continue
            if kind == "tgt":
                bo, nrel, a24n = val
                lab = p.labels.get(bo)
                if lab is not None:
                    E = lab.text if nrel == 0 else "%s+%d" % (lab.text, nrel)
                    if size == 2:
                        text = "    .addr .loword(%s)" % E
                    else:
                        text = far_statement(p.packed.get(x), E, p.value(bo) + nrel, a24n, int.from_bytes(a.new[pos:pos + size], "little"))
            elif kind == "sym":
                tn, a24n = val
                rt = p.ref_text(tn, x)
                if rt is not None:
                    E, V = rt
                    if size == 2 and views.word(E, V, a24n & 0xFFFF) is not None:
                        text = "    .addr " + views.word(E, V, a24n & 0xFFFF)
                    elif size == 3:
                        text = far_statement(p.packed.get(x), E, V, a24n, int.from_bytes(a.new[pos:pos + size], "little"))
            if text is None:
                raw = a.new[pos:pos + size]
                if kind != "raw":
                    (self.errors if x in p.packed else self.warns).append("%s: the pointer at %s (new value $%s) has no label to refer to; "
                                      "written as built" % (a.where(), snes(x), raw[::-1].hex().upper()))
                text = "    .byte " + ", ".join("$%02X" % b for b in raw)
            out.append((x, text))
            cur = pos + size
        if cur < ln:
            out.append((None, '    .incbin "%s", $%X, $%X' % (inc, cur, ln - cur)))
        g.stats["asset_bytes"] += ln


    def told_text(self, a, pos, val):
        """The source line of a pointer the codec told: a label, or an error."""
        p = self.p
        size, base, named, place = val
        text = None
        if place:
            lab, n = p.labels.get(place[0]), place[1]
            V = None if lab is None else p.value(place[0]) + n
        else:
            t = to_off(named) if to_off(named) is not None else to_off(M.with_base(named))
            o_lab, n = p.anchor(t)
            rt = self.ref_text(t, a.o)
            lab, V = (None, None) if rt is None else (p.labels[o_lab], rt[1])
            to = self.containing(o_lab)
            if lab is not None and to is not None:
                n = self.remap(to, o_lab, n, "the pointer at +$%X of %s" % (pos, a.name)) or 0
        if lab is not None:
            E = lab.text if n == 0 else "%s+%d" % (lab.text, n)
            text = "    .addr .loword(%s)" % E if size == 2 else far_statement(base, E, V, named, int.from_bytes(a.new[pos:pos + size], "little"))
        if text is None:
            self.errors.append("%s: the pointer at +$%X goes to %s, where the source has no label: give that place a line in labels.txt" % (
                a.where(), pos, fa(named)))
            text = "    .res %d" % size
        return text


def padding_runs(g, area, first):
    """The fill runs of an area that a size change may take bytes from, in the order they are
    taken: [(0 if after `first` else 1, -length, start, end)]. Not in a `fixed` file, not in a
    unit (it moves only as one piece), and only padding: a run that ends its file or is followed
    by code, typed or codec data (the runs the shifted build uses). Each run keeps one byte."""
    p = g.p
    fills = []
    for r in area[5]:
        if getattr(r, "fixed", False):
            continue
        stop = g.stop.get(r.off, r.offend)
        for (fo, fe) in g._fill_runs(r):
            if g._in_unit(fo, fe):
                continue
            if g.padding_run(fo, fe, stop) in FREE:
                fills.append((0 if fo >= first else 1, -(fe - fo), fo, fe))
    return sorted(fills)


def room(g):
    """Room for growth of every memory area of the normal layout, as _check_room counts it:
    -> [(area name, bytes free at the end of the area, bytes it may take from padding runs, all
    files fixed)]."""
    out = []
    for area in g.areas:
        last = area[5][-1]
        trailing = last.offend - g.stop.get(last.off, last.offend)
        pad = sum(fe - fo - 1 for (_a, _n, fo, fe) in padding_runs(g, area, area[5][0].off))
        out.append((area[0], trailing, pad, all(getattr(r, "fixed", False) for r in area[5])))
    return out


def main(argv=None):
    """python tools/modbuild.py --room: print the room for growth of every memory area."""
    import argparse
    ap = argparse.ArgumentParser(description=main.__doc__)
    ap.add_argument("--room", action="store_true", required=True,
                    help="bytes free at the end of each area + bytes usable in its padding runs")
    ap.parse_args(argv)
    from snesdis import db as dbmod
    from snesdis.trace import run as tracemod
    from snesdis.model import analysis
    from snesdis.source import gen
    database = dbmod.DB()
    prog = analysis.Program(tracemod.load_image(database), database)
    g = gen.Generator(prog)
    g._prepare()
    print("%-12s %8s %8s  %s" % ("area", "at end", "padding", ""))
    for (name, trailing, pad, fixed) in room(g):
        if trailing or pad:
            print("%-12s %8d %8d  %s" % (name, trailing, pad, "fixed: no size change allowed" if fixed else ""))
    print("every other area: 0 + 0")


# ---------------------------------------------------------------------------------------------
# after the link

def fix_size(rom, mapping):
    """The ROM size byte of the header ($00:FFD7: the power of two in KB that holds the ROM)."""
    rom[mapping.header + 0x17] = (len(rom) - 1).bit_length() - 10


def fix_checksum(rom, mapping=None):
    """Recompute the internal checksum in the header ($00:FFDC complement, $00:FFDE sum) in place:
    the 16-bit sum of the image as the cartridge shows it (mapping.Mapping.checksum: the last part of
    a size that is not a power of two counts as often as it repeats), computed with the two words set
    to $FFFF / $0000 (which add $1FE, as any complement/checksum pair does). `mapping`: that of the
    output when it is not the game's own (an expanded ROM). -> (old, new) sums."""
    m = mapping or M
    at = m.header + COMPLEMENT
    old = rom[at + 2] | rom[at + 3] << 8
    rom[at:at + 4] = b"\xFF\xFF\x00\x00"
    total = m.checksum(rom)
    rom[at:at + 2] = (total ^ 0xFFFF).to_bytes(2, "little")
    rom[at + 2:at + 4] = total.to_bytes(2, "little")
    return old, total


def read_labels(path):
    """ld65 VICE label file -> {name: address}."""
    out = {}
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for ln in f:
                t = ln.split()
                if len(t) >= 3 and t[0] == "al":
                    out[t[2].lstrip(".")] = int(t[1], 16)
    except OSError:
        pass
    return out


def read_segments(path):
    """ld65 map file -> {segment name: size}."""
    out = {}
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            text = f.read()
    except OSError:
        return out
    m = re.search(r"Segment list:\s*\n-+\n.*?\n-+\n(.*?)(?:\n\s*\n|\Z)", text, re.S)
    if not m:
        return out
    for ln in m.group(1).splitlines():
        t = ln.split()
        if len(t) >= 4:
            try:
                out[t[0]] = int(t[3], 16)
            except ValueError:
                pass
    return out


def report(plan, g, build_dir, built):
    """Lines of the --mod report, and errors found after the link."""
    p = plan.p
    lines = []
    errors = []

    def out_addr(a):                        # the canonical address in the output ROM
        o = g.out.rom_off(a)
        return fa(g.out.canon(o) if o is not None else a)
    labels = read_labels(os.path.join(build_dir, P.output("labels")))
    segs = read_segments(os.path.join(build_dir, P.output("map")))
    errors += ["align: %s" % e for e in g.align_check(labels)]
    pads = getattr(g, "align_pads", {})
    if p.db.aligns:
        fixes = ["%d byte(s) of padding before %s" % (k, snes(o)) for o, k in sorted(pads.items())] + [
            "%d fill byte(s) left out at %s" % (k, snes(o)) for o, k in sorted(getattr(g, "align_shrinks", {}).items())]
        lines.append("alignment (align lines in db/seeds.txt): %d rule(s), %d fix(es)%s" % (
            len(p.db.aligns), len(fixes), (": " + ", ".join(fixes)) if fixes else ""))
    ch = sorted(plan.changed.values(), key=lambda a: a.o)
    lines.append("changed ranges: %d" % len(ch))
    for a in ch:
        new_at = labels.get(ModPlan.marker_name(a.o))
        at = ("now at %s" % out_addr(new_at)) if new_at is not None else "address unknown"
        moved = new_at is not None and new_at != p.value(a.o)
        sz = "%d -> %d bytes (%+d)" % (len(a.old), len(a.new), a.delta) if a.delta else "%d bytes, same size" % len(a.old)
        ndiff = sum(1 for i in range(min(len(a.old), len(a.new))) if a.old[i] != a.new[i]) if not a.delta else None
        extra = []
        if ndiff is not None:
            extra.append("%d byte(s) differ" % ndiff)
        else:
            w = a.window
            extra.append("edited part %s-%s -> %d bytes" % (snes(a.o + w[0]), snes(a.o + w[1]), w[2] - w[0]))
        lines.append("  %-28s %s-%s  %s, %s%s; %s" % (
            a.name, snes(a.o), snes(a.e), sz, at, " (moved)" if moved else "", "; ".join(extra)))
    # areas
    used = {}
    for (name, start, size, image, fill, regs) in g.areas:
        used[name] = segs.get(name, 0) + segs.get(name + "_ROT", 0) + segs.get(name + "_ROT2", 0)
    touched = set(plan.area_growth)
    for a in ch:
        for area in g.areas:
            if any(r.off <= a.o < r.offend for r in area[5]):
                touched.add(area[0])
    if touched:
        lines.append("areas with changes (bytes free at the end of the area, before -> after):")
    for (name, start, size, image, fill, regs) in g.areas:
        if name not in touched:
            continue
        before = g.end_room((name, start, size, image, fill, regs))
        after = size - used[name] if name in segs else None
        tr, taken = plan.area_room.get(name, (before, 0))
        note = (", %d taken from padding runs" % taken) if taken else ""
        if name in plan.freed:
            note += ", from ranges that got shorter: %s" % ", ".join("%s %d" % x for x in plan.freed[name])
        lines.append("  %-10s %s: %d -> %s%s" % (name, "fixed" if all(getattr(r, "fixed", False) for r in regs) else "     ",
                                             before, after if after is not None else "?", note))
    # what else moved
    moved = 0
    moved_list = []
    unref = []
    for (o, e, man) in p.assets:
        n = labels.get(ModPlan.marker_name(o))
        if n is None or (o, e) in plan.changed:
            continue
        if n != p.value(o):
            moved += 1
            moved_list.append("%s -> %s (%+d)" % (snes(o), out_addr(n), n - p.value(o)))
            if not any(o <= t < e for t in p.refs) and not any(o <= t < e for t in p.override_refs()):
                unref.append(snes(o))
    if unref:
        plan.warns.append("%d range(s) moved that nothing in the database refers to (%s): if the game "
                          "finds them through a pointer the database does not know, that pointer still "
                          "holds the old address" % (len(unref), ", ".join(unref[:12])))
    lines.append("unchanged codec ranges that moved: %d%s" % (
        moved, (": " + ", ".join(moved_list[:12]) + (" ..." if len(moved_list) > 12 else "")) if moved else ""))
    return lines, errors

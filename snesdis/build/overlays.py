"""Programs that are stored packed in the ROM and run from RAM (`overlay` lines of db/seeds.txt).

    overlay <RAM address> <packing> <ROM address of the packed bytes> [<ROM address of another copy> ...]

The tracer reads such a program unpacked, the generator writes it as source for its RAM address, the
linker gives it an image of its own (`image=NAME` in db/modules.txt -> <build>/NAME.bin), and the
build packs that image again and puts it where the ROM has it, when a codec manifest gives that place
a file (the slot).

The packings are the game's: the profile names a module ([plugins] overlays) with

    PACKINGS = {"lz": packing}

    packing.unpack(data, offset) -> (bytes, length of the packed bytes)
    packing.pack(bytes) -> packed bytes
    packing.fill          the byte after a packed program that is shorter than its slot
    packing.contents(bytes) -> bytes      only where pack() does not pack the bytes it is given: what it packs instead. For a block whose
                          contents an asset tree changes (--mod), with the addresses of this link, which the given bytes tell
"""
from snesdis import profile as gameprofile
from snesdis import c816
from snesdis.c816 import canon, fa, to_off
from snesdis.mapping import M


class Overlay:
    __slots__ = ("ram", "end", "vo", "src", "places", "packing", "image")
    # RAM start, RAM end, offset in the analysis image, file offset of the packed bytes, those of all copies, packing, image name

    @property
    def off_end(self):
        return self.vo + self.end - self.ram

    @property
    def what(self):
        return "packed program %s (%s)" % (self.image or "at " + fa(self.ram), fa(canon(self.src)))


def packing(name):
    mod = gameprofile.current().plugin("overlays")
    table = getattr(mod, "PACKINGS", {})
    if name not in table:
        raise SystemExit("db/seeds.txt: overlay packing %r is not known (game.toml, [plugins] overlays: %s)" % (
            name, ", ".join(sorted(table)) or "none"))
    return table[name]


def contents(packing_, linked):
    """What the packed bytes of a program hold when it is linked as `linked`."""
    get = getattr(packing_, "contents", None)
    return linked if get is None else get(linked)


def differing(packing_, linked):
    """How many bytes of contents() are not those of the link."""
    data = contents(packing_, linked)
    return sum(a != b for a, b in zip(data, linked)) + abs(len(data) - len(linked))


def load(rom, database):
    """The unpacked programs one after the other; registers their places in c816.OVERLAYS."""
    c816.OVERLAYS.clear()
    out = bytearray()
    for (ram, name, src) in database.overlays:
        blob, used = packing(name).unpack(rom, to_off(src))
        for a in database.overlay_copies.get(src, ()):
            if rom[to_off(a):to_off(a) + used] != rom[to_off(src):to_off(src) + used]:
                raise SystemExit("db/seeds.txt: overlay %s: the %d bytes at %s are not those at %s" % (fa(ram), used, fa(a), fa(src)))
        c816.OVERLAYS.append((ram, ram + len(blob), M.size + len(out)))
        out += blob
    return bytes(out)


def of(prog):
    """[Overlay] of a loaded program, in the order of the database."""
    out = []
    for (ram, end, vo), (_ram, name, src) in zip(c816.OVERLAYS, prog.db.overlays):
        v = Overlay()
        v.ram, v.end, v.vo, v.src, v.packing = ram, end, vo, to_off(src), packing(name)
        v.places = [v.src] + [to_off(a) for a in prog.db.overlay_copies.get(src, ())]
        v.image = next((r.image for r in prog.regions if r.off == vo), None)
        out.append(v)
    return out


def slot_line(prog, v, at):
    """What to do for an overlay whose packed bytes no manifest names, as text."""
    used = v.packing.unpack(prog.img, v.src)[1]
    return "To have it assembled and packed, name its place in db/assets/programs.txt: `%s %s {build}/assets/programs/%s.bin`" % (
        fa(canon(at)), fa(M.canon_end(at + used)), (v.image or "%06X" % v.ram) + ("_%d" % v.places.index(at) if at != v.src else ""))


def packed_ranges(database, rom):
    """[(start, end)]: the packed bytes of every program, all copies."""
    out = []
    for (_ram, name, src) in database.overlays:
        used = packing(name).unpack(rom, to_off(src))[1]
        out += [(to_off(a), to_off(a) + used) for a in [src] + database.overlay_copies.get(src, [])]
    return out


def at_slot(prog, off):
    """The overlay whose packed bytes start at file offset `off`, or None."""
    return next((v for v in of(prog) if off in v.places), None) if prog.db.overlays else None

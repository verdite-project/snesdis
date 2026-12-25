"""new.py -- start a game: everything up to the first byte-identical build.

    python -m snesdis new ROM DIR [--name NAME] [--title TITLE] [--map hirom|lorom|exhirom|sa1] [--no-build] [--url URL]

Reads the cartridge header of ROM and writes in DIR (new or empty): the profile (game.toml), a module
map with one or two files per bank, seeds for the interrupt vectors, a Makefile, a README, a
.gitignore that keeps the ROM out, a skeleton of the emulator plug-in, and the thin commands in tools/. DIR becomes a git
repository with this toolkit as the submodule toolkit/, at the commit checked out here (kit/link.py). The ROM is copied to
DIR/baserom.sfc. Then it installs the assembler (taken from
the toolkit when it is there, otherwise fetched) and builds: the result must be the ROM, byte for byte.

At that point the source is one block of bytes per file; tracing (`python tools/dis/trace.py
--set-run`) turns them into code.

A ROM with a 512-byte copier header, a coprocessor other than the SA-1, or a header that fits no map is refused with the
reason; --map says which map it is when the header is wrong.
"""
import argparse
import hashlib
import os
import re
import shutil
import subprocess
import sys

from snesdis import cli, mapping, toolchain
from snesdis.kit import link

TEMPLATE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "template")
ROMFILE = "baserom.sfc"
CANON = {"hirom": 0xC0, "lorom": 0x80, "exhirom": 0xC0, "sa1": 0xC0}
HEADERS = (("lorom", 0x7FC0), ("hirom", 0xFFC0), ("exhirom", 0x40FFC0), ("sa1", 0x7FC0))


def word(rom, off):
    return rom[off] | rom[off + 1] << 8


def score(rom, mode, h):
    """How much the 64 bytes at h look like the header of a cartridge with that map; None = not at all."""
    if h + 0x40 > len(rom):
        return None
    reset = word(rom, h + 0x3C)
    if reset < 0x8000 or reset == 0xFFFF:
        return None
    n = 0
    n += 4 if mapping.MAP_MODES.get(rom[h + 0x15] & 0x0F) == mode and rom[h + 0x15] & 0xE0 == 0x20 else 0
    n += 4 if word(rom, h + 0x1C) ^ word(rom, h + 0x1E) == 0xFFFF else 0
    n += 2 if all(0x20 <= c < 0x7F or c >= 0xA0 for c in rom[h:h + 21]) else 0
    n += 1 if rom[h + 0x17] in range(8, 14) else 0
    n += 1 if rom[h + 0x18] <= 8 else 0
    return n


def find_map(rom):
    """-> (map, header offset) of the best header, or a reason to stop."""
    found = [(score(rom, m, h), m, h) for m, h in HEADERS]
    found = sorted((f for f in found if f[0] is not None), reverse=True)
    if not found or found[0][0] < 6:
        raise SystemExit("no cartridge header at $7FC0, $FFC0 or $40FFC0: is this a SNES ROM? (--map takes one of them anyway)")
    return found[0][1], found[0][2]


def slug(title):
    """A short name from a title: initials of three words or more, else the first word."""
    words = [w for w in "".join(c if c.isalnum() else " " for c in title).lower().split() if w.isascii()]
    if len(words) >= 3:
        return "".join(w[0] for w in words)
    return words[0] if words else "game"


VECTORS = (("Cop", 0xFFE4), ("Brk", 0xFFE6), ("Nmi", 0xFFEA), ("Irq", 0xFFEE),
           ("EmulationCop", 0xFFF4), ("EmulationNmi", 0xFFFA), ("Reset", 0xFFFC),
           ("EmulationIrq", 0xFFFE))


def vectors(rom, m):
    """{handler address: ([names of its vectors], its first byte)} of the vectors that point into the ROM."""
    out = {}
    for name, a in VECTORS:
        v = word(rom, m.rom_off(a))
        if 0x8000 <= v < 0xFFC0:
            out.setdefault(v, ([], rom[m.rom_off(v)]))[0].append(name)
    return out


def ram_vectors(rom, m):
    """{address: [names of its vectors]} of the vectors that point into work RAM."""
    out = {}
    for name, a in VECTORS:
        v = word(rom, m.rom_off(a))
        if 0 < v < 0x2000:
            out.setdefault(v, []).append(name)
    return out


# LDA / LDX / LDY #$8000 or more, then its store to $2203 or to a place behind X
STARTS = re.compile(rb"(?s)(?:\xA9|\xA2(?=..\x8E)|\xA0(?=..\x8C)).[\x80-\xFF]([\x8C-\x8E]\x03\x22|\x8F\x03\x22\x00|\x95.|\x9D.\x00)")


def sa1_starts(rom, m):
    """Start addresses of the SA-1: 16-bit constants that the program stores to $2203, straight or through an index register
    that holds the address of a register block. -> sorted addresses in bank $00"""
    out = set()
    for found in STARTS.finditer(rom):
        i, v, store = found.start(), word(rom, found.start() + 1), found.group(1)
        if store[0] in (0x95, 0x9D):                        # STA $03,X behind LDX #$2200
            at = rom.rfind(b"\xA2", max(0, i - 24), i)
            while at >= 0 and word(rom, at + 1) + store[1] != 0x2203:
                at = rom.rfind(b"\xA2", max(0, i - 24), at)
            if at < 0:
                continue
        if v < 0xFFC0 and rom[m.rom_off(v)] not in (0x00, 0xFF):
            out.add(v)
    return sorted(out)


def is_code(first, stops):
    """A vector that points at $FF, or at STP in a game where STP is an instruction, shows nothing about code."""
    return first != 0xFF and (first != 0xDB or stops)


def handler_name(names):
    return "Vector_" + ("Reset" if "Reset" in names else names[0])


def write(root, rel, text):
    p = os.path.join(root, *rel.split("/"))
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)


def profile_text(name, title, rom, mode, h, stops):
    size, kind, sram = len(rom), rom[h + 0x16], rom[h + 0x18]
    fast = rom[h + 0x15] & 0x10
    bigger = 1 << (size - 1).bit_length()
    if bigger == size:
        bigger = size * 2 if size < 0x400000 else 0
    t = ["# What the tools must be told about this cartridge (docs/profile.md of the toolkit).",
         "[rom]", 'name = "%s"' % name, 'title = "%s"' % title.replace("\\", "").replace('"', "'"), 'file = "%s"' % ROMFILE,
         'sha1 = "%s"' % hashlib.sha1(rom).hexdigest(), "size = 0x%X" % size, 'map = "%s"' % mode, "canonical = 0x%02X" % CANON[mode], "",
         "[run]", "# banks in which the same ROM is also seen; %s" % (
             "FastROM: code normally runs in $80 and up" if fast else "SlowROM: code normally runs below $80"),
         "mirrors = [%s]" % ("" if mode == "sa1" else "0x00" if mode == "lorom" else "0x80, 0x00" if fast else "0x00, 0x80"), ""]
    if mode == "exhirom":
        t[-2] = "mirrors = [0x80, 0x00]"            # the first 4 MB and the rest
    if (kind & 0x0F in (1, 2) or mode == "sa1" and kind & 0x0F in (4, 5)) and 0 < sram <= 8:
        t += ["[sram]", "size = 0x%X" % (1024 << sram), ""]
    t += ["[trace]"]
    if stops:
        t += ["# the BRK vector points at STP: in this game BRK and STP are stops, not instructions", 'trap = ["BRK", "STP"]']
    else:
        t += ["# opcodes that only stop the game, if unused table entries turn out to point at them", 'trap = []']
    if bigger and mode not in ("exhirom", "sa1"):
        t += ["", "[output]", "expand = 0x%X            # size of an output with room to grow (build.py --move)" % bigger]
    return "\n".join(t) + "\n"


def module_map(m, size):
    """One file per bank; the first bank is cut at $8000 (the reset code runs in a bank that shows only
    the upper half) and at the header. `trace.py --set-run` cuts the others where that is needed."""
    out = ["# <range, end exclusive>  <module>  <source file>  [run=BB] [fixed]     (docs/database.md of the toolkit)",
           "# A first cut: split and name the files as the subsystems become known."]
    step = 0x8000 if m.mode == "lorom" else 0x10000
    for off in range(0, size, step):
        a, end = m.canon(off), m.canon_end(min(off + step, size))
        name = "bank_%02x" % (a >> 16)
        if not off <= m.header < off + step:
            out.append("%s-%s  unsorted  unsorted/%s.s" % (fmt(a), fmt(end), name))
        elif m.mode == "sa1":                       # the header is in the middle of the first bank, and the code runs in $C0
            out.append("%s-%s  system  system/%s_lo.s" % (fmt(a), fmt(m.canon(m.header - 0x30)), name))
            out.append("%s-%s  system  system/header.s  fixed" % (fmt(m.canon(m.header - 0x30)), fmt(m.canon(off + 0x8000))))
            out.append("%s-%s  unsorted  unsorted/%s_hi.s" % (fmt(m.canon(off + 0x8000)), fmt(end), name))
            continue
        elif m.mode == "lorom":
            out.append("%s-%s  system  system/%s.s" % (fmt(a), fmt(m.canon(m.header - 0x10)), name))
        else:
            half = m.canon(off + 0x8000)
            out.append("%s-%s  unsorted  unsorted/%s_lo.s" % (fmt(a), fmt(half), name))
            out.append("%s-%s  system  system/%s_hi.s  run=%02X" % (
                fmt(half), fmt(m.canon(m.header - 0x10)), name, 0x80 if 0x80 in m.mirrors and m.mode != "exhirom" else 0x00))
        if off <= m.header < off + step:            # the 16 bytes before it: maker and game code
            out.append("%s-%s  system  system/header.s  run=00  fixed" % (fmt(m.canon(m.header - 0x10)), fmt(end)))
    return "\n".join(out) + "\n"


def fmt(a):
    return "%02X:%04X" % (a >> 16, a & 0xFFFF)


def seeds_text(vecs, stops, ram=None, second=None):
    """ram: ram_vectors(); second: sa1_starts(), or None when there is no second processor."""
    out = ["# Where the trace starts (docs/database.md of the toolkit, \"Tracing\"): the interrupt vectors.",
           "# seed <address in the bank it runs in> <A width> <index width> <tier>",
           "# An interrupt keeps the register widths of the code it interrupts, so those of the handlers other",
           "# than Reset are a guess until their first instructions set them; check before you rely on it."]
    for v, (names, first) in sorted(vecs.items()):
        if is_code(first, stops):
            out.append("seed 00:%04X %s t1      # %s" % (v, "m8 x8" if "Reset" in names else "m16 x16", ", ".join(names)))
        else:
            out.append("# 00:%04X %s: starts with $%02X, not taken for code" % (v, ", ".join(names), first))
    if ram:
        out.append("# These vectors point into RAM: when the program builds a JML there, its address is that of the handler")
        for v, names in sorted(ram.items()):
            out.append("hook $%04X m16 x16      # %s: $%04X" % (v + 1, ", ".join(names), v))
    if second is not None:
        out.append("# The second processor (SA-1) starts at the address that the program stores to $2203, in bank $00")
        for v in second:
            out.append("seed 00:%04X m8 x8 t1 cpu=sa1      # SA-1 reset" % v)
        if not second:
            out.append("# No constant that is stored there was found. When you know the address: seed 00:XXXX m8 x8 t1 cpu=sa1")
    return "\n".join(out) + "\n"


def handler_texts(rom, m, vecs, stops):
    """(labels.txt, data.txt) of module system: the handlers by the names of their vectors, and the
    vectors as pointers, so that they follow the handlers in a moved ROM."""
    labels = ["# <address> <kind> <name>"]
    data = ["# <range> <type>"]
    for v, (names, first) in sorted(vecs.items()):
        labels.append("%s %s %s" % (fmt(m.canon(m.rom_off(v))), "routine" if is_code(first, stops) else "data", handler_name(names)))
    for name, a in VECTORS:
        v = word(rom, m.rom_off(a))
        if v in vecs:
            at = m.canon(m.rom_off(a))
            data.append("%s-%s ptr16%s      # %s" % (fmt(at), fmt(m.canon_end(m.rom_off(a) + 2)), " to=code" if is_code(vecs[v][1], stops) else "", name))
    return "\n".join(labels) + "\n", "\n".join(data) + "\n"


def create(rom_path, root, name=None, title=None, mode=None, url=link.URL):
    link.commit_of(cli.PARENT)                  # a reason to stop comes before the first file
    with open(rom_path, "rb") as f:
        rom = f.read()
    try:
        mapping.refuse_copier_header(rom, os.path.basename(rom_path))
        if mode:
            h = dict(HEADERS)[mode]
        else:
            mode, h = find_map(rom)
        m = mapping.Mapping(mode, len(rom), canonical=CANON[mode])
        wrong = False
        try:
            mapping.check_header(rom, m, os.path.basename(rom_path))
        except mapping.MapError as e:
            if "header_check" not in str(e):
                raise
            wrong = True
        m = mapping.Mapping(mode, len(rom), canonical=CANON[mode],
                            mirrors=() if mode == "sa1" else (0x80, 0x00) if mode == "exhirom" else (0x80,) if rom[h + 0x15] & 0x10 else (0x00,))
    except mapping.MapError as e:
        raise SystemExit(str(e))
    if os.path.isdir(root) and os.listdir(root):
        raise SystemExit("%s is not empty" % root)
    raw = "".join(chr(c) if 0x20 <= c < 0x7F else " " for c in rom[h:h + 21]).strip()
    title = title or " ".join(raw.split()).title() or os.path.splitext(os.path.basename(rom_path))[0]
    name = name or slug(title)
    vecs = vectors(rom, m)
    stops = any("Brk" in names and first == 0xDB for names, first in vecs.values())
    os.makedirs(root, exist_ok=True)
    text = profile_text(name, title, rom, mode, h, stops)
    if wrong:
        text = text.replace("\n\n[run]", "\nheader_check = false        # the header names another map\n\n[run]", 1)
    write(root, "game.toml", text)
    write(root, "db/modules.txt", module_map(m, len(rom)))
    write(root, "db/seeds.txt", seeds_text(vecs, stops, ram_vectors(rom, m), sa1_starts(rom, m) if mode == "sa1" else None))
    labels, data = handler_texts(rom, m, vecs, stops)
    write(root, "db/modules/system/labels.txt", labels)
    write(root, "db/modules/system/data.txt", data)
    for fn, to in (("README.md", "README.md"), ("Makefile", "Makefile"), ("gitignore", ".gitignore"),
                   ("gitattributes", ".gitattributes"), ("emu.py", "tools/game/emu.py")):
        with open(os.path.join(TEMPLATE, fn), encoding="utf-8") as f:
            write(root, to, f.read().replace("@TITLE@", title).replace("@SHA1@", hashlib.sha1(rom).hexdigest()).replace("@ROM@", ROMFILE))
    shutil.copyfile(rom_path, os.path.join(root, ROMFILE))
    link.git(root, "init", "-q", "-b", "main")
    link.link(root, url)
    print("%s: %s, %d KB, %s%s%s; reset %04X" % (title, mode, len(rom) >> 10, "FastROM" if rom[h + 0x15] & 0x10 else "SlowROM",
          ", save RAM %d KB" % (1 << rom[h + 0x18]) if rom[h + 0x18] and rom[h + 0x16] & 15 in (1, 2) else "",
          ", header names another map" if wrong else "", word(rom, h + 0x3C)), flush=True)
    return root


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("rom")
    ap.add_argument("dir")
    ap.add_argument("--name", help="short name for the outputs (default: from the title)")
    ap.add_argument("--title")
    ap.add_argument("--map", choices=sorted(CANON), help="when the header is wrong")
    ap.add_argument("--no-build", action="store_true", help="write the files only")
    ap.add_argument("--url", default=link.URL, help="where clones of the game fetch the toolkit (default: %(default)s)")
    a = ap.parse_args(argv)
    root = create(a.rom, os.path.abspath(a.dir), a.name, a.title, a.map, a.url)
    if a.no_build:
        return 0
    if toolchain.is_ready() and not os.environ.get("SNESDIS_EXT"):
        shutil.copytree(toolchain.EXT, os.path.join(root, "tools", "ext", "cc65"))
    env = {k: v for k, v in os.environ.items() if k not in ("GAME_PROFILE", "SNESDIS_TOOLKIT")}
    for cmd in (["tools/setup.py"], ["tools/build.py", "--build-dir", "build/first"]):
        r = subprocess.call([sys.executable] + cmd, cwd=root, env=env)
        if r:
            return r
    print("\nnext, in %s:\n  python tools/dis/trace.py --set-run     # the code map; read what it warns about\n"
          "  python tools/dis/dispatch.py            # where the trace stopped, with lines for db/seeds.txt\n"
          "  python tools/dis/reloc.py               # register contexts and pointers\n"
          "  python tools/build.py --build-dir build/x\n  docs/playbook.md of the toolkit has the stages after that" % root)
    return 0

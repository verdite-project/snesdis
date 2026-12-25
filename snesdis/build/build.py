#!/usr/bin/env python3
"""Build the ROM from the database and compare it with baserom.sfc.

    python tools/build.py [--build-dir build/<name>] [options]

    --build-dir DIR   where everything is written (default build/default). Use a directory
                      of your own; two builds may run at once if the directories differ.
    --write-src       also write the generated source tree to the top-level src/
                      (the committed copy; a normal build never touches src/). Only files
                      listed in src/GENERATED.txt are ever replaced or removed.
    --src-dir DIR     with --write-src: write the tree to DIR instead of src/
    --strict-assets   fail when a codec range cannot be used. Without it a range falls back to
                      the ROM slice only when the asset tree holds edits of its codec (one
                      summary line; build edits with --mod); a failed codec step, a missing or
                      wrong built file with an unedited tree, or an extraction conflict stop
                      every build
    --no-assets       ignore db/assets/*.txt: every data range comes from the ROM
    --jobs N          parallel assembler processes (default: number of CPUs)
    --clean           delete the build directory first
    --map             also write <name>.map and <name>.labels (ld65 map file, VICE label file)
    -q                print only the result line
    --shift SPEC      build a shifted test ROM instead (not compared with baserom.sfc): SPEC is a
                      comma list of pad=N (N bytes of padding before the first routine of every
                      file with code), data=N (N bytes before every data range that follows other
                      data), rotate (the first file -- or the first piece of a single file -- of
                      every memory area moves to the end of the area), rotate=N (two neighbouring pieces
                      of every area change places so that every byte moves by a multiple of N: with
                      rotate=256 the low byte of every address stays, which takes the timing of pointer
                      steps out of a comparison; docs/relocation.md). Padding is taken from the
                      free space at the end of the area, then from fill runs inside it; areas
                      without room are reported and left unpadded. The build then checks every byte
                      and the value of every symbolic field against the original through the layout
                      map (tools/dis/shiftcheck.py), writes <build>/shift-report.txt,
                      <build>/shift-map.tsv and <build>/shift-fields.tsv, and fails on anything
                      it cannot explain.
                      shuffle=SEED puts the blocks of every area (routines, typed tables, codec ranges) in another
                      order, given by the number SEED. It adds no byte, so it needs no free space, and it parts
                      neighbours as padding does (snesdis/build/shuffle.py). With it: keep=N, every byte moves by a
                      multiple of N; labels, also cut at each name in untyped data.
                      areas=A+B limits the changes to the named memory areas (BANK_C1+BANK_C6), without=A+B
                      to all others; an area left out keeps every byte that is no pointer, its filler too;
                      at=DF:6000+DF:67A0 limits padding to items starting at those addresses.
                      A fill run that ends an object is taken only when db/unread_fill.txt marks
                      it unread (tools/dis/unreadfill.py); cdl=FILE decides from that Mesen
                      code/data log of the original instead, cdl=none takes no such run.
    --moved [NAME=SPEC ...]
                      several shifted ROMs side by side, by default rot=rotate and pad=pad=16,data=16, in
                      <build-dir>-NAME; the last line speaks for all of them. When the default pad moves no code
                      (no bank with code has free space), shuffle=1 is built in its place, in <build-dir>-shuffle
    --mod             modified build (docs/database.md): take the asset tree as it is, accept codec
                      ranges that differ from the ROM in content and size (what follows moves, the
                      references follow the link), fix the header checksum, print a report of what
                      changed. Not compared with baserom.sfc. Fails, naming the range and the area,
                      where a size change is not possible (`fixed` file, unit, no room).
                      With --shift the changed game also moves: every byte and every pointer is checked, in the changed ranges
                      against what the codec built
    --expand SIZE     with --shift or --mod: an output ROM of SIZE bytes; the banks it adds hold filler
    --move FILE=BANK  with --shift or --mod: put this file of src/ into one of those banks (hexadecimal,
                      canonical); what followed it in its old bank moves up, and the room it leaves is
                      free there. The size is [output] expand of game.toml unless --expand gives one
    --assets DIR      the asset tree to build from (default assets/). A normal build still
                      compares every codec output with the ROM; use it to test another tree.

Before the codec steps the asset tree is checked against its extraction record
(tools/assettree.py, docs/database.md "The extraction record"): after a codec change, unedited
files are re-extracted; an edited file the codecs now extract differently is never touched and
stops every build with a message naming it and the command that migrates it.

Steps: load db/ -> analyse -> generate ca65 source under DIR/src -> cut the data slices from
baserom.sfc into DIR/rom -> assemble the files that changed -> link DIR/<name>.sfc -> compare
SHA-1 with baserom.sfc. The outputs of an earlier build are removed first. Until a --shift or --mod build has
passed, its ROM is <name>.unchecked.sfc and its map shift-map.unchecked.tsv; if it fails they stay so, and no
comparison finds them. Exit status 0 only on MATCH (MOD BUILD OK, SHIFTED BUILD OK) with a database
without errors: a line with an error is left out of the build, so the result does not speak for it.
"""
import argparse
import bisect
import hashlib
import os
import re
import shutil
import subprocess
import sys
import time
from snesdis.cli import command
from concurrent.futures import ThreadPoolExecutor


from snesdis import toolchain as toolchain
from snesdis import profile as gameprofile
from snesdis import c816
from snesdis.c816 import fa, canon
from snesdis.mapping import M, MapError
from snesdis import db as dbmod
from snesdis.trace import run as tracemod
from snesdis.model import analysis
from snesdis.source import gen
from snesdis.build import overlays
from snesdis.build import shiftcheck
from snesdis.build import shuffle
from snesdis.build import unreadfill
from snesdis.build import modbuild
from snesdis.build import assettree

ROOT = gameprofile.current().root


def output(ext):
    return gameprofile.current().output(ext)


UNCHECKED = "unchecked."                # in front of the extension while a build runs, and for good when it fails
SHIFT_MAP = "shift-map.tsv"


def unchecked(name):
    stem, ext = os.path.splitext(name)
    return stem + "." + UNCHECKED + ext[1:]


def inside(path, folder):
    path, folder = (os.path.normcase(os.path.realpath(p)) for p in (path, folder))
    return path == folder or path.startswith(folder.rstrip(os.sep) + os.sep)


def check_places(args):
    """The build empties directories of its own. Nobody's edited files may lie there."""
    build_dir = os.path.abspath(args.build_dir)
    if inside(ROOT, build_dir):
        raise SystemExit("the build directory must not hold the game's own files: use one like build/default")
    tree = os.path.abspath(args.assets or os.path.join(ROOT, "assets"))
    for name in ("assets", "fresh-assets"):
        own = os.path.join(build_dir, name)
        if inside(tree, own):
            raise SystemExit("the asset tree %s lies in %s, which the build empties and writes itself: "
                             "give the tree or the build directory another place. Nothing was changed" % (tree, own))
    if args.clean and inside(tree, build_dir):
        raise SystemExit("--clean would delete the asset tree %s, which is in the build directory. Nothing was changed" % tree)


def drop_outputs(args):
    """Before anything can fail: take away what an earlier build left for the comparisons. A ROM and its shift map get
    their names back when this build has passed (publish)."""
    check_places(args)
    build_dir = os.path.abspath(args.build_dir)
    if os.path.normcase(build_dir) == os.path.normcase(os.path.join(ROOT, "build")):
        raise SystemExit("use a sub-directory of build/ (for example --build-dir build/%s)" % "default")
    names = [output("sfc"), unchecked(output("sfc")), SHIFT_MAP, unchecked(SHIFT_MAP), "shift-report.txt", "shift-fields.tsv"]
    if args.mod or args.shift is not None:
        names += [output("map"), output("labels")]
    for name in names:
        path = os.path.join(build_dir, name)
        try:
            os.remove(path)
        except FileNotFoundError:
            pass
        except OSError as e:
            raise SystemExit("the output of an earlier build cannot be removed, perhaps because a program has it open: %s" % e)


def publish(build_dir):
    for name in (output("sfc"), SHIFT_MAP):
        path = os.path.join(build_dir, unchecked(name))
        if os.path.exists(path):
            os.replace(path, os.path.join(build_dir, name))


INCBIN_RE = re.compile(r'^\s*\.incbin\s+"([^"]+)"', re.M)


def log(quiet, *a):
    if not quiet:
        print(*a)
        sys.stdout.flush()


def write_if_changed(path, data):
    """Write bytes/str only when the content differs. Returns True when written."""
    if isinstance(data, str):
        data = data.encode("utf-8")
    try:
        with open(path, "rb") as f:
            if f.read() == data:
                return False
    except OSError:
        pass
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp%d" % os.getpid()
    with open(tmp, "wb") as f:
        f.write(data)
    os.replace(tmp, path)
    return True


def seed_packed(prog, build_dir):
    """A packed program whose slot no codec builds (a manifest line without a `cmd`): the first link
    includes the bytes of the ROM, pack_overlays() replaces them."""
    built = set(c[0] for c in prog.db.asset_cmds)
    slots = set(o for v in overlays.of(prog) for o in v.places)
    for (o, e, a) in prog.assets:
        if o in slots and a.codec not in built and "{build}" in a.path:
            write_if_changed(os.path.join(build_dir, a.path.replace("{build}/", "")), prog.img[o:e])


def resolve_assets(prog, build_dir, args, quiet):
    """Run the codec build steps and decide, for each manifest range, whether its built file
    can be used. -> ({(off, end): include path}, [errors], [(range text, codec)] edited).

    A codec range falls back to the ROM slice only when the asset tree holds edits of that codec
    (files that differ from the extraction record, tools/assettree.py): the built file then
    differs from the ROM in content or size because of the edit, and a normal build, which must
    give the original ROM, uses the ROM bytes (--mod builds the edit). Everything else is an
    error in every build, because with an unedited tree it can only be a tool bug: a build step
    that fails, a built file that is missing, or one that differs from the ROM. (A build step can
    fail because of an edit -- the misc build refuses a text shorter than its range -- so a failed
    step of an edited codec is an edit too: its ranges fall back, and its message is kept.)"""
    errors = []
    edited_ranges = []
    edited_notes = []
    step_errors = {}
    if args.no_assets:
        return {}, errors, edited_ranges
    failed = set()
    for codec, code, said in modbuild.run_steps(prog.db, build_dir, modbuild.default_env(args.assets and os.path.abspath(args.assets)), 600):
        if code != 0:
            failed.add(codec)
            step_errors[codec] = "codec %s: build step could not run: %s" % (codec, said) if code is None else (
                "codec %s: build step failed (exit %d): %s" % (codec, code, " ".join(said[-1:])))
    out = {}
    img = prog.img
    tree = os.path.abspath(args.assets or os.path.join(ROOT, "assets"))
    edited = None

    def is_edited(codec):
        nonlocal edited
        if edited is None:
            edited = assettree.edited_files(tree) if os.path.isdir(tree) else {}
        return codec in edited

    for codec, msg in sorted(step_errors.items()):
        if is_edited(codec):
            edited_notes.append(msg)
        else:
            errors.append(msg)
    for (o, e, a) in prog.assets:
        where = "%s:%d" % (os.path.relpath(a.file, ROOT).replace("\\", "/"), a.line)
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
            if a.codec in failed and is_edited(a.codec):
                edited_ranges.append(("%s-%s" % (fa(a.start), fa(a.end)), a.codec))
            elif a.codec not in failed:
                errors.append("%s: %s was not built (range %s-%s)" % (where, a.path, fa(a.start), fa(a.end)))
            continue
        if len(data) != e - o or data != img[o:e]:
            if is_edited(a.codec):
                edited_ranges.append(("%s-%s" % (fa(a.start), fa(a.end)), a.codec))
            elif len(data) != e - o:
                errors.append("%s: %s is %d bytes, the range %s-%s is %d, and the %s files are not edited" % (
                    where, a.path, len(data), fa(a.start), fa(a.end), e - o, a.codec))
            else:
                first = next(i for i in range(e - o) if data[i] != img[o + i])
                errors.append("%s: %s differs from the ROM at +$%X (%s), and the %s files are not edited" % (
                    where, a.path, first, fa(canon(o + first)), a.codec))
            continue
        out[(o, e)] = inc
    if edited_ranges:
        edited_ranges.append((edited, edited_notes))  # last item: edited files per codec, step messages
    return out, errors, edited_ranges


# ld65 (cc65 V2.19, src/ld65/main.c: MAX_INPUTFILES 256, "Too many input files" when the count
# of input files on its command line reaches it) links at most 255 object files. Above
# MAX_OBJECTS source files, consecutive files (in the order of db/modules.txt, which is the order
# of the segments' contents) are assembled together as one object through a generated wrapper
# that .includes them (<build>/groups/gNNN.s); the bytes are the same.
MAX_OBJECTS = 240                   # environment variable <NAME>_MAX_OBJECTS


def object_groups(regions, limit=None):
    """-> [[region, ...], ...]: one list per object file, in link order. One file per object
    while the count fits, else runs of consecutive files of (nearly) equal length."""
    limit = limit or int(gameprofile.current().env("MAX_OBJECTS", MAX_OBJECTS))
    n = len(regions)
    if n <= limit:
        return [[r] for r in regions]
    k = -(-n // limit)
    return [regions[i:i + k] for i in range(0, n, k)]


def group_wrapper(regs):
    """Source of an object made of several generated files: each part is included as it is (its
    `.include "common.inc"` is read once, the include guard skips the others); a global label
    between parts ends the cheap-local scope of the part before, as the end of a file does."""
    out = ["; Generated by tools/build.py: %d consecutive source files assembled as one object" % len(regs),
           "; (ld65 links at most 255 object files). Do not edit."]
    for i, r in enumerate(regs):
        if i:
            out.append("__part_%06X:" % r.start)
        out.append('.include "../src/%s"' % r.path)
    return "\n".join(out) + "\n"


def assemble_one(job):
    ca65, src, obj, inc, bin_dirs, key, keyfile = job
    cmd = [ca65, "--cpu", "65816", "-I", inc]
    for b in bin_dirs:
        cmd += ["--bin-include-dir", b]
    cmd += ["-o", obj, src]
    # run inside the build directory: a relative .incbin path is looked up there first
    # (the codec outputs), and only then in the repository root (prebuilt files in assets/)
    r = subprocess.run(cmd, cwd=bin_dirs[0], capture_output=True, text=True)
    if r.returncode != 0:
        try:
            os.remove(keyfile)
        except OSError:
            pass
        return src, (r.stderr or r.stdout).strip()
    with open(keyfile, "w") as f:
        f.write(key)
    return src, None


def describe_offset(prog, off):
    reg = prog.region_of(off)
    where = reg.path if reg else "?"
    i = None
    import bisect
    labs = sorted(prog.labels)
    j = bisect.bisect_right(labs, off) - 1
    near = ""
    if j >= 0 and reg and labs[j] >= reg.off:
        lab = prog.labels[labs[j]]
        near = " (%s+$%X)" % (lab.name, off - labs[j])
    return "%s in %s%s" % (fa(canon(off)), where, near)


def build(args):
    """-> exit status. The last line of a build whose database has errors says so."""
    seen = {}
    code = build_rom(args, seen)
    errors = list(dict.fromkeys(str(p) for p in seen["problems"]() if p.sev == "error")) if "problems" in seen else []
    build_dir = os.path.abspath(args.build_dir)
    left = os.path.join(build_dir, unchecked(output("sfc")))
    if (code == 0 and not errors) or not (args.mod or args.shift is not None) and "bytes" in seen:
        publish(build_dir)              # a normal build that does not match keeps its ROM: it is there to be looked at
    elif os.path.exists(left):
        print("the ROM of this build has not passed, so it is only kept as %s" % os.path.relpath(left, ROOT).replace("\\", "/"))
    if not errors:
        return code
    for e in errors[:20]:
        print(e)
    if len(errors) > 20:
        print("... %d more: python tools/lint.py --errors" % (len(errors) - 20))
    print("BUILD NOT OK: %d database error(s) above; the build left those lines out. %s" % (
        len(errors), seen.get("bytes", "No ROM was finished")))
    return code or 1


def build_rom(args, seen):
    """seen: gets "problems", a function -> [Problem], and "bytes", what is known of the ROM's bytes."""
    quiet = args.q
    profile = gameprofile.current()
    t0 = time.time()
    build_dir = os.path.abspath(args.build_dir)
    if args.clean and os.path.isdir(build_dir):
        shutil.rmtree(build_dir)
    os.makedirs(build_dir, exist_ok=True)
    if not toolchain.is_ready():
        toolchain.build()

    database = dbmod.DB()
    img = tracemod.load_image(database)
    if hashlib.sha1(img[:M.size]).hexdigest() != profile.sha1:
        raise SystemExit("%s is not the expected ROM (SHA-1 %s)" % (profile.rom_file, profile.sha1))
    prog = analysis.Program(img, database)
    seen["problems"] = lambda: database.problems + prog.problems
    t1 = time.time()

    if not args.no_assets:
        rc_ = check_tree(build_dir, args, quiet)
        if rc_ is not None:
            return rc_
    mod = None
    shift = parse_shift(args.shift) if args.shift else None
    seed_packed(prog, build_dir)
    if args.mod:
        asset_files, mod = mod_resolve(prog, build_dir, args, quiet)
        if mod is None:
            return 1
        asset_warns = []
    else:
        asset_files, asset_errors, edited_ranges = resolve_assets(prog, build_dir, args, quiet)
        if asset_errors:
            for w in asset_errors:
                print("error:", w)
            print("BUILD FAILED: %d codec problem(s) above; with an unedited asset tree they are tool bugs "
                  "(no ROM was built)" % len(asset_errors))
            return 2
        asset_warns = []
        if edited_ranges:
            files, notes = edited_ranges.pop()
            asset_warns += notes
            asset_warns.append("%d codec range(s) come from the ROM because the asset tree is edited (%s); "
                               "build the edits with --mod (docs/database.md)" % (
                                   len(edited_ranges), "; ".join("%s: %s" % (c, ", ".join(v[:4]) + (
                                       " ..." if len(v) > 4 else "")) for c, v in sorted(files.items()))))
    try:
        g = gen.Generator(prog, asset_files, shift=shift, mod=mod, out=args.out, moves=args.moves)
    except gen.MoveError as e:
        print("BUILD FAILED: --move: %s" % e)
        return 1
    files = g.generate()
    g.unused()
    if mod is not None and getattr(g, "align_errors", None):
        mod.errors += ["align: %s" % e for e in g.align_errors]
    if mod is not None and mod.errors:
        return mod_failed(mod)
    t2 = time.time()

    # sources
    changed = 0
    for rel, text in files.items():
        if write_if_changed(os.path.join(build_dir, rel), text):
            changed += 1
    srcdir = os.path.join(build_dir, "src")
    for dp, dn, fn in os.walk(srcdir):
        for f in fn:
            rel = os.path.relpath(os.path.join(dp, f), build_dir).replace("\\", "/")
            if rel not in files:
                os.remove(os.path.join(dp, f))
    # ROM slices
    for name, (off, ln) in g.slices.items():
        path = os.path.join(build_dir, name)
        try:
            ok = os.path.getsize(path) == ln
        except OSError:
            ok = False
        if not ok:
            write_if_changed(path, img[off:off + ln])

    # assemble
    ca65, ld65 = toolchain.tool("ca65"), toolchain.tool("ld65")
    inc_dir = os.path.join(srcdir, "include")
    inc_digest = hashlib.sha1()
    for rel in sorted(files):
        if rel.startswith("src/include/"):
            inc_digest.update(rel.encode())
            inc_digest.update(files[rel].encode("utf-8"))
    inc_digest.update((toolchain.installed_version() or "").encode())
    inc_digest = inc_digest.hexdigest()
    out_rom = os.path.join(build_dir, unchecked(output("sfc")))
    st_ = {"jobs": 0, "t3": None}

    def assemble_and_link():
        asset_digest = {}
        for (o, e), inc in asset_files.items():
            try:
                with open(os.path.join(build_dir, inc), "rb") as f:
                    asset_digest[inc] = hashlib.sha1(f.read()).hexdigest()
            except OSError:
                asset_digest[inc] = hashlib.sha1(img[o:e]).hexdigest()
        jobs = []
        objs = []
        groups = object_groups(prog.regions)
        for gi, regs in enumerate(groups):
            if len(regs) == 1:
                reg = regs[0]
                rel = "src/" + reg.path
                text = files[rel]
                src = os.path.join(build_dir, rel)
                obj = os.path.join(build_dir, "obj", os.path.splitext(reg.path)[0] + ".o")
            else:
                reg = regs[0]
                text = group_wrapper(regs)
                src = os.path.join(build_dir, "groups", "g%03d.s" % gi)
                write_if_changed(src, text)
                obj = os.path.join(build_dir, "obj", "groups", "g%03d.o" % gi)
                text = text + "".join(files["src/" + r.path] for r in regs)
            objs.append((reg, obj))
            h = hashlib.sha1(text.encode("utf-8"))
            h.update(inc_digest.encode())
            for m in INCBIN_RE.finditer(text):
                h.update(asset_digest.get(m.group(1), "").encode())
                h.update(repr(g.slices.get(m.group(1))).encode())     # a ROM slice's extent
            key = h.hexdigest()
            keyfile = obj + ".key"
            try:
                with open(keyfile) as f:
                    fresh = f.read() == key and os.path.exists(obj)
            except OSError:
                fresh = False
            if not fresh:
                os.makedirs(os.path.dirname(obj), exist_ok=True)
                jobs.append((ca65, src, obj, inc_dir, (build_dir, ROOT), key, keyfile))
        errors = []
        if jobs:
            with ThreadPoolExecutor(max_workers=args.jobs) as ex:
                for src, err in ex.map(assemble_one, jobs):
                    if err:
                        errors.append((src, err))
        st_["jobs"] += len(jobs)
        st_["t3"] = t3 = time.time()
        if errors:
            for src, err in errors[:10]:
                print("assembler error in %s:" % os.path.relpath(src, ROOT))
                print("\n".join("    " + l for l in err.splitlines()[:12]))
            print("BUILD FAILED: %d file(s) did not assemble" % len(errors))
            return 2

        # link (one run: the ROM and the RAM-resident programs)
        cmd = [ld65, "-C", os.path.join("src", output("cfg")), "-o", unchecked(output("sfc"))]
        if args.map or shift or mod is not None:
            cmd += ["-m", output("map"), "-Ln", output("labels")]
        cmd += [os.path.relpath(o, build_dir) for (_r, o) in objs]
        r = subprocess.run(cmd, cwd=build_dir, capture_output=True, text=True)
        if r.returncode != 0:
            print("\n".join((r.stderr or r.stdout).strip().splitlines()[:25]))
            print("BUILD FAILED: link error")
            return 2
        return None

    rc_ = assemble_and_link()
    if rc_ is not None:
        return rc_
    notes, rc_ = pack_overlays(prog, asset_files, build_dir, assemble_and_link, mod)
    if rc_ is not None:
        return rc_
    t3 = st_["t3"]
    jobs = range(st_["jobs"])
    t4 = time.time()

    # compare
    with open(out_rom, "rb") as f:
        built = f.read()
    if shift:
        if mod is not None and not mod_report(prog, g, mod, built, build_dir, notes, quiet):
            seen["bytes"] = "No ROM was written"
            return mod_failed(mod)
        rc_ = shift_report(prog, g, built, build_dir, quiet)
        for note in notes:
            if "not built" in note:
                print(note)
        rom = bytearray(built)                    # after the check: a moved ROM has a sum of its own
        if g.out is not M:
            modbuild.fix_size(rom, g.out)
        modbuild.fix_checksum(rom, g.out)
        write_if_changed(out_rom, bytes(rom))
        seen["bytes"] = "The check of the moved ROM %s for the rest" % ("passed" if rc_ == 0 else "did not pass")
        return rc_
    if mod is not None:
        rc_ = mod_finish(prog, g, mod, built, build_dir, notes, quiet)
        seen["bytes"] = "The modified ROM was written" if rc_ == 0 else "No ROM was written"
        return rc_
    ok = True
    lines = []
    if built != img[:M.size]:
        ok = False
        lines.append("ROM MISMATCH: built %d bytes, SHA-1 %s" % (len(built), hashlib.sha1(built).hexdigest()))
        n = min(len(built), M.size)
        diffs = []
        i = 0
        while i < n and len(diffs) < 10:
            if built[i] != img[i]:
                j = i
                while j < n and built[j] != img[j]:
                    j += 1
                diffs.append((i, j))
                i = j
            else:
                i += 1
        for (a, b) in diffs:
            lines.append("    first differences: %s, %d byte(s): built %s, ROM %s" % (
                describe_offset(prog, a), b - a, built[a:min(b, a + 8)].hex(" "), img[a:min(b, a + 8)].hex(" ")))
        if len(built) != M.size:
            lines.append("    size differs: built %d, ROM %d" % (len(built), M.size))
    for (s, e, vo) in c816.OVERLAYS:
        names = [a[0] for a in g.areas if a[3] != "rom" and a[1] == s]
        if not names:
            continue
        image = [r.image for r in prog.regions if r.off == vo][0]
        try:
            with open(os.path.join(build_dir, image + ".bin"), "rb") as f:
                ov = f.read()
        except OSError:
            ov = b""
        want = img[vo:vo + (e - s)]
        if ov != want:
            ok = False
            first = next((i for i in range(min(len(ov), len(want))) if ov[i] != want[i]), min(len(ov), len(want)))
            lines.append("OVERLAY MISMATCH (%s): first difference at %s" % (image, fa(s + first)))

    problems = database.problems + prog.problems
    nerr = sum(1 for p in problems if p.sev == "error")
    nwarn = len(problems) - nerr
    st = g.stats
    code = st["insn_bytes"]
    if not quiet:
        for w in asset_warns:
            print("warning:", w)
        print("source: %d files (%d rewritten), %d assembled; %d instructions, %d routines, %d labels" % (
            len(prog.regions), changed, len(jobs), st["insn"], len(prog.routines), len(prog.labels)))
        print("bytes: %d as instructions, %d as pointer tables, %d typed/inline data, %d fill, "
              "%d from codecs, %d incbin from the ROM" % (
                  code, st["table_bytes"], st["typed_bytes"] + st["inline_bytes"], st["fill_bytes"],
                  st["asset_bytes"], st["incbin_bytes"]))
        for note in notes:
            print(note)
        if nerr or nwarn:
            print("database: %d error(s), %d warning(s) -- run: python tools/lint.py" % (nerr, nwarn))
        print("note: a match says that no byte was lost, not that all code was found: python tools/dis/dispatch.py")
        print("time: load+analyse %.1fs, generate %.1fs, assemble %.1fs, link %.1fs, total %.1fs" % (
            t1 - t0, t2 - t1, t3 - t2, t4 - t3, time.time() - t0))
    for l in lines:
        print(l)
    rejected = len(prog.assets) - len(asset_files) if not args.no_assets else 0
    note = ""
    if prog.assets and not args.no_assets:
        note = " (%d codec range(s) used, %d fell back to the ROM)" % (len(asset_files), rejected)
    seen["bytes"] = "The bytes %s the original's" % ("match" if ok else "DO NOT match")
    if ok and args.strict_assets and rejected:
        print("MISMATCH: --strict-assets and %d codec range(s) could not be used" % max(rejected, 1))
        return 1
    if ok:
        print("MATCH: %s is byte-identical to %s, SHA-1 %s%s" % (
            os.path.relpath(os.path.join(build_dir, output("sfc")), ROOT).replace("\\", "/"), profile.rom_file, profile.sha1, note))
    else:
        print("MISMATCH")

    if args.write_src and not ok:
        print("src/ not written: the build does not match")
    elif args.write_src:
        # The committed tree is generated for the state in which every codec range is
        # available. Only files this tool wrote before are ever removed: the list is kept in
        # <src>/GENERATED.txt, anything else under src/ (hand-written code) is left alone.
        g2 = gen.Generator(prog, None)
        files2 = g2.generate()
        top = os.path.abspath(args.src_dir or os.path.join(ROOT, "src"))
        listing = os.path.join(top, "GENERATED.txt")
        old = set()
        if os.path.isfile(listing):
            with open(listing, "r", encoding="utf-8") as f:
                old = set(ln.strip() for ln in f if ln.strip() and not ln.startswith("#"))
        new = set()
        n = 0
        for rel, text in files2.items():
            assert rel.startswith("src/")
            sub = rel[4:]
            new.add(sub)
            if write_if_changed(os.path.join(top, sub), text):
                n += 1
        gone = 0
        for sub in sorted(old - new):
            path = os.path.join(top, sub)
            if ".." not in sub.split("/") and os.path.isfile(path):
                os.remove(path)
                gone += 1
        write_if_changed(listing, "# Files written by tools/build.py --write-src. Do not edit them: "
                         "change db/ and regenerate.\n" + "".join(x + "\n" for x in sorted(new)))
        print("%s: %d file(s) written, %d stale file(s) removed, %d generated in total" % (
            os.path.relpath(top, ROOT).replace("\\", "/"), n, gone, len(new)))
    return 0 if ok else 1


def check_tree(build_dir, args, quiet):
    """The extraction record of the asset tree (tools/assettree.py). -> exit code or None."""
    tree = os.path.abspath(args.assets or os.path.join(ROOT, "assets"))
    if args.mod and not os.path.isdir(tree):
        return None                                  # mod_resolve says so
    if not args.mod:
        modbuild.select_tree(build_dir, tree, False)
    try:
        res = assettree.sync(tree, build_dir, mod=args.mod, quiet=quiet)
    except assettree.TreeError as e:
        print("error: asset tree %s: %s" % (tree, e))
        print("%s: the asset tree could not be checked" % ("MOD BUILD FAILED" if args.mod else "BUILD FAILED"))
        return 1
    for n in res.notes():
        print("note:", n)
    if not res.conflicts:
        return None
    print(assettree.conflict_message(res, args.mod, args.assets))
    if args.mod:
        print("MOD BUILD FAILED: the asset tree needs migrating; no ROM was written")
        return 1
    if args.strict_assets:
        print("MISMATCH: --strict-assets and the asset tree needs migrating")
        return 1
    print("BUILD FAILED: the asset tree needs migrating (above); no ROM was built")
    return 1


def pack_overlays(prog, asset_files, build_dir, relink, mod=None):
    """The programs that run from RAM (`overlay` lines) are linked with everything else; their packed
    form in the ROM must come from those assembled bytes. Pack <build>/<image>.bin, put the result
    where the ROM includes it, relink until it is stable. -> ([note], exit code or None)"""
    notes, slots = [], []
    for v, at in [(v, at) for v in overlays.of(prog) for at in v.places]:
        slot = next(((o, e, inc) for (o, e), inc in asset_files.items() if o == at), None)
        if slot is None:
            notes.append("%s%s: not built (ROM slice used). %s" % (v.what, "" if at == v.src else ", its copy", overlays.slot_line(prog, v, at)))
        elif not os.path.exists(os.path.join(build_dir, "%s.bin" % v.image)):
            notes.append("%s: no %s.bin from the link" % (v.what, v.image))
        else:
            slots.append((v, slot))
    for _ in range(4 if slots else 0):
        done, changed, grew = [], False, []
        for v, (o, e, inc) in slots:
            path = os.path.join(build_dir, inc)
            with open(os.path.join(build_dir, v.image + ".bin"), "rb") as f:
                data = f.read()
            z = v.packing.pack(data)
            size = os.path.getsize(path) if mod is not None else e - o
            if len(z) > size:
                if mod is not None:
                    grew.append((v, z, size))        # --mod: a size change; build.py starts again
                    continue
                print("BUILD FAILED: %s packs to %d bytes; its slot holds %d" % (v.what, len(z), size))
                return notes, 2
            done.append("%s: %d bytes assembled, packed into %d bytes" % (v.what, len(data), len(z)))
            z = z + bytes([v.packing.fill]) * (size - len(z))
            with open(path, "rb") as f:
                if f.read() == z:
                    continue
            with open(path, "wb") as f:
                f.write(z)
            changed = True
        if grew:
            raise OverlayGrew(grew)
        if not changed:
            return notes + done, None
        rc = relink()
        if rc is not None:
            return notes, rc
    if not slots:
        return notes, None
    print("BUILD FAILED: the packed programs did not settle after 4 links")
    return notes, 2


class OverlayGrew(Exception):
    """--mod: programs that run from RAM pack to more bytes than their slots hold. grew: [(Overlay, packed bytes, bytes of the slot)]"""

    def __init__(self, grew):
        super().__init__(", ".join(v.what for v, _z, _n in grew))
        self.grew = grew


def mod_resolve(prog, build_dir, args, quiet):
    assets = os.path.abspath(args.assets or os.path.join(ROOT, "assets"))
    if not os.path.isdir(assets):
        print("MOD BUILD FAILED: no asset tree at %s" % assets)
        return None, None
    modbuild.select_tree(build_dir, assets, True)       # this may empty the directory that the packed programs start from
    seed_packed(prog, build_dir)
    try:
        files, plan = modbuild.resolve(prog, build_dir, assets, quiet, getattr(args, "packed", None))
    except modbuild.ModError as e:
        print("error: %s" % e)
        print("MOD BUILD FAILED: a codec could not build the asset tree %s" % assets)
        return None, None
    return files, plan


def mod_failed(plan):
    for w in plan.warns:
        print("warning:", w)
    for e in plan.errors:
        print("error:", e)
    print("MOD BUILD FAILED: %d problem(s); no ROM was written" % len(plan.errors))
    return 1


MOVE_NOTE = "note: bank bytes that stand in data or are computed are not checked: test the moved file(s) in the emulator"


def move_warnings(prog, g):
    """--move: numbers that may be the bank a moved file left. The check of the addresses cannot tell."""
    return ["%s loads #$%02X, the bank a moved file left, as a number: if it is the bank of a pointer into "
            "that file, write it as ^Label (operands.txt)" % (describe_offset(prog, o), b)
            for (o, b) in shiftcheck.raw_banks(prog, g)] + [
            "%s reads %s, which did not move with it, in the data bank $%02X, the one the code ran in: wrong if the bank comes from "
            "PHK, right if it is a number" % (describe_offset(prog, o), fa(a), a >> 16)
            for (o, a) in shiftcheck.stayed_behind(prog, g)] if g.moves else []


def mod_report(prog, g, plan, built, build_dir, notes, quiet):
    """--mod with --shift: what changed; the check of the moved build follows. -> False with errors"""
    lines, errors = modbuild.report(plan, g, build_dir, built)
    plan.errors += errors
    if plan.errors:
        os.remove(os.path.join(build_dir, unchecked(output("sfc"))))
        return False
    for w in plan.warns:
        print("warning:", w)
    for line in [] if quiet else lines + notes:
        print(line)
    return True


def mod_finish(prog, g, plan, built, build_dir, notes, quiet):
    lines, errors = modbuild.report(plan, g, build_dir, built)
    if g.moves:
        far = shiftcheck.far_references(prog, g)
        errors += ["--move: %s %s" % (describe_offset(prog, o), t) for (o, t) in far[:20]]
        if len(far) > 20:
            errors.append("--move: %d more such references" % (len(far) - 20))
    edge_bad, edge_open = g.edge_check()
    errors += edge_bad
    if edge_open:
        plan.warns.append("data that may be one block across a bank edge was parted at %s (a `unit` line over the edge keeps it together)" %
                          " ".join(fa(a) for a in edge_open))
    out_rom = os.path.join(build_dir, unchecked(output("sfc")))
    if errors or plan.errors:
        plan.errors += errors
        os.remove(out_rom)
        return mod_failed(plan)
    rom = bytearray(built)
    if g.out is not M:
        modbuild.fix_size(rom, g.out)
    old_sum, new_sum = modbuild.fix_checksum(rom, g.out)
    with open(out_rom, "wb") as f:
        f.write(rom)
    if any(cur != prog.value(a) for a, _b, cur in g.pieces):
        write_map(prog, g, build_dir)
    for w in plan.warns + move_warnings(prog, g):
        print("warning:", w)
    if not quiet:
        for l in lines:
            print(l)
        for note in notes:
            print(note)
        print("header checksum: $%04X -> $%04X (complement $%04X)" % (old_sum, new_sum, new_sum ^ 0xFFFF))
    same = bytes(rom) == bytes(prog.img[:M.size])
    if g.moves:
        print(MOVE_NOTE)
    print("MOD BUILD OK: %s, %d changed codec range(s), SHA-1 %s%s" % (
        os.path.relpath(os.path.join(build_dir, output("sfc")), ROOT).replace("\\", "/"), len(plan.changed), hashlib.sha1(rom).hexdigest(),
        " (identical to %s)" % gameprofile.current().rom_file if same else ""))
    return 0


def parse_shift(spec):
    out = {}
    for part in spec.split(","):
        part = part.strip()
        if part == "none":                 # only --expand / --move
            continue
        if part == "rotate":
            out["rotate"] = True
        elif part.startswith("rotate="):
            out["rotate"] = int(part[7:], 0)
            if out["rotate"] < 2:
                raise SystemExit("--shift: rotate=N moves by multiples of N, 2 or more (256 keeps the low byte of every address)")
        elif part.startswith("shuffle="):
            out["shuffle"] = int(part[8:], 0)
        elif part.startswith("keep="):
            out["keep"] = int(part[5:], 0)
            if out["keep"] < 2:
                raise SystemExit("--shift: keep=N moves by multiples of N, 2 or more")
        elif part == "labels":
            out["labels"] = True
        elif part.startswith("at="):
            out["at"] = set(c816.parse_addr(x) for x in part[3:].split("+"))
        elif part == "cdl=none":
            out["cdl_none"] = True
        elif part.startswith("cdl="):
            # free space for the padding may also come from fill runs this emulator CDL never saw read
            with open(part[4:], "rb") as f:
                out["cdl_bytes"] = f.read()
        elif part.startswith("areas="):
            out["areas"] = set(part[6:].split("+"))
        elif part.startswith("without="):
            out["without"] = set(part[8:].split("+"))
        elif part.startswith(("pad=", "data=")):
            k, v = part.split("=", 1)
            out[k] = int(v, 0)
        elif part:
            raise SystemExit("--shift: unknown part %r (want none, pad=N, data=N, rotate, rotate=N, shuffle=SEED, keep=N, labels, areas=A+B, without=A+B, "
                             "at=ADDR+ADDR, cdl=FILE)" % part)
    if out.get("rotate", True) is not True and (out.get("pad") or out.get("data")):
        raise SystemExit("--shift: rotate=N does not go with pad or data, which move by other distances")
    if "shuffle" in out and any(k in out for k in ("rotate", "pad", "data", "at")):
        raise SystemExit("--shift: shuffle is a layout of its own; it goes with keep=N, labels, areas= and without=, not with rotate, pad, data or at")
    if "shuffle" not in out and ("keep" in out or "labels" in out):
        raise SystemExit("--shift: keep=N and labels go with shuffle=SEED")
    if "cdl_bytes" not in out and not out.pop("cdl_none", False):
        # the fill runs that end an object and the comparison runs never read (tools/dis/unreadfill.py)
        out["unread"] = unreadfill.unread_set()
    return out


def write_map(prog, g, build_dir):
    """Where every byte of the original is in this build: the emulator tools look up the routines of a job there."""
    with open(os.path.join(build_dir, unchecked(SHIFT_MAP)), "w", encoding="utf-8", newline="\n") as f:
        f.write("# original start (canonical)\toriginal end\tnew run address\n")
        for (a, b, cur) in shiftcheck.Layout(g.pieces, prog.value, g.mod).whole():
            f.write("%s\t%s\t%06X\n" % (fa(canon(a)), fa(canon(b - 1) + 1), cur))


def shift_report(prog, g, built, build_dir, quiet):
    """Static check of a shifted build (tools/dis/shiftcheck.py): every byte and every symbolic field
    against the original through the layout map, and the scan for raw address-like values."""
    packed, given = [], []
    for v in overlays.of(prog):
        try:
            with open(os.path.join(build_dir, "%s.bin" % v.image), "rb") as f:
                linked = f.read()
        except OSError:
            linked = b""
        slots = [(o, oe) for (o, oe, _a) in prog.assets if o in v.places]
        for slot in slots if len(slots) == len(v.places) else ():
            packed.append((slot[0], slot[1], v.vo, v.off_end, linked, v.packing))
            n = overlays.differing(v.packing, linked)
            given += ["  %s: %d byte(s) are not those of the link but the packing's own (contents()); no check of the addresses in them" % (v.what, n)] if n else []
    labels = modbuild.read_labels(os.path.join(build_dir, output("labels")))
    res = shiftcheck.verify(prog, g, built, packed, labels)
    shiftcheck.write_fields(os.path.join(build_dir, "shift-fields.tsv"), res)
    scan = shiftcheck.raw_scan(prog, g)
    align_bad = g.align_check(labels)
    lines = []
    lines.append("shifted build %s" % os.path.relpath(os.path.join(build_dir, output("sfc")), ROOT).replace("\\", "/"))
    lines += given
    for (area, what, n, need, room) in g.shift_report:
        if what in ("padded", "no room"):
            lines.append("  %-10s %-11s %d insertion(s), %d byte(s), room %d" % (area, what, n, need, room))
        else:
            lines.append("  %-10s %-11s %s" % (area, what, ("%d byte(s) moved %s" % (
                n, "to the end" if g.shift.get("rotate") is True else "behind the piece that followed them")) if n else ""))
    if g.shuffled:
        lines += shuffle.report(g)
    lost = getattr(g, "pads_lost", [])
    if lost:
        lines.append("  padding planned at %d offset(s) where no item starts (left out): %s" % (
            len(lost), " ".join(fa(canon(o)) for o in lost[:12])))
    if g.auto_rejected:
        lines.append("  generated operand expressions that did not evaluate to the ROM operand: %d (%s)" % (
            len(g.auto_rejected), " ".join(fa(a) for a in sorted(g.auto_rejected)[:10])))
    pads = getattr(g, "align_pads", {})
    lines += ["  filler: %s" % n for n in g.end_notes]
    by = g.shift.get("rotate", True)
    if by is not True:
        off_by = sum(1 for (a, _b, cur) in g.pieces if (cur - prog.value(a)) % by)
        lines.append("rotate=%d: %s" % (by, "every byte moved by a multiple of it" if not off_by else "%d piece(s) moved by another distance" % off_by))
    fixes = ["%d byte(s) of padding before %s" % (k, fa(canon(o))) for o, k in sorted(pads.items())] + [
        "%d fill byte(s) left out at %s" % (k, fa(canon(o))) for o, k in sorted(getattr(g, "align_shrinks", {}).items())]
    lines.append("alignment (align lines in db/seeds.txt): %d rule(s), %d fix(es)%s, %d broken" % (
        len(prog.db.aligns), len(fixes), (": " + ", ".join(fixes)) if fixes else "", len(align_bad)))
    for e in align_bad:
        lines.append("    alignment broken: %s" % e)
    edge_bad, edge_open = g.edge_check()
    lines += ["    %s" % e for e in edge_bad]
    if edge_open:
        lines.append("bank edges where untyped data goes on and that this layout parted: %s" % " ".join(fa(a) for a in edge_open))
    first_check = len(lines)
    lines += shiftcheck.report_lines(res, lambda o: describe_offset(prog, o))
    lines.append("raw values that look like ROM addresses (missing relocations or coincidences):")
    for k in ("ctl", "long-rom", "abs-rom?", "abs-noctx", "neg-index", "imm-code", "imm-data", "imm-bank", "mvn-rom", "data-ptr"):
        lst = scan.get(k, [])
        lines.append("  %-10s %d" % (k, len(lst)))
    detail = []
    for k, lst in sorted(scan.items()):
        for (o, t) in lst:
            detail.append("%s\t%s\t%s" % (k, fa(canon(o)), t))
    detail += ["imm16-bank\t%s" % fa(canon(o)) for o in res.lone_banks]
    with open(os.path.join(build_dir, "shift-report.txt"), "w", encoding="utf-8", newline="\n") as f:
        f.write("\n".join(lines) + "\n\n" + "\n".join(detail) + "\n")
    write_map(prog, g, build_dir)
    ok = res.ok and not align_bad and not edge_bad and (by is True or not off_by)
    raw = move_warnings(prog, g)
    for w in raw:
        print("warning:", w)
    for w in g.end_notes:
        print("WARNING:" if "ALONE" in w else "note:", w)
    if edge_open:
        print("WARNING: data that may be one block across a bank edge was parted at %s%s. If it is one block, a `unit` line over "
              "the edge keeps it together; if not, a label or type at the edge says so (docs/database.md)" % (
                  " ".join(fa(a) for a in edge_open[:8]), " and %d more" % (len(edge_open) - 8) if len(edge_open) > 8 else ""))
    for l in lines if not quiet or not ok else lines[first_check:first_check + 1]:
        print(l)
    idle = ok and not (res.count["moved"] if g.mod is None else g.rearranged()) and (g.shuffled or any((g.shift or {}).get(k) for k in ("pad", "data", "rotate")))
    print("SHIFTED BUILD %s: %s (%d bytes moved; details in %s)" % (
        "NOT SHIFTED" if idle else "OK" if ok else "FAILED", os.path.relpath(os.path.join(build_dir, output("sfc") if ok and not idle else unchecked(output("sfc"))), ROOT).replace("\\", "/"),
        res.count["moved"], os.path.relpath(os.path.join(build_dir, "shift-report.txt"), ROOT).replace("\\", "/")))
    tight = [a for (a, what, _n, _need, _room) in g.shift_report if what == "no room"]
    if tight:
        print("not shifted for want of room: %s (a `filler <range>` line in db/seeds.txt names unused space; "
              "--shift shuffle=1 needs none)" % " ".join(tight))
    if by is not True:
        code = {a[0] for a in g.areas if any(g._reg_has_code[r.off] and not getattr(r, "fixed", False) for r in a[5])}
        stuck = [a for (a, what, _n, _need, _room) in g.shift_report if what == "not rotated"]
        if stuck:
            print("not moved, for want of free space or of three places to cut a multiple of %d apart: %s%d area(s) without code" % (
                by, "".join(a + " " for a in stuck if a in code) + ("and " if code & set(stuck) else ""), len(set(stuck) - code)))
    if idle:
        print(NOTHING + "this ROM has the layout of %s, so it proves nothing about relocation" % ("the original" if g.mod is None else "--mod alone"))
        print(NOTHING_MOVED)
        return 1
    if ok and not res.count["moved"]:
        print(NOTHING_MOVED)
    elif ok and any((g.shift or {}).get(k) for k in ("pad", "data")) and not {"areas", "without"} & set(g.shift) and code_stays(prog, g):
        print(NO_CODE + "no bank with code has free space, so of the program this build tests nothing; --shift rotate and shuffle=1 need none")
    elif ok and not quiet:
        print("note: this checks the addresses the database knows. What the running game uses beside them: tools/emu/audit.py")
    if g.moves:
        print(MOVE_NOTE)
    if raw:
        print("NOT PROVED: %d place(s) above may still use the old bank of a moved file" % len(raw))
    return 0 if ok else 1


NOTHING_MOVED = ("WARNING: nothing moved, so this build tests nothing. Padding needs free space in the bank (--shift rotate and shuffle=1 need "
                 "none), and a `unit` or `fixed` line keeps its bytes together")
NOTHING = "NOTHING MOVED: "
NO_CODE = "NO CODE MOVED: "
MOVED = {"rot": "rotate", "pad": "pad=16,data=16"}              # the moved ROMs that are built when none are named
INSTEAD = {"pad": ("shuffle", "shuffle=1")}                     # and what takes the place of one of them that moves no code


def code_stays(prog, g):
    """Does every instruction outside the fixed files lie where the original has it, although there are some?"""
    movable = 0
    for a, b, cur in g.pieces:
        reg = prog.region_of(a)
        n = bisect.bisect_left(prog.insn_offs, b) - bisect.bisect_left(prog.insn_offs, a)
        if n and not getattr(reg, "fixed", False):
            if cur != prog.value(a):
                return False
            movable += n
    return movable > 0


def instead(name, out, table=None):
    """(NAME, SPEC, why) of the ROM that is built in the place of the default one `name`, whose build said `out`; or None.
    table: {name: (NAME, SPEC)}, by default INSTEAD."""
    table = INSTEAD if table is None else table
    if name not in table or NOTHING not in out and NO_CODE not in out:
        return None
    return (*table[name], "moves nothing, for no bank has free space" if NOTHING in out else "moves no code, for no bank with code has free space")


def moved(args):
    """The builds of --moved, each a process of its own; their output one after the other, and a line for all."""
    kinds = dict(x.split("=", 1) for x in args.moved) or dict(MOVED)
    more = ["--jobs", str(max(1, args.jobs // len(kinds)))]
    for flag, on in (("--strict-assets", args.strict_assets), ("--no-assets", args.no_assets), ("--clean", args.clean), ("--map", args.map), ("-q", args.q)):
        more += [flag] if on else []
    more += ["--assets", args.assets] if args.assets else []
    more += ["--expand", str(args.expand)] if args.expand else []
    for m in args.move:
        more += ["--move", m]

    def run(name, spec):
        return subprocess.run(command("build", "--build-dir", "%s-%s" % (args.build_dir, name), "--shift", spec, *more),
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace")

    def one(name):
        r = run(name, kinds[name])
        other = None if args.moved else instead(name, r.stdout)
        if other is None:
            return name, kinds[name], r, None
        return (*other[:2], run(*other[:2]), (name, other[2]))
    with ThreadPoolExecutor(len(kinds)) as pool:
        built = list(pool.map(one, kinds))
    done = {name: r for name, _spec, r, _for in built}
    swapped = []
    for name, spec, r, instead_of in built:
        print("== %s (%s)\n%s" % (name, spec, r.stdout.rstrip()))
        if instead_of:
            swapped.append("%s (%s) %s: %s-%s (%s) was built in its place" % (
                instead_of[0], kinds[instead_of[0]], instead_of[1], os.path.relpath(args.build_dir, ROOT).replace("\\", "/"), name, spec))
    print("".join("note: %s\n" % s for s in swapped), end="")
    bad = [n for n, r in done.items() if r.returncode]
    good = [n for n in done if n not in bad]
    print("MOVED BUILDS %s" % ("OK: " + ", ".join(good) if not bad else "FAILED: " + ", ".join(bad) + (" (OK: %s)" % ", ".join(good) if good else "")))
    return 1 if bad else 0


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--build-dir", default=os.path.join(ROOT, "build", "default"))
    ap.add_argument("--write-src", action="store_true")
    ap.add_argument("--src-dir", help="with --write-src: write the tree here instead of src/")
    ap.add_argument("--strict-assets", action="store_true")
    ap.add_argument("--no-assets", action="store_true")
    ap.add_argument("--jobs", type=int, default=os.cpu_count() or 4)
    ap.add_argument("--clean", action="store_true")
    ap.add_argument("--map", action="store_true")
    ap.add_argument("-q", action="store_true")
    ap.add_argument("--shift", metavar="SPEC")
    ap.add_argument("--moved", metavar="NAME=SPEC", nargs="*")
    ap.add_argument("--mod", action="store_true")
    ap.add_argument("--assets", metavar="DIR")
    ap.add_argument("--expand", metavar="SIZE", type=lambda v: int(v, 0))
    ap.add_argument("--move", metavar="FILE=BANK", action="append", default=[])
    args = ap.parse_args(argv)
    if args.moved is not None:
        if args.shift or args.mod or args.write_src:
            ap.error("--moved does not go with --shift, --mod or --write-src")
        if any("=" not in x for x in args.moved):
            ap.error("--moved wants NAME=SPEC (rot=rotate)")
        return moved(args)
    drop_outputs(args)
    args.moves, args.out = {}, None
    for spec in args.move:
        path, _, bank = spec.partition("=")
        try:
            args.moves[path] = int(bank, 16)
        except ValueError:
            ap.error("--move %s: want FILE=BANK (data/maps.s=E0)" % spec)
    if (args.moves or args.expand) and args.shift is None and not args.mod:
        ap.error("--expand and --move go with --shift or --mod: the original ROM has its own size")
    if args.moves and not args.expand:
        args.expand = gameprofile.current().expand or ap.error("--move needs --expand SIZE, or [output] expand in game.toml")
    if args.expand:
        if args.expand <= M.size:
            ap.error("--expand: the original has $%X bytes already" % M.size)
        try:
            args.out = gameprofile.current().expanded(args.expand)
        except MapError as e:
            ap.error("--expand: %s" % e)
    if args.mod and (args.write_src or args.no_assets):
        ap.error("--mod does not go with --write-src or --no-assets")
    if args.mod and any(x.strip().startswith(("rotate=", "keep=")) for x in (args.shift or "").split(",")):
        ap.error("rotate=N and keep=N do not go with --mod: what follows a changed size moves by another distance")
    if args.mod:
        args.packed = {}
        for _ in range(8):
            try:
                return build(args)
            except OverlayGrew as e:
                for v, z, n in e.grew:
                    print("%s: packs to %d bytes, more than its slot of %d; building again with the slot grown" % (v.what, len(z), n))
                    args.packed.update(dict.fromkeys(v.places, z))
        print("MOD BUILD FAILED: the packed programs did not settle")
        return 1
    return build(args)

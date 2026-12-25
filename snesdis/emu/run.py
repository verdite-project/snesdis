"""run.py -- run a ROM headless at maximum speed with scripted input.

    python tools/emu/run.py --rom baserom.sfc --inputs S.inp --frames 6000
           [--name NAME] [--out DIR] [--load-state FILE.mss] [--sram FILE.srm]
           [--trace]
           [--no-video] [--no-apu] [--no-wram] [--no-spc] [--ppu] [--spcio]
           [--wram-exclude SPEC] [--wram-pages] [--dump-wram-at N]
           [--watch ADDR[:BYTES],...] [--shot-every N] [--save-at-end] [--quiet]

Power-on state is fixed: RAM all zero, no battery file (unless --sram), the region of the header, pad in port 1,
nothing in port 2. No window, no sound device, no host input devices (see mesen.py).

Outputs, in --out (default build/emu/runs/NAME, NAME defaults to the input script's name):

    frames.tsv     one line per frame: frame, pad state, video hash, APU-write hash and count,
                   SPC hash, full WRAM hash, "safe" WRAM hash (see docs/emulator.md);
                   with --ppu one more column, the hash of VRAM, CGRAM and OAM. On an SA-1
                   cartridge "WRAM" is the whole RAM image: I-RAM and BW-RAM too (ram.py)
    spcio.txt      with --spcio: checkpoints of a running hash over every value the sound CPU
                   reads from its ports (lua/spcio.lua)
    inputs.inlog   the pad state actually sent on every frame; feed it back with --inputs to
                   replay the run exactly
    summary.json   frame count, wall time, speed, marks, files written
    shots/*.png    screenshots requested by the script or --shot-every
    states/*.mss   savestates requested by the script (`save NAME`) or --save-at-end; each has
                   a NAME.json sidecar (frame, ROM, script). Continue with --load-state.
    home/          the emulator's scratch folder for this run (native log, battery file)
    watch.tsv      with --watch 7EE002:2,7EE004:2 : those WRAM values (little-endian, hex) at
                   the end of every frame (SA-1: also 003000-0037FF and 400000-...)

With --trace, also (NAME as above):

    build/emu/coverage/NAME.cov.tsv       per-address observations (see coverage.py)
    build/emu/coverage/NAME.romread.tsv   ROM bytes read as data, by instruction
    build/emu/coverage/NAME.sa1.*         the same two for the SA-1, on a cartridge that has one
    build/emu/coverage/NAME.cdl           the emulator's own code/data log for the ROM

Frame numbering: frame N is the N-th video frame completed since power-on (or since the
loaded savestate). The pad state on line N of inputs.inlog is latched at the end of frame
N-1's picture, i.e. it is what the game reads during frame N.
"""
import argparse
import hashlib
import json
import os
import shutil
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
from snesdis.emu.env import P, ROOT

from snesdis.emu import inputs as inp
from snesdis.emu import ram
from snesdis.emu import traceagg

DEFAULT_WRAM_EXCLUDE = P.at(*P.wram_exclude.split("/")) if P.wram_exclude else None     # [emulator] wram_exclude


def parse_ranges(spec):
    """'0100-01FF,1F00-1FFF' or a file of such lines (# comments) -> sorted [(lo, hi_excl)]
    of WRAM offsets ($00000-$1FFFF; $7E0000 = 0, $7F0000 = $10000); with an SA-1, of the RAM image (ram.py)."""
    if spec is None:
        return []
    if os.path.exists(spec):
        with open(spec, encoding="utf-8") as f:
            spec = ",".join(line.split("#", 1)[0].strip() for line in f)
    out = []
    for part in spec.replace(" ", "").split(","):
        if not part:
            continue
        lo, _, hi = part.partition("-")
        lo = ram.parse(lo)
        hi = ram.parse(hi) if hi else lo
        out.append((lo, hi + 1))
    out.sort()
    return out


def include_ranges(exclude, size=None):
    size = ram.size() if size is None else size
    out, pos = [], 0
    for lo, hi in exclude:
        if lo > pos:
            out.append((pos, lo))
        pos = max(pos, hi)
    if pos < size:
        out.append((pos, size))
    return out


def _h(*chunks):
    h = hashlib.blake2b(digest_size=8)
    for c in chunks:
        h.update(c)
    return h.hexdigest()


def run(args):
    from snesdis.emu import mesen
    name = args.name or (os.path.splitext(os.path.basename(args.inputs))[0] if args.inputs else "run")
    out = os.path.abspath(args.out or os.path.join(ROOT, "build", "emu", "runs", name))
    home = os.path.join(out, "home")
    if os.path.isdir(home):
        shutil.rmtree(home)
    for d in ("shots", "states"):
        os.makedirs(os.path.join(out, d), exist_ok=True)
    rom = os.path.abspath(args.rom)

    source = inp.InputSource.from_file(args.inputs)
    frames = args.frames or source.total_frames()
    if frames <= 0:
        raise SystemExit("nothing to run: give --frames or a non-empty --inputs script")

    tracer = None
    if args.trace:
        from snesdis.emu import tracer as tracer_mod
        tracer = tracer_mod.Tracer(rom)       # worker process that reduces the trace stream
    m = mesen.Mesen(home)
    m.load(rom, state=args.load_state, sram=args.sram)

    lua_out = os.path.join(home, "lua_frames.txt").replace("\\", "/")
    lua_sid = None
    if not (args.no_video and args.no_apu):
        with open(os.path.join(HERE, "lua", "framehash.lua"), encoding="utf-8") as f:
            body = f.read()
        head = "OUT_PATH = %r\nVIDEO = %s\nAPU = %s\n" % (
            lua_out, "false" if args.no_video else "true", "false" if args.no_apu else "true")
        lua_sid = m.load_script("framehash", head + body)
    spcio_out = os.path.join(home, "spcio.txt").replace("\\", "/")
    spcio_sid = None
    if args.spcio:
        with open(os.path.join(HERE, "lua", "spcio.lua"), encoding="utf-8") as f:
            spcio_sid = m.load_script("spcio", "OUT_PATH = %r\n" % spcio_out + f.read())

    exclude = parse_ranges(args.wram_exclude if args.wram_exclude is not None else
                           DEFAULT_WRAM_EXCLUDE)
    include = include_ranges(exclude, len(m.ram()))

    pages_f = None
    if args.wram_pages:
        import numpy as np
        pages_f = open(os.path.join(out, "wram_pages.bin"), "wb")
        w1 = (np.arange(256, dtype=np.uint32) * 2654435761 + 12345) | 1
        w2 = (np.arange(256, dtype=np.uint32) * 40503 + 977) | 1
    dump_at = set(args.dump_wram_at)
    watch = []               # (label, WRAM offset, bytes)
    for part in (args.watch or "").replace(" ", "").split(","):
        if part:
            a, _, n = part.partition(":")
            v = ram.index(int(a, 16))
            if v is None:
                raise SystemExit("--watch takes WRAM addresses ($0000-$1FFF or $7E0000-$7FFFFF): " + part)
            watch.append((a.upper(), v, int(n or 1)))
    watch_rows = []

    rec = []                 # per frame: (field, spc, wram, wsafe, ppu)
    log_lines = []           # inputs.inlog
    marks, shots, states = {}, [], []
    oneshot = []             # (script id, frame to remove at)
    ctx = type("Ctx", (), {})()
    ctx.m, ctx.frame, ctx.rom = m, 0, rom
    state = {"mask": 0}
    t0 = time.time()
    last_print = [t0]

    def shot(nm):
        p = os.path.join(out, "shots", nm + ".png").replace("\\", "/")
        src = ("local done = false\n"
               "emu.addEventCallback(function()\n"
               "  if done then return end\n"
               "  done = true\n"
               "  local f = io.open(%r, 'wb')\n"
               "  f:write(emu.takeScreenshot())\n"
               "  f:close()\n"
               "end, emu.eventType.endFrame)\n" % p)
        oneshot.append((m.load_script("shot", src), m.frame + 3))
        shots.append(p)

    def save(nm):
        p = os.path.join(out, "states", nm + ".mss")
        oneshot.append((m.request_savestate(p), m.frame + 3))
        with open(os.path.splitext(p)[0] + ".json", "w", encoding="utf-8") as f:
            json.dump({"frame": m.frame, "base_frame": args.base_frame, "rom": rom, "inputs": args.inputs,
                       "load_state": args.load_state, "run": name}, f, indent=1)
        states.append(p)

    def on_frame(m, frame):
        ctx.frame = frame
        # 1. state at the end of this frame
        spc = wram = wsafe = ppu = "-"
        if not args.no_wram or pages_f or watch or frame in dump_at:
            w = m.ram()
            if watch:
                watch_rows.append([int.from_bytes(w[o:o + n], "little") for _, o, n in watch])
            wram = _h(w)
            mv = memoryview(w)
            wsafe = _h(*[mv[a:b] for a, b in include]) if exclude else wram
            if pages_f:
                pg = np.frombuffer(w, dtype=np.uint8).reshape(-1, 256).astype(np.uint32)
                pages_f.write(((pg * w1).sum(axis=1, dtype=np.uint32) ^ ((pg * w2).sum(axis=1, dtype=np.uint32) << np.uint32(7))).tobytes())
            if frame in dump_at:
                with open(os.path.join(out, "wram_f%06d.bin" % frame), "wb") as df:
                    df.write(w)
        if not args.no_spc:
            spc = _h(m.mem(mesen.MEM_SPCRAM), m.mem(mesen.MEM_DSPREG))
        if args.ppu:
            ppu = _h(m.mem(mesen.MEM_VRAM), m.mem(mesen.MEM_CGRAM), m.mem(mesen.MEM_OAM))
        rec.append((state["mask"], spc, wram, wsafe, ppu))
        while oneshot and oneshot[0][1] <= frame:
            m.remove_script(oneshot.pop(0)[0])
        # 2. input for the next frame, and script events at this point
        mask, events = source.next(ctx)
        if mask is None:
            mask = 0
        ev_text = ""
        for kind, nm in events:
            ev_text += " @%s %s" % (kind, nm)
            if kind == "shot":
                shot(nm)
            elif kind == "save":
                save(nm)
            elif kind == "mark":
                marks[nm] = frame
        if args.shot_every and frame % args.shot_every == 0:
            shot("f%06d" % frame)
        state["mask"] = mask
        m.set_input(inp.mask_to_names(mask))
        log_lines.append(inp.mask_to_field(mask) + ev_text)
        if not args.quiet and time.time() - last_print[0] > 10:
            last_print[0] = time.time()
            print("  frame %d/%d  %.0f fps" % (frame, frames, frame / (time.time() - t0)), flush=True)

    # input for frame 1 (and events at frame 0)
    mask, events = source.next(ctx)
    mask = mask or 0
    ev0 = ""
    for kind, nm in events:
        ev0 += " @%s %s" % (kind, nm)
        if kind == "mark":
            marks[nm] = 0
    state["mask"] = mask
    m.set_input(inp.mask_to_names(mask))
    log_lines.append(inp.mask_to_field(mask) + ev0)
    if tracer:
        tracer.begin(m, int(m.cpu().EmulationMode))

    try:
        n = m.run(on_frame, frames, timeout=args.timeout)
        wall = m.wall
        if args.save_at_end:
            # the emulator is paused at the first instruction boundary after the last frame
            p = os.path.join(out, "states", "end.mss")
            m.save_state(p)
            with open(os.path.splitext(p)[0] + ".json", "w", encoding="utf-8") as f:
                json.dump({"frame": n, "base_frame": args.base_frame, "rom": rom, "inputs": args.inputs,
                           "load_state": args.load_state, "run": name}, f, indent=1)
            states.append(p)
        if lua_sid is not None:
            m.remove_script(lua_sid)          # closes the Lua output file
        if spcio_sid is not None:
            m.remove_script(spcio_sid)        # writes the `end` line
        acc = cdl = None
        if tracer:
            tracer.end(m)
            cdl = m.cdl()
            acc = tracer.finish()
    finally:
        m.close()
        if tracer:
            tracer.abort()
        if pages_f:
            pages_f.close()

    lua, dead = {}, False
    if lua_sid is not None and os.path.exists(lua_out):
        with open(lua_out, encoding="utf-8") as f:
            for line in f:
                t = line.split()
                if len(t) == 4:
                    lua[int(t[0])] = t[1:]
        # run() stops at the next instruction after the last frame. When the processor executes none for a
        # whole frame (STP, or WAI with nothing to wake it) one more frame goes by before it does
        dead = len(lua) == n + 1
        if len(lua) != n and not dead:
            # the script counts every frame end from the moment it is loaded; a count other
            # than the frames run() saw means the emulator ran outside run(), and then the
            # video and apu columns would sit on the wrong lines
            raise SystemExit("run.py: the frame hash log has %d lines for %d frames; run rejected" % (len(lua), n))
    if spcio_sid is not None:
        shutil.copyfile(spcio_out, os.path.join(out, "spcio.txt"))
    with open(os.path.join(out, "frames.tsv"), "w", encoding="utf-8", newline="\n") as f:
        f.write("#frame\tpad\tvideo\tapu\tapu_writes\tspc\twram\twram_safe%s\n" % ("\tppu" if args.ppu else ""))
        for i, (mask, spc, wram, wsafe, ppu) in enumerate(rec, 1):
            v, a, an = lua.get(i, ("-", "-", "-"))
            if args.no_video:
                v = "-"
            if args.no_apu:
                a = an = "-"
            f.write("%d\t%s\t%s\t%s\t%s\t%s\t%s\t%s%s\n" % (i, inp.mask_to_field(mask), v, a, an, spc, wram, wsafe,
                                                              "\t" + ppu if args.ppu else ""))
    with open(os.path.join(out, "inputs.inlog"), "w", encoding="utf-8", newline="\n") as f:
        f.write("# pad state per frame, order BYsSUDLRAXlr; line N is read by the game during frame N\n")
        f.write("\n".join(log_lines[:n]) + "\n")

    if watch:
        with open(os.path.join(out, "watch.tsv"), "w", encoding="utf-8", newline="\n") as f:
            f.write("#frame\t" + "\t".join(lab for lab, _, _ in watch) + "\n")
            for i, row in enumerate(watch_rows, 1):
                f.write("%d\t%s\n" % (i, "\t".join("%0*X" % (2 * n, v) for v, (_, _, n) in zip(row, watch))))

    summary = {"name": name, "rom": rom, "inputs": args.inputs, "load_state": args.load_state,
               "frames": n, "wall_seconds": round(wall, 2), "fps": round(n / wall, 1),
               "cpu_stopped": dead, "marks": marks, "shots": shots, "states": states, "trace": bool(tracer),
               "wram_exclude": ["%05X-%05X" % (a, b - 1) for a, b in exclude]}
    if tracer:
        from snesdis.emu import coverage
        import numpy as np
        covdir = coverage.COV_DIR
        os.makedirs(covdir, exist_ok=True)
        base = os.path.join(covdir, name)
        recs = acc.write_tsv(base + ".cov.tsv", header=[
            "run %s" % name, "rom %s" % os.path.basename(rom), "rom_sha1 %s" % coverage.rom_sha1(rom),
            "inputs %s" % args.inputs,
            "load_state %s" % args.load_state, "frames %d" % n])
        acc.write_romread(base + ".romread.tsv")
        with open(base + ".cdl", "wb") as f:
            f.write(cdl)
        summary["trace_rows"] = acc.rows
        summary["addresses"] = len(recs)
        if acc.sa1 is not None:
            summary["sa1"] = {"trace_rows": acc.sa1.rows, "addresses": len(np.unique(acc.sa1.exec_k >> np.uint64(3)))}
        summary["coverage"] = base + ".cov.tsv"
    with open(os.path.join(out, "summary.json"), "w", encoding="utf-8") as f:
        json.dump(summary, f, indent=1)
    if not args.quiet:
        if dead:
            print("%s: the processor has stopped (it executed nothing after the last frame)" % name)
        print("%s: %d frames in %.1f s (%.0f fps)%s" % (
            name, n, wall, n / wall,
            "; %d trace rows, %d addresses" % (summary["trace_rows"], summary["addresses"]) if tracer else ""))
        if "sa1" in summary:
            print("  SA-1: %(trace_rows)d trace rows, %(addresses)d addresses" % summary["sa1"])
    return summary


def build_parser():
    ap = argparse.ArgumentParser(description="Headless scripted emulator run (see module docstring).")
    ap.add_argument("--rom", required=True)
    ap.add_argument("--inputs", help="input script (.inp) or input log (.inlog); none = no input")
    ap.add_argument("--frames", type=int, default=0, help="frames to run (default: length of the script)")
    ap.add_argument("--name")
    ap.add_argument("--out")
    ap.add_argument("--load-state")
    ap.add_argument("--base-frame", type=int, default=0, help="informational: frame number of the loaded state")
    ap.add_argument("--sram")
    ap.add_argument("--trace", action="store_true", help="record per-instruction coverage")
    ap.add_argument("--no-video", action="store_true")
    ap.add_argument("--no-apu", action="store_true")
    ap.add_argument("--no-wram", action="store_true")
    ap.add_argument("--no-spc", action="store_true")
    ap.add_argument("--ppu", action="store_true", help="add a column to frames.tsv: hash of VRAM, CGRAM and OAM at the end of every frame")
    ap.add_argument("--spcio", action="store_true", help="write spcio.txt: checkpoints of a hash over every value the sound CPU reads from its ports")
    ap.add_argument("--wram-exclude", help="ranges of WRAM offsets left out of the wram_safe hash, or a file")
    ap.add_argument("--wram-pages", action="store_true", help="also write wram_pages.bin: a checksum per 256-byte WRAM page per frame")
    ap.add_argument("--dump-wram-at", type=int, action="append", default=[], help="write wram_fN.bin at the end of frame N (repeatable)")
    ap.add_argument("--watch", help="WRAM values to log every frame, e.g. 7EE002:2,7EE004:2 -> watch.tsv")
    ap.add_argument("--shot-every", type=int, default=0)
    ap.add_argument("--save-at-end", action="store_true")
    ap.add_argument("--timeout", type=float, default=None)
    ap.add_argument("--quiet", action="store_true")
    return ap


def main(argv=None):
    run(build_parser().parse_args(argv))

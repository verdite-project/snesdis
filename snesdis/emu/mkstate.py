"""mkstate.py -- build a savestate by making the game run actions from a start state.

    python tools/emu/mkstate.py --from S.mss --out build/emu/states/NAME.mss STEP...
    python tools/emu/mkstate.py --rom ROM --states DIR [--force]      the job start states, by recipe

The second form builds the states the job lists start from, on any ROM, from nothing but
the ROM and the tracked input scripts (no state is tracked: each ROM gets its own, made by the
same steps). First the input scripts of EmuGame.boot (or of [emulator] boot in the profile) run from
power-on, and the states they save with `save NAME` are the first ones; then EmuGame.recipes, each a
state made from another one by steps. DIR/made.json says what the states were made from (the ROM, its
shift map, the scripts and recipes, the emulator core, the harness files): when all of that is
the same and the files are there, nothing is done (--force: made again). A state that could not be made, because
its script ended before the `save` or a step failed, is named; the others are made all the same, made.json lists
both ("states", "missing"), and the exit status is 1.

docs/emulator.md ("Start states") says more. With a shifted build the
addresses the steps wait for are read from shift-map.tsv beside the ROM (jobs.use_rom);
--shift-map names another.

Steps, run in order on one (untraced) emulator:

    poke:ADDR=HEX      write bytes to WRAM (24-bit address) -- makes the state `forced`
    frames:N[:BTNS]    run N frames holding BTNS (default nothing)
    inputs:FILE        play an input script
    shot:NAME          screenshot next to the output state
    sram:PATH          write the battery RAM (SRAM) as it is now to PATH (.srm, for jobs.py)
    KIND:ARG           an action of the game's plug-in (EmuGame.step_action): run it, then press the
                       buttons of EmuGame.confirm in turn until the game has been settled for 30
                       frames (text boxes, naming screens and menus are confirmed with their defaults)

The state is saved with a .json sidecar: steps, start state, and "set": "forced" when any
poke was used, else "legit" (jobs built on it inherit that, see mkjobs.py).
"""
import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys

from snesdis.cli import command
from snesdis.emu.env import P, ROM, ROOT

from snesdis.emu import inputs as inp
from snesdis.emu import jobs
from snesdis.emu import mesen
from snesdis.emu.game import GAME


def boot_scripts():
    """[(path of the input script, names of the states wanted or None for all)]"""
    return [(jobs.rpath(p), names) for p, names in GAME.boot] or [(P.at(*p.split("/")), None) for p in P.boot]


def made_from(rom, shift_map):
    """What the states depend on, as text values (made.json)."""
    from snesdis.emu import jobcmp
    sm = shift_map or jobs.shift_map_of(rom)
    return {"rom": jobcmp._sha(rom), "shift_map": jobcmp._sha(sm) if sm else None, "emulator": jobcmp._sha(mesen.DLL_PATH),
            "harness": jobcmp.harness_shas(),
            "boot": [[os.path.basename(p), hashlib.sha1("\n".join(jobcmp.input_lines(p)).encode()).hexdigest(), list(n or ())]
                     for p, n in boot_scripts()],
            "recipes": json.loads(json.dumps(GAME.recipes)), "confirm": list(GAME.confirm)}


def remove(path):
    if os.path.exists(path):
        os.remove(path)


def up_to_date(rom, states, shift_map=None):
    """The number of start states in the directory when all are there and made from what is there now, else 0."""
    from snesdis.emu import jobcmp
    try:
        with open(os.path.join(states, "made.json"), encoding="utf-8") as f:
            have = json.load(f)
        ok = have["from"] == made_from(rom, shift_map) and all(jobcmp._sha(os.path.join(states, n)) == h for n, h in have["states"].items()) and not have.get("missing")
        return len(have["states"]) if ok else 0
    except (OSError, ValueError, KeyError):
        return 0


def clear(states):
    """Remove the start states: an old one must not be taken for the new one (jobcmp.py --wait-states)."""
    remove(os.path.join(states, "made.json"))
    for n in [n for _, names in boot_scripts() for n in names or ()] + [name for name, _, _ in GAME.recipes]:
        remove(os.path.join(states, n + ".mss"))


def build_recipes(rom, states, shift_map=None, force=False):
    """Make every start state in the directory `states`, unless they are there."""
    from snesdis.emu import jobcmp
    states = os.path.abspath(states)
    os.makedirs(states, exist_ok=True)
    note = os.path.join(states, "made.json")
    want = made_from(rom, shift_map)
    n = 0 if force else up_to_date(rom, states, shift_map)
    if n:
        print("%s: %d state(s), up to date" % (states, n))
        return
    if not boot_scripts():
        raise SystemExit("no start states: neither the plug-in (EmuGame.boot) nor the profile ([emulator] boot) names an input script")
    clear(states)
    made, missing = [], {}                          # missing: name -> why
    for path, names in boot_scripts():
        stem = os.path.splitext(os.path.basename(path))[0]
        out = os.path.join(states, stem + "_run")
        shutil.rmtree(os.path.join(out, "states"), ignore_errors=True)
        rc = subprocess.call(command("emu run", "--rom", os.path.abspath(rom), "--inputs", path,
                              "--name", "mkstate_" + stem, "--out", out, "--quiet", "--no-wram", "--no-video", "--no-apu", "--no-spc"))
        there = sorted(os.path.splitext(f)[0] for f in os.listdir(os.path.join(out, "states")) if f.endswith(".mss")) \
            if os.path.isdir(os.path.join(out, "states")) else []
        if rc and not names:
            missing["(%s)" % stem] = "run.py %s failed (exit status %d)" % (path, rc)
        for n in names or there:
            if n not in there:
                missing[n] = "%s %s" % (path, "failed (exit status %d)" % rc if rc else "ended before its `save %s`, or has none" % n)
                continue
            shutil.copyfile(os.path.join(out, "states", n + ".mss"), os.path.join(states, n + ".part"))
            os.replace(os.path.join(states, n + ".part"), os.path.join(states, n + ".mss"))
            made.append(n)
    for name, src, steps in GAME.recipes:
        if not os.path.exists(os.path.join(states, src + ".mss")):
            missing[name] = "it starts from %s, which is not there" % src
            continue
        argv = ["--rom", rom, "--from", os.path.join(states, src + ".mss"),
                "--out", os.path.join(states, name + ".mss")] + list(steps)
        if shift_map:
            argv[0:0] = ["--shift-map", shift_map]
        rc = subprocess.call(command("emu mkstate", *argv))
        if rc:
            missing[name] = "a step failed (exit status %d)" % rc
            continue
        made.append(name)
    with open(note, "w", encoding="utf-8") as f:
        json.dump({"from": want, "states": {n + ".mss": jobcmp._sha(os.path.join(states, n + ".mss")) for n in made},
                   **({"missing": missing} if missing else {})}, f, indent=1)
    if missing:
        raise SystemExit("%s: %d state(s) made, %d not:\n%s" % (states, len(made), len(missing),
                                                                "\n".join("  %s: %s" % x for x in missing.items())))


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--from", dest="src")
    ap.add_argument("--out")
    ap.add_argument("--rom", default=ROM)
    ap.add_argument("--states", help="build every start state in this directory (no steps)")
    ap.add_argument("--force", action="store_true", help="with --states: make them even when they are up to date")
    ap.add_argument("--shift-map", help="shift map of a shifted ROM (default: shift-map.tsv beside it)")
    ap.add_argument("--timeout-frames", type=int, default=6000)
    ap.add_argument("steps", nargs="*")
    args = ap.parse_args(argv)
    if args.states:
        if args.steps or args.src or args.out:
            ap.error("--states takes no --from, --out or steps")
        build_recipes(args.rom, args.states, args.shift_map, args.force)
        return
    if not (args.src and args.out and args.steps):
        ap.error("--from, --out and at least one step are needed")
    jobs.use_rom(args.rom, args.shift_map)
    if GAME.describe_rom():
        print(GAME.describe_rom(), flush=True)
    out = os.path.abspath(args.out)
    os.makedirs(os.path.dirname(out), exist_ok=True)
    home = os.path.splitext(out)[0] + "_home"
    m = mesen.Mesen(home)
    m.load(os.path.abspath(args.rom), state=jobs.rpath(args.src))
    forced = False
    src_json = os.path.splitext(jobs.rpath(args.src))[0] + ".json"
    if os.path.exists(src_json):
        try:
            with open(src_json, encoding="utf-8") as f:
                forced = json.load(f).get("set") == "forced"
        except ValueError:
            pass
    log = []

    def shot(nm):
        p = (os.path.splitext(out)[0] + "_" + nm + ".png").replace("\\", "/")
        src = ("local done=false\nemu.addEventCallback(function()\n if done then return end\n done=true\n"
               " local f=io.open(%r,'wb')\n f:write(emu.takeScreenshot())\n f:close()\nend, emu.eventType.endFrame)\n" % p)
        sid = m.load_script("shot", src)
        m.run(lambda m, f: None, 3)
        m.remove_script(sid)

    for step in args.steps:
        kind, _, arg = step.partition(":")
        if kind == "poke":
            a, _, hx = arg.partition("=")
            jobs.poke(m, int(a, 16), bytes.fromhex(hx))
            forced = True
            log.append(step)
            continue
        if kind == "sram":                 # write the battery RAM as it is now to a .srm file
            p = jobs.rpath(arg)
            os.makedirs(os.path.dirname(p), exist_ok=True)
            with open(p, "wb") as f:
                f.write(m.mem(mesen.MEM_SRAM))
            log.append(step)
            continue
        if kind == "shot":
            shot(arg)
            continue
        if kind == "frames":
            n, _, b = arg.partition(":")
            names = inp.mask_to_names(inp.parse_buttons(b)) if b else []
            m.run(lambda m, f: m.set_input(names), int(n))
            log.append(step)
            continue
        if kind == "inputs":
            source = inp.InputSource.from_file(jobs.rpath(arg))
            m.run(lambda m, f: m.set_input(inp.mask_to_names(source.next(None)[0] or 0)), source.total_frames())
            log.append(step)
            continue
        act = GAME.step_action(kind, arg)
        if act is None:
            raise SystemExit("unknown step " + step)
        action = jobs.Action(act)
        st = {"fired": None, "idle": 0}

        def on_frame(m, f):
            w = m.wram()
            if st["fired"] is None:
                if action.ready(w):
                    action.start(m)
                    st["fired"] = f
                m.set_input([])
                return False
            idle = GAME.settled(w)
            st["idle"] = st["idle"] + 1 if idle else 0
            if st["idle"] >= 30 and f > st["fired"] + 10:
                m.set_input([])
                return True
            k = (f - st["fired"]) // 12
            if idle or (f - st["fired"]) % 12 > 5 or not GAME.confirm:
                m.set_input([])
            else:
                m.set_input([GAME.confirm[k % len(GAME.confirm)]])
            return False

        n = m.run(on_frame, args.timeout_frames)
        log.append("%s fired=%s frames=%d %s room=%03X" % (step, st["fired"], n, "idle" if st["idle"] >= 30 else "TIMEOUT",
                                                       GAME.room(m.wram())))
        print(log[-1], flush=True)
    m.save_state(out + ".part")             # it is there when it is whole
    os.replace(out + ".part", out)
    with open(os.path.splitext(out)[0] + ".json", "w", encoding="utf-8") as f:
        json.dump({"from": args.src, "steps": log, "set": "forced" if forced else "legit"}, f, indent=1)
    m.close()
    print("saved %s (%s)" % (out, "forced" if forced else "legit"))

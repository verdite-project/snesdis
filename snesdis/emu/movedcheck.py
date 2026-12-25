"""movedcheck.py -- do the moved ROMs still behave like the original? One command from the tree to the verdict.

    python tools/emu/movedcheck.py DIR [--sample | --list LIST] [--layout NAME=SPEC ...] [--workers N]
                                   [--force] [--fresh-base] [--keep-roms] [--wram]

Default: the profile's sample ([emulator] sample) on two moved ROMs, `rot=rotate` and
`pad=pad=16,data=16`; in a ROM without free space, where padding moves no code, `shuffle=shuffle=1` in place of the second.
For a cartridge with an SA-1 `even=shuffle=1,keep=2` and `pad`: by an even distance the clocks of that processor stay, and a
difference is a fault and not another moment (docs/relocation.md). In place of `pad` it is `even2=shuffle=2,keep=2` there.
In DIR:

    <name>/         the ROM of each layout, `tools/build.py --shift SPEC` (built anew each time,
                    unless --keep-roms)
    states/<name>/  the start states of the original (base) and of each moved ROM that the jobs begin from,
                    `mkstate.py --states --only` (kept while nothing they are made from has changed). One that cannot be made
                    is named with the reason, its jobs are not played, all others are, and the result is NOT OK
    jobs-<hash>/    the results of `jobcmp.py run`, one folder per set of inputs: the same tree gives the
                    same folder, so a run that was stopped goes on

and at the end `jobcmp.py summary --expect auto` for every layout, against LIST_<name>.tsv beside the
list where there is one. Exit status 0: every job did what it says and gave its recorded result (or,
without a recorded result, was identical in every channel).

The jobs start while the start states of the moved ROMs are still being made: those that begin at power-on
first, the others as soon as their state is there.

**A change of names or documents does not change the ROM.** The ROMs are always built. When they, and
everything else the verdict depends on, are what they were at a run that passed, that is said and nothing
is played (--force plays all the same). What it depends on is `inputs_of` below: every ROM with its shift
map, the layouts, every file of this package, the plug-in with its sources, the emulator core, the list with
each job and the files it names, the recorded results, the recipes of the start states. The note of a
run that passed is build/emu/passed/<hash>.json and holds all of these; all are compared.
"""
import argparse
import hashlib
import json
import os
import platform
import shutil
import subprocess
import sys
import time

from snesdis import cli
from snesdis.build.build import INSTEAD, MOVED, instead
from snesdis.cli import command
from snesdis.emu.env import M, P, ROM, ROOT

from snesdis.emu import jobcmp


def default_layouts():
    """({name: SPEC} of the moved ROMs that are played when none are named, {name: what takes its place when it moves no code})"""
    if M.mode == "sa1":             # the clocks of the SA-1 depend on whether an address is odd and on the half of the bank
        return {"even": "shuffle=1,keep=2", "pad": MOVED["pad"]}, {"pad": ("even2", "shuffle=2,keep=2")}
    return dict(MOVED), INSTEAD


def start(cmd, log):
    f = open(log, "w", encoding="utf-8")
    p = subprocess.Popen(cmd, cwd=ROOT, stdout=f, stderr=subprocess.STDOUT)
    f.close()
    return p


def together(cmds, what, logs):
    """Run commands at the same time; stop with the log of the first that fails."""
    finish([start(c, l) for c, l in zip(cmds, logs)], what, logs)


def finish(ps, what, logs):
    bad = [l for p, l in zip(ps, logs) if p.wait()]
    if bad:
        with open(bad[0], encoding="utf-8", errors="replace") as f:
            print("".join(f.readlines()[-25:]))
        raise SystemExit("%s failed: %s" % (what, bad[0]))


def said(log):
    if not os.path.exists(log):                 # --keep-roms, and the ROM came without its log
        return ""
    with open(log, encoding="utf-8", errors="replace") as f:
        return f.read()


def lint(lists):
    """A list that cannot be run is said before anything is built."""
    with open(ROM, "rb") as f:
        rom = f.read()
    bad = []
    for l in lists:
        js = jobcmp.load_list(l)
        bad.append((l, jobcmp.lint_list(js, rom) + ["%s: input or battery file not found" % j["id"] for j in js if jobcmp.job_sha(j) is None]))
    if any(b for _, b in bad):
        raise SystemExit("\n".join("%s:\n  %s" % (jobcmp.short_path(l), "\n  ".join(b)) for l, b in bad if b))


def state_of(job):
    """The name of the start state a job begins from, or None."""
    return os.path.splitext(os.path.basename(job["state"]))[0] if job.get("state") and not job.get("sram") else None


def not_made(states, name, js):
    """Say which start states mkstate.py could not make for a ROM: -> {name: why}."""
    from snesdis.emu import mkstate
    missing = mkstate.note_of(states).get("missing", {})
    for n, why in missing.items():
        print("NO START STATE %s on %s: %s; %d job(s) begin there" % (n, name, why, sum(state_of(j) == n for j in js)), flush=True)
    return missing


def inputs_of(lists, layouts, roms):
    """Everything the verdict of a run depends on, as JSON values."""
    from snesdis.emu import jobs, mesen, mkstate
    from snesdis.kit import link
    sha = lambda p: jobcmp._sha(p) if p and os.path.exists(p) else None
    out = {"package": link.tree(cli.PACKAGE), "python": platform.python_version(), "original": sha(ROM), "emulator": sha(mesen.DLL_PATH),
           "profile": sha(P.path), "plug-in": {f: sha(P.at(*f.split("/"))) for f in (P.plugin_files["emulator"],) + tuple(jobs.GAME.sources) if f},
           "layouts": layouts, "roms": {n: [sha(r), sha(jobs.shift_map_of(r))] for n, r in roms.items()},
           "states": mkstate.made_from(ROM, None), "lists": {}}
    for lst in lists:
        out["lists"][jobcmp.short_path(lst)] = {
            "file": sha(lst), "jobs": [[j["id"], jobcmp.job_sha(j)] for j in jobcmp.load_list(lst)],
            "expected": {n: [sha(f) for f in jobcmp.expected_files(lst, n)] for n in layouts}}
    return json.loads(json.dumps(out))


def passed_path(inputs):
    return os.path.join(ROOT, "build", "emu", "passed", hashlib.sha1(json.dumps(inputs, sort_keys=True).encode()).hexdigest() + ".json")


def passed(inputs):
    """The note of an earlier run that passed with exactly these inputs, or None."""
    try:
        with open(passed_path(inputs), encoding="utf-8") as f:
            x = json.load(f)
        return x if x["inputs"] == inputs else None
    except (OSError, ValueError, KeyError, TypeError):
        return None


def note_passed(inputs, seconds):
    p = passed_path(inputs)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p + ".tmp", "w", encoding="utf-8") as f:
        json.dump({"when": time.strftime("%Y-%m-%d %H:%M"), "seconds": round(seconds), "inputs": inputs}, f, indent=1)
    os.replace(p + ".tmp", p)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("dir")
    ap.add_argument("--sample", action="store_true", help="the profile's sample (the default)")
    ap.add_argument("--list", action="append", default=[], help="a job list instead; repeatable")
    ap.add_argument("--layout", action="append", default=[], metavar="NAME=SPEC", help="moved ROM: a name and a --shift of tools/build.py")
    ap.add_argument("--workers", type=int)
    ap.add_argument("--force", action="store_true", help="play although these very ROMs passed before, and results that are there")
    ap.add_argument("--fresh-base", action="store_true", help="play the original too, and compare with its stored results (implies --force)")
    ap.add_argument("--keep-roms", action="store_true", help="do not build a ROM that is there")
    ap.add_argument("--wram", action="store_true", help="work RAM has to be the same too, without the ranges of [emulator] wram_exclude (jobcmp.py)")
    a = ap.parse_args(argv)
    lists = [os.path.abspath(l) for l in a.list]
    if not lists:
        if not P.sample:
            raise SystemExit("the profile names no sample ([emulator] sample): give --list")
        lists = [P.at(*P.sample.split("/"))]
    lint(lists)
    layouts = dict(x.split("=", 1) for x in a.layout) or default_layouts()[0]
    d = os.path.abspath(a.dir)
    os.makedirs(os.path.join(d, "states"), exist_ok=True)
    t0 = time.time()
    roms = {n: os.path.join(d, n, P.output("sfc")) for n in layouts}
    log = lambda n: os.path.join(d, "build_%s.log" % n)
    new = [n for n in layouts if not (a.keep_roms and os.path.exists(roms[n]))]
    building = {n: start(command("build", "--build-dir", os.path.join(d, n), "--shift", layouts[n], "-q"), log(n)) for n in new}
    for n in list(layouts):
        if n in building:
            building[n].wait()
        other = None if a.layout else instead(n, said(log(n)), default_layouts()[1])
        if other:
            m, spec, why = other
            print("%s %s: %s (%s) in its place" % (n, why, m, spec))
            del layouts[n], roms[n]
            layouts[m], roms[m] = spec, os.path.join(d, m, P.output("sfc"))
            if not (a.keep_roms and os.path.exists(roms[m])):
                together([command("build", "--build-dir", os.path.join(d, m), "--shift", spec, "-q")], "building the moved ROMs", [log(m)])
        elif n in building:
            finish([building[n]], "building the moved ROMs", [log(n)])
    for n in layouts:
        print("%-4s %s  %s" % (n, jobcmp._sha(roms[n]), layouts[n]), flush=True)
    inputs = dict(inputs_of(lists, layouts, roms), wram=a.wram)
    force = a.force or a.fresh_base
    before = None if force else passed(inputs)
    if before:
        print("PASSED BEFORE, NOTHING PLAYED: these ROMs passed %s on %s (%d s) with the same lists, recorded results, tools and emulator; "
              "--force plays them again" % (", ".join(os.path.basename(l) for l in lists), before["when"], before["seconds"]))
        print("OK, %.0f s" % (time.time() - t0))
        return 0
    t1 = time.time()
    rc, making, nobase, absent = 0, {}, {}, False       # making: ROM name -> process; nobase: states the original has not; absent: a moved ROM lacks one
    every = [j for l in lists for j in jobcmp.load_list(l)]
    wanted = sorted({state_of(j) for j in every} - {None})
    if wanted:
        from snesdis.emu import mkstate
        dir_of = lambda n: os.path.join(d, "states", n)
        states = lambda n, r: command("emu mkstate", "--rom", r, "--states", dir_of(n), "--only", ",".join(wanted))
        log = lambda n: os.path.join(d, "states_%s.log" % n)
        made = lambda n: mkstate.done(dir_of(n))
        p = start(states("base", ROM), log("base"))
        if p.wait():
            nobase = made("base") and not_made(dir_of("base"), "the original", every)
            if not nobase:
                finish([p], "making the start states of the original", [log("base")])
            print("  see %s" % log("base"))
            rc = 1
            wanted = [n for n in wanted if n not in nobase]
        t1 = time.time()
        for n, r in roms.items():
            if wanted and not mkstate.up_to_date(r, dir_of(n), None, wanted):
                mkstate.clear(dir_of(n), mkstate.good_states(r, dir_of(n)))
                making[n] = start(states(n, r), log(n))
    print("ROMs and start states of the original %.0f s" % (t1 - t0), flush=True)
    for lst in lists:
        key = hashlib.sha1(json.dumps([lst, jobcmp.harness_shas(), [jobcmp._sha(r) for r in roms.values()],
                                       [jobcmp.job_sha(j) for j in jobcmp.load_list(lst)]]).encode()).hexdigest()[:10]
        out = os.path.join(d, "jobs-" + key)
        if force:
            shutil.rmtree(out, ignore_errors=True)
        os.makedirs(out, exist_ok=True)
        stop = os.path.join(out, "STOP")
        if os.path.exists(stop):
            os.remove(stop)
        cmd = command("emu jobcmp", "run", lst, out, "--states", os.path.join(d, "states"))
        for n, r in roms.items():
            cmd += ["--b", "%s=%s" % (n, r)]
        cmd += (["--workers", str(a.workers)] if a.workers else []) + (["--fresh-base"] if a.fresh_base else []) + (["--wait-states"] if making or absent else []) + (["--wram"] if a.wram else [])
        left = [j["id"] for j in jobcmp.load_list(lst) if state_of(j) not in nobase]
        if not left:
            print("%s: no job can be played" % jobcmp.short_path(lst))
            continue
        if nobase:
            with open(os.path.join(out, "ids.txt"), "w", encoding="utf-8") as f:
                f.write("\n".join(left) + "\n")
            cmd += ["--ids", "@" + os.path.join(out, "ids.txt")]
        run = start(cmd, os.path.join(out, "run.txt"))
        while run.poll() is None:
            if any(p.poll() and not made(n) for n, p in making.items()):       # its states would be waited for without end
                open(stop, "w").close()
                break
            time.sleep(0.2)
        run.wait()
        for n, p in making.items():
            if p.wait():
                if not (made(n) and not_made(dir_of(n), n, every)):
                    finish([p], "making the start states", [log(n)])
                print("  see %s" % log(n))
                rc, absent = 1, True
        making = {}
        if not os.path.exists(os.path.join(out, "manifest.json")):
            print(said(os.path.join(out, "run.txt")).rstrip())
            raise SystemExit("jobcmp.py run did not begin: %s" % os.path.join(out, "run.txt"))
        with open(os.path.join(out, "run.txt"), encoding="utf-8") as f:
            print("\n".join(l for l in f.read().splitlines() if " frames p" in l or l.startswith(("worker", "PROBLEM", "restarted"))), flush=True)
        rc = rc or run.returncode
        for n in layouts:
            files = jobcmp.expected_files(lst, n)
            known = all(os.path.exists(f) for f in files)
            same = known and all(jobcmp.load_expect(f)[1] in (None, jobcmp._sha(roms[n])) for f in files)
            r = subprocess.run(command("emu jobcmp", "summary", out, "--list", lst, "--b", n) + (["--expect", "auto"] if known else []) +
                               (["--other-rom"] if known and not same else []) + (["--wram"] if a.wram else []),
                               cwd=ROOT, stdout=subprocess.PIPE, text=True)
            lines = r.stdout.splitlines()
            show = [l for l in lines if "[EXPECTED" in l or "FAILED" in l or "ERROR" in l]
            if not known:
                show += [l for l in lines if " differ: " in l]
                rc = rc or int(any(" differ: " in l for l in lines))
                show.append("no recorded results for %s: every channel of every job had to be identical" % n)
            if known and not same:
                show.append("%s is not the ROM the expected results were recorded on: a row that changed needs a look" % n)
            print("\n".join(show + [l for l in lines if l.startswith((n + ": ", "expected results", "PROBLEM", "SAMPLE", "check", "PARTIAL"))]), flush=True)
            rc = rc or r.returncode
        print("results: %s" % out)
    if rc == 0:
        if dict(inputs_of(lists, layouts, roms), wram=a.wram) == inputs:       # nothing was edited while it ran
            note_passed(inputs, time.time() - t0)
        else:
            print("a file changed while this ran: the result is not kept for the next time")
    print("%s, %.0f s" % ("OK" if rc == 0 else "NOT OK", time.time() - t0))
    return rc

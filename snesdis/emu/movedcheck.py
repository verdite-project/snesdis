"""movedcheck.py -- do the moved ROMs still behave like the original? One command from the tree to the verdict.

    python tools/emu/movedcheck.py DIR [--sample | --list LIST] [--layout NAME=SPEC ...] [--workers N]
                                   [--fresh-base] [--keep-roms]

Default: the profile's sample ([emulator] sample) on two moved ROMs, `rot=rotate` and
`pad=pad=16,data=16`. In DIR:

    <name>/         the ROM of each layout, `tools/build.py --shift SPEC` (built anew each time,
                    unless --keep-roms)
    states/<name>/  the start states of the original (base) and of each moved ROM, `mkstate.py --states`
                    (kept while nothing they are made from has changed); skipped when no job has a state
    jobs-<hash>/    the results of `jobcmp.py run`, one folder per set of inputs: the same tree gives the
                    same folder, so a run that was stopped goes on

and at the end `jobcmp.py summary --expect auto` for every layout, against LIST_<name>.tsv beside the
list where there is one. Exit status 0: every job did what it says and gave its recorded result (or,
without a recorded result, was identical in every channel).
"""
import argparse
import hashlib
import json
import os
import subprocess
import sys
import time

from snesdis.cli import command
from snesdis.emu.env import P, ROM, ROOT

from snesdis.emu import jobcmp



def together(cmds, what, logs):
    """Run commands at the same time; stop with the log of the first that fails."""
    ps = []
    for cmd, log in zip(cmds, logs):
        f = open(log, "w", encoding="utf-8")
        ps.append((subprocess.Popen(cmd, cwd=ROOT, stdout=f, stderr=subprocess.STDOUT), f, log))
    bad = None
    for p, f, log in ps:
        p.wait()
        f.close()
        if p.returncode and bad is None:
            bad = log
    if bad:
        with open(bad, encoding="utf-8", errors="replace") as f:
            print("".join(f.readlines()[-25:]))
        raise SystemExit("%s failed: %s" % (what, bad))


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("dir")
    ap.add_argument("--sample", action="store_true", help="the profile's sample (the default)")
    ap.add_argument("--list", action="append", default=[], help="a job list instead; repeatable")
    ap.add_argument("--layout", action="append", default=[], metavar="NAME=SPEC", help="moved ROM: a name and a --shift of tools/build.py")
    ap.add_argument("--workers", type=int)
    ap.add_argument("--fresh-base", action="store_true", help="play the original too, and compare with its stored results")
    ap.add_argument("--keep-roms", action="store_true", help="do not build a ROM that is there")
    a = ap.parse_args(argv)
    lists = a.list
    if not lists:
        if not P.sample:
            raise SystemExit("the profile names no sample ([emulator] sample): give --list")
        lists = [P.at(*P.sample.split("/"))]
    layouts = dict(x.split("=", 1) for x in a.layout) or {"rot": "rotate", "pad": "pad=16,data=16"}
    d = os.path.abspath(a.dir)
    os.makedirs(os.path.join(d, "states"), exist_ok=True)
    t0 = time.time()
    roms = {n: os.path.join(d, n, P.output("sfc")) for n in layouts}
    for n, spec in layouts.items():             # one after the other: each build uses every processor
        if not (a.keep_roms and os.path.exists(roms[n])):
            together([command("build", "--build-dir", os.path.join(d, n), "--shift", spec, "-q")], "building %s" % n,
                     [os.path.join(d, "build_%s.log" % n)])
        print("%-4s %s  %s" % (n, jobcmp._sha(roms[n]), spec), flush=True)
    t1 = time.time()
    if any(j.get("state") and not j.get("sram") for l in lists for j in jobcmp.load_list(l)):
        every = {"base": ROM, **roms}
        together([command("emu mkstate", "--rom", r, "--states", os.path.join(d, "states", n)) for n, r in every.items()],
                 "making the start states", [os.path.join(d, "states_%s.log" % n) for n in every])
    print("ROMs %.0f s, start states %.0f s" % (t1 - t0, time.time() - t1), flush=True)
    rc = 0
    for lst in lists:
        key = hashlib.sha1(json.dumps([lst, jobcmp.harness_shas(), [jobcmp._sha(r) for r in roms.values()],
                                       [jobcmp.job_sha(j) for j in jobcmp.load_list(lst)]]).encode()).hexdigest()[:10]
        out = os.path.join(d, "jobs-" + key)
        cmd = command("emu jobcmp", "run", lst, out, "--states", os.path.join(d, "states"))
        for n, r in roms.items():
            cmd += ["--b", "%s=%s" % (n, r)]
        cmd += (["--workers", str(a.workers)] if a.workers else []) + (["--fresh-base"] if a.fresh_base else [])
        r = subprocess.run(cmd, cwd=ROOT, stdout=subprocess.PIPE, text=True)
        with open(os.path.join(out, "run.txt"), "w", encoding="utf-8") as f:
            f.write(r.stdout)
        print("\n".join(l for l in r.stdout.splitlines() if " frames p" in l or l.startswith(("worker", "PROBLEM", "restarted"))), flush=True)
        rc = rc or r.returncode
        for n in layouts:
            files = [os.path.splitext(p)[0] + "_%s.tsv" % n for p in
                     (dict.fromkeys(p for p, _ in jobcmp.sample_lines(lst)) if jobcmp.sample_of(lst) else (lst,))]
            known = all(os.path.exists(f) for f in files)
            same = known and all(jobcmp.load_expect(f)[1] == jobcmp._sha(roms[n]) for f in files)
            r = subprocess.run(command("emu jobcmp", "summary", out, "--list", lst, "--b", n) + (["--expect", "auto"] if known else []) +
                               (["--other-rom"] if known and not same else []),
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
    print("%s, %.0f s" % ("OK" if rc == 0 else "NOT OK", time.time() - t0))
    return rc

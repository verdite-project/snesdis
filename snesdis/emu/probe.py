"""probe.py -- run one job (jobs.py) untraced and say which routines it reached (code/data log).

    python tools/emu/probe.py JOB.json|'{"id":..}' [--shots N] [--routines NAME,NAME|PREFIX*]
                              [--module M] [--out build/emu/probe/ID]

Cheap check of a job recipe before it goes into a traced batch: the emulator's own code/data
log (CDL, no trace) tells which ROM bytes executed. Prints, for each routine asked for (by
name, `Prefix*`, or every routine of --module), whether its first byte executed, and the
number of database code bytes of each module that executed. --shots N writes a screenshot
every N frames into the output folder. Labels come from db/modules/*/labels.txt.
"""
import argparse
import glob
import json
import os
import re
import sys

from snesdis.emu import ram
from snesdis.emu.env import M, P, ROM, ROOT


def load_labels():
    """name -> (canonical address, module) of every `routine` / `entry` label."""
    out = {}
    for p in glob.glob(os.path.join(P.db_dir, "modules", "*", "labels.txt")):
        mod = os.path.basename(os.path.dirname(p))
        for line in open(p, encoding="utf-8"):
            m = re.match(r"([0-9A-F]{2}):([0-9A-F]{4})\s+(routine|entry|label)\s+(\S+)", line)
            if m:
                out[m.group(4)] = (int(m.group(1) + m.group(2), 16), mod)
    return out


def shot_script(folder, every):
    folder = folder.replace("\\", "/")
    return ("local n=0\nemu.addEventCallback(function()\n n=n+1\n if n %% %d == 0 then\n"
            "  local f=io.open(string.format('%s/f%%06d.png', n),'wb')\n f:write(emu.takeScreenshot())\n f:close()\n"
            " end\nend, emu.eventType.endFrame)\n" % (every, folder))


def main(argv=None):
    import numpy as np
    from snesdis.emu import jobs
    from snesdis.emu import mesen
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("job")
    ap.add_argument("--shots", type=int, default=0)
    ap.add_argument("--routines", default="")
    ap.add_argument("--module", default="")
    ap.add_argument("--out")
    ap.add_argument("--rom", default=ROM)
    ap.add_argument("--watch", default="", help="WRAM addresses (hex, 2 bytes) printed every 600 frames")
    args = ap.parse_args(argv)
    job = json.load(open(args.job)) if os.path.exists(args.job) else json.loads(args.job)
    out = args.out or os.path.join(ROOT, "build", "emu", "probe", job["id"])
    os.makedirs(out, exist_ok=True)
    jobs.use_rom(args.rom)
    m = mesen.Mesen(os.path.join(out, "home"))
    m.load(os.path.abspath(args.rom))
    if args.shots:
        m.load_script("shots", shot_script(out, args.shots))
    watch = [ram.parse(a) for a in args.watch.split(",") if a]
    wlog = []

    def extra(m_, f, w):
        if watch and f % 600 == 0:
            wlog.append("%6d " % f + " ".join("%04X" % (w[a] | w[(a + 1) % len(w)] << 8) for a in watch))
    m.reset_cdl()
    res = jobs.run_job(m, job, None, timeout=3000, on_frame_extra=extra)
    cdl = np.frombuffer(m.cdl(), dtype=np.uint8).copy()
    m.close()
    print(json.dumps(res))
    for l in wlog:
        print(l)
    labels = load_labels()
    want = []
    for r in [t for t in args.routines.split(",") if t]:
        if r.endswith("*"):
            want += sorted(n for n in labels if n.startswith(r[:-1]))
        else:
            want.append(r)
    if args.module:
        want += sorted((n for n, (a, md) in labels.items() if md == args.module), key=lambda n: labels[n][0])
    hit = 0
    for n in want:
        if n not in labels:
            print("  ?? %s" % n)
            continue
        a = labels[n][0]
        ok = bool(cdl[M.rom_off(a)] & 1 if M.rom_off(a) is not None else 0)
        hit += ok
        print("  %s %06X %s" % ("RAN" if ok else "-- ", a, n))
    if want:
        print("%d of %d routines ran" % (hit, len(want)))
    np.save(os.path.join(out, "cdl.npy"), cdl)

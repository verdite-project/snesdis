"""firstdiff.py -- the first instruction at which each differing job leaves the original's path, in groups.

    python tools/emu/firstdiff.py OUT --states DIR --b NAME=ROM [--list LIST ...] [--ids ID,ID...|@FILE] [--workers N]
                                  [--channels video,...]

diverge.py for the jobs of a list. OUT is a folder of `jobcmp.py run`, DIR the same --states, NAME=ROM one of its
moved ROMs (its shift map beside it). For every job of OUT that differs on NAME, both ROMs play it again from its start
state and log the instructions around the first differing frame; the logs are matched as diverge.py does it (moved
interrupts, wait loops, pointer carries). A detour of at most 40 instructions after which both do the same again is
passed over and counted. A job whose sound commands come a few clocks apart from its first frame on differs there, too;
--channels video looks at the first frame with another picture instead.

One line per group, the largest first: number of jobs, the last common instruction, the instruction behind it in
the original, and the nearest load before it whose value differs and is not the same address moved. On an SA-1 cartridge both
processors are looked at, and the group begins with "SA-1" when that one leaves the path first. When the path is
the same, the instruction that stored the first different byte sent to the PPU. Mostly a group is one fault. The jobs
are looked up in --list (default: every list beside the profile's sample, else tools/emu/joblists/*.jsonl). Each worker
runs two emulators.
"""
import argparse
import collections
import concurrent.futures
import glob
import json
import os
import re
import shutil
import subprocess
import sys

from snesdis.cli import command
from snesdis.emu import diverge as D
from snesdis.emu.env import P, ROM, ROOT

BEFORE = (4, 14, 45, 100)                 # frames logged before the differing one; more when they are apart at the start
DETOUR = 40
CHANNELS = ("video", "apu", "spc", "map", "ppu")
ASKED = ("spcio", "wram_safe")          # further ones for --channels; the first is looked at by itself, the second only when it is named


def record(job, rom, state, start, frames, out):
    """Log the instructions of `frames` frames behind frame `start` of a job (own process: one emulator per process)."""
    from snesdis.emu import jobs, mesen
    with open(job, encoding="utf-8") as f:
        job = json.load(f)
    if state:
        job["state"] = state
    job["frames"] = min(job["frames"], start + frames + 1)
    jobs.use_rom(rom)
    m = mesen.Mesen(out + ".home")
    m.set_port2(job.get("port2", "none"))
    m.load(rom)
    n = [0]

    def on_frame(m_, _f, _w):
        n[0] += 1
        if n[0] == start:
            D.log_from_here(m, out)
        if n[0] == start + frames:
            m.trace_stop()
    jobs.run_job(m, job, on_frame_extra=on_frame)
    m.trace_stop()
    m.close()


def meet(pa, pb, x, y, la, lb):
    """(u, v): both streams are together again u and v instructions behind the difference, with the same X and Y."""
    for t in range(1, DETOUR):
        for u in range(t + 1):
            v = t - u
            if x + u + 8 < len(pa) and y + v + 8 < len(pb) and pa[x + u:x + u + 8] == pb[y + v:y + v + 8] \
                    and D._axy(la(x + u + 7))[5:] == D._axy(lb(y + v + 7))[5:]:
                return u, v
    return None


def search(pa, pb, la, lb, entries):
    """-> (index in a, index in b) or None, and the number of detours passed over."""
    i = j = detours = 0
    while True:
        r = D.first(pa[i:], pb[j:], entries, lambda k: la(k + i), lambda k: lb(k + j))
        if r is None:
            return None, detours
        x, y = r[0] + i, r[1] + j
        w = meet(pa, pb, x, y, la, lb) if x >= 2 else None
        if w is None or detours > 400:
            return (x, y), detours
        i, j, detours = x + w[0], y + w[1], detours + 1


def moved(pieces, a, b):
    """The 16-bit value b is a in the moved ROM, whatever the bank."""
    return any(s <= (k << 16 | b) < e and (o + (k << 16 | b) - s) & 0xFFFF == a
               for s, e, o in pieces for k in range(s >> 16, (e - 1 >> 16) + 1))


def wrong_value(pa, pb, x, y, la, lb, pieces):
    for k in range(1, min(x, y, 4000)):
        if pa[x - k] != pb[y - k]:
            break
        op = D._op(la(x - k))
        if op[:3] in ("LDA", "LDX", "LDY", "ADC", "PLA", "PLX", "PLY"):
            reg = "AXY".index(op[2] if op[2] in "AXY" else "A")
            va, vb = (int(re.findall(r"[0-9A-F]{4}", D._axy(s))[reg], 16) for s in (la(x - k + 1), lb(y - k + 1)))
            if va != vb and not moved(pieces, va, vb):
                return "%s %s" % (la(x - k)[:6], op.split(" A:")[0].strip()[:18].strip())
    return ""


def stored(lines, by):
    """The instruction that stored a byte, as D.picture names it."""
    second, t = by < 0, lines.second(-1 - by) if by < 0 else lines(by)
    return "%s%s %s" % ("the SA-1 at " if second else "", t[:6], D._op(t).split(" A:")[0].strip()[:18].strip())


def one(job, a, b, states, frame, work):
    """The group a job belongs to."""
    os.makedirs(work, exist_ok=True)
    back = D.Back(b)
    spec = os.path.join(work, "job.json")
    with open(spec, "w", encoding="utf-8") as f:
        json.dump(job, f)
    own = job.get("state") and not job.get("sram")
    try:
        for n in BEFORE:
            start = max(1, frame - n)
            logs = [os.path.join(work, s + ".txt") for s in "ab"]
            ps = [subprocess.Popen(command("emu firstdiff", "record", spec, rom, os.path.join(st, os.path.basename(job["state"])) if own else "",
                                           str(start), str(frame - start + 1), log),
                                   stdout=subprocess.DEVNULL) for rom, st, log in zip((a, b), states, logs)]
            if any([p.wait() for p in ps]):
                return "no log"
            la, lb = D.Lines(logs[0]), D.Lines(logs[1])
            pa, pb = D.places(logs[0]), D.places(logs[1], back)
            r, detours = search(pa, pb, la, lb, D.handlers(a))
            whole, who = la, ""
            if la.second is not None and lb.second is not None:
                sa, sb = la.second, lb.second
                qa, qb = D.places(logs[0], None, True), D.places(logs[1], back, True)
                q, more = search(qa, qb, sa, sb, D.entered(sa))
                detours += more
                if q is not None and (r is None or sa.at[q[0]] < la.at[r[0]]):
                    r, la, lb, pa, pb, who = q, sa, sb, qa, qb, "SA-1 "
            w = D.picture((a, b), logs, la, lb, pa, pb) if r is None and not detours else None
            if start == 1 or (r[0] >= 2 if r else w or detours):        # else the cause lies before the log
                break
        if r is None:
            if detours:
                return "short detours only"
            if w is None:
                return "the same instructions, other data"
            (i, reg, got), _other, k = w
            by = got[k][2] if k < len(got) else i
            return "the same instructions, other bytes to $%04X by %s, stored by %s" % (
                reg, la(i)[:6], "something before the log" if by is None else stored(whole, by))
        x, y = r
        if x < 2:
            return "apart before the log"
        last = D._op(la(x - 1)).split(" A:")[0].strip()
        v = wrong_value(pa, pb, x, y, la, lb, back.pieces) if last[0] == "B" or last[:5] == "JMP (" else ""
        return who + "%s %-20s -> %s%s" % (la(x - 1)[:6], last[:20].strip(), la(x)[:6], "   value from " + v if v else "")
    finally:
        shutil.rmtree(work, ignore_errors=True)


def job_lists(given):
    if given:
        return given
    d = os.path.dirname(P.at(*P.sample.split("/"))) if P.sample else os.path.join(ROOT, "tools", "emu", "joblists")
    return sorted(glob.glob(os.path.join(d, "*.jsonl")))


def differing(recs, name, ids=None, channels=CHANNELS + ("spcio",)):
    """{job id: first differing frame on the moved ROM `name`, in one of `channels`} of the records of jobcmp.results"""
    out = {}
    for i, (good, _errors) in recs.items():
        for c in (x[name] for x in good if name in x):
            at = [c[k][1] for k in CHANNELS + ASKED if k in channels and c.get(k, (0, 0))[0]]
            if (at or c["len_a"] != c["len_b"]) and (ids is None or i in ids):
                out[i] = max(1, min(at or [c["frames"]]))
    return out


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["record"]:
        job, rom, state, start, frames, out = argv[1:]
        record(job, rom, state, int(start), int(frames), out)
        return 0
    from snesdis.emu import jobcmp
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("out")
    ap.add_argument("--states", required=True)
    ap.add_argument("--b", required=True, metavar="NAME=ROM")
    ap.add_argument("--a", default=ROM, help="the original")
    ap.add_argument("--list", action="append", default=[], help="job list with the jobs of OUT; repeatable")
    ap.add_argument("--ids", help="only these jobs (comma-separated, or @FILE)")
    ap.add_argument("--channels", default=",".join(CHANNELS + ("spcio",)), help="only what differs in these, from its first frame there")
    ap.add_argument("--workers", type=int, default=2, help="jobs at once, two emulators each (default 2)")
    a = ap.parse_args(argv)
    channels = a.channels.split(",")
    unknown = sorted(set(channels) - set(CHANNELS + ASKED))
    if unknown:
        raise SystemExit("--channels: %s is none of %s" % (", ".join(unknown), ", ".join(CHANNELS + ASKED)))
    (name, rom), = jobcmp.parse_b([a.b]).items()
    jobs = {j["id"]: j for f in job_lists(a.list) for j in jobcmp.load_list(f)}
    todo = differing(jobcmp.results(a.out), name, jobcmp.want_ids(a.ids) if a.ids else None, channels)
    lost = sorted(set(todo) - set(jobs))
    if lost:
        raise SystemExit("in no list (--list): %s" % ", ".join(lost))
    states = [os.path.abspath(os.path.join(a.states, n)) for n in ("base", name)]
    work = D.claim(os.path.join(ROOT, "build", "emu", "firstdiff"))
    groups = collections.defaultdict(list)
    ids = sorted(todo)
    with concurrent.futures.ThreadPoolExecutor(max(1, a.workers)) as ex:
        for i, g in zip(ids, ex.map(lambda i: one(jobs[i], os.path.abspath(a.a), os.path.abspath(rom), states, todo[i],
                                                  os.path.join(work, i)), ids)):
            groups[g].append(i)
    shutil.rmtree(work, ignore_errors=True)
    print("%d differing job(s), %d group(s)" % (len(ids), len(groups)))
    for g, v in sorted(groups.items(), key=lambda t: (-len(t[1]), t[0])):
        print("%4d  %s   %s" % (len(v), g, " ".join(v[:4])))
    return 1 if ids else 0


if __name__ == "__main__":
    sys.exit(main())

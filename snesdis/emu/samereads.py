"""samereads.py -- does each instruction read the same bytes of the ROM in a moved ROM as in the original?

    python -m snesdis emu samereads [LIST | --sample] --b NAME=ROM --states DIR [--ids ID,ID...|@FILE] [--out DIR] [--workers N] [--limit N]

The jobs of LIST (a job list or a sample, as jobcmp.py takes them) are played on the original and on ROM with the trace on, about
40 frames a second in each process. DIR is the folder with the start states of both, as `movedcheck.py` and
`mkstate.py --states` leave it. Every instruction that ran is noted with each address of the ROM it read through an operand; the
shift map beside the moved ROM turns its addresses back into those of the original, and both are compared job by job,
each processor of an SA-1 cartridge by itself. Two lists:

    outside   the moved ROM read a place where nothing of the original lies: padding, or free space that was left out.
              That is a wrong address, or a read that the original makes by chance
    other     the instruction read a place that it does not read in the original in this job, or did not read one. On a
              layout that keeps the timing (docs/relocation.md) that is a fault too. On another one it follows from other random
              numbers, a frame more or less, and only a place that belongs to another table says anything

It finds a wrong address whose bytes happen to be right, or do nothing yet, which no picture shows; and it says at once which
instruction. It does not see what DMA reads (the picture does), nor the second byte of a word whose first byte is right.

Exit status 1 when there is something under `outside`, or under `other` with --strict, or a job could not be played.
"""
import multiprocessing as mp
import os
import sys

from snesdis.cli import parser
from snesdis.emu.env import M, ROM, ROOT

RAM = 1 << 24               # added to the address of code that runs from RAM


def split(keys, back=None):
    """keys: what tracer.py notes, place << 26 | width << 24 | address of the instruction. -> {(instruction, width, place read)}, in addresses
    of the original: file offsets, RAM + address for code in RAM, below 0 (-1 - offset) where nothing of the original is."""
    out, known = set(), {}
    for k in keys:
        k = int(k)
        pc = k & 0xFFFFFF
        if pc not in known:
            o = M.rom_off(pc)
            known[pc] = RAM + pc if o is None else back(o) if back else o
        o = k >> 26
        out.add((known[pc], k >> 24 & 3, back(o) if back else o))
    return out


def compare(a, b):
    """a, b: sets of split(). -> ({instruction: places outside}, {instruction: (places only b reads, places only a reads)})"""
    outside, other = {}, {}
    for p, _w, o in b - a:
        if o < 0 or p < 0:
            outside.setdefault(p, set()).add(o)
        else:
            other.setdefault(p, (set(), set()))[0].add(o)
    lost = a - b
    for p, _w, o in lost:
        if p not in outside:                # there the right place is lacking because the wrong one was read
            other.setdefault(p, (set(), set()))[1].add(o)
    return outside, other


def show(o):
    if o >= RAM:
        return "RAM %02X:%04X" % (o >> 16 & 0xFF, o & 0xFFFF)
    a = M.canon(o if o >= 0 else -1 - o)
    return "%02X:%04X%s" % (a >> 16, a & 0xFFFF, "" if o >= 0 else " of the moved ROM")


def ranges(places):
    v = sorted(places)
    return show(v[0]) if len(v) == 1 else "%d places, %s to %s" % (len(v), show(v[0]), show(v[-1]))


def report(found, jobs, reads, sites, limit=40):
    """found: {(processor, instruction): {job: (outside, more, less)}}. -> lines"""
    out = []
    for title, pick in (("outside", lambda t: t[0]), ("other", lambda t: t[1] | t[2])):
        rows = [(k, {j: t for j, t in by.items() if pick(t)}) for k, by in sorted(found.items())]
        rows = [r for r in rows if r[1]]
        out.append("%s: %d instruction(s)" % (title, len(rows)))
        for (cpu, p), by in rows[:limit]:
            if title == "outside":
                text = "reads " + ranges(set().union(*(t[0] for t in by.values())))
            else:
                more, less = (set().union(*(t[i] for t in by.values())) for i in (1, 2))
                text = "; ".join(x for x in (more and "also reads " + ranges(more), less and "does not read " + ranges(less)) if x)
            out.append("  %s%s  %s; in %d job(s): %s" % (show(p), " (SA-1)" if cpu == "sa1" else "", text, len(by), ", ".join(sorted(by)[:4])))
        if len(rows) > limit:
            out.append("  and %d more (--limit)" % (len(rows) - limit))
    out.append("%d job(s): %d instructions of the moved ROM read %d places of the ROM" % (jobs, sites, reads))
    return out


def worker(queue, done, out, number):
    import numpy as np
    from snesdis.emu import jobs, mesen, tracer
    m = mesen.Mesen(os.path.join(out, "home%d" % number))
    while True:
        item = queue.get()
        if item is None:
            break
        job, side, rom, state = item
        t = None
        try:
            jobs.use_rom(rom)
            m.set_port2(job.get("port2", "none"))
            m.load(rom)
            t = tracer.Tracer(rom)
            r = jobs.run_job(m, dict(job, state=state) if state else job, t, timeout=3600)
            acc, t = t.finish(), None
            none = acc.romread[:0]
            np.savez_compressed(path_of(out, job["id"], side), main=acc.romread, sa1=acc.sa1.romread if acc.sa1 is not None else none)
            done.put((job["id"], side, r.get("crash") and "ran wild at %s" % r["crash"]))
        except Exception as e:              # noqa: BLE001  the next job goes on
            if t is not None:
                t.abort()
            done.put((job["id"], side, repr(e)))
    m.close()


def path_of(out, jid, side):
    return os.path.join(out, "%s.%s.npz" % (jid, side))


def play(js, roms, states, out, workers):
    """-> {job id: why it says nothing}"""
    queue, done, bad = mp.Queue(), mp.Queue(), {}
    for j in sorted(js, key=lambda j: -j["frames"]):
        for side, (name, rom) in roms.items():
            st = j.get("state") if not j.get("sram") else None
            queue.put((j, side, rom, os.path.abspath(os.path.join(states, name, os.path.basename(st))) if st else None))
    ps = [mp.Process(target=worker, args=(queue, done, out, n)) for n in range(workers)]
    for p in ps:
        queue.put(None)
        p.start()
    for _ in range(2 * len(js)):
        jid, side, why = done.get()
        if why:
            bad[jid] = "%s: %s" % (roms[side][0], why)
    for p in ps:
        p.join()
    return bad


def main(argv=None):
    import numpy as np
    from snesdis.emu import diverge, jobcmp
    ap = parser(__doc__)
    ap.add_argument("list", nargs="?")
    ap.add_argument("--sample", action="store_true", help="the jobs of the profile's sample")
    ap.add_argument("--b", required=True, metavar="NAME=ROM", help="the moved ROM, with shift-map.tsv beside it; NAME is its folder in DIR")
    ap.add_argument("--states", required=True, metavar="DIR")
    ap.add_argument("--ids", help="ID,ID... or @FILE")
    ap.add_argument("--out", default=os.path.join(ROOT, "build", "emu", "samereads"))
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--limit", type=int, default=40, help="instructions to print in each list")
    ap.add_argument("--strict", action="store_true", help="what is under `other` counts too: for a layout that keeps the timing")
    a = ap.parse_args(argv)
    if not a.sample and not a.list:
        raise SystemExit("a job list, or --sample")
    js = jobcmp.load_list(jobcmp.list_path(a))
    want = jobcmp.want_ids(a.ids) if a.ids else None
    if want is not None:
        lacking = set(want) - {j["id"] for j in js}
        if lacking:
            raise SystemExit("not in the list: %s" % ", ".join(sorted(lacking)))
        js = [j for j in js if j["id"] in set(want)]
    (name, rom), = jobcmp.parse_b([a.b]).items()
    out = os.path.abspath(a.out)
    os.makedirs(out, exist_ok=True)
    back = diverge.Back(rom)
    bad = play(js, {"a": ("base", ROM), "b": (name, os.path.abspath(rom))}, a.states, out, a.workers)
    found, reads, sites = {}, 0, set()
    for j in js:
        jid = j["id"]
        if jid in bad:
            continue
        with np.load(path_of(out, jid, "a")) as x, np.load(path_of(out, jid, "b")) as y:
            for cpu in ("main", "sa1"):
                was, now = split(x[cpu]), split(y[cpu], back)
                reads += len(now)
                sites |= {(cpu, t[0]) for t in now}
                outside, other = compare(was, now)
                for p in set(outside) | set(other):
                    found.setdefault((cpu, p), {})[jid] = (outside.get(p, set()),) + other.get(p, (set(), set()))
    for jid, why in sorted(bad.items()):
        print("NOT COMPARED %s on %s" % (jid, why))
    print("\n".join(report(found, len(js) - len(bad), reads, len(sites), a.limit)))
    wrong = any(t[0] for by in found.values() for t in by.values())
    return int(bool(bad) or wrong or a.strict and bool(found))


if __name__ == "__main__":
    sys.exit(main())

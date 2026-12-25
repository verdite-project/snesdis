"""batch.py -- run many jobs (jobs.py) on up to 3 traced emulators, merging coverage as it goes.

    python tools/emu/batch.py run NAME [--workers 3] [--flush-every 12] [--job-timeout 900]
    python tools/emu/batch.py status NAME

Jobs come from build/emu/batch/NAME/jobs.jsonl (one JSON job per line, see jobs.py; the
generators in warps.py / events.py write them). Everything the batch writes is in
build/emu/batch/NAME/:

    results.jsonl   one line per finished job (maps reached, whether the action fired, ...)
    done.txt        ids of jobs whose coverage has been written and merged
    failed.txt      ids of jobs that killed their worker twice (with the reason)
    chunks.txt      coverage chunks written: path, set, job ids
    log.txt         progress

Each worker process owns one emulator and one trace reducer (tracer.py). Every
--flush-every jobs it writes the trace of those jobs as one coverage chunk,
build/emu/coverage/NAME_kGGG_cNNN.cov.tsv / .romread.tsv / .cdl, with a `set` header line
(`legit` or `forced`, from the jobs), and the driver merges the chunk at once into
merged.cov.tsv (set legit) or merged_forced.cov.tsv (set forced), writing new files and
renaming them over the old ones, so the merged files are complete and valid at any moment.

A worker that dies (crash, emulator hang past --job-timeout, the core's exit hook) loses
only its unflushed jobs: they go back in the queue, the job that was running counts an
attempt, a job with two attempts is written to failed.txt, and a new worker is started.
The run can be stopped at any time (Ctrl-C, or create build/emu/batch/NAME/STOP: the
workers flush and exit) and resumed with the same command: done jobs are skipped.
"""
import argparse
import json
import multiprocessing as mp
import os
import sys
import time

from snesdis.emu.env import ROM, ROOT
BATCH_DIR = os.path.join(ROOT, "build", "emu", "batch")


def worker_main(gen, wid, rom, name, flush_every, task_q, res_q, port2):
    import numpy as np
    from snesdis.emu import coverage
    from snesdis.emu import jobs
    from snesdis.emu import mesen
    from snesdis.emu import tracer as tracer_mod
    tr = None
    try:
        jobs.use_rom(rom)
        tr = tracer_mod.Tracer(rom)
        res_q.put(("tracer_pid", wid, tr.proc.pid))
        m = mesen.Mesen(os.path.join(BATCH_DIR, name, "home_k%03d" % gen), port2=port2)
        m.load(rom)
        cdl = np.zeros(m.dll.GetMemorySize(mesen.MEM_PRGROM), dtype=np.uint8)
        pending, cur_set, nchunk = [], None, 0

        def flush():
            nonlocal tr, cdl, pending, nchunk
            if not pending:
                return
            acc = tr.finish()
            nchunk += 1
            base = os.path.join(coverage.COV_DIR, "%s_k%03d_c%03d" % (name, gen, nchunk))
            acc.write_tsv(base + ".cov.tsv", header=[
                "batch %s worker %d" % (name, gen), "set %s" % cur_set, "rom %s" % os.path.basename(rom),
                "rom_sha1 %s" % coverage.rom_sha1(rom), "jobs %s" % ",".join(pending)])
            acc.write_romread(base + ".romread.tsv")
            cdl.tofile(base + ".cdl")
            res_q.put(("chunk", wid, base + ".cov.tsv", cur_set, list(pending)))
            pending = []
            cdl = np.zeros_like(cdl)
            tr = tracer_mod.Tracer(rom)
            res_q.put(("tracer_pid", wid, tr.proc.pid))

        res_q.put(("ready", wid))
        while True:
            task = task_q.get()
            if task[0] == "stop":
                flush()
                break
            job = task[1]
            jset = job.get("set", "legit")
            if cur_set is not None and jset != cur_set:
                flush()
            cur_set = jset
            m.reset_cdl()
            res = jobs.run_job(m, job, tr, timeout=task[2])
            cdl |= np.frombuffer(m.cdl(), dtype=np.uint8)
            pending.append(job["id"])
            res_q.put(("result", wid, res))
            if len(pending) >= flush_every:
                flush()
            res_q.put(("ready", wid))
        tr.cmd_q.put(("finish",))          # the fresh tracer of the last flush: let it exit
        m.close()
        res_q.put(("exited", wid))
    except BaseException:
        import traceback
        res_q.put(("error", wid, traceback.format_exc()))
        if tr is not None:
            tr.abort()
        raise


def _read_ids(path):
    out = set()
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            for line in f:
                t = line.split("\t")[0].strip()
                if t:
                    out.add(t)
    return out


def _kill(pid):
    """End a process this batch started (worker or its trace reducer)."""
    try:
        import ctypes
        k = ctypes.windll.kernel32
        h = k.OpenProcess(1, False, pid)          # PROCESS_TERMINATE
        if h:
            k.TerminateProcess(h, 9)
            k.CloseHandle(h)
    except Exception:
        pass


def run(args):
    from snesdis.emu import coverage
    rom = os.path.abspath(args.rom)
    base = os.path.join(BATCH_DIR, args.name)
    jobs_all = []
    with open(os.path.join(base, "jobs.jsonl"), encoding="utf-8") as f:
        for line in f:
            if line.strip():
                jobs_all.append(json.loads(line))
    done = _read_ids(os.path.join(base, "done.txt"))
    failed = _read_ids(os.path.join(base, "failed.txt"))
    queue = [j for j in jobs_all if j["id"] not in done and j["id"] not in failed]
    attempts = {}
    logf = open(os.path.join(base, "log.txt"), "a", encoding="utf-8")
    stop_file = os.path.join(base, "STOP")
    if os.path.exists(stop_file):
        os.remove(stop_file)

    def say(s):
        s = time.strftime("%H:%M:%S ") + s
        print(s, flush=True)
        logf.write(s + "\n")
        logf.flush()

    say("batch %s: %d jobs, %d done, %d failed, %d to run" % (args.name, len(jobs_all), len(done), len(failed), len(queue)))
    if not queue:
        return 0
    ctx = mp.get_context("spawn")
    res_q = ctx.Queue()
    gen_counter = [0]
    if os.path.exists(os.path.join(base, "gen.txt")):
        gen_counter[0] = int(open(os.path.join(base, "gen.txt")).read().strip() or 0)
    workers = {}      # wid -> dict(proc, q, job, since, unflushed, tracer_pids)

    def spawn(wid):
        gen_counter[0] += 1
        with open(os.path.join(base, "gen.txt"), "w") as f:
            f.write(str(gen_counter[0]))
        q = ctx.Queue()
        p = ctx.Process(target=worker_main, args=(gen_counter[0], wid, rom, args.name, args.flush_every, q, res_q, args.port2))
        p.start()
        workers[wid] = {"proc": p, "q": q, "job": None, "since": time.time(), "unflushed": [], "tracers": set(),
                        "stopping": False}

    def lost(wid, why):
        w = workers.pop(wid)
        if w["proc"].is_alive():
            _kill(w["proc"].pid)
        for pid in w["tracers"]:
            _kill(pid)
        back = [j for j in w["unflushed"]]
        if w["job"] is not None:
            j = w["job"]
            attempts[j["id"]] = attempts.get(j["id"], 0) + 1
            if attempts[j["id"]] >= 2:
                with open(os.path.join(base, "failed.txt"), "a", encoding="utf-8") as f:
                    f.write("%s\t%s\n" % (j["id"], why.strip().splitlines()[-1][:200] if why.strip() else "died"))
                say("job %s failed twice: dropped" % j["id"])
            else:
                back.append(j)
        queue[:0] = back
        say("worker %d lost (%s); %d jobs back in the queue" % (wid, why.strip().splitlines()[-1][:160] if why.strip() else "died", len(back)))

    for wid in range(min(args.workers, 6)):
        spawn(wid)
    t0 = time.time()
    nres = 0
    stopping = False
    try:
        while workers:
            try:
                r = res_q.get(timeout=5)
            except Exception:
                r = None
            now = time.time()
            if r is None:
                for wid, w in list(workers.items()):
                    if not w["proc"].is_alive():
                        lost(wid, "process ended, exit code %s" % w["proc"].exitcode)
                        if queue and not stopping:
                            spawn(wid)
                    elif w["job"] is not None and now - w["since"] > args.job_timeout:
                        lost(wid, "job %s ran over %d s" % (w["job"]["id"], args.job_timeout))
                        if queue and not stopping:
                            spawn(wid)
                if os.path.exists(stop_file) and not stopping:
                    stopping = True
                    say("STOP file: finishing")
                    for w in workers.values():
                        if w["job"] is None and not w["stopping"]:
                            w["q"].put(("stop",))
                            w["stopping"] = True
                continue
            kind, wid = r[0], r[1]
            w = workers.get(wid)
            if w is None:
                continue
            if kind == "tracer_pid":
                w["tracers"].add(r[2])
            elif kind == "result":
                res = r[2]
                w["unflushed"].append(w["job"])
                w["job"] = None
                nres += 1
                with open(os.path.join(base, "results.jsonl"), "a", encoding="utf-8") as f:
                    f.write(json.dumps(res) + "\n")
                if nres % 10 == 0:
                    el = now - t0
                    say("%d results in %.1f min (%d queued)" % (nres, el / 60, len(queue)))
            elif kind == "chunk":
                path, cset, ids = r[2], r[3], r[4]
                target = coverage.MERGED if cset == "legit" else coverage.MERGED_FORCED
                t1 = time.time()
                n = coverage.merge_into(target, [path])
                with open(os.path.join(base, "chunks.txt"), "a", encoding="utf-8") as f:
                    f.write("%s\t%s\t%s\n" % (os.path.basename(path), cset, ",".join(ids)))
                with open(os.path.join(base, "done.txt"), "a", encoding="utf-8") as f:
                    for i in ids:
                        f.write(i + "\n")
                idset = set(ids)
                w["unflushed"] = [j for j in w["unflushed"] if j["id"] not in idset]
                w["tracers"] = set()
                say("chunk %s (%d jobs, %s) merged into %s: %d addresses (%.1f s)" % (
                    os.path.basename(path), len(ids), cset, os.path.basename(target), n, time.time() - t1))
            elif kind == "ready":
                if os.path.exists(stop_file):
                    stopping = True
                if queue and not stopping:
                    j = queue.pop(0)
                    w["job"], w["since"] = j, now
                    w["q"].put(("job", j, args.job_timeout - 60))
                elif not w["stopping"]:
                    w["q"].put(("stop",))
                    w["stopping"] = True
            elif kind == "error":
                lost(wid, r[2])
                if queue and not stopping:
                    spawn(wid)
            elif kind == "exited":
                w["proc"].join(30)
                for pid in w["tracers"]:
                    _kill(pid)
                workers.pop(wid)
    except KeyboardInterrupt:
        say("interrupted: ending workers (unflushed jobs will rerun on resume)")
        for wid, w in list(workers.items()):
            _kill(w["proc"].pid)
            for pid in w["tracers"]:
                _kill(pid)
        return 1
    say("batch %s finished: %d results in %.1f min" % (args.name, nres, (time.time() - t0) / 60))
    return 0


def status(args):
    base = os.path.join(BATCH_DIR, args.name)
    n = sum(1 for line in open(os.path.join(base, "jobs.jsonl"), encoding="utf-8") if line.strip())
    print("%s: %d jobs, %d done, %d failed" % (args.name, n, len(_read_ids(os.path.join(base, "done.txt"))),
                                               len(_read_ids(os.path.join(base, "failed.txt")))))


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("run")
    a.add_argument("name")
    a.add_argument("--rom", default=ROM)
    a.add_argument("--workers", type=int, default=3)
    a.add_argument("--flush-every", type=int, default=12)
    a.add_argument("--job-timeout", type=int, default=900)
    a.add_argument("--port2", action="store_true", help="plug a second pad into port 2")
    s = sub.add_parser("status")
    s.add_argument("name")
    args = ap.parse_args(argv)
    if args.cmd == "run":
        if args.workers > 6:
            raise SystemExit("at most 6 emulator instances")
        return run(args)
    return status(args)

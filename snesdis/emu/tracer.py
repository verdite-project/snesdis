"""tracer.py -- receive the emulator's instruction trace through a named pipe and reduce it.

The core's trace logger can only write to a "file". At about 0.6 MB per frame that would
be hundreds of gigabytes of disk writes for a long session, so the file is a Windows named
pipe instead: a worker process owns the reading end, cuts the byte stream into blocks of
whole rows, reduces each block with traceagg.parse_rows and merges the result into one
coverage.Acc. Nothing touches the disk, and the pipe gives back-pressure for free (the
emulator waits when the reducer is behind).

    t = Tracer(rom_path)             # starts the worker process (before or after the DLL loads)
    t.begin(m, e_init)               # start a segment: m = mesen.Mesen, e_init = current E flag
    ... m.run(...) ...
    t.end(m)                         # end of the segment (also call before loading a savestate)
    acc = t.finish()                 # coverage.Acc with everything seen

A segment is one uninterrupted stretch of execution. Segments matter because two things
are inferred from row order: the E flag (from XCE) and the successor of RTS/RTL.

With an SA-1 the rows of both processors arrive in one stream. They are taken apart first, so
row order means the order of one processor, and what the SA-1 did is an Acc of its own, acc.sa1.
"""
import multiprocessing as mp
import os
import queue
import threading

from snesdis.emu.env import M, P

BLOCK_ROWS = 1 << 20          # rows per reduction block (about 48 MB of text)


def _vectors(rom_path):
    with open(rom_path, "rb") as f:
        f.seek(M.vectors)
        v = f.read(28)
    out = set()
    for i in range(0, 28, 2):
        w = v[i] | (v[i + 1] << 8)
        if w:
            out.add(w)
    return tuple(sorted(out))


def _worker(pipe_name, vectors, cmd_q, res_q):
    import ctypes
    import _winapi
    import numpy as np
    from snesdis.emu import traceagg
    from snesdis.emu import coverage
    acc = coverage.Acc()
    row = traceagg.ROW
    handle = None
    try:
        while True:
            cmd = cmd_q.get()
            if cmd[0] == "finish":
                res_q.put(("acc", acc))
                return
            e, e_sa1 = cmd[1], cmd[2]               # e_sa1: None without an SA-1
            # A new pipe instance for every segment: a new instance accepts a client from the
            # moment it exists, so the emulator may open it at any time after "ready" and
            # ConnectNamedPipe then just waits for (or confirms) that client. A re-used,
            # disconnected instance refuses clients (ERROR_PIPE_BUSY) until ConnectNamedPipe is
            # called, and a client that lost that race left the segment untraced and this
            # process waiting for ever (seen once in about 450 segments).
            handle = _winapi.CreateNamedPipe(pipe_name, 1, 0, 1, 1 << 20, 1 << 23, 0, 0)   # inbound, byte mode
            res_q.put(("ready",))
            try:
                _winapi.ConnectNamedPipe(handle, overlapped=False)
            except OSError as ex:
                if ex.winerror != 535:               # ERROR_PIPE_CONNECTED: client got there first
                    raise
            blocks = queue.Queue(maxsize=3)
            err = []

            def reduce_loop():
                nonlocal e, e_sa1
                try:
                    while True:
                        b = blocks.get()
                        if b is None:
                            return
                        raw = np.frombuffer(b, dtype=np.uint8)
                        if e_sa1 is not None:
                            raw, second = traceagg.split(raw)
                            r = traceagg.parse_rows(second, e_sa1, sa1=True)
                            e_sa1 = r["e_end"]
                            acc.of_sa1().add(r)
                        r = traceagg.parse_rows(raw, e, vectors, by_stack=e_sa1 is not None)
                        e = r["e_end"]
                        acc.add(r)
                except BaseException as ex:          # keep draining so the emulator is not blocked
                    err.append(ex)
                    while blocks.get() is not None:
                        pass
            th = threading.Thread(target=reduce_loop)
            th.start()
            buf = bytearray()
            want = BLOCK_ROWS * row
            rows = 0
            while True:
                try:
                    data, _ = _winapi.ReadFile(handle, 1 << 22)
                except (BrokenPipeError, OSError):
                    break
                if not data:
                    break
                buf += data
                if len(buf) >= want:
                    cut = (len(buf) // row) * row
                    blocks.put(bytes(buf[:cut]))
                    rows += cut // row
                    del buf[:cut]
            cut = (len(buf) // row) * row
            if cut:
                blocks.put(bytes(buf[:cut]))
                rows += cut // row
            blocks.put(None)
            th.join()
            ctypes.windll.kernel32.DisconnectNamedPipe(ctypes.c_void_p(handle))
            _winapi.CloseHandle(handle)
            handle = None
            if err:
                res_q.put(("error", repr(err[0])))
                return
            res_q.put(("segdone", rows))
    except BaseException as ex:
        res_q.put(("error", repr(ex)))
    finally:
        if handle is not None:
            _winapi.CloseHandle(handle)


class Tracer:
    _n = 0

    def __init__(self, rom_path):
        ctx = mp.get_context("spawn")
        Tracer._n += 1
        self.pipe = r"\\.\pipe\%strace_%d_%d" % (P.name, os.getpid(), Tracer._n)
        self.cmd_q, self.res_q = ctx.Queue(), ctx.Queue()
        self.proc = ctx.Process(target=_worker, args=(self.pipe, _vectors(rom_path), self.cmd_q, self.res_q), daemon=True)
        self.proc.start()
        self.active = False
        self.rows = 0

    def _get(self, timeout=600):
        r = self.res_q.get(timeout=timeout)
        if r[0] == "error":
            raise RuntimeError("trace worker: " + r[1])
        return r

    def begin(self, m, e_init):
        from snesdis.emu import mesen, traceagg
        self.cmd_q.put(("seg", int(e_init), int(m.cpu(mesen.CPU_SA1).EmulationMode) if m.sa1 else None))
        self._get()                                  # "ready": the pipe is listening
        m.trace_both(traceagg.TRACE_FORMAT, traceagg.MARK)
        m.dll.StartLogTraceToFile(self.pipe.encode("ascii"))
        m._trace_on = True
        self.active = True

    def end(self, m):
        if not self.active:
            return
        m.trace_stop()                               # closes the pipe's writing end
        self.rows += self._get()[1]
        self.active = False

    def finish(self):
        self.cmd_q.put(("finish",))
        r = self._get()
        self.proc.join(30)
        return r[1]

    def abort(self):
        if self.proc.is_alive():
            self.proc.terminate()                    # our own child process only

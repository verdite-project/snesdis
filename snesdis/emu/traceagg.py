"""traceagg.py -- turn raw emulator trace chunks into per-address observations.

The emulator's trace logger writes one fixed-width text row per executed main-CPU
instruction (state *before* the instruction runs). tracer.py receives that stream through a
named pipe (nothing is written to disk) and hands it here in blocks of whole rows; each
block is parsed with numpy and reduced to small sorted arrays, which coverage.py merges and
writes as text.

Trace format (set in run.py, must match ROW/columns below):

    [ByteCode,11] [P,2h] [SP,4h] [D,4h] [DB,2h][EffectiveAddress,10][Align,45]

which the core prefixes with the 6-digit PC and two spaces:

    col  0- 5  PC (K:PC, 24-bit, as executed: mirror banks are not folded)
    col  8-18  instruction bytes "XX XX XX XX", blank padded (1-4 bytes)
    col 20-21  P
    col 23-26  S
    col 28-31  D
    col 33-34  DB
    col 35-44  " [$XXXXXX]" effective address, or blanks
    col 45     newline

The effective address column is, per the core (SnesDisUtils::GetEffectiveAddress):
  * memory operands (direct page, absolute, indexed, indirect, stack relative): the first
    address read or written, fully resolved to 24 bits;
  * 3-byte jumps and calls (JMP a, JSR a, BRL, JMP (a), JMP (a,X), JSR (a,X), JML [a]): the
    destination K:PC;
  * nothing for immediate, implied, stack, relative, long absolute and block-move modes.

The emulation flag E is not in P. It is reconstructed from the XCE instructions in the
stream (new E = carry before XCE) starting from the value the host read at the chunk start.
"""
import numpy as np

from snesdis.emu.env import M

ROW = 46
TRACE_FORMAT = "[ByteCode,11] [P,2h] [SP,4h] [D,4h] [DB,2h][EffectiveAddress,10][Align,45]"

OP_XCE = 0xFB
CALL_OPS = (0x20, 0x22, 0xFC)                 # JSR a, JSL al, JSR (a,X)
IJMP_OPS = (0x6C, 0x7C, 0xDC, 0xFC)           # JMP (a), JMP (a,X), JML [a], JSR (a,X)
RET_OPS = (0x60, 0x6B)                        # RTS, RTL
JUMP_EA_OPS = (0x4C, 0x20, 0x82) + IJMP_OPS   # EA column holds a code address, not data
# memory operands whose width follows the X flag (index register loads/stores/compares)
XWIDTH_OPS = (0xA6, 0xB6, 0xAE, 0xBE, 0xA4, 0xB4, 0xAC, 0xBC, 0x86, 0x96, 0x8E, 0x84, 0x94, 0x8C,
              0xE4, 0xEC, 0xC4, 0xCC)
WIDTH2_OPS = (0xD4,)                          # PEI (dp): always 16-bit

_HEX = np.zeros(256, dtype=np.uint32)
for _c in "0123456789ABCDEF":
    _HEX[ord(_c)] = int(_c, 16)
for _c in "abcdef":
    _HEX[ord(_c)] = int(_c, 16)


def _hexcols(a, first, ndigits):
    v = np.zeros(a.shape[0], dtype=np.uint32)
    for i in range(ndigits):
        v = (v << np.uint32(4)) | _HEX[a[:, first + i]]
    return v


def _isin_ops(op, ops):
    lut = np.zeros(256, dtype=bool)
    lut[list(ops)] = True
    return lut[op]


def rom_offset_array(addr):
    """Returns (is_rom, offset) for an array of 24-bit CPU addresses."""
    return M.rom_off_array(addr)


def parse_chunk(path, e_init=0, vectors=()):
    """Reduce one trace file (see parse_rows)."""
    return parse_rows(np.fromfile(path, dtype=np.uint8), e_init, vectors, path)


def parse_rows(raw, e_init=0, vectors=(), what="trace"):
    """Reduce a block of whole trace rows (uint8 array). Returns a dict of numpy arrays
    (see keys below) plus 'rows' and 'e_end' (the emulation flag after the last row).
    `vectors` = interrupt entry addresses (24-bit) to ignore as the successor of a return
    instruction."""
    n = raw.size // ROW
    if n == 0:
        return {"rows": 0, "e_end": e_init}
    if raw.size % ROW:
        raise ValueError("%s: size %d is not a multiple of the row width" % (what, raw.size))
    a = raw.reshape(n, ROW)
    if not ((a[:, ROW - 1] == 10).all() and (a[:, 6] == 32).all() and (a[:, 19] == 32).all()):
        raise ValueError("%s: unexpected trace row layout" % what)

    pc = _hexcols(a, 0, 6)
    b0 = _hexcols(a, 8, 2)
    has1 = a[:, 11] != 32
    has2 = a[:, 14] != 32
    has3 = a[:, 17] != 32
    b1 = np.where(has1, _hexcols(a, 11, 2), 0).astype(np.uint32)
    b2 = np.where(has2, _hexcols(a, 14, 2), 0).astype(np.uint32)
    b3 = np.where(has3, _hexcols(a, 17, 2), 0).astype(np.uint32)
    nb = (1 + has1.astype(np.uint32) + has2 + has3).astype(np.uint64)
    ps = _hexcols(a, 20, 2)
    sp = _hexcols(a, 23, 4)
    dreg = _hexcols(a, 28, 4)
    db = _hexcols(a, 33, 2)
    has_ea = a[:, 36] == ord("[")
    ea = _hexcols(a, 38, 6)
    del a
    op = b0.astype(np.uint8)
    pc64 = pc.astype(np.uint64)

    # ---- emulation flag ------------------------------------------------------------
    xce = np.flatnonzero(op == OP_XCE)
    if xce.size:
        vals = np.concatenate(([e_init], (ps[xce] & 1))).astype(np.uint64)
        bounds = np.concatenate(([0], xce + 1, [n]))
        e = np.repeat(vals, np.diff(bounds))
        e_end = int(vals[-1])
    else:
        e = np.full(n, e_init, dtype=np.uint64)
        e_end = e_init
    m = ((ps >> 5) & 1).astype(np.uint64)
    x = ((ps >> 4) & 1).astype(np.uint64)

    out = {"rows": n, "e_end": e_end}
    # executed (pc, e, m, x) with counts
    k, c = np.unique((pc64 << np.uint64(3)) | (e << np.uint64(2)) | (m << np.uint64(1)) | x, return_counts=True)
    out["exec_k"], out["exec_c"] = k, c.astype(np.uint64)
    # instruction bytes as executed: pc<<35 | len<<32 | b3 b2 b1 b0
    byt = (b0 | (b1 << np.uint32(8)) | (b2 << np.uint32(16)) | (b3 << np.uint32(24))).astype(np.uint64)
    out["bytes"] = np.unique((pc64 << np.uint64(35)) | (nb << np.uint64(32)) | byt)
    out["d"] = np.unique((pc64 << np.uint64(16)) | dreg)
    out["db"] = np.unique((pc64 << np.uint64(8)) | db)
    spk = np.unique((pc64 << np.uint64(16)) | sp)
    # keep only min and max S per pc (first and last of each group)
    g = spk >> np.uint64(16)
    first = np.r_[True, g[1:] != g[:-1]]
    last = np.r_[g[1:] != g[:-1], True]
    out["sp"] = spk[first | last]
    out["sp_pages"] = np.unique(sp >> np.uint32(8)).astype(np.uint32)

    is_jump_ea = _isin_ops(op, JUMP_EA_OPS)
    mem = has_ea & ~is_jump_ea
    ea64 = ea.astype(np.uint64)
    out["ea"] = np.unique((pc64[mem] << np.uint64(24)) | ea64[mem])
    ij = has_ea & _isin_ops(op, IJMP_OPS)
    out["ijmp"] = np.unique((pc64[ij] << np.uint64(24)) | ea64[ij])

    # returns: successor row's pc, unless that is an interrupt entry
    ret = _isin_ops(op, RET_OPS)
    ret[-1] = False
    ri = np.flatnonzero(ret)
    nxt = pc64[ri + 1] if ri.size else np.zeros(0, dtype=np.uint64)
    if len(vectors) and ri.size:
        ok = ~np.isin(nxt, np.array(list(vectors), dtype=np.uint64))
        ri, nxt = ri[ok], nxt[ok]
    out["ret"] = np.unique((pc64[ri] << np.uint64(24)) | nxt)

    # data reads/writes that land in ROM: off<<26 | width<<24 | pc
    is_rom, off = rom_offset_array(ea)
    rr = mem & is_rom
    width = np.where(_isin_ops(op, XWIDTH_OPS), 2 - x, 2 - m).astype(np.uint64)
    width[_isin_ops(op, WIDTH2_OPS)] = 2
    out["romread"] = np.unique((off[rr].astype(np.uint64) << np.uint64(26)) | (width[rr] << np.uint64(24)) | pc64[rr])
    return out


def _selftest(path):
    import time
    t = time.time()
    r = parse_chunk(path, 1)
    dt = time.time() - t
    print("rows %d in %.2fs (%.1f M rows/s)" % (r["rows"], dt, r["rows"] / dt / 1e6))
    for k, v in r.items():
        if hasattr(v, "size"):
            print("  %-8s %d" % (k, v.size))



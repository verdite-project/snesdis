"""ca65 source generator: Program (analysis.py) -> text of every source file.

    g = Generator(prog)
    files = g.generate()          # {relative path: text}; includes, linker config, sources
    g.slices                      # {relative .bin path: (image offset, length)} to cut from the ROM

Each source line is produced as (image offset or None, text) so that tools/show.py can print
the same text with addresses in the margin.
"""
import bisect
import os
import re

from snesdis import c816
from snesdis.model import packed, services, views
from snesdis import profile as gameprofile
from snesdis.c816 import OPS, to_off, canon, fa
from snesdis.mapping import IRAM, M
from snesdis.model import analysis
from snesdis.model.analysis import DP_MODES, ABS_MODES, LONG_MODES, AUTO_TOKEN_RE
from snesdis.build import shuffle
from snesdis import expr as exprmod
from snesdis import hardware

ROOT_DIR = gameprofile.current().root

COMMENT_COL = 40
RAW_INLINE_MAX = 16          # an untyped run this short inside a code file is written as .byte
# Typed data (bytes/words/longs/struct) is listed in the source only when it is a small table
# next to code; anything larger, or in a file without code, stays an .incbin so that no game
# content ends up in git (CLAUDE.md). Pointer tables are always written as label references.
TYPED_INLINE_MAX = 256
FREE_MIN = 16                # a trailing filler run at least this long is free space (linker fill)
FILL_MIN = 8                 # a run of one repeated $00/$FF byte at least this long is written as .res


FREE = ("filler", "unread", "behind", "guess")      # how a run of filler is judged (Generator._judge): room for padding,
KEPT = ("read", "label", "zeros")                   # or the end of a table


def long_form(E, V, P):
    """Expression for a 24-bit operand P that names label E (value V) through a mirror bank.
    The expression never starts with `(` (ca65 would read an indirect operand), and E is put in
    parentheses when it is compound: `&` binds tighter than `+` in ca65."""
    if V == P:
        return E
    if views.is_low(P) and M.rom_off(P) == M.rom_off(V):
        return views.low_text(E)
    if not E.replace("_", "").replace(":", "").isalnum():
        E = "(%s)" % E
    if (V | 0xC00000) == P:
        return "$C00000 | %s" % E
    if (V | 0x800000) == P:
        return "$800000 | %s" % E                     # the FastROM view of a bank $00-$7D
    for mask in M.mirror_masks:                       # $00-$3F, or (all of LoROM) $00-$7D: without the $80 bit
        if (V & (mask << 16 | 0xFFFF)) == P:
            return "$%02XFFFF & %s" % (mask, E)
    if ((V & 0x3FFFFF) | 0x400000) == P:
        return "$400000 | ($3FFFFF & %s)" % E
    if ((V & 0x3FFFFF) | 0x800000) == P:
        return "$800000 | ($3FFFFF & %s)" % E         # the FastROM view of a bank $C0-$FF
    return None


def far_statement(form, E, V, a24, old=0):
    """The line for a 24-bit pointer field that names a24, by the label expression E (value V); or None. form: that of a
    pointer that does not hold the address itself (model/packed.py), or None; old: its value, for the flags."""
    if form is not None:
        s = packed.statement(E, V, a24, form, old)
        return s and "    " + s
    f = long_form(E, V, a24)
    return f and "    .faraddr " + f


# comment of macros.inc: how an operand names another view of a label (long_form)
MIRROR_NOTE = {
    "hirom": [
        "; A label has the address its code runs at. The upper half of ROM banks $C0-$FF is also",
        "; visible in banks $00-$3F, and a few long operands name the other view of a label:",
        ";     Label | $C00000     the $C0-$FF view of a label that runs in $00-$3F",
        ";     Label & $3FFFFF     the $00-$3F view of a label that runs in $C0-$FF"],
    "lorom": [
        "; A label has the address its code runs at. Every ROM bank $80-$FF is also visible 128 banks",
        "; lower, and a long operand may name the other view of a label:",
        ";     Label | $800000     the $80-$FF view of a label that runs in $00-$7D",
        ";     Label & $7FFFFF     the $00-$7D view of a label that runs in $80-$FF"],
}
MIRROR_NOTE["exhirom"] = MIRROR_NOTE["hirom"][:1] + [
    "; visible in banks $80-$BF, and a long operand may name the other view of a label:",
    ";     $800000 | ($3FFFFF & Label)     the $80-$BF view of a label that runs in $C0-$FF",
    ";     Label & $3FFFFF                 the $00-$3F view of a label that runs in $40-$7D"]


MIRROR_NOTE["sa1"] = MIRROR_NOTE["hirom"][:1] + [
    "; visible in 32 KB pieces in the upper halves of banks $00-$3F and $80-$BF, at another place in the bank:"] + views.NOTE


def _hex(v, digits):
    return "$%0*X" % (digits, v)


class MoveError(Exception):
    pass


class Generator:
    block_starts = frozenset()               # offsets where a block of --shift shuffle starts
    _raw_cuts = None                         # sorted offsets where a piece of untyped data starts

    def __init__(self, prog, asset_files=None, shift=None, mod=None, out=None, moves=None):
        """asset_files: {(start off, end off): include path} for asset ranges whose built file
        is usable; ranges missing from it fall back to the ROM slice. None = trust every manifest.
        shift: layout changes for a shifted test build (see plan_layout), None for the real layout.
        mod: a tools/modbuild.py ModPlan for a modified build (codec ranges that differ from the
        ROM in content or size), None for the normal build.
        out: the mapping of an output ROM larger than the original (profile.Profile.expanded).
        moves: {source file: bank} of files that go into the banks this adds."""
        self.p = prog
        self.shift_spec = shift
        self.mod = mod
        self.out = out or M
        self.moves = moves or {}
        self.db = prog.db
        self.asset_files = asset_files
        self.slices = {}
        self.problems = prog.problems
        self.lab_offs = sorted(prog.labels)
        self.used_comments = set()
        self.used_operands = set()
        self.ctx_used = set()                # id() of context lines with view lists that changed an operand
        self.auto_rejected = {}              # address -> why: generated overrides (operands.auto.txt) that did not fit
        from snesdis.build import unreadfill
        self.fill_seen = unreadfill.load()   # {(start off, end off): True when the original never read it}
        self._emitted = set()
        self._frame_defs_done = set()        # offsets whose frame-name definitions are written
        self.block_starts = set()            # --shift shuffle: offsets where a block starts
        self.reach = None                    # (shuffle.py)
        self.sym_sites = set()               # instructions whose operand was written as an expression
        self.sym_data = set()                # offsets of pointer-table entries written as label references
        self.sym_data_size = {}              # their sizes where not 3
        self.numbers = gameprofile.current().numbers
        self.bank_at = {}                    # offset of a 16-bit one among parameters -> offset of the byte with its bank
        self.stats = {"insn_bytes": 0, "insn": 0, "table_bytes": 0, "typed_bytes": 0, "inline_bytes": 0,
                      "fill_bytes": 0, "incbin_bytes": 0, "asset_bytes": 0, "sym_operands": 0, "param_bytes": 0}
        self._segments()

    # ------------------------------------------------------------------ layout
    def _segments(self):
        """Memory areas: consecutive regions with the same bank and run bank share one area, which
        starts at a fixed address; a region marked `fixed` in db/modules.txt starts an area of its
        own (it must stay at its address). Inside an area nothing is pinned: the files follow each
        other, and free space at the end of the area (a trailing run of one filler byte) is not
        emitted but left to the linker's fill, so it absorbs growth."""
        self.areas = []           # [segment name, run start, size, image, fillval, [regions]]
        counts = {}
        prev = None
        for r in self.p.regions:
            key = (r.start >> 16, r.run, r.image)
            if prev is not None and prev[0] == key and prev[1] == r.off and not getattr(r, "fixed", False):
                r.segment = self.areas[-1][0]
                self.areas[-1][2] += r.offend - r.off
                self.areas[-1][5].append(r)
            else:
                n = counts.get((r.run, r.image), 0) + 1
                counts[(r.run, r.image)] = n
                base = "BANK_%02X" % r.run if r.image == "rom" else r.image.upper()
                name = base if n == 1 else "%s_%d" % (base, n)
                r.segment = name
                self.areas.append([name, r.off + r.delta, r.offend - r.off, r.image, 0xFF, [r]])
            prev = (key, r.offend)
        self.all_areas = list(self.areas)            # the linker configuration also holds the areas left empty
        if self.out is not M:
            self._expand()

    def _expand(self):
        """Areas for the banks the output has and the original has not, and the files that move there."""
        size = self.out.bank_size
        new = {self.out.canon(off) >> 16: (off, {}) for off in range(M.size, self.out.size, size)}     # {bank: (offset, {run bank: [region]})}
        by_path = {r.path: r for r in self.p.regions}
        for path, bank in self.moves.items():
            r = by_path.get(path)
            if r is None:
                raise MoveError("%s is not a file of db/modules.txt" % path)
            if bank not in new:
                raise MoveError("%s: bank $%02X is not one the larger ROM adds (%s)" % (
                    path, bank, " ".join("%02X" % b for b in new)))
            if getattr(r, "fixed", False) or r.image != "rom":
                raise MoveError("%s cannot move: it is %s" % (path, "`fixed`" if r.image == "rom" else "no part of the ROM"))
            # code that runs in a mirror of its bank keeps the distance: $8C for bank $CC is $B0 for bank $F0
            run = bank ^ (r.start >> 16) ^ r.run
            if self.out.rom_off(run << 16 | 0x8000) != self.out.rom_off(bank << 16 | 0x8000):
                raise MoveError("%s cannot move: it runs in bank $%02X, and $%02X would be no mirror of bank $%02X" % (path, r.run, run, bank))
            next(a for a in self.areas if r in a[5])[5].remove(r)
            new[bank][1].setdefault(run, []).append(r)
        names = {a[0] for a in self.areas}
        for bank, (off, files) in new.items():
            # an area for each half of a bank where files run in a mirror that shows the upper half alone
            room = min(size, self.out.size - off)
            whole = [run for run in files if self.out.whole_bank(run)] or [bank]
            half = [run for run in files if not self.out.whole_bank(run)]
            if len(whole) > 1 or len(half) > 1:
                raise MoveError("bank $%02X: %s run in different mirrors of it (%s); give each its own bank" % (
                    bank, " and ".join(rs[0].path for rs in files.values()), " ".join("$%02X" % run for run in files)))
            for run, at, end in ([(whole[0], 0, 0x8000), (half[0], 0x8000, room)] if half else [(whole[0], 0, room)]):
                name = "BANK_%02X" % run
                while name in names:
                    name += "_new"
                names.add(name)
                regs = files.get(run, [])
                area = [name, run << 16 | (0x8000 if size == 0x8000 else at), end - at, "rom", 0xFF, regs]
                for i, r in enumerate(regs):
                    r.segment = name
                    if sum(x.offend - x.off for x in regs[:i + 1]) > area[2]:
                        raise MoveError("%s does not fit into bank $%02X any more%s" % (r.path, bank, ": code that runs in bank $%02X has only the "
                                        "upper half" % half[0] if half else ""))
                self.all_areas.append(area)
        self.areas = [a for a in self.all_areas if a[5]]

    def end_room(self, area):
        """Bytes free at the end of an area: its trailing filler, and what files that moved away left."""
        last = area[5][-1]
        return area[2] - sum(r.offend - r.off for r in area[5]) + last.offend - self.stop.get(last.off, last.offend)

    def _unit_list(self):
        """The `unit` lines, and every call of a service with its parameters: [(start offset, end offset, file, line)], by start."""
        if getattr(self, "_units_of", None) is not self.db.units or self._units_count != len(self.db.units):
            self._units_of, self._units_count = self.db.units, len(self.db.units)
            self._edges = None
            us = [(to_off(s), e - s, f, l) for (s, e, f, l) in self.db.units]
            us = [(o, o + n, f, l) for (o, n, f, l) in us if o is not None]
            have = {(o, e) for (o, e, _f, _l) in us} | {(o, e - 1) for (o, e, _f, _l) in us}
            us += [(c.off, c.end, None, 0) for c in self.p.service_calls.values() if c.end > c.off + 2 and (c.off, c.end) not in have]
            self._units = sorted(us, key=lambda u: u[:2])
            self._unit_starts = [u[0] for u in self._units]
            self._unit_ends = set(u[1] for u in self._units)
            self._unit_longest = max((e - o for (o, e, _f, _l) in self._units if e - o <= 0x400), default=0)
            self._unit_big = [u for u in self._units if u[1] - u[0] > 0x400]
        return self._units

    def _units_near(self, lo, hi):
        """The units that overlap lo..hi (and perhaps some more)."""
        us = self._unit_list()
        i = bisect.bisect_left(self._unit_starts, lo - self._unit_longest)
        return us[i:bisect.bisect_left(self._unit_starts, hi, i)] + [u for u in self._unit_big if u[0] < lo - self._unit_longest and u[1] > lo]

    def _in_unit(self, fo, fe):
        """True when the fill run fo..fe overlaps a `unit` (db/seeds.txt): a unit moves only as one
        piece, so no byte inside it may be left out either."""
        return any(fo < ue and fe > uo for (uo, ue, _f, _l) in self._units_near(fo, fe))

    def _judge(self, o, e, start):
        """Is the run o..e of one $00/$FF byte unused space, or the end of a table (which looks the same)?
        `start`: where its first byte is, one before `o` when a label stands on it. It is free when it is
            filler   named by a `filler` line of db/seeds.txt,
            unread   never read by the original in the emulator (db/unread_fill.txt, or the log cdl=FILE),
            behind   right behind code, a `unit`, or typed or codec data: what comes before has a known end,
            guess    $FF behind untyped data. $FF is what empty ROM holds; the build names the run aloud;
        and it is kept with the data (KEPT) when it is
            read     read by the original in the emulator,
            label    pointed at: a label stands on its first byte,
            zeros    $00 behind untyped data: as likely the end of a table."""
        p = self.p
        if any(a <= o and e <= z for (a, z) in self._filler_ranges()):
            return "filler"
        cdl, seen = self.shift.get("cdl_bytes"), self.fill_seen.get((o, e))
        if cdl is not None and e <= len(cdl):
            seen = not any(cdl[o:e])
        if seen is not None:
            return "unread" if seen else "read"
        if start in p.labels:
            return "label"
        i = bisect.bisect_right(self._special_offs, o - 1) - 1
        if o and (p.kind[o - 1] != 0 or (i >= 0 and self._special[self._special_offs[i]][1] == o) or
                  self._unit_list() and o in self._unit_ends):
            return "behind"
        return "guess" if p.img[o] == 0xFF else "zeros"

    def _filler_ranges(self):
        return [(to_off(a), to_off(a) + (b - a)) for (a, b, _f, _l) in self.db.fillers if to_off(a) is not None]

    def _trailing_free(self, reg):
        """Start of the free space at the end of a region: a run of one $00/$FF byte that is not
        code, not typed or codec data, not in a `unit`, carries no label, and is not judged to be the end of a table
        (self.end_runs: {(start, end): why}). -> offset (reg.offend when none)."""
        p = self.p
        e = reg.offend
        if reg.offend > p.n or e <= reg.off:
            return e
        b = p.img[e - 1]
        if b not in (0x00, 0xFF):
            return e
        i = bisect.bisect_right(self._special_offs, e - 1) - 1
        lim = reg.off
        if i >= 0:
            ss = self._special_offs[i]
            lim = max(lim, self._special[ss][1])
            if self._special[ss][1] > e - 1:
                return e
        # the zeroes at the end of a `unit` belong to it: a table may end in them
        for (uo, ue, _f, _l) in self._units_near(lim, e):
            if uo < e and ue > lim:
                lim = min(e, ue)
        o = e
        while o > lim and p.kind[o - 1] == 0 and p.img[o - 1] == b and (o - 1) not in p.labels:
            o -= 1
        if e - o < FREE_MIN:
            return e
        for (a, z) in self._filler_ranges():
            if z == e and a > o and e - a >= FREE_MIN:       # only the end of the run is declared
                o = a
        labelled = o > lim and p.kind[o - 1] == 0 and p.img[o - 1] == b and (o - 1) in p.labels
        why = self.end_runs[(o, e)] = self._judge(o, e, o - 1 if labelled else o)
        return e if why in KEPT else o

    def _named_free(self, reg):
        """The same for a `filler` line whose bytes are no such run: an erased chip with random bits, or what is left of another version. Its bytes
        are left out only when a layout needs the room, since the linker cannot fill them in again. -> offset (reg.offend when none)."""
        p = self.p
        for (a, z) in self._filler_ranges():
            a = max(a, reg.off)
            if z == reg.offend <= p.n and z - a >= FREE_MIN and not any(p.kind[a:z]) and not self._in_unit(a, z):
                i = bisect.bisect_left(self.lab_offs, a)
                j = bisect.bisect_right(self._special_offs, z - 1) - 1
                if (i == len(self.lab_offs) or self.lab_offs[i] >= z) and (j < 0 or self._special[self._special_offs[j]][1] <= a):
                    return a
        return reg.offend

    def padding_run(self, fo, fe, stop):
        """How a fill run inside an area is judged when it is one that ends its file or is followed by code (only
        those may be padding without evidence), else None. `stop`: where its file ends."""
        if fe != stop and self.p.kind[fe] == 0 and not any(a <= fo and fe <= b for (a, b) in self._filler_ranges()):
            return None
        for (o, e), why in self.end_runs.items():
            if fe == e and why in KEPT:
                return why
        return self._judge(fo, fe, fo)

    def _edge_units(self):
        """`unit` lines that cross a bank edge: [(start offset, end offset, file, line)]."""
        self._unit_list()
        if self._edges is None:
            self._edges = [u for u in self._units if u[0] // M.bank_size != (u[1] - 1) // M.bank_size and u[1] <= M.size and u[2] is not None]
        return self._edges

    def edge_check(self):
        """Data that goes on in the next bank must stay in one piece in the ROM: the first half at the end of its
        bank, the second at the start of the next. -> ([error] for `unit` lines across an edge, [address] of the
        edges this layout parted where untyped data without a name goes on and no line says whether it is one block)"""
        p, size = self.p, M.bank_size

        def parted(e):
            a, b = self.map_offset(e - 1), self.map_offset(e)
            a, b = (None if v is None else self.out.rom_off(v) for v in (a, b))
            return None in (a, b) or b != a + 1

        errors, open_, inside = [], [], set()
        for (o, z, f, l) in self._edge_units():
            for e in range((o // size + 1) * size, z, size):
                inside.add(e)
                if parted(e):
                    errors.append("the unit %s-%s (%s:%d) goes over the bank edge at %s, and this layout parts its halves" % (
                        fa(canon(o)), fa(canon(z - 1) + 1), os.path.relpath(f, ROOT_DIR).replace("\\", "/"), l, fa(canon(e))))
        ends = {e for (_o, e) in self.end_runs}
        for e in range(size, M.size, size):
            if e not in inside and p.kind[e - 1] == 0 and p.kind[e] == 0 and e not in p.labels and e not in self._special and \
                    e not in ends and parted(e):
                open_.append(canon(e))
        return errors, open_

    def run_note(self, area, o, e, why):
        """What the build says about a run of filler that it used on its look alone, or did not use."""
        reg = self.p.region_of(o)
        i = bisect.bisect_right(self.lab_offs, o) - 1
        lab = self.lab_offs[i] if i >= 0 and self.lab_offs[i] >= reg.off else reg.off
        name = self.p.labels[lab].name if lab in self.p.labels else reg.path
        end = fa(canon(e - 1) + 1)
        what = "%s: the %d bytes of $%02X at %s-%s" % (area[0], e - o, self.p.img[o], fa(canon(o)), end)
        lines = "db/seeds.txt: `filler %s-%s` if nothing uses them, `unit %s-%s` if they end what starts at %s" % (
            fa(canon(o)), end, fa(canon(lab)), end, name)
        if why == "guess":
            return "%s are taken for unused space ON THEIR LOOK ALONE. Settle it in %s" % (what, lines)
        return "%s are NOT taken as room: %s. Settle it in %s" % (what, {
            "read": "the original was seen reading them", "label": "%s points at them" % name,
            "zeros": "a table that ends in zeros looks the same"}[why], lines)

    def area_notes(self, area, wanted):
        """run_note() of the free end of an area and of the fill runs that were shortened, when they were taken on
        their look; and, when room was `wanted`, of what was not taken."""
        out = []
        for reg in area[5]:
            for (o, e), why in self.end_runs.items():
                if reg.off <= o < e == reg.offend and (why == "guess" or wanted and why in KEPT):
                    out.append(self.run_note(area, o, e, why))
            if getattr(reg, "fixed", False):
                continue
            stop = self.stop.get(reg.off, reg.offend)
            for (fo, fe) in self._fill_runs(reg):
                if self._in_unit(fo, fe) or any(o < fe and fo < e for (o, e) in self.end_runs):
                    continue
                why = self.padding_run(fo, fe, stop)
                if why == "guess" and fo in self.shrink or wanted and why in KEPT:
                    out.append(self.run_note(area, fo, fe, why))
        return out

    def end_candidates(self):
        """The runs at the end of an area that need evidence before they are used: [(start off, end off)]."""
        return sorted(k for k, why in self.end_runs.items() if why not in ("filler", "behind") and k[0] < self.p.n)

    def plan_layout(self, shift=None):
        """Decide free space, and for a shifted build (`shift`: {"pad": N, "data": N, "rotate": bool})
        where padding goes, which fill runs shrink and which piece of each area moves to its end.
        Also computes self.pieces: [(orig off, orig end, new run address)] for every emitted byte."""
        p = self.p
        shift = shift or {}
        self.shift = shift
        self.end_runs = {}        # (start, end) of the fill run that ends an area -> how it is judged
        self.end_notes = []       # what the build has to say about them
        self.stop = {}            # region off -> offset where emission stops (free space follows)
        self.pads = {}            # offset -> bytes of padding emitted before the item there
        self.shrink = {}          # fill run start -> bytes left out of it
        self.rot_cut = {}         # region off -> offset from which the region continues in the main segment
        self.rot_three = {}       # area name -> (b0, b1, b2): b1..b2 goes in front of b0..b1 (rotate=N)
        self.rot_whole = set()    # region offs emitted entirely into the area's _ROT segment
        self.shuffled = {}        # area name -> what shuffle.plan() says about it
        self.block_starts = set() # offsets where one of its blocks starts
        self.shift_report = []
        for area in self.areas:
            regs = area[5]
            last = regs[-1]
            fs = self._trailing_free(last)
            self.stop[last.off] = fs
            free = self.end_room(area)
            growth = 0
            if self.mod is not None:            # what got longer needs the room first
                growth = sum(a.delta for a in self.mod.changed.values() if any(r.off <= a.o < r.offend for r in regs))
            stays = bool(shift.get("areas") and area[0] not in shift["areas"]) or area[0] in shift.get("without", ())
            named = self._named_free(last) if area[3] == "rom" and (shift and not stays or growth > free) else last.offend
            if named < fs:                      # not one run of one byte: the bytes are gone when the space is used
                self.stop[last.off] = fs = named
                self.end_runs[(fs, last.offend)] = "filler"
                free = self.end_room(area)
            elif last.offend > fs:
                area[4] = p.img[last.offend - 1]
            crowded, free = growth > free, max(0, free - max(0, growth))
            if area[3] != "rom":
                continue
            if stays:
                continue
            if shift.get("shuffle") is not None:
                parts = self.shuffled[area[0]] = shuffle.plan(self, area, shift)
                self.block_starts.update(o for x in parts for o in (x.starts if isinstance(x, shuffle.Run) else [x.off]))
                self._note_end(area, False, any(isinstance(x, shuffle.Run) and x.movable() for x in parts))
                continue
            # padding
            want = []
            if shift.get("pad"):
                for r in regs:
                    i = bisect.bisect_left(p.insn_offs, r.off)
                    if i < len(p.insn_offs) and p.insn_offs[i] < self.stop.get(r.off, r.offend):
                        want.append((p.insn_offs[i], shift["pad"]))
            if shift.get("data"):
                for r in regs:
                    j = bisect.bisect_left(self._special_offs, r.off)
                    while j < len(self._special_offs) and self._special_offs[j] < self.stop.get(r.off, r.offend):
                        o = self._special_offs[j]
                        if p.kind[o - 1] == 0 or o == r.off:
                            want.append((o, shift["data"]))
                        j += 1
            # a `fixed` file keeps its address and its layout: nothing is inserted in front of it or in it
            if shift.get("at"):
                want = [(o, n) for (o, n) in want if canon(o) in shift["at"]]
            fixed_regs = [(r.off, r.offend) for r in regs if getattr(r, "fixed", False)]
            want = [(o, n) for (o, n) in want if not any(a <= o < e for (a, e) in fixed_regs) and
                    not any(uo < o < ue for (uo, ue, _f, _l) in self._units_near(o, o + 1))]     # padding before a unit is fine
            # nothing inside the span of a short branch (code with data between the branch and its target)
            spans = self._branch_spans(regs)
            want = [(o, n) for (o, n) in want if not any(a < o <= e for (a, e) in spans)]
            # data that goes on in the next bank must stay at the end of this one
            across = [(o, z) for (o, z, _f, _l) in self._edge_units() if o < last.offend and z > regs[0].off]
            if any(z > last.offend for (_o, z) in across):
                want = []
            if crowded and want:                                 # (then it takes the fill runs too)
                self.shift_report.append((area[0], "no room", len(want), sum(n for (_o, n) in want), 0))
                want = []
            need = sum(n for (_o, n) in want)
            wanted = need > free                                 # more room than the end of the area gives
            if need:
                budget = free
                shrinks = {}
                if budget < need:
                    # take the rest from fill runs inside the area (largest first), keeping one byte
                    fills = []
                    cdl = shift.get("cdl_bytes")
                    unread = shift.get("unread")
                    for (fo, fe, evidence) in self.pad_fill_runs(regs):
                        if evidence and not (
                                (cdl is not None and fe <= len(cdl) and not any(cdl[fo:fe])) or
                                (cdl is None and unread is not None and (fo, fe) in unread)):
                            continue
                        fills.append((fe - fo, fo))
                    for (ln, fo) in sorted(fills, reverse=True):
                        if budget >= need:
                            break
                        k = min(ln - 1, need - budget)
                        shrinks[fo] = k
                        budget += k
                if budget < need and budget > 0:
                    # not room for all: keep the insertions that fit (in address order) so that
                    # every area with any room is shifted, then take only the fill bytes they need
                    keep, total = [], 0
                    for (o, n) in sorted(want):
                        if total + n <= budget:
                            keep.append((o, n))
                            total += n
                    if keep:
                        want, need = keep, total
                        budget, shrinks = free, {}
                        for (ln, fo) in sorted(fills, reverse=True):
                            if budget >= need:
                                break
                            k = min(ln - 1, need - budget)
                            shrinks[fo] = k
                            budget += k
                if budget >= need:
                    for (o, n) in want:
                        self.pads[o] = self.pads.get(o, 0) + n
                    self.shrink.update(shrinks)
                    self.shift_report.append((area[0], "padded", len(want), need, free))
                else:
                    self.shift_report.append((area[0], "no room", len(want), need, budget))
            if shift.get("rotate"):
                # a `fixed` file keeps its address: rotate only what follows the leading fixed files
                rregs = list(regs)
                while rregs and getattr(rregs[0], "fixed", False):
                    rregs.pop(0)
                if any(getattr(r, "fixed", False) for r in rregs):
                    rregs = []
                rules = [(to_off(a_), k_) for (a_, _e, k_, _f, _l) in self.db.aligns
                         if to_off(a_) is not None and any(r.off <= to_off(a_) < r.offend for r in rregs)]
                by = shift["rotate"] if shift["rotate"] is not True else 0
                if by:
                    three = self._rotation_by(rregs, rules, by, self.end_room(area), across) if rregs else None
                    if three is None:
                        self.shift_report.append((area[0], "not rotated", 0, 0, 0))
                        wanted = any(self._reg_has_code[r.off] for r in rregs)
                    else:
                        (b0, b1, b2), k1, k2 = three
                        self.rot_three[area[0]] = (b0, b1, b2)
                        for o, k in ((b1, k1), (b0, k2)):
                            if k:
                                self.pads[o] = self.pads.get(o, 0) + k
                        self.shift_report.append((area[0], "rotated", b1 - b0, 0, 0))
                        wanted = wanted or bool(k1 or k2)
                    self._note_end(area, wanted, three is not None)
                    continue
                cut = self._rotation_cut(rregs, rules) if rregs else None
                # a unit moves only as one piece: moving whole files keeps it intact, a cut must not split it
                if cut is not None and cut[1] is not None and any(
                        uo < cut[1] < ue for (uo, ue, _f, _l) in self._units_near(cut[1], cut[1] + 1)):
                    cut = None
                if across:
                    cut = None
                if cut is None:
                    self.shift_report.append((area[0], "not rotated", 0, 0, 0))
                elif cut[1] is None:
                    for rr in cut[2]:
                        self.rot_whole.add(rr.off)
                    self.shift_report.append((area[0], "rotated", sum(rr.offend - rr.off for rr in cut[2]), 0, 0))
                else:
                    self.rot_cut[cut[0].off] = cut[1]
                    self.shift_report.append((area[0], "rotated", cut[1] - cut[0].off, 0, 0))
                self._note_end(area, wanted, cut is not None)
            else:
                self._note_end(area, wanted, bool(need) and self.shift_report[-1][:2] == (area[0], "padded"))
        self._pads_done = set()
        self._cut_at = {}
        for r in self.p.regions:
            if r.off in self.rot_cut:
                self._cut_at[self.rot_cut[r.off]] = r.segment
            for b, seg in self._three_segments(r):
                if b > r.off:
                    self._cut_at[b] = seg
        self._pieces()

    def rearranged(self):
        """True when --shift itself moves something, beside what a changed size moves."""
        return bool(self.rot_whole or self.rot_cut or self.rot_three or set(self.pads) - set(getattr(self, "align_pads", {})) or any(
            order != sorted(order) for a in self.shuffled for order in [shuffle.layout(self, self.shuffled[a], self.shift["shuffle"])]))

    def _note_end(self, area, wanted, changed):
        """Keep what area_notes() says when the layout of the area changed, or room was missing."""
        if changed or wanted:
            self.end_notes += self.area_notes(area, wanted)

    def _three_segments(self, reg):
        """rotate=N: [(offset, segment name)] where the emission of this region starts and switches."""
        three = next((self.rot_three[a[0]] for a in self.areas if a[0] in self.rot_three and reg in a[5]), None)
        if three is None:
            return []
        b0, b1, b2 = three
        ends = ((b0, ""), (b1, "_ROT"), (b2, ""), (float("inf"), "_ROT2"))
        first = next(seg for end, seg in ends if reg.off < end)
        return [(reg.off, reg.segment + first)] + [
            (b, reg.segment + seg) for b, seg in ((b0, "_ROT"), (b1, ""), (b2, "_ROT2")) if reg.off < b < self.stop.get(reg.off, reg.offend)]

    def _rotation_by(self, regs, rules, n, room, across=()):
        """Two neighbouring pieces b0..b1 and b1..b2 of an area to swap so that every byte moves by a multiple of
        n (the low byte of every address stays, for n = 256): -> ((b0, b1, b2), padding in front of the second,
        of the first), or None. Without free space three places to cut with the same remainder are needed; when
        b2 is the end of what the area holds, its free space makes up the difference. The largest move wins."""
        p = self.p
        low, high = regs[0].off, self.stop.get(regs[-1].off, regs[-1].offend)
        for (o, z) in across:                              # a unit over the edge of the bank stays where it is
            if z > high:
                high, room = min(high, o), 0
            else:
                low = max(low, z)
        cuts = {low, high}
        for i, r in enumerate(regs):
            cuts.update(self._boundaries(r))
            stop = self.stop.get(r.off, r.offend)
            for o in p.insn_offs[bisect.bisect_right(p.insn_offs, r.off):bisect.bisect_left(p.insn_offs, stop)]:
                if (p.kind[o - 1] == 0 or p.prev_insn(o) is not None) and not p.falls_into(o):
                    cuts.add(o)                                       # code behind a jump, a return or data
            for o in self.lab_offs[bisect.bisect_right(self.lab_offs, r.off):bisect.bisect_left(self.lab_offs, stop)]:
                if p.kind[o] == 0 and p.kind[o - 1] != 0 and not p.falls_into(o):
                    cuts.add(o)                                       # data with a name behind them
            if i and not p.falls_into(r.off):
                cuts.add(r.off)
        cuts = {b for b in cuts if low <= b <= high}
        spans = []
        for o in p.insn_offs[bisect.bisect_left(p.insn_offs, low):bisect.bisect_left(p.insn_offs, high)]:
            ins = p.insn[o]
            if OPS[ins.op][1] in ("r", "rl") and ins.tgt is not None and ins.tgt < p.n:
                spans.append((min(o, ins.tgt), max(o, ins.tgt)))
        spans += [(uo, ue - 1) for (uo, ue, _f, _l) in self._units_near(low, high)]
        spans.sort()
        good, far, k = [], -1, 0
        for b in sorted(cuts):
            while k < len(spans) and spans[k][0] < b:
                far = max(far, spans[k][1])
                k += 1
            if low <= b <= high and (b in (low, high) or far < b):
                good.append(b)
        found = []
        classes = {}
        for b in good:
            classes.setdefault(b % n, []).append(b)
        for bs in classes.values():
            if len(bs) >= 3:
                mid = min(bs[1:-1], key=lambda b: abs(2 * b - bs[0] - bs[-1]))
                found.append(((bs[0], mid, bs[-1]), 0, 0))
        for b0 in good[:-2][:200] if room else ():
            for b1 in sorted(good, key=lambda b: abs(2 * b - b0 - high)):
                if b0 < b1 < high:
                    k1 = (b1 - b0) % n
                    k2 = -(k1 + high - b1) % n
                    if k1 + k2 <= room:
                        found.append(((b0, b1, high), k1, k2))
                        break
            else:
                continue
            break
        for (b0, b1, b2), k1, k2 in sorted(found, key=lambda t: t[0][0] - t[0][2]):
            if all(not (b0 <= o < b1 and (k1 + b2 - b1 + k2) % a or b1 <= o < b2 and (b1 - b0 - k1) % a) for (o, a) in rules):
                return (b0, b1, b2), k1, k2
        return None

    def pad_fill_runs(self, regs):
        """Fill runs of these regions the padding may shrink: [(start off, end off, evidence)].

        Only padding qualifies: a run that ends its file or is followed by code (evidence False, unless
        _judge() finds that it may be the end of a table: evidence True).
        A run inside a data blob may be part of a table read by computed offsets (C6:65B7, inside
        the grid at C6:46EA+). A run that ends an object (a label or a typed/codec range starts
        after it) qualifies too when the comparison runs never read or executed a byte of it
        (evidence True: the caller decides from db/unread_fill.txt or a CDL given as cdl=FILE).
        Unread alone is not enough: C8:1CC7 is inside the table at C8:1000.
        Every run inside a `filler` range of db/seeds.txt qualifies (evidence False)."""
        out = []
        for r in regs:
            if getattr(r, "fixed", False):
                continue
            stop = self.stop.get(r.off, r.offend)
            for (fo, fe) in self._fill_runs(r):
                if self._in_unit(fo, fe):
                    continue
                why = self.padding_run(fo, fe, stop)
                if why is not None:
                    if why != "read" and not (why in KEPT and any(e == fe for (_o, e) in self.end_runs)):
                        out.append((fo, fe, why in KEPT))
                elif fe in self.p.labels or any(a == fe for (a, _e) in self.p._ranges):
                    out.append((fo, fe, True))
        return out

    def evidence_fill_runs(self):
        """Every fill run of a movable ROM area whose use as padding room needs the emulator's
        evidence (pad_fill_runs, evidence True): [(start off, end off)]. Needs plan_layout()."""
        out = []
        for area in self.areas:
            if area[3] != "rom":
                continue
            out += [(fo, fe) for (fo, fe, ev) in self.pad_fill_runs(area[5]) if ev]
        return sorted(out)

    def _branch_spans(self, regs):
        """(low, high) offsets spanned by the 8-bit relative branches of these regions."""
        p = self.p
        out = []
        for r in regs:
            i = bisect.bisect_left(p.insn_offs, r.off)
            while i < len(p.insn_offs) and p.insn_offs[i] < r.offend:
                o = p.insn_offs[i]
                ins = p.insn[o]
                if OPS[ins.op][1] == "r":
                    v = ins.val - 256 if ins.val > 127 else ins.val
                    t = o + 2 + v
                    out.append((min(o + 2, t), max(o + 2, t)))
                i += 1
        return out

    def _mixed_fillers(self, reg):
        """`filler` ranges inside a region whose bytes are not all the same: [(start, end)]. Each is one run from which a
        layout may leave out bytes, the last ones first (_emit_raw)."""
        p, stop, out = self.p, self.stop.get(reg.off, reg.offend), []
        for (a, z) in self._filler_ranges():
            a, z = max(a, reg.off), min(z, stop)
            if z - a < 32 or p.img[a:z].count(p.img[a]) == z - a or any(p.kind[a:z]) or self._in_unit(a, z):
                continue
            i, j = bisect.bisect_right(self.lab_offs, a), bisect.bisect_right(self._special_offs, z - 1) - 1
            if (i == len(self.lab_offs) or self.lab_offs[i] >= z) and (j < 0 or self._special[self._special_offs[j]][1] <= a):
                out.append((a, z))
        return out

    def _fill_runs(self, reg):
        """Fill runs _emit_raw writes as .res inside a region (start, end), and the filler of mixed bytes, excluding free space."""
        p = self.p
        out = []
        o = reg.off
        e = self.stop.get(reg.off, reg.offend)
        while o < e:
            if p.kind[o] != 0 or o in self._special:
                if o in self._special:
                    o = self._special[o][1]
                else:
                    o += 1
                continue
            b = p.img[o]
            if b in (0x00, 0xFF):
                j = o + 1
                while j < e and p.img[j] == b and p.kind[j] == 0 and j not in self._special:
                    j += 1
                if j - o >= 32 and not any(q in p.labels for q in range(o + 1, j)):
                    out.append((o, j))
                o = j
            else:
                o += 1
        mixed = self._mixed_fillers(reg)
        if mixed:
            out = sorted([(o, j) for (o, j) in out if not any(o < z and j > a for (a, z) in mixed)] + mixed)
        return out

    def _boundaries(self, reg):
        """Offsets inside a region where it can be cut into independent pieces: routine starts
        nothing falls into, starts of data items after data."""
        p = self.p
        out = []
        e = self.stop.get(reg.off, reg.offend)
        for o in p.routines[bisect.bisect_right(p.routines, reg.off):bisect.bisect_left(p.routines, e)]:
            if not p.falls_into(o) and p.kind[o - 1] != 2:
                out.append(o)
        for o in self._special_offs[bisect.bisect_right(self._special_offs, reg.off):bisect.bisect_left(self._special_offs, e)]:
            if p.kind[o - 1] == 0:
                out.append(o)
        return sorted(set(out))

    def _crosses(self, cut, lo, hi):
        """True when a relative branch or a label-relative row crosses `cut` (within [lo, hi))."""
        p = self.p
        i = bisect.bisect_left(p.insn_offs, lo)
        while i < len(p.insn_offs) and p.insn_offs[i] < hi:
            o = p.insn_offs[i]
            ins = p.insn[o]
            if OPS[ins.op][1] in ("r", "rl") and ins.tgt is not None:
                if (o < cut) != (ins.tgt < cut):
                    return True
            i += 1
        return False

    def _rotation_cut(self, regs, rules=()):
        """-> (region, None, [regions]) to move whole first files to the end of their area, (region,
        cut, []) to move the part of a single file before `cut`, or None. The first candidate wins
        (the whole first file, else the first cut inside it); with `align` rules in the area
        (`rules`: [(offset, n)]) the first candidate that moves every aligned range by a multiple of
        its n, which may also be the first two or more files."""
        cands = []
        if len(regs) >= 2:
            r = regs[0]
            if not self._crosses(r.offend, regs[0].off, regs[1].offend):
                cands.append((r, None, [r]))
        r = regs[0]
        e = self.stop.get(r.off, r.offend)
        for b in self._boundaries(r):
            if b - r.off >= 16 and e - b >= 16 and not self._crosses(b, r.off, e):
                cands.append((r, b, []))
                if not rules:
                    break
        if rules:
            for k in range(2, len(regs)):
                b = regs[k - 1].offend
                if self._crosses(b, regs[0].off, regs[k].offend) or any(uo < b < ue for (uo, ue, _f, _l) in self._units_near(b, b + 1)):
                    continue
                cands.append((regs[0], None, regs[:k]))
        for c in cands:
            if self._rotation_keeps_alignment(c, regs, rules):
                return c
        return None

    def _rotation_keeps_alignment(self, cand, regs, rules):
        """True when moving `cand` (see _rotation_cut) to the end of the area moves every aligned
        range among `regs` by a multiple of its n."""
        if not rules:
            return True
        r0, cut, whole = cand
        if cut is not None:
            moved = [(r0.off, cut)]
            rest = [(cut, self.stop.get(r0.off, r0.offend))] + [
                (r.off, self.stop.get(r.off, r.offend)) for r in regs[1:]]
        else:
            moved = [(r.off, self.stop.get(r.off, r.offend)) for r in whole]
            rest = [(r.off, self.stop.get(r.off, r.offend)) for r in regs[len(whole):]]
        L = sum(b - a for (a, b) in moved)
        R = sum(b - a for (a, b) in rest)
        for (o, n) in rules:
            if any(a <= o < b for (a, b) in moved):
                d = R
            elif any(a <= o < b for (a, b) in rest):
                d = -L
            else:
                d = 0
            if d % n:
                return False
        return True

    def _pieces(self):
        """Map every emitted original byte to its address in the (shifted) layout. In a modified
        build the size change of every changed codec range is applied at its end (self.grow), so the
        map is exact outside the changed ranges. self.area_end: area name -> end of what is emitted."""
        self.pieces = []
        self.area_end = {}
        grow = getattr(self, "grow", {})
        for area in self.areas:
            cur = area[1]
            tail = []
            if area[0] in self.shuffled:
                for (a, b) in shuffle.layout(self, self.shuffled[area[0]], self.shift["shuffle"]):
                    cur = self._walk(a, b, sorted({o for o in (*self.pads, *self.shrink) if a <= o < b} | {o for o in grow if a < o <= b}), cur)
                self.area_end[area[0]] = cur
                continue
            if area[0] in self.rot_three:
                b0, b1, b2 = self.rot_three[area[0]]
                for (lo, hi) in ((0, b0), (b1, b2), (b0, b1), (b2, float("inf"))):
                    for r in area[5]:
                        a, b = max(r.off, lo), min(self.stop.get(r.off, r.offend), hi)
                        if a < b:
                            cur = self._walk(a, b, sorted(o for o in {*self.pads, *self.shrink} if a <= o < b), cur)
                self.area_end[area[0]] = cur
                continue
            for r in area[5]:
                stop = self.stop.get(r.off, r.offend)
                events = sorted(set([o for o in self.pads if r.off <= o < stop] +
                                    [o for o in self.shrink if r.off <= o < stop] +
                                    [o for o in grow if r.off < o <= stop]))
                if r.off in self.rot_whole:
                    tail.append((r.off, stop, events))
                    continue
                if r.off in self.rot_cut:
                    c = self.rot_cut[r.off]
                    tail.append((r.off, c, [x for x in events if x < c or x == c and x in grow]))
                    cur = self._walk(c, stop, [x for x in events if x >= c], cur)
                    continue
                cur = self._walk(r.off, stop, events, cur)
            for (a, b, ev) in tail:
                cur = self._walk(a, b, ev, cur)
            self.area_end[area[0]] = cur

    def _walk(self, a, b, events, cur):
        o = a
        grow = getattr(self, "grow", {})
        for x in events:
            if x in grow and o < x <= b:
                # a modified build: the changed range that ends here grew or shrank
                self.pieces.append((o, x, cur))
                cur += x - o + grow[x]
                o = x
            if x >= b:
                break
            if x in self.pads and x >= o:
                if x > o:
                    self.pieces.append((o, x, cur))
                    cur += x - o
                    o = x
                cur += self.pads[x]
            if x in self.shrink and x >= o:
                ln = None
                for (fo, fe) in self._fill_cache_for(x):
                    ln = fe - fo
                keep = ln - self.shrink[x]
                self.pieces.append((o, x + keep, cur))
                cur += x + keep - o
                o = x + ln
        if b > o:
            self.pieces.append((o, b, cur))
            cur += b - o
        return cur

    def _keep_alignment(self):
        """`align <range> <n>` (db/seeds.txt): in a shifted or modified build every such range must move
        by a multiple of n. For a range that would not, bytes are left out of a fill run in front of it
        (after the aligned range before it in the area), or else padding ($FF) is inserted in front of
        it, taken from the free space at the end of the area, else from fill runs that the layout
        places after the aligned ranges of the area. A rule that cannot be kept goes to self.align_errors."""
        p = self.p
        self.align_pads = {}
        self.align_shrinks = {}
        self.align_errors = []
        rules = []
        for (s, e, n, f, l) in self.db.aligns:
            o = to_off(s)
            if o is None or o >= p.n:
                continue
            rules.append((o, o + (e - s), n, f, l))
        if not rules or not (self.shift or self.mod is not None):
            return
        area_of = {}
        for area in self.areas:
            for r in area[5]:
                area_of[r.off] = area
        for _round in range(4 * len(rules) + 8):
            self._pieces()
            if hasattr(self, "_piece_starts"):
                del self._piece_starts
            bad = None
            for (o, e, n, f, l) in rules:
                new = self.map_offset(o)
                if new is not None and (new - p.value(o)) % n:
                    bad = (o, n, (n - (new - p.value(o)) % n))
                    break
            if bad is not None:
                o, n, k = bad
                # first choice: leave (n - k) bytes out of a fill run in front of the range (after the
                # aligned range before it); that needs no room. Otherwise k bytes of padding.
                r_ = n - k
                new = self.map_offset(o)
                area = area_of[p.region_of(o).off]
                prev = max([self.map_offset(q) for (q, _e, _n, _f, _l) in rules
                            if q != o and any(rr.off <= q < rr.offend for rr in area[5])
                            and self.map_offset(q) is not None and self.map_offset(q) < new] or [area[1] - 1])
                took = False
                for rr in area[5]:
                    if getattr(rr, "fixed", False) or took:
                        continue
                    stop = self.stop.get(rr.off, rr.offend)
                    for (fo, fe) in self._fill_runs(rr):
                        at = self.map_offset(fo)
                        left = fe - fo - 1 - self.shrink.get(fo, 0)
                        if at is not None and prev < at < new and left >= r_ and self.padding_run(fo, fe, stop) in FREE \
                                and not self._in_unit(fo, fe):
                            self.shrink[fo] = self.shrink.get(fo, 0) + r_
                            self.align_shrinks[fo] = self.align_shrinks.get(fo, 0) + r_
                            took = True
                            break
                if took:
                    continue
                self.pads[o] = self.pads.get(o, 0) + k
                self.align_pads[o] = self.align_pads.get(o, 0) + k
                continue
            # room: an area must still hold what is emitted into it
            over = None
            for area in self.areas:
                if area[0] in self.area_end and self.area_end[area[0]] > area[1] + area[2] and \
                        any(r.off <= o < r.offend for (o, _e, _n, _f, _l) in rules if o in self.align_pads
                            for r in area[5]):
                    over = area
                    break
            if over is None:
                break
            need = self.area_end[over[0]] - (over[1] + over[2])
            last = max(self.map_offset(o) for (o, _e, _n, _f, _l) in rules if o in self.align_pads
                       and any(r.off <= o < r.offend for r in over[5]))
            fills = []
            for r in over[5]:
                if getattr(r, "fixed", False):
                    continue
                stop = self.stop.get(r.off, r.offend)
                for (fo, fe) in self._fill_runs(r):
                    at = self.map_offset(fo)
                    left = fe - fo - 1 - self.shrink.get(fo, 0)
                    if at is not None and at > last and left > 0 and self.padding_run(fo, fe, stop) in FREE \
                            and not self._in_unit(fo, fe):
                        fills.append((-left, fo))
            for (neg, fo) in sorted(fills):
                if need <= 0:
                    break
                k = min(-neg, need)
                self.shrink[fo] = self.shrink.get(fo, 0) + k
                need -= k
            if need > 0:
                self.align_errors.append("area %s has no room for %d byte(s) of alignment padding" % (
                    over[0], self.area_end[over[0]] - (over[1] + over[2])))
                break
        else:
            self.align_errors.append("the alignment padding did not settle")
        if self.align_errors:
            # leave the layout as the shift planned it (it links); the check reports the broken rules
            for o, k in self.align_pads.items():
                self.pads[o] -= k
                if not self.pads[o]:
                    del self.pads[o]
            for o, k in self.align_shrinks.items():
                self.shrink[o] -= k
                if not self.shrink[o]:
                    del self.shrink[o]
            self.align_pads = {}
            self.align_shrinks = {}
            self._pieces()
            if hasattr(self, "_piece_starts"):
                del self._piece_starts
        for (o, e, n, f, l) in rules:
            new = self.map_offset(o)
            if new is not None and (new - p.value(o)) % n:
                self.align_errors.append("%s-%s (%s:%d) moves by %+d, not a multiple of %d" % (
                    fa(canon(o)), fa(canon(e - 1) + 1), os.path.relpath(f, ROOT_DIR).replace("\\", "/"), l, new - p.value(o), n))

    def align_check(self, labels=None):
        """After the link: every `align` range moved by a multiple of its n, by the layout map (every
        piece that overlaps the range) and, given the linker's label file ({name: address}), by the
        address its marker symbol got. -> [error text]."""
        p = self.p
        out = list(getattr(self, "align_errors", []))
        for (s, e, n, f, l) in self.db.aligns:
            o = to_off(s)
            if o is None or o >= p.n:
                continue
            oe = o + (e - s)
            where = "%s-%s (%s:%d)" % (fa(s), fa(e), os.path.relpath(f, ROOT_DIR).replace("\\", "/"), l)
            if self.mod is None:
                for (a, b, cur) in self.pieces:
                    if a < oe and o < b and (cur - p.value(a)) % n:
                        out.append("align %s: the bytes from %s move by %+d, not a multiple of %d" % (
                            where, fa(canon(max(a, o))), cur - p.value(a), n))
                        break
            else:
                for (co, ce), ch in self.mod.changed.items():
                    if o < co < oe and ch.delta % n:
                        out.append("align %s: the changed range %s inside it changes size by %+d, not a "
                                   "multiple of %d" % (where, ch.name, ch.delta, n))
            if labels is not None:
                v = labels.get(self.align_marker_name(o))
                if v is None:
                    out.append("align %s: its marker %s is not in the label file" % (where, self.align_marker_name(o)))
                elif (v - p.value(o)) % n:
                    out.append("align %s: linked at $%06X, moved by %+d, not a multiple of %d" % (
                        where, v, v - p.value(o), n))
        return out

    @staticmethod
    def align_marker_name(off):
        return "__align_%06X" % canon(off)

    def _fill_cache_for(self, x):
        reg = self.p.region_of(x)
        return [(fo, fe) for (fo, fe) in self._fill_runs(reg) if fo == x]

    def map_offset(self, off):
        """Address in the layout of the byte at image offset `off`, or None if not emitted."""
        if not hasattr(self, "_piece_starts"):
            self.pieces.sort()
            self._piece_starts = [t[0] for t in self.pieces]
        i = bisect.bisect_right(self._piece_starts, off) - 1
        if i >= 0:
            a, b, cur = self.pieces[i]
            if off < b:
                return cur + (off - a)
        return None

    def _mirror_note(self):
        """Comment lines on the areas that run in another bank than the canonical one."""
        runs = sorted(set((r.run, r.start >> 16) for r in self.p.regions if r.image == "rom" and r.run != r.start >> 16))
        if not runs:
            return ["# Every area is assembled at its canonical address."]

        def span(banks):
            return "$%02X" % banks[0] if len(banks) == 1 else "%s $%02X-$%02X" % ("", banks[0], banks[-1])
        rb, cb = [r for (r, _c) in runs], [c for (_r, c) in runs]
        if rb != list(range(rb[0], rb[0] + len(rb))) or cb != list(range(cb[0], cb[0] + len(cb))):
            return ["# Code that runs in another bank than the canonical one of its bytes is assembled",
                    "# with the address it executes at."]
        if len(runs) == 1:
            return ["# Bank %s is the mirror of the upper half of %s: code placed there" % (span(rb), span(cb)),
                    "# is assembled with the address it executes at."]
        return ["# Banks%s are the mirrors of the upper halves of%s: code placed there" % (span(rb), span(cb)),
                "# is assembled with the address it executes at."]

    def linker_config(self):
        out = ["# Linker configuration -- generated from db/modules.txt by tools/build.py.",
               "# One memory area per run of source files that share a ROM bank and a run bank; an area",
               "# starts at a fixed address, everything inside it follows in order. Free space at the",
               "# end of an area is the linker's fill (fillval), so code and data may grow into it.",
               *self._mirror_note(), "", "MEMORY {"]
        for (name, start, size, image, fill, _regs) in self.all_areas:
            f = "%O" if image == "rom" else '"%s.bin"' % image
            out.append("    %-12s start = $%06X, size = $%05X, type = ro, file = %s, fill = yes, fillval = $%02X;" % (
                name + ":", start, size, f, fill))
        out += ["}", "", "SEGMENTS {"]
        for (name, start, size, image, fill, _regs) in self.areas:
            out.append("    %-12s load = %s, type = ro;" % (name + ":", name))
            if self.rot_whole.intersection(r.off for r in _regs) or self.rot_cut.keys() & set(r.off for r in _regs):
                out.append("    %-12s load = %s, type = ro;    # shifted build: moved to the end" % (
                    name + "_ROT:", name))
            elif name in self.rot_three:
                for part in ("_ROT", "_ROT2"):
                    out.append("    %-12s load = %s, type = ro, optional = yes;    # shifted build: rotate=N" % (name + part + ":", name))
        out += ["}", ""]
        return "\n".join(out)

    # ------------------------------------------------------------------ operands
    def _names_at(self, off):
        """For an operand override at off: the value of a name there, and what an automatic name (AUTO_TOKEN_RE) is called now."""
        p = self.p
        scope = p.scope_of(off)

        def retarget(m):
            if m.group(1) == "ram":
                return m.group(0)
            o = to_off(int(m.group(2), 16))
            lab = p.labels.get(o) if o is not None else None
            if lab is not None and lab.cheap:
                rt = p.ref_text(o, off)                  # a local label: usable from its own scope
                return rt[0] if rt is not None else m.group(0)
            return lab.name if lab is not None else m.group(0)

        def lookup(name):                                # @name: a cheap local of this scope
            if name.startswith("@"):
                o = p.cheap_names.get((scope, name[1:]))
                return p.value(o) if o is not None else None
            return p.lookup(name)
        return lookup, retarget

    def _check_override(self, ins, mode, text):
        """Return the override expression if it evaluates to the operand in the ROM, else None."""
        p = self.p
        addr = canon(ins.off)
        ent = self.db.operands[addr]

        lookup, retarget = self._names_at(ins.off)
        auto = addr in self.db.operands_auto
        text = AUTO_TOKEN_RE.sub(retarget, text)
        if mode == "bm":
            # `src,dst`: each a full address of which ca65 uses the bank byte
            parts = text.split(",")
            if len(parts) != 2:
                if not auto:
                    p.problem("error", "operand override at %s: want <source>,<destination>" % fa(addr), ent[1], ent[2])
                return None
            try:
                vals = [exprmod.evaluate(x.strip(), lookup)[0] for x in parts]
            except exprmod.ExprError as e:
                if not auto:
                    p.problem("error", "operand override at %s: %s" % (fa(addr), e), ent[1], ent[2])
                else:
                    self.auto_rejected[addr] = str(e)
                return None
            if ((vals[0] >> 16) & 0xFF) != ins.val >> 8 or ((vals[1] >> 16) & 0xFF) != ins.val & 0xFF:
                if not auto:
                    p.problem("error", "operand override at %s: banks do not match the ROM" % fa(addr), ent[1], ent[2])
                else:
                    self.auto_rejected[addr] = "banks do not match the ROM"
                return None
            return ",".join(x.strip() for x in parts)
        try:
            val, syms = exprmod.evaluate(text, lookup)
        except exprmod.ExprError as e:
            if not auto:
                p.problem("error", "operand override at %s: %s" % (fa(addr), e), ent[1], ent[2])
            else:
                self.auto_rejected[addr] = str(e)
            return None
        reloc = any(s in p.label_by_name for s in syms)
        want = ins.val
        if mode in ("im", "ix", "i8") or mode in DP_MODES or mode in ("sr", "sry"):
            bits = 8 * (ins.ln - 1)
            ok = val == want or (val < 0 and val >= -(1 << (bits - 1)) and (val & ((1 << bits) - 1)) == want)
        elif mode in ABS_MODES and ins.op != 0xF4:
            ok = (val & 0xFFFF) == want if reloc else val == want
        elif mode in ("a", "ai", "axi", "ail"):
            ok = val == want
        elif mode in LONG_MODES:
            ok = val == want
        else:
            p.problem("error", "operand override at %s: this instruction takes no expression" % fa(addr), ent[1], ent[2])
            return None
        if not ok and auto:
            self.auto_rejected[addr] = "%s = $%X but the ROM has $%X" % (text, val, want)
            return None
        if not ok:
            p.problem("error", "operand override at %s: %s = $%X but the ROM has $%X" % (fa(addr), text, val, want),
                      ent[1], ent[2])
            return None
        if self.mod is not None:
            text = self.mod.remap_expr(text, ins.off)       # Label+N into a changed codec range
        if text.lstrip().startswith("(") and mode not in ("im", "ix", "i8"):
            # ca65 reads `lda f:(X)+1,x` as indirect addressing ("Illegal addressing mode"): an
            # expression that starts with a parenthesis is written `0+(X)+1`
            text = "0+" + text.lstrip()
        return text

    # ------------------------------------------------------------------ calls of services
    def _call_text(self, c):
        """`COP_NAME a, b, c`: the call of a declared service as a macro (services.inc)."""
        args = [self._arg(c, q, o) for q, o in c.args]
        addr = canon(c.off)
        if addr in self.db.operands:
            self.used_operands.add(addr)
            args = self._call_override(c, args, self.db.operands[addr])
        return c.form.name + (" " + ", ".join(args) if args else "")

    def _arg(self, c, q, o):
        p = self.p
        v = int.from_bytes(p.img[o:o + q.size], "little")
        size, bank = q.size, isinstance(q.bank, str) and next(at for r, at in c.fields if r.name == q.bank)
        if bank:                                            # its bank is another parameter: one address for both
            v |= p.img[bank] << 16
            size = 3
        t = p.param_target(o)
        if t is not None:
            width, target, a24, less, lin = t
            rt = p.ref_text(target, o)
            text = None
            if rt is not None:
                E, V = rt
                if size == 2:
                    if V - less & 0xFFFF == v:
                        text = E + ("-1" if less else "")
                        text = text if q.addr else ".loword(%s)" % text
                elif bank and less:
                    pass
                elif lin is not None:
                    text = packed.target(E, V, a24)
                else:
                    text = long_form(E, V, v + less)
                    if text is not None and less:
                        text = "(%s)-1" % text if " " in text else text + "-1"
            if text is not None:
                self.sym_data.add(o)
                self.sym_data_size[o] = width
                if bank:
                    self.bank_at[o] = bank
                return text
        elif q.addr and not q.is_none(v & 0xFFFF if bank else v):
            a = services.address(p, q, c, o)
            text = self._ram_text(a, v, size, c.off) if a is not None and (q.size == 3 or q.bank is not None) else None
            if text is not None:
                return text
        if bank:
            return "$%06X" % v
        if q.page is not None and q.page << 8 | v in hardware.REGS:
            return "<" + hardware.REGS[q.page << 8 | v]
        text = q.cache.get(v)
        if text is None:
            if not hasattr(self, "_groups"):
                self._groups = services.group_table(self.db)
            text = q.cache[v] = "0" if q.addr and not v and not q.groups else services.value_text(v, q, self._groups)
        return text

    def _ram_text(self, a, v, size, off):
        """The name of the RAM at the address a, for a parameter with the value v; None when it has none."""
        p = self.p
        key = p.ram_key(a)
        hit = p.ram_lookup(key, p.ctx["scope"].get(off)) if key is not None else None
        if hit is None:
            return None
        sym, k = hit
        E = sym.name + ("+$%X" % k if k else "")
        st = self.db.structs.get(sym.args.get("of", "")) if sym.args else None
        if st is not None and st.size:
            n, r = divmod(k, st.size)
            f = self._field_expr(st, r)
            E = sym.name + ("+$%X" % (n * st.size) if n else "") + "+" + f if f is not None else E
        V = p.ram_value(sym.addr) + k
        if V == v or size == 2 and V & 0xFFFF == v:
            return E
        return "$7E0000+%s" % E if size == 3 and V < 0x10000 and v == 0x7E0000 | V else None

    def _call_override(self, c, args, ent):
        """The arguments of a call with those of its line in operands.txt: all of them in order, or `name=expression` for some."""
        p, (text, file, line) = self.p, ent
        lookup, retarget = self._names_at(c.off)
        out, names = list(args), [q.name for q, _o in c.args]

        def bad(msg):
            p.problem("error", "operand override at %s: %s" % (fa(canon(c.off)), msg), file, line)
            return args

        parts, depth, cur = [], 0, ""
        for ch in AUTO_TOKEN_RE.sub(retarget, text) + ",":
            if ch == "," and not depth:
                parts.append(cur.strip())
                cur = ""
                continue
            depth += (ch == "(") - (ch == ")")
            cur += ch
        named = [re.match(r"^([A-Za-z_][A-Za-z0-9_]*)=(.+)$", x) for x in parts]
        if all(named):
            new = {}
            for m in named:
                if names.count(m[1]) != 1:
                    return bad("%s has %s parameter %s (%s)" % (c.form.name, "no" if m[1] not in names else "more than one", m[1], ", ".join(names)))
                new[names.index(m[1])] = m[2].strip()
        elif len(parts) == len(names) and not any(named):
            new = dict(enumerate(parts))
        else:
            return bad("want %d expressions with commas between them, or <parameter>=<expression> for some of: %s" % (
                len(names), ", ".join(names)))
        for i, e in new.items():
            q, o = c.args[i]
            v, size = int.from_bytes(p.img[o:o + q.size], "little"), q.size
            if isinstance(q.bank, str):
                v |= p.img[next(at for r, at in c.fields if r.name == q.bank)] << 16
                size = 3
            try:
                val, syms = exprmod.evaluate(e, lookup)
            except exprmod.ExprError as x:
                return bad(str(x))
            bits = 8 * size
            if q.lin is not None:
                ok = packed.value(val, q.lin) == v
            else:
                ok = val == v or q.addr and size == 2 and val & 0xFFFF == v or q.signed and -(1 << bits - 1) <= val < 0 and val + (1 << bits) == v
            if not ok:
                return bad("%s = $%X, but the parameter %s is $%X in the ROM" % (e, val, q.name, v))
            if any(s in p.label_by_name or s.startswith("@") for s in syms):
                if q.size > 1 and p.param_target(o) is None:
                    return bad("%s names a label, and no line says that the parameter %s is an address (none= or the type in services.txt, or "
                               "ptrfield)" % (e, q.name))
            elif o in self.sym_data:
                return bad("the parameter %s is an address that moves: %s names no label" % (q.name, e))
            if self.mod is not None:
                e = self.mod.remap_expr(e, c.off)
            out[i] = e
        return out

    def _of_views(self, ins, mode):
        """Views an X=/Y=Struct:view context selects for an of=Struct RAM array indexed by that register:
        ({struct name: views}, context line) or None. The first item of the list naming the struct wins."""
        key = "X" if mode in ("dx", "ax", "alx") else "Y" if mode in ("dy", "ay") else None
        raw = self.p.ctx[key].get(ins.off) if key else None
        if raw is None or raw[0] != "views":
            return None
        sel = {}
        for it in raw[1]:
            if it[0] == "struct" and it[2]:
                sel.setdefault(it[1], it[2])
        return (sel, raw[2]) if sel else None

    def _own_cell(self, ins):
        """The address of an operand that is work RAM for one processor and I-RAM for the other, when a symbol with `in=` of this very
        code names it: that is a cell of the code, whoever runs it."""
        a = self.p.seen_address(ins)
        hit = self.p.ram_lookup(self.p.ram_key(a), self.p.ctx["scope"].get(ins.off))
        return a if hit is not None and hit[0].scope is not None else None

    def _ram_expr(self, ins, mode, addr, no_of=False, of_views=None):
        """Expression for a RAM / hardware operand, or None. `no_of`: the context line of an X=/Y=offset
        that applies here (False when none): the index is a plain offset, so a RAM symbol with of=Struct
        is written as name+$N, without record fields. `of_views` (from _of_views): the views a register
        context selects for an of=Struct array."""
        p = self.p
        P = ins.val
        b, a = addr >> 16, addr & 0xFFFF
        key = p.ram_key(addr)
        if key is None:
            if (b & 0x7F) < 0x40 and a in hardware.REGS:
                name = hardware.REGS[a]
                if mode in ABS_MODES and P == a:
                    return name
                if mode in LONG_MODES and P == a:
                    return name
                if mode in DP_MODES:
                    d = p.ctx["D"].get(ins.off)
                    if d is not None and d[0] == "const":
                        if (d[1] & 0xFF) == 0 and (a & 0xFF) == P:
                            return "<%s" % name
                        if a - d[1] == P:
                            return "%s-$%04X" % (name, d[1])
            return None
        hit = p.ram_lookup(key, p.ctx["scope"].get(ins.off))
        if hit is None and not p.is_work_ram(key):
            return None                                 # save RAM has names only from the database
        if hit is None:
            # no name yet: an automatic symbol, one per address (ram_7E1D01)
            E = p.auto_ram_name(key)
            V = p.ram_value(key)
            k = 0
        else:
            sym, k = hit
            E = sym.name if k == 0 else "%s+%d" % (sym.name, k)
            st = self.db.structs.get(sym.args.get("of", "")) if sym.args else None
            if st is not None and no_of is not False:
                if no_of is not None:
                    self.ctx_used.add(id(no_of))
                st = None
                E = sym.name + ("+$%X" % k if k else "")       # an offset into the array, written like of= offsets
            if st is not None and st.size:
                # an array of records: name+n*.sizeof(Struct)+Struct::field
                n, r = divmod(k, st.size)
                views = of_views[0].get(st.name, ()) if of_views else ()
                f = self._field_expr(st, r, views)
                if views and f is not None:
                    self.ctx_used.add(id(of_views[1]))
                if f is not None:
                    E = sym.name + ("+$%X" % (n * st.size) if n else "") + "+" + f
            V = p.ram_value(sym.addr) + k
        if M.mode == "sa1" and mode not in DP_MODES and V & 0xFFFF != P & 0xFFFF and P & 0x40FFFF < 0x8000:
            if key >> 16 == 0 and P == V - IRAM:            # the SA-1 has its I-RAM at $0000 too
                return "%s-$%04X" % (E, IRAM)
            if key >> 16 and P == 0x6000 | V & 0x1FFF:      # BW-RAM through the window
                return "$6000 | %s & $1FFF" % (E if re.match(r"\w+$", E) else "(%s)" % E)
        if mode in ABS_MODES or mode in ("ai", "ail"):
            if V == P:
                return E
            if (V & 0xFFFF) == P:
                return ".loword(%s)" % E
        elif mode in LONG_MODES:
            if V == P:
                return E
            if key < 0x10000:
                return long_form(E, V, P)                # I-RAM through another bank
            if V < 0x10000 and P == (0x7E0000 | V):
                return "$7E0000+%s" % E
            if not p.is_work_ram(key):
                return long_form(E, V, P)                # a mirror bank of the save RAM
        elif mode in DP_MODES:
            if V == P:
                return E
            d = p.ctx["D"].get(ins.off)
            if d is not None and d[0] == "const":
                if (d[1] & 0xFF) == 0 and (V & 0xFF) == P:
                    return "<%s" % E if k == 0 else "<(%s)" % E
                if V - d[1] == P:
                    return "%s-$%04X" % (E, d[1])
                if key < 0x10000 and V - IRAM - d[1] == P:
                    return "%s-$%04X" % (E, IRAM + d[1])
        return None

    def _struct_expr(self, ins, mode):
        """What the X= / Y= / D= context says about an operand (docs/database.md, "Register context"):
        None, ("field", text), ("ptr", context), ("offset", context) or ("no field", context) for a place
        in the record that has no name. The views of the register are
        tried left to right; a struct applies when the operand is smaller than the struct and a field
        covers it. A direct-page indexed operand (`$95,x`) is a field of the record X/Y points at only
        where D = 0: with another direct page the record offset would be D + operand."""
        p = self.p
        P, front = ins.val, ""
        if mode == "alx" and P >> 16 == 0x7E:                   # lda f:$7E0045,x: the bank, and the field at $45
            P, front = P & 0xFFFF, "$7E0000+"                   # (in $7F it is a table from the start of the bank on)
        key = None
        if mode in DP_MODES:
            d = p.ctx["D"].get(ins.off)
            if d is not None and d[0] in ("struct", "views"):
                key = "D"
        if key is None and mode in ("dx", "ax", "alx"):
            key = "X"
        if key is None and mode in ("dy", "ay"):
            key = "Y"
        if key is None:
            return None
        raw = p.ctx[key].get(ins.off)
        ctxline = raw[2] if raw is not None and raw[0] == "views" else None
        if key != "D" and mode in ("dx", "dy"):
            d = p.ctx["D"].get(ins.off)
            dp0 = d is not None and d == ("const", 0)
        else:
            dp0 = True
        inside = False
        for it in p.reg_views(key, ins.off):
            if it[0] == "struct":
                if not dp0:
                    continue
                st = self.db.structs[it[1]]
                if P >= st.size:
                    continue
                inside = True
                f = self._field_expr(st, P, it[2])
                if f is not None:
                    if ctxline is not None:
                        self.ctx_used.add(id(ctxline))
                    return ("field", front + f)
            else:
                return (it[0], ctxline)
        return ("no field", ctxline) if inside and key != "D" else None

    @staticmethod
    def _field_expr(st, P, views=()):
        """Struct::field[+k] for byte offset P inside a record, or None (no field covers it). Fields of
        the selected views win over the plain fields; among fields that cover P the one that starts
        last wins, and at equal starts the one listed first."""
        for group in [st.views.get(v, ()) for v in views] + [st.fields]:
            best = None
            for (o, z, name) in group:
                if o <= P < o + z and (best is None or o > best[0]):
                    best = (o, name)
            if best is not None:
                k = P - best[0]
                inner = getattr(st, "field_of", {}).get(best[1])
                if inner is not None and inner.size:
                    # a field that holds records of another struct: Outer::field[+$N]+Inner::sub
                    n, r = divmod(k, inner.size)
                    f = Generator._field_expr(inner, r, views)
                    if f is not None:
                        return "%s::%s" % (st.name, best[1]) + ("+$%X" % (n * inner.size) if n else "") + "+" + f
                return "%s::%s" % (st.name, best[1]) + ("+%d" % k if k else "")
        inc = getattr(st, "include", None)
        if inc is not None and P < inc.size:
            return Generator._field_expr(inc, P)
        return None

    def operand(self, ins):
        """-> (expression text, symbolic?) for the value part of the operand."""
        p = self.p
        mode = OPS[ins.op][1]
        P = ins.val
        addr = canon(ins.off)
        if addr in self.db.operands:
            self.used_operands.add(addr)
            t = self._check_override(ins, mode, self.db.operands[addr][0])
            if t is not None:
                return t, True
        if mode in ("im", "ix"):
            t = p.immptr.get(ins.off)
            if t is not None:
                rt = p.ref_text(t, ins.off)
                for less in (0, 1) if rt is not None else ():           # 1: what an RTS takes
                    text = views.word(rt[0], rt[1], P, less)
                    if text is not None:
                        return text, True
            return _hex(P, 2 * (ins.ln - 1)), False
        if mode == "i8":
            return _hex(P, 2), False
        if mode in ("r", "rl"):
            if ins.tgt is not None:
                rt = p.ref_text(ins.tgt, ins.off)
                if rt is not None:
                    return rt[0], True
            return None, False
        if ins.op in (0x20, 0x4C):
            if ins.tgt is not None:
                rt = p.ref_text(ins.tgt, ins.off)
                if rt is not None and (rt[1] & 0xFFFF) == P:
                    return rt[0], True
            return _hex(P, 4), False
        if ins.op in (0x22, 0x5C):
            if ins.tgt is not None:
                rt = p.ref_text(ins.tgt, ins.off)
                f = long_form(rt[0], rt[1], P) if rt is not None else None     # also through another view
                if f is not None:
                    return f, True
            return _hex(P, 6), False
        if ins.op == 0xF4:
            return _hex(P, 4), False
        digits = 2 if mode in DP_MODES or mode in ("sr", "sry") else (6 if mode in LONG_MODES else 4)
        if mode in ("sr", "sry"):
            fr = p.frame_ref.get(ins.off)
            if fr is not None:
                # a stack cell (frames.txt, stack position): a cheap-local constant, the offset from S here
                return "@%s" % fr[0].name + ("+%d" % fr[1] if fr[1] else ""), False
            return _hex(P, digits), False
        if mode == "bm":
            return _hex(P, digits), False
        fr = p.frame_ref.get(ins.off) if mode in DP_MODES else None
        if fr is not None:
            # a stack-frame local (frames.txt): a cheap-local constant, a number, not an address
            return "@%s" % fr[0].name + ("+%d" % fr[1] if fr[1] else ""), False
        no_of = False
        if mode in ("dx", "dy", "ax", "ay", "alx") or (
                mode in DP_MODES and p.ctx["D"].get(ins.off, ("",))[0] in ("struct", "views")):
            # a register that points at a record (context X=/Y=/D=Struct) wins over any address
            e = self._struct_expr(ins, mode)
            if e is not None and e[0] == "field":
                return e[1], True
            if e is not None and e[0] == "ptr":
                # X=ptr / Y=ptr: the register holds the address, the operand is a displacement
                if ins.tgt is not None and p.ref_text(ins.tgt, ins.off) is not None:
                    c = e[1]
                    p.problem("error", "context %s at %s: the operand is a reference to %s, not a "
                              "displacement; ptr ignored there" % (
                                  "X=/Y=ptr", fa(addr), p.ref_text(ins.tgt, ins.off)[0]),
                              c.file if c is not None else None, c.line if c is not None else 0)
                else:
                    if e[1] is not None:
                        self.ctx_used.add(id(e[1]))
                    return _hex(P, digits), False
            if e is not None and e[0] == "offset":
                no_of = e[1]
            if ins.tgt is None and (e is not None and e[0] == "no field" or no_of is False and mode in ("ax", "ay", "alx")
                                    and P >> 16 != 0x7F and p.is_displacement(ins)):
                return _hex(P, digits), False       # a place in a record: the RAM name of the number would say something else
        if ins.tgt is not None:
            rt = p.ref_text(ins.tgt, ins.off)
            if rt is not None:
                E, V = rt
                if mode in ABS_MODES and (V & 0xFFFF) == P:
                    return E, True
                if mode in ("ai", "axi", "ail") and (V & 0xFFFF) == P:
                    return ".loword(%s)" % E, True
                if mode in ABS_MODES and views.word(E, V, P) is not None:       # the other view of an SA-1 cartridge
                    return views.word(E, V, P), True
                if mode in LONG_MODES:
                    f = long_form(E, V, P)
                    if f is not None:
                        return f, True
        else:
            maddr, _assumed = p.mem_address(ins)
            if maddr is None and p.seen_address(ins) is not None:
                maddr = self._own_cell(ins)
            if maddr is not None:
                e = self._ram_expr(ins, mode, maddr, no_of, self._of_views(ins, mode))
                if e is not None:
                    return e, True
        return _hex(P, digits), False

    FORMS = {"d": "z:%s", "dx": "z:%s,x", "dy": "z:%s,y", "di": "(%s)", "dxi": "(%s,x)", "diy": "(%s),y",
             "dil": "[%s]", "dily": "[%s],y", "sr": "%s,s", "sry": "(%s,s),y",
             "a": "a:%s", "ax": "a:%s,x", "ay": "a:%s,y", "ai": "(%s)", "axi": "(%s,x)", "ail": "[%s]",
             "al": "f:%s", "alx": "f:%s,x", "im": "#%s", "ix": "#%s", "i8": "#%s", "r": "%s", "rl": "%s"}

    def insn_text(self, ins):
        mn, mode = OPS[ins.op]
        mn = mn.lower()
        if mode == "imp":
            return mn
        if mode == "acc":
            return mn + " a"
        if mode == "bm":
            addr = canon(ins.off)
            if addr in self.db.operands:
                self.used_operands.add(addr)
                t = self._check_override(ins, mode, self.db.operands[addr][0])
                if t is not None:
                    self.sym_sites.add(ins.off)
                    return "%s %s" % (mn, t)
            # ca65 2.19: `mvn src,dst`, each operand a full address whose bank byte is used
            return "%s $%02X0000,$%02X0000" % (mn, ins.val >> 8, ins.val & 0xFF)
        if ins.op in (0x00, 0x02) and ins.off in self.p.service_calls and self.p.service_calls[ins.off].why is None:
            return self._call_text(self.p.service_calls[ins.off])
        if ins.op in (0x00, 0x02, 0x42):
            # BRK / COP / WDM with their signature byte, kept as data so the byte count is explicit
            fs = self.db.forms.get((ins.op, ins.val))
            return ".byte $%02X, $%02X" % (ins.op, ins.val) + "    ; %s" % (fs[0].name if fs else mn)
        e, sym = self.operand(ins)
        if e is None:
            # a branch whose target has no usable label: keep the bytes
            return ".byte " + ", ".join("$%02X" % b for b in self.p.img[ins.off:ins.off + ins.ln]) + "    ; %s" % mn
        if sym:
            self.stats["sym_operands"] += 1
            self.sym_sites.add(ins.off)
        if ins.op in (0x20, 0x4C, 0x22, 0x5C, 0xF4):
            return "%s %s" % (mn, e)
        if mode == "rl" and self._far_apart(ins.off, ins.tgt):
            # in a moved ROM: round the end of the bank it reaches every place of it, but ld65 takes no distance over 32 KB
            return ".byte $%02X    ; %s %s\n    .word .loword(%s-*-2)" % (ins.op, mn, e, e)
        return "%s %s" % (mn, self.FORMS[mode] % e)

    def _far_apart(self, off, target):
        """Can --shift, --mod or --move bring these two places of one bank more than 32 KB apart?"""
        if target is None or not (self.shift or self.mod is not None or self.moves):
            return False
        regs = [self.p.region_of(o) for o in (off, target)]
        both = [a for a in self.areas if any(r in a[5] for r in regs)]
        return bool(both) and max(a[1] + a[2] for a in both) - min(a[1] for a in both) > 0x7F00

    # ------------------------------------------------------------------ comments
    def _comment(self, addr, tag):
        c = self.db.comments.get(addr)
        if c and tag in c:
            self.used_comments.add((addr, tag))
            return c[tag]
        return ()

    @staticmethod
    def _with_eol(text, eol):
        if not eol:
            return text
        return "%-*s; %s" % (COMMENT_COL, text, " / ".join(eol)) if len(text) < COMMENT_COL else "%s ; %s" % (text, " / ".join(eol))

    # ------------------------------------------------------------------ region body
    def _label_lines(self, off, out, state):
        lab = self.p.labels.get(off)
        addr = canon(off)
        head = self._comment(addr, "head")
        if lab is None:
            for h in head:
                out.append((off, "; " + h if h else ";"))
            return
        self._emitted.add(off)
        if lab.cheap:
            for h in head:
                out.append((off, "    ; " + h if h else "    ;"))
            out.append((off, "@%s:" % lab.name))
            return
        if out and out[-1][1] != "":
            out.append((None, ""))
        for h in head:
            out.append((off, "; " + h if h else ";"))
        out.append((off, "%s:" % lab.name))
        state[0] = state[1] = None           # restate the register widths after a global label
        self._frame_defs(off, out)

    def _frame_defs(self, off, out):
        """The frame names (frames.txt) used in the cheap-local scope that starts at `off`, as
        cheap-local constants (`@count = $07`): their scope ends at the next global label, as the
        scope of the routine's local labels does."""
        p = self.p
        defs = p.frame_defs.get(p.scope_of(off))
        if not defs or off in self._frame_defs_done:
            return
        self._frame_defs_done.add(off)
        for name, (v, f) in sorted(defs.items(), key=lambda x: (x[1][0], x[0])):
            text = "@%s = $%02X" % (name, v)
            note = f.note
            if f.stack:                     # an offset from S (`lda @name,s`), not a direct-page offset
                note = "stack" + (": " + note if note else "")
            out.append((off, self._with_eol(text, [note] if note else ())))

    def emit_region(self, reg):
        """-> [(offset or None, text)] for the body of one source file."""
        p = self.p
        kind = p.kind
        out = []
        state = [None, None]                 # assembler's idea of (m, x)
        o = reg.off
        end = self.stop.get(reg.off, reg.offend)
        self._frame_defs_done = set()
        if o in self.block_starts:
            out.append((o, shuffle.BLOCK))
        lab0 = p.labels.get(o)
        if lab0 is None or lab0.cheap:
            self._frame_defs(o, out)            # a scope that starts with the file, not at a label
        while o < end:
            if kind[o] == 1:
                ins = p.insn[o]
                self._item_start(o, out, state)
                self._label_lines(o, out, state)
                # .a8/.a16/.i8/.i16 are written where the width matters (before an immediate
                # operand) and right after the REP/SEP that changes it
                mode = OPS[ins.op][1]
                if mode == "im" and state[0] != ins.m:
                    out.append((o, "    .a8" if ins.m else "    .a16"))
                    state[0] = ins.m
                elif mode == "ix" and state[1] != ins.x:
                    out.append((o, "    .i8" if ins.x else "    .i16"))
                    state[1] = ins.x
                addr = canon(o)
                eol = self._comment(addr, "eol")
                call = p.service_calls.get(o) if ins.op in (0x00, 0x02) else None
                if call is not None and (call.why is not None or call.end == o + 2):
                    call = None
                for c in self._comment(addr, "pre"):
                    out.append((o, "    ; " + c if c else ""))
                for x in range(addr + 2, addr + call.end - o) if call is not None else ():
                    if x in self.db.comments:                  # comments on a parameter
                        for c in [*self._comment(x, "head"), *self._comment(x, "pre")]:
                            out.append((o, "    ; " + c if c else ""))
                        eol = [*eol, *self._comment(x, "eol")]
                out.append((o, self._with_eol("    " + self.insn_text(ins), eol)))
                if ins.op == 0xC2 or ins.op == 0xE2:
                    v = 1 if ins.op == 0xE2 else 0
                    if ins.val & 0x20 and state[0] != v:
                        out.append((None, "    .a8" if v else "    .a16"))
                        state[0] = v
                    if ins.val & 0x10 and state[1] != v:
                        out.append((None, "    .i8" if v else "    .i16"))
                        state[1] = v
                self.stats["insn_bytes"] += ins.ln
                self.stats["insn"] += 1
                if call is not None:
                    self.stats["param_bytes"] += call.end - o - 2
                    o = call.end
                    continue
                o += ins.ln
                continue
            if kind[o] == 2:                    # the file begins inside an instruction
                first = o - 1
                while first and kind[first] == 2:
                    first -= 1
                p.problem("error", "the edge of a file at %s cuts the instruction at %s: move the edge in db/modules.txt"
                          % (fa(canon(o)), fa(canon(first))))
                while o < end and kind[o] == 2:
                    o += 1
                continue
            # a run of non-code bytes
            e = o
            while e < end and kind[e] == 0:
                e += 1
            self._emit_data(reg, o, e, out, state)
            o = e
        return out

    def _next_label(self, o, e):
        """First label offset in (o, e), or e."""
        i = bisect.bisect_right(self.lab_offs, o)
        if i < len(self.lab_offs) and self.lab_offs[i] < e:
            return self.lab_offs[i]
        return e

    def _emit_data(self, reg, s, e, out, state):
        p = self.p
        # cut the run into: tracer tables, typed definitions, assets, and raw runs in between
        marks = []
        i = bisect.bisect_left(self._special_offs, s)
        while i < len(self._special_offs) and self._special_offs[i] < e:
            marks.append(self._special[self._special_offs[i]])
            i += 1
        o = s
        for (ms, me, what, obj) in marks:
            if ms > o:
                self._emit_raw(reg, o, ms, out, state)
            self._item_start(ms, out, state)
            if what == "table":
                self._emit_table(ms, me, obj.entries, obj.size, out, state, jump=True, minus1=obj.minus1)
            elif what == "asset":
                self._emit_asset(ms, me, obj, out, state)
            else:
                self._emit_typed(reg, ms, me, obj, out, state)
            o = me
        if o < e:
            self._emit_raw(reg, o, e, out, state)

    def _data_label(self, o, out, state):
        self._label_lines(o, out, state)
        for c in self._comment(canon(o), "pre"):
            out.append((o, "    ; " + c if c else ""))

    def _inner_labels(self, o, size, out):
        """Labels in the middle of the pointer at o, defined in front of it."""
        for inner in range(o + 1, o + size):
            lab = self.p.labels.get(inner)
            if lab is not None:
                out.append((inner, "%s = * + %d" % (lab.name, inner - o)))
                self._emitted.add(inner)

    def _emit_table(self, s, e, ents, size, out, state, jump=False, minus1=0):
        p = self.p
        img = p.img
        for n, o in enumerate(range(s, e, size)):
            self._data_label(o, out, state)
            self._inner_labels(o, size, out)
            v = int.from_bytes(img[o:o + size], "little")
            t = ents[n] if ents else None
            text = None
            if t is not None:
                rt = p.ref_text(t, o)
                if rt is not None:
                    E, V = rt
                    if size == 2 and views.word(E, V, v, minus1) is not None:
                        text = "    .addr " + views.word(E, V, v, minus1)
                    elif size == 3:
                        f = long_form(E, V, v + minus1)
                        if f is not None:
                            text = "    .faraddr %s%s" % ("(%s)" % f if minus1 and " " in f else f, "-1" if minus1 else "")
            if text is not None:
                self.sym_data.add(o)
            elif jump and size == 2 and v == 0:
                text = "    .word 0"                # empty entry of a jump table, not a pointer
            else:
                text = "    .word $%04X" % v if size == 2 else "    .faraddr $%06X" % v
            out.append((o, self._with_eol(text, self._comment(canon(o), "eol"))))
        self.stats["table_bytes"] += e - s

    def _rows(self, s, e, width, cols, directive, out, state):
        """Emit values of `width` bytes, `cols` per line, breaking lines at labels."""
        img = self.p.img
        o = s
        while o < e:
            self._data_label(o, out, state)
            stop = min(e, o + cols * width, self._next_label(o, e))
            if (stop - o) % width:
                # a label in the middle of a value: fall back to bytes up to it
                out.append((o, "    .byte " + ", ".join("$%02X" % b for b in img[o:stop])))
                o = stop
                continue
            vals = [int.from_bytes(img[i:i + width], "little") for i in range(o, stop, width)]
            text = "    %s %s" % (directive, ", ".join("$%0*X" % (2 * width, v) for v in vals))
            out.append((o, self._with_eol(text, self._comment(canon(o), "eol"))))
            o = stop

    def _emit_typed(self, reg, s, e, d, out, state):
        t = d.type
        img = self.p.img
        if t in ("bytes", "words", "longs", "struct") and e - s > self.numbers and (
                e - s > TYPED_INLINE_MAX or not self._reg_has_code[reg.off]):
            out.append((None, "    ; %s%s, %d bytes: not listed (see docs/database.md, \"Data\")" % (
                t, " of " + d.args["of"] if t == "struct" else "", e - s)))
            self._emit_slice(s, e, s, e, out, state)
            return
        if t == "bytes":
            self._rows(s, e, 1, self._cols(d, 16), ".byte", out, state)
        elif t == "words":
            self._rows(s, e, 2, self._cols(d, 8), ".word", out, state)
        elif t == "longs":
            self._rows(s, e, 3, self._cols(d, 4), ".faraddr", out, state)
        elif t in ("ptr16", "ptr24"):
            self._emit_table(s, e, d.args["_ents"], d.args["_size"], out, state)
            return
        elif t == "struct":
            self._rows(s, e, 1, d.args["_size"], ".byte", out, state)
        elif t == "fill":
            if len(set(img[s:e])) == 1:
                self._emit_fill(s, e, out, state)
                return
            self.p.problem("error", "data %s-%s: 'fill' but the bytes are not all the same" % (fa(d.start), fa(d.end)),
                           d.file, d.line)
            self._emit_slice(s, e, s, e, out, state)
            return
        elif t == "asset":
            path = d.args.get("path") or (d.args["_pos"][0] if d.args["_pos"] else None)
            if not path:
                self.p.problem("error", "data %s: asset needs path=<file>" % fa(d.start), d.file, d.line)
                self._emit_slice(s, e, s, e, out, state)
                return
            self._emit_incbin_file(s, e, self._asset_path(s, e, path), out, state, "asset_bytes")
            return
        else:                                   # text and anything else that must stay out of the source
            self._emit_slice(s, e, s, e, out, state)
            return
        self.stats["typed_bytes"] += e - s

    @staticmethod
    def _cols(d, default):
        try:
            return max(1, min(64, int(d.args.get("cols", default))))
        except ValueError:
            return default

    def _emit_fill(self, s, e, out, state):
        img = self.p.img
        o = s
        cut = self.shrink.get(s, 0)
        if cut:
            e -= cut                            # shifted build: part of this fill is left out
            out.append((None, "    ; shifted build: %d byte(s) of this fill left out" % cut))
        while o < e:
            self._data_label(o, out, state)
            stop = self._next_label(o, e)
            out.append((o, self._with_eol("    .res %d, $%02X" % (stop - o, img[o]), self._comment(canon(o), "eol"))))
            o = stop
        self.stats["fill_bytes"] += e - s

    def _asset_path(self, s, e, path):
        """Include path for a built asset, or None to fall back to the ROM slice."""
        inc = path.replace("{build}/", "").replace("{build}\\", "").replace("\\", "/")
        if self.asset_files is None:
            return inc
        return self.asset_files.get((s, e))

    def _emit_asset(self, s, e, a, out, state):
        self._emit_incbin_file(s, e, self._asset_path(s, e, a.path), out, state, "asset_bytes")

    def _emit_incbin_file(self, s, e, inc, out, state, stat):
        if inc is None:
            self._emit_slice(s, e, s, e, out, state)
            return
        if self.mod is not None:
            out.append((None, self.mod.marker(s)))           # where the range ends up, for the report
            if (s, e) in self.mod.changed:
                self.mod.emit_asset(self, s, e, inc, out, state)
                return
        o = s
        while o < e:
            self._data_label(o, out, state)
            if self._ptr_field(o, out):
                o += self.p.ptr_fields[o][0]
                continue
            stop = self._next_field(o, self._next_label(o, e))
            if o == s and stop == e:
                text = '    .incbin "%s"' % inc
            else:
                text = '    .incbin "%s", $%X, $%X' % (inc, o - s, stop - o)
            out.append((o, self._with_eol(text, self._comment(canon(o), "eol"))))
            self.stats[stat] += stop - o          # only bytes emitted as .incbin (not pointer fields)
            o = stop

    def _next_field(self, o, e):
        """First pointer field offset in (o, e), or e."""
        fo = self.p.ptr_field_offs
        i = bisect.bisect_right(fo, o)
        return fo[i] if i < len(fo) and fo[i] < e else e

    def _ptr_field(self, o, out):
        """Emit the pointer field at o (data.auto.txt) as a label reference; -> True if there is one."""
        f = self.p.ptr_fields.get(o)
        if f is None:
            return False
        size, t, a24 = f
        rt = self.p.ref_text(t, o)
        text = None
        if rt is not None:
            E, V = rt
            if size == 2 and views.word(E, V, a24 & 0xFFFF) is not None:
                text = "    .addr " + views.word(E, V, a24 & 0xFFFF)
            elif size == 3:
                text = far_statement(self.p.packed.get(o), E, V, a24, int.from_bytes(self.p.img[o:o + 3], "little"))
        if text is None:
            img = self.p.img
            text = "    .byte " + ", ".join("$%02X" % b for b in img[o:o + size])
        else:
            self.sym_data.add(o)
            self.sym_data_size[o] = size
        self._inner_labels(o, size, out)
        out.append((o, text))
        return True

    def _emit_slice(self, s, e, rs, re_, out, state):
        """Emit [s, e) as .incbin of the ROM slice [rs, re_)."""
        name = "rom/%06X.bin" % canon(rs)
        used = False
        o = s
        while o < e:
            stop = self._next_field(o, self._next_label(o, e))
            if stop - o <= self.numbers and o not in self.p.ptr_fields:
                self._rows(o, stop, 1, 16, ".byte", out, state)
                self.stats["inline_bytes"] += stop - o
                o = stop
                continue
            self._data_label(o, out, state)
            if self._ptr_field(o, out):
                o += self.p.ptr_fields[o][0]
                continue
            if o == rs and stop == re_:
                text = '    .incbin "%s"' % name
            else:
                text = '    .incbin "%s", $%X, $%X' % (name, o - rs, stop - o)
            out.append((o, self._with_eol(text, self._comment(canon(o), "eol"))))
            self.stats["incbin_bytes"] += stop - o
            used = True
            o = stop
        if used:                                  # a slice emitted entirely as pointer fields needs no file
            old = self.slices.get(name)
            if old is None or old[1] < re_ - rs:
                self.slices[name] = (rs, re_ - rs)

    def _cut_at_aligns(self, segs):
        """An `align` line can name a label in the middle of untyped data: a piece starts there, so that padding fits in front.
        A block of --shift shuffle can start there too."""
        out = []
        cuts = sorted(self._align_starts) if self._raw_cuts is None else self._raw_cuts
        for (a, b, fill) in segs:
            for c in cuts[bisect.bisect_right(cuts, a):bisect.bisect_left(cuts, b)]:
                out.append((a, c, fill))
                a = c
            out.append((a, b, fill))
        return out

    def _emit_bytes(self, s, e, out, state):
        """Untyped bytes as numbers, with the pointers among them."""
        o = s
        while o < e:
            if o in self.p.ptr_fields:
                self._data_label(o, out, state)
                self._ptr_field(o, out)
                o += self.p.ptr_fields[o][0]
                continue
            stop = self._next_field(o, e)
            self._rows(o, stop, 1, 16, ".byte", out, state)
            o = stop
        self.stats["inline_bytes"] += e - s

    def _emit_raw(self, reg, s, e, out, state):
        img = self.p.img
        has_code = self._reg_has_code[reg.off]
        i = bisect.bisect_right(self._param_starts, s) - 1
        if i >= 0 and s < self._param_ends[i]:              # parameters of a COP or BRK that is not written as a call
            stop = min(e, self._param_ends[i])
            self._item_start(s, out, state)
            self._emit_bytes(s, stop, out, state)
            if stop == e:
                return
            s = stop
        for (a, z) in self._mixed_fillers(reg) if self.shrink else ():
            if a in self.shrink and s <= a and z <= e:          # the layout needs its room: only its first bytes stay
                cut = self.shrink[a]
                if a > s:
                    self._emit_raw(reg, s, a, out, state)
                self._item_start(a, out, state)
                out.append((None, "    ; %d byte(s) of this unused space left out" % cut))
                self._emit_slice(a, z - cut, a, z - cut, out, state)
                if z < e:
                    self._emit_raw(reg, z, e, out, state)
                return
        # split off long runs of one repeated $00/$FF byte (padding)
        segs = []                              # (start, end, is_fill)
        o = nf = s
        while o < e:
            b = img[o]
            if b == 0x00 or b == 0xFF:
                j = o + 1
                while j < e and img[j] == b:
                    j += 1
                if j - o >= 32 or (o == s and j == e and j - o >= FILL_MIN):
                    if o > nf:
                        segs.append((nf, o, False))
                    segs.append((o, j, True))
                    nf = j
                o = j
            else:
                o += 1
        if nf < e:
            segs.append((nf, e, False))
        for (a, b, fill) in self._cut_at_aligns(segs):
            self._item_start(a, out, state)
            if fill:
                self._emit_fill(a, b, out, state)
            elif has_code and e - s <= RAW_INLINE_MAX:
                self._emit_bytes(a, b, out, state)
            else:
                self._emit_slice(a, b, a, b, out, state)

    # ------------------------------------------------------------------ files
    def _prepare(self):
        p = self.p
        self._special = {}
        for o, tb in p.table_at.items():
            self._special[o] = (o, o + (tb.end - tb.start), "table", tb)
        for d in p.datadefs:
            self._special[d.args["_off"]] = (d.args["_off"], d.args["_end"], "typed", d)
        for (o, e, a) in p.assets:
            self._special[o] = (o, e, "asset", a)
        self._special_offs = sorted(self._special)
        self._reg_has_code = {}
        for r in p.regions:
            i = bisect.bisect_left(p.insn_offs, r.off)
            self._reg_has_code[r.off] = i < len(p.insn_offs) and p.insn_offs[i] < r.offend
        spans = {}
        for (a, z) in self.db.param_ranges:
            o = to_off(a)
            if o is not None:
                spans[o] = max(spans.get(o, 0), o + z - a)
        for c in p.service_calls.values():
            if c.why is not None and c.end > c.off + 2:
                n = c.off + 2                               # up to the code that begins inside
                while n < c.end and p.kind[n] == 0:
                    n += 1
                spans[c.off + 2] = max(spans.get(c.off + 2, 0), n)
        self._param_starts = sorted(spans)
        self._param_ends = [spans[o] for o in self._param_starts]
        self.plan_layout(self.shift_spec)
        if self.mod is not None:
            self.mod.plan(self)
            self.grow = {}
            for (co, ce), ch in self.mod.changed.items():
                if ch.delta:
                    self.grow[ce] = self.grow.get(ce, 0) + ch.delta
            self._pieces()
            self.__dict__.pop("_piece_starts", None)
        self._keep_alignment()
        self._align_starts = set(to_off(s) for (s, _e, _n, _f, _l) in self.db.aligns)
        self._raw_cuts = sorted(self._align_starts | self.block_starts | {b for three in self.rot_three.values() for b in three})
        self.item_starts = set()
        self._align_done = set()

    def _item_start(self, o, out, state):
        """Hooks before the item at `o`: padding of a shifted build, the switch back to the main
        segment where the moved piece of a rotated area ends, and the start of a block that shuffle puts elsewhere."""
        if o in self.block_starts and o != self.p.region_of(o).off:      # (emit_region writes that one)
            out.append((o, shuffle.BLOCK))
            state[0] = state[1] = None           # other code may come before it: say the register widths again
        reg_cut = self._cut_at.get(o)
        if reg_cut is not None:
            out.append((None, ""))
            out.append((None, '.segment "%s"' % reg_cut))
        if o in self._align_starts:
            self.item_starts.add(o)
        n = self.pads.get(o)
        if n and o not in self._pads_done:
            self._pads_done.add(o)
            k = self.align_pads.get(o, 0) if hasattr(self, "align_pads") else 0
            if n - k:
                out.append((None, "    .res %d, $FF    ; shifted build: padding" % (n - k)))
            if k:
                out.append((None, "    .res %d, $FF    ; alignment padding (align in db/seeds.txt)" % k))
        if o in self._align_starts and (self.shift or self.mod is not None) and o not in self._align_done:
            self._align_done.add(o)
            name = self.align_marker_name(o)
            out.append((None, "    .export %s\n%s = *" % (name, name)))

    def source(self, reg, body=None, regs=None):
        """regs: all the files whose lines `body` holds (a shuffled area is one file)."""
        if body is None:
            body = self.emit_region(reg)
        p = self.p
        exports = [p.labels[o].name for r in regs or (reg,)
                   for o in self.lab_offs[bisect.bisect_left(self.lab_offs, r.off):bisect.bisect_left(self.lab_offs, r.offend)]
                   if p.labels[o].exported]
        out = ["; %s" % reg.path,
               "; %s-%s%s" % (fa(reg.start), fa(reg.end),
                              "" if reg.run == reg.start >> 16 else "  (runs in bank $%02X)" % reg.run),
               "; Generated from db/ and the ROM by tools/build.py; edit the database, not this file.",
               "",
               '.include "common.inc"',
               "",
               '.segment "%s"' % (self._three_segments(reg)[0][1] if reg.segment in self.rot_three else
                                   reg.segment + "_ROT" if (reg.off in self.rot_whole or reg.off in self.rot_cut)
                                   else reg.segment)]
        if exports:
            out.append("")
            line = ".export "
            for name in exports:
                if len(line) + len(name) > 100 and line != ".export ":
                    out.append(line.rstrip(", "))
                    line = ".export "
                line += name + ", "
            out.append(line.rstrip(", "))
        if body and body[0][1] != "":
            out.append("")
        out.extend(t for (_o, t) in body)
        return "\n".join(out) + "\n"

    def includes(self):
        p = self.p
        files = {}
        guard = gameprofile.current().var("COMMON_INC")
        files["include/common.inc"] = "\n".join([
            "; Included at the top of every source file. Read once per object file: tools/build.py may",
            "; assemble several consecutive source files as one object (ld65 takes at most 255 input files).",
            ".ifndef %s" % guard,
            "%s = 1" % guard,
            ".p816",
            ".autoimport +",
            '.include "macros.inc"',
            '.include "hardware.inc"',
            '.include "constants.inc"',
            '.include "structs.inc"',
            '.include "ram.inc"',
            *(['.include "services.inc"'] if self.db.forms else []),
            ".endif",
            ""])
        files["include/macros.inc"] = "\n".join([
            "; Shared macros.",
            ";",
            *MIRROR_NOTE[M.mode],
            *packed.macros(set(self.p.packed.values()) | (self.mod.told_forms() if self.mod is not None else set()) | {q.lin for fs in self.db.forms.values() for f in fs for q in f.params if q.lin is not None}),
            ""])
        if self.db.forms:
            longest = {}
            for c in p.service_calls.values():
                k = c.form.op, c.form.n
                longest[k] = max(longest.get(k, 0), len(c.args))
            files["include/services.inc"] = "\n".join(services.macros(self.db.forms, longest)) + "\n"
        hw = ["; SNES hardware registers."]
        for a in sorted(hardware.REGS):
            hw.append("%-12s = $%04X" % (hardware.REGS[a], a))
        files["include/hardware.inc"] = "\n".join(hw) + "\n"
        cs = ["; Constants (db/**/consts.txt)."]
        group = object()
        for c in sorted(self.db.consts.values(), key=lambda c: (c.group or "", c.value, c.name)):
            if c.group != group:
                group = c.group
                cs.append("")
                if group:
                    cs.append("; %s" % group)
            cs.append("%-28s = $%02X" % (c.name, c.value))
        files["include/constants.inc"] = "\n".join(cs) + "\n"
        st = ["; Structures (db/**/structs.txt)."]
        for s in sorted(self.db.structs.values(), key=lambda s: s.name):
            st.append("")
            fields = sorted(s.fields)
            flat = all(a[0] + a[1] <= b[0] for a, b in zip(fields, fields[1:])) and (not fields or fields[-1][0] + fields[-1][1] <= s.size)
            if s.views:
                st.extend(self._union_struct(s))
            elif flat:
                st.append(".struct %s" % s.name)
                pos = 0
                for (o, z, name) in fields:
                    if o > pos:
                        st.append("    %-20s .res %d" % ("", o - pos))
                    st.append("    %-20s .res %d" % (name, z))
                    pos = o + z
                if s.size > pos:
                    st.append("    %-20s .res %d" % ("", s.size - pos))
                st.append(".endstruct")
            else:
                st.append("; %s has overlapping fields: written as offsets" % s.name)
                st.append(".scope %s" % s.name)
                for (o, z, name) in fields:
                    st.append("    %-20s = $%02X" % (name, o))
                st.append(".endscope")
        files["include/structs.inc"] = "\n".join(st) + "\n"
        rm = ["; RAM variables (db/**/ram.txt). Low RAM ($0000-$1FFF) symbols have 16-bit values,",
              "; the rest of work RAM has 24-bit values ($7E2000-$7FFFFF)."]
        if M.mode == "sa1":
            rm.append("; I-RAM symbols have the address that both processors use ($3000-$37FF). The SA-1 has the same bytes at $0000-$07FF: name-$3000.")
        for r in p.ram_syms:
            v = p.ram_value(r.addr)
            rm.append("%-28s = $%0*X%s" % (r.name, 4 if v < 0x10000 else 6, v, "" if r.size == 1 else "    ; %d bytes" % r.size))
        if any(not p.is_work_ram(r.addr) for r in p.ram_syms):
            rm.append("; Save RAM symbols have the 24-bit address of the first bank that shows the byte.")
        if p.auto_ram:
            rm += ["", "; Addresses that have no name yet (automatic; the name follows the address)."]
            for key in sorted(p.auto_ram):
                v = p.ram_value(key)
                rm.append("%-28s = $%0*X" % (p.auto_ram_name(key), 4 if v < 0x10000 else 6, v))
        files["include/ram.inc"] = "\n".join(rm) + "\n"
        return files

    @staticmethod
    def _union_struct(s):
        """.struct lines for a struct with views (docs/database.md, "Structs"): every byte range where
        fields overlap -- a view against the plain fields, or plain fields against each other -- becomes
        a .union of anonymous .structs, one per view (and per chain of non-overlapping plain fields)."""
        plain = sorted(s.fields)
        spans = [(o, o + z) for v in s.views.values() for (o, z, _n) in v]
        for i, a in enumerate(plain):
            for b in plain[i + 1:]:
                if b[0] < a[0] + a[1]:
                    spans.append((a[0], max(a[0] + a[1], b[0] + b[1])))
        while True:                                    # merge, and swallow plain fields that cross a span
            spans.sort()
            merged = []
            for (a, b) in spans:
                if merged and a < merged[-1][1]:
                    merged[-1][1] = max(merged[-1][1], b)
                else:
                    merged.append([a, b])
            grow = False
            for (o, z, _n) in plain:
                for m in merged:
                    if o < m[1] and m[0] < o + z and (o < m[0] or o + z > m[1]):
                        m[0], m[1] = min(m[0], o), max(m[1], o + z)
                        grow = True
            spans = [tuple(m) for m in merged]
            if not grow:
                break

        def chains(fs):
            out = []
            for f in sorted(fs):
                for ch in out:
                    if ch[-1][0] + ch[-1][1] <= f[0]:
                        ch.append(f)
                        break
                else:
                    out.append([f])
            return out

        def row(name, n, ind):
            return "%s%-20s .res %d" % (" " * ind, name, n)

        out = [".struct %s" % s.name]
        pos = 0
        items = [(o, 0, (o, z, n)) for (o, z, n) in plain if not any(a <= o < b for (a, b) in spans)]
        items += [(a, 1, (a, b)) for (a, b) in spans]
        for (o, kind, it) in sorted(items):
            if o > pos:
                out.append(row("", o - pos, 4))
            if kind == 0:
                out.append(row(it[2], it[1], 4))
                pos = o + it[1]
                continue
            a, b = it
            alts = [("", ch) for ch in chains([f for f in plain if a <= f[0] < b])]
            for v in sorted(s.views):
                alts += [(v, ch) for ch in chains([f for f in s.views[v] if a <= f[0] < b])]
            out.append("    .union")
            for i, (v, ch) in enumerate(alts):
                out.append("        .struct" + ("    ; view %s" % v if v else ""))
                q = a
                for (fo, fz, fn) in ch:
                    if fo > q:
                        out.append(row("", fo - q, 12))
                    out.append(row(fn, fz, 12))
                    q = fo + fz
                if i == 0 and q < b:
                    out.append(row("", b - q, 12))
                out.append("        .endstruct")
            out.append("    .endunion")
            pos = b
        if s.size > pos:
            out.append(row("", s.size - pos, 4))
        out.append(".endstruct")
        return out

    def generate(self, only=None):
        """-> {path relative to the output directory: text}."""
        self._prepare()
        files = {}
        mixed = {r.off for a in self.areas if a[0] in self.shuffled for r in a[5]}
        bodies = {}
        for reg in self.p.regions:
            if only is not None and reg.path not in only:
                continue
            if reg.off in mixed:
                bodies[reg.off] = self.emit_region(reg)
                continue
            files["src/" + reg.path] = self.source(reg)
        for area in self.areas:
            if area[0] in self.shuffled:
                first = area[5][0]
                files.update(("src/" + r.path, "; %s: its blocks are in %s, shuffled with those of the other files of the area\n" % (r.path, first.path))
                             for r in area[5][1:])
                files["src/" + first.path] = self.source(first, [(None, t) for t in shuffle.assemble(self, area, bodies)], area[5])
        if mixed:
            self._pieces()                       # a planned place at which no line starts was taken back
            if hasattr(self, "_piece_starts"):
                del self._piece_starts
        if only is None:
            for o in self.lab_offs:
                if o not in self._emitted:
                    self.p.problem("error", "internal: label %s at %s was not emitted" % (
                        self.p.labels[o].name, fa(canon(o))))
        if only is None and self.pads:
            # padding is planned per offset; an offset no item starts at gets none -- map what was emitted
            lost = sorted(o for o in self.pads if o not in self._pads_done)
            for o in lost:
                del self.pads[o]
            self.pads_lost = lost
            self._pieces()
            if hasattr(self, "_piece_starts"):
                del self._piece_starts
        for k, v in self.includes().items():
            files["src/" + k] = v
        files["src/" + gameprofile.current().output("cfg")] = self.linker_config()
        return files

    def unused(self):
        """Database entries that did not attach to anything (after generate())."""
        out = []
        for addr, tags in self.db.comments.items():
            for tag in tags:
                if (addr, tag) not in self.used_comments:
                    out.append("comment (%s) at %s is not at the start of an instruction or data item" % (tag, fa(addr)))
        for addr, ent in self.db.operands.items():
            if addr not in self.used_operands and addr not in self.db.operands_auto:
                self.p.problem("error", "operand override at %s: no instruction with an operand starts there" % fa(addr),
                               ent[1], ent[2])
            elif addr not in self.used_operands:
                self.p.problem("warning", "generated operand line for %s: no instruction with an operand starts there; run "
                               "tools/dis/reloc.py" % fa(addr), ent[1], ent[2])
            elif addr in self.auto_rejected:
                number = to_off(addr) not in self.sym_sites
                self.p.problem("error" if number else "warning", "generated operand line for %s does not fit: %s; %s. Run "
                               "tools/dis/reloc.py; if the line comes back, write one in operands.txt" % (
                                   fa(addr), self.auto_rejected[addr], "the operand stays a number and does not follow a move"
                                   if number else "the operand got its label another way"), ent[1], ent[2])
        for (a, _bank, _less, file, line) in self.db.ptrimms:
            o = to_off(a)
            if o not in self.p.insn or canon(o) not in self.db.operands:      # (a line that does not fit has its own message)
                self.p.problem("error", "ptrimm %s: %s" % (fa(a), "no instruction starts there" if o not in self.p.insn else
                                                           "the operand stays a number and does not follow a move; run tools/dis/reloc.py, "
                                                           "which says why if that does not help"), file, line)
        self._dead_ptrfields()
        return out

    def _dead_ptrfields(self):
        """`ptrfield` lines on bytes that data.txt types as something else than pointers: the type wins, the field stays a
        number, and the address in it does not follow a move."""
        p = self.p
        plain = sorted((d.args["_off"], d.args["_end"], d) for d in p.datadefs if d.type not in ("ptr16", "ptr24"))
        starts = [t[0] for t in plain]
        said = set()
        for (a, _size, _bank, file, line, _lin) in self.db.ptrfield_seeds:
            o = to_off(a)
            if o is None or o in p.ptr_fields or (file, line) in said:
                continue
            i = bisect.bisect_right(starts, o) - 1
            if i >= 0 and o < plain[i][1]:
                d = plain[i][2]
                said.add((file, line))
                p.problem("error", "ptrfield %s has no effect: %s:%d types %s-%s as %s; the address stays a number and does not follow "
                          "a move. Split that range around the pointer" % (
                              fa(a), os.path.basename(d.file), d.line, fa(d.start), fa(d.end), d.type), file, line)

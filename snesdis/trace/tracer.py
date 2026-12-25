"""Recursive-descent 65816 tracer with M/X flag tracking and per-function exit-flag summaries.

Tracer(image).seed(addr24, m, x) ... .run()
  kind[off]  : 0 unknown, 1 opcode start, 2 operand byte
  tier[off]  : tier in force when the byte was first marked (1 = confirmed seeds, 2+ = heuristic)
  iflags[off]: set of (m, x) states the instruction was reached in
  ibank[off] : bank the instruction was first traced in (its run bank)
  tables[site off] = (table addr24, [target addr24...], is_call)   for JMP/JSR (abs,X)

Calls are followed with per-(target, m, x) exit-state summaries, so the state after a JSR/JSL
is the state the callee really returns with.
"""
import sys, json, collections
from snesdis.c816 import OPS, TRAPS, canon, oplen, to_off
from snesdis.mapping import M

BAD = {0x00: "BRK", 0x02: "COP", 0xDB: "STP", 0x42: "WDM"}
COND = {0x10, 0x30, 0x50, 0x70, 0x90, 0xB0, 0xD0, 0xF0}


BANK_JUMPS = {0x20, 0x4C, 0x7C, 0xFC}                 # JSR a, JMP a, JMP (a,X), JSR (a,X): their address lies in the program bank


def other_view(off, bank):
    """Is this byte at another place in the bank than in its own? ($00:FF90 of an SA-1 cartridge is $C0:7F90.) `run=` cannot say
    that, and it matters to the instructions of BANK_JUMPS only."""
    return M.mode == "sa1" and off < M.size and M.bank_of_run(off, bank) is None


class Tracer:
    def __init__(self, rom):
        self.rom = rom
        n = len(rom)
        self.kind = bytearray(n)
        self.tier = bytearray(n)
        self.cur_tier = 1
        self.iflags = {}                      # off -> set of (m,x) seen at this opcode start
        self.visited = set()
        self.work = []
        self.summary = collections.defaultdict(set)   # ctx -> exit (m,x) states
        self.waiters = collections.defaultdict(set)   # ctx -> {(ret_pc, pst, callerctx)}
        self.jsr_t = collections.defaultdict(set)     # target off -> caller offs
        self.jsl_t = collections.defaultdict(set)
        self.jmp_t = collections.defaultdict(set)     # JMP/JML/branch-long targets (non-call)
        self.tables = {}                      # site off -> (table addr24, [targets], is_call)
        self.diag = collections.defaultdict(list)
        self.func_tier = {}                   # function entry off -> tier
        self.ram_calls = collections.Counter()
        self.pea = []
        self.noplaus = 0
        self.prov = {}
        self.llr = [0.0] * 256
        self.pl_llr = 0.0
        self._pl_unknown_calls = []
        self.code_banks = set()
        self.pl_count = 0
        self.pl_known_calls = 0
        self.ibank = {}
        self.strict = False
        self.rare_ops = set()
        self.tabledata = set()
        self.exit_site = {}
        self.prev_summary = None
        self.go_on = set()                    # sites of declared tables that are read on behind a bad entry
        self.table_limit = {}      # site off -> max entries (manual override)
        self.pl_fail = None
        self.table_bases = set()   # offsets of known table starts (from a previous run)
        self.blacklist = set()
        self.badlog = []
        self._lastpc = 0
        self.preserve = set()                 # call targets forced to "returns with caller's flags"
        self._bankseen = set()
        self.open_calls = []                  # calls through a table that was not read
        self._settled = set()                 # settle_returns(): what it has gone on with
        self.immslot_rejected = set()
        self.long_banks = set()               # strict mode: banks a long operand may name (empty = any)
        self.need_closed = False              # strict mode: every path must end within the budget
        self.deferred = []                    # jump-table dispatches waiting to be read
        self._deferred_seen = set()
        self.pending_bases = set()
        self.forbid = set()                   # image offsets that must never be decoded as code
        self.nobranch = set()                 # conditional branches whose taken edge is not followed
        self.noexit = set()                   # RTS/RTL that are not a return of their routine
        self.returns = {}                     # run address of a routine -> (m, x) its caller goes on with
        self.mxforce = {}                     # run address -> (m or None, x or None): state forced there
        self.inline = {}                      # offset of a routine -> (m, x): it jumps through the table of words behind the call (`inlinetable`)
        self.services = {}                    # (opcode of COP or BRK, second byte or None for any) -> [db.Service]: `cop` and `brk` lines
        self.open_ends = collections.defaultdict(set)   # context -> {offset of a jump in it whose target is not in the instruction}
        self.anybank = set()                  # offsets of code that is known to run in more than one bank
        self.copargs = {}                     # offset of a COP or BRK -> what service() says
        self.params = set()                   # offsets of the parameter bytes: neither code nor free data

    def bad_op(self, off):
        """An opcode that no path runs into: BRK/COP/STP/WDM, but for a declared trap or COP service."""
        op = self.rom[off]
        return op in BAD and op not in TRAPS and not self.service(off)

    def service(self, off):
        """The parameters of the COP or BRK at off when a line makes it a call of the game's handler: (bytes, code addresses,
        data addresses, returns?, {offset: bank}), the addresses as [(offset, size)]; those with an entry in the last item are not in
        the bank of the program. None without a line for its number, or when none of
        them fits the parameters: a line with a condition goes before the one without."""
        op = self.rom[off]
        lines = self.services.get((op, self.rom[off + 1])) or self.services.get((op, None)) or ()
        for s in sorted(lines, key=lambda s: s.when is None):
            found = self.fit(s, off + 2)
            if found:
                return found
        return None

    def fit(self, s, at):
        """What the line s says about the parameters at the offset at, or None when it is not for them. A list of words in
        front of them, which goes on as long as a word has a bit of the mask, is counted here, and so is a table behind them."""
        n = 0
        if s.mask:
            while n < 64 and int.from_bytes(self.rom[at + n:at + n + 2], "little") & s.mask:
                n += 2
            n += 2
        head = self.rom[at + n:at + n + 2]
        if s.when and int.from_bytes(self.rom[at + n + s.when[2]:at + n + s.when[2] + s.when[0]], "little") != s.when[1]:
            return None

        def address(o, k):                      # not one of the values that none= calls no address
            v = int.from_bytes(self.rom[at + n + o:at + n + o + k], "little")
            return not any(lo <= v <= hi for lo, hi in s.none.get(o, ()))
        size, code, data = n + s.size, [(o + n, k) for o, k in s.code if address(o, k)], [(o + n, k) for o, k in s.data if address(o, k)]
        if s.table:
            if len(head) < 2 or head[1] < head[0]:
                return None
            k = 3 if s.table.endswith("24") else 2
            entries = [(size + k * i, k) for i in range(head[1] - head[0] + 1)]
            size += k * len(entries)
            if s.table.startswith("code"):
                code += entries
            else:
                data += entries
        banks = {o + n: self.rom[at + n + b[1]] if isinstance(b, tuple) else b for o, b in s.banks.items()}
        return size, code, data, s.returns, banks

    def cop_targets(self, pc):
        """Code addresses among the parameters of the COP or BRK at pc: a word is in the bank of the program."""
        off = to_off(pc)
        out = []
        _size, code, _data, _returns, banks = self.service(off)
        for (at, size) in code:
            v = int.from_bytes(self.rom[off + 2 + at:off + 2 + at + size], "little")
            out.append(v if size == 3 else banks.get(at, pc >> 16) << 16 | v)
        return [t for t in out if to_off(t) is not None]                  # a service may take 0 for "none"

    # ------------------------------------------------------------------
    def seed(self, pc, m, x, as_func=True):
        ctx = (pc, m, x) if as_func else None
        if as_func:
            off = to_off(pc)
            if off is not None:
                self.func_tier.setdefault(off, self.cur_tier)
        self.work.append((pc, m, x, (), ctx, (0, 'seed')))

    def plausible(self, pc, m, x, budget=300, depth=0):
        ok = self._plausible(pc, m, x, budget)
        if ok and self.strict and depth < 2:
            cnt, kc, lr = self.pl_count, self.pl_known_calls, self.pl_llr
            for (t, tm, tx) in list(self._pl_unknown_calls):
                if not self.plausible(t, tm, tx, 400, depth + 1):
                    self.pl_fail = (t, 904)
                    return False
            self.pl_count, self.pl_known_calls, self.pl_llr = cnt, kc, lr
        return ok

    def _sets_state(self, off, m, x):
        """Traced code at off that begins with a REP or SEP after which it runs in a state it is known in, whatever state it is
        reached in: a common way out that several routines jump to."""
        op, bits = self.rom[off], self.rom[off + 1]
        if op not in (0xC2, 0xE2):
            return False
        v = int(op == 0xE2)
        return (v if bits & 0x20 else m, v if bits & 0x10 else x) in self.iflags.get(off + 2, ())

    def _plausible(self, pc, m, x, budget=300):
        """Speculative bounded trace (branches followed, calls assumed flag-preserving).
        Reject on BRK/COP/STP/WDM (unless the profile declares them as traps), non-ROM flow, FF-run decode, or landing inside a known operand."""
        rom = self.rom
        seen = set()
        stack = [(pc, m, x)]
        n = 0
        spec_starts = set()
        spec_operands = set()
        self.pl_count = 0
        self.pl_known_calls = 0
        self.pl_llr = 0.0
        self._pl_unknown_calls = []
        while stack and n < budget:
            pc, m, x = stack.pop()
            while n < budget:
                if n and pc in self.mxforce:
                    break                      # `setmx`: read by hand, and run() goes on with the widths given there
                if (pc, m, x) in seen:
                    break
                seen.add((pc, m, x))
                off = to_off(pc)
                if off is None or off + 4 > len(rom):
                    self.pl_fail = (pc, 15); return False
                k = self.kind[off]
                if k == 2 or off in self.forbid or off in self.params:
                    self.pl_fail = (pc, 18); return False
                if k == 1 and (m, x) in self.iflags.get(off, ()):
                    break                      # joins already-traced code in the same mode
                if k == 1 and self.strict and not self._sets_state(off, m, x):
                    self.pl_fail = (pc, 910); return False      # joins traced code in a state it never runs in
                op = rom[off]
                if self.bad_op(off):
                    self.pl_fail = (pc, 23); return False
                if self.strict:
                    if op in self.rare_ops or off in self.tabledata:
                        self.pl_fail = (pc, 900); return False
                    lnx = oplen(op, m, x)
                    for q in range(1, lnx):
                        if self.kind[off + q] == 1 or (off + q) in spec_starts:
                            self.pl_fail = (pc, 901); return False
                    if off in spec_operands:
                        self.pl_fail = (pc, 902); return False
                    spec_starts.add(off)
                    for q in range(1, lnx):
                        spec_operands.add(off + q)
                if op == 0xFF and rom[off + 1] == 0xFF and rom[off + 2] == 0xFF:
                    self.pl_fail = (pc, 25); return False
                n += 1
                self.pl_count = n
                self.pl_llr += self.llr[op]
                ln = oplen(op, m, x)
                operand = int.from_bytes(rom[off + 1:off + ln], "little")
                if self.strict and ln == 4 and self.long_banks and (operand >> 16) not in self.long_banks:
                    self.pl_fail = (pc, 905); return False      # long address in a bank known code never uses
                if op == 0xC2:
                    if operand & 0x20: m = 0
                    if operand & 0x10: x = 0
                elif op == 0xE2:
                    if operand & 0x20: m = 1
                    if operand & 0x10: x = 1
                if op in (0x60, 0x6B, 0x40, 0x6C, 0x7C, 0xDC) or op in TRAPS:
                    break
                if op in (0x00, 0x02):
                    size, _code, _data, returns, _banks = self.service(off)
                    stack += [(t, m, x) for t in self.cop_targets(pc)]
                    if not returns:
                        break
                    ln += size
                if op in COND:
                    t = (pc & 0xFF0000) | ((pc + 2 + (operand - 256 if operand > 127 else operand)) & 0xFFFF)
                    if pc not in self.nobranch:
                        stack.append((t, m, x))
                elif op == 0x80:
                    pc = (pc & 0xFF0000) | ((pc + 2 + (operand - 256 if operand > 127 else operand)) & 0xFFFF)
                    continue
                elif op == 0x82:
                    pc = (pc & 0xFF0000) | ((pc + 3 + (operand - 65536 if operand > 32767 else operand)) & 0xFFFF)
                    continue
                elif op == 0x4C:
                    if to_off((pc & 0xFF0000) | operand) is None and operand >= 0x2000 and not M.sa1_ram((pc & 0xFF0000) | operand):
                        self.pl_fail = (pc, 906); return False      # jump into the I/O area
                    pc = (pc & 0xFF0000) | operand
                    continue
                elif op == 0x5C:
                    if to_off(operand) is None:
                        if (operand >> 16) in (0x7E, 0x7F, 0x00) or M.sa1_ram(operand):
                            break
                        self.pl_fail = (pc, 907); return False
                    pc = operand
                    continue
                elif op in (0x20, 0x22):
                    t = operand if op == 0x22 else ((pc & 0xFF0000) | operand)
                    to = to_off(t)
                    if to is None:
                        if op == 0x22 and (operand >> 16) not in (0x7E, 0x7F, 0x00) and not M.sa1_ram(operand):
                            self.pl_fail = (pc, 63); return False
                        if op == 0x20 and operand >= 0x2000 and not M.sa1_ram(t):
                            self.pl_fail = (pc, 908); return False  # call into the I/O area
                    elif to in self.inline:
                        break                  # a table comes next, not code
                    elif t in self.blacklist or t in self.preserve:
                        pass
                    elif self.bad_op(to) or self.kind[to] == 2:
                        self.pl_fail = (pc, 65); return False
                    elif self.strict and self.kind[to] == 0 and (to in self.tabledata or (op == 0x22 and self.code_banks and M.bank_of(to) not in self.code_banks)):
                        self.pl_fail = (pc, 903); return False
                    elif self.kind[to] == 1:
                        self.pl_known_calls += 1
                    elif self.strict:
                        self._pl_unknown_calls.append((t, m, x))
                    elif self.prev_summary is not None:
                        ex = self.prev_summary.get((t, m, x))
                        if ex is None or len(ex) != 1:
                            break              # callee exit flags unknown: stop speculating on this path
                        m, x = next(iter(ex))
                pc = (pc & 0xFF0000) | ((pc + ln) & 0xFFFF)
        if self.strict and self.need_closed and (stack or n >= budget):
            self.pl_fail = (pc, 909); return False      # did not come to an end within the budget
        return True

    def read_table(self, bank, base, m, x, site):
        rom = self.rom
        ents = []
        min_above = 0x10000
        for i in range(256):
            ea = base + 2 * i
            if ea + 1 > 0xFFFF or ea >= min_above:
                break
            eoff = to_off((bank << 16) | ea)
            if eoff is None:
                break
            if self.kind[eoff] or self.kind[eoff + 1] or eoff in self.params:
                break
            t = rom[eoff] | (rom[eoff + 1] << 8)
            tgt = (bank << 16) | t
            declared = i < self.table_limit.get(site, 0)
            if t in (0, 0xFFFF) and declared:
                ents.append(None)              # an empty entry of a table whose length is declared
                continue
            if to_off(tgt) is None:
                break
            if base <= t <= ea + 1:
                break
            if site in self.table_limit and i >= self.table_limit[site]:
                break
            if i > 0 and (eoff in self.table_bases or eoff in self.pending_bases):
                break
            if to_off(tgt) in self.table_bases or to_off(tgt) in self.pending_bases:
                self.diag["table_entry_is_table"].append((site, tgt))
                break                          # the start of another jump table is not code
            if not self.plausible(tgt, m, x):
                self.noplaus += 1
                self.diag["table_entry_implausible"].append((site, tgt, self.pl_fail[0], self.pl_fail[1]))
                if declared and site in self.go_on:
                    ents.append(None)          # the table is longer all the same: go on behind this one
                    self.diag["table_entry_left"].append((site, tgt, self.pl_fail[0]))
                    continue
                break
            ents.append(tgt)
            if t > ea + 1:
                min_above = min(min_above, t)
        return ents

    def cont(self, ret_pc, em, ex, pst, ctx, cm, cx, callee):
        """Queue a call continuation, filtered by speculative plausibility."""
        if self.plausible(ret_pc, em, ex):
            self.work.append((ret_pc, em, ex, pst, ctx, (callee, 'ret')))
        elif (cm, cx) != (em, ex) and self.plausible(ret_pc, cm, cx):
            self.diag["ret_state_fallback"].append((ret_pc, callee))
            self.work.append((ret_pc, cm, cx, pst, ctx, (callee, 'ret-fallback')))
        else:
            self.diag["ret_rejected"].append((ret_pc, callee, self.pl_fail[0], self.pl_fail[1], em * 2 + ex, cm * 2 + cx))

    def call(self, target, m, x, ret_pc, pst, ctx, site_off, long, site_pc=0):
        toff = to_off(target)
        if target in self.blacklist:
            self.work.append((ret_pc, m, x, pst, ctx, (target, 'ret-blacklisted')))
            return
        (self.jsl_t if long else self.jsr_t)[toff].add(site_off)
        self.func_tier.setdefault(toff, self.cur_tier)
        if target in self.preserve:
            self.work.append((target, m, x, (), None, (site_pc, 'call', m, x)))
            self.work.append((ret_pc, m, x, pst, ctx, (target, 'ret-preserve')))
            return
        cctx = (target, m, x)
        w = (ret_pc, pst, ctx, m, x)
        if w not in self.waiters[cctx]:
            self.waiters[cctx].add(w)
            for (em, ex) in list(self.summary[cctx]):
                self.cont(ret_pc, em, ex, pst, ctx, m, x, target)
        self.work.append((target, m, x, (), cctx, (site_pc, 'call', m, x)))

    def inline_table(self, target, m, x, table, pst, ctx, site_off, long, site_pc):
        """A call of a routine that jumps through the table of words behind the call: the routine is code, what
        follows the call is a jump table, and its entries return for the caller."""
        toff = to_off(target)
        (self.jsl_t if long else self.jsr_t)[toff].add(site_off)
        self.func_tier.setdefault(toff, self.cur_tier)
        self.work.append((target, m, x, (), None, (site_pc, 'call', m, x)))
        self.defer(table, *self.inline[toff], pst, ctx, site_pc, site_off, table, False)

    def defer(self, table, m, x, pst, ctx, pc, site_off, nxt, is_call):
        """Jump tables are read only when no straight-line work is left, lowest table first: by then the code
        reached directly (which often follows the table) is marked and bounds the table."""
        at = to_off(table)
        key = (at, site_off, m, x, pst, ctx)
        if key not in self._deferred_seen:
            self._deferred_seen.add(key)
            self.deferred.append((at if at is not None else -1, site_off, table >> 16, table & 0xFFFF, m, x, pst, ctx, pc, nxt, is_call))

    def do_return(self, m, x, ctx):
        if ctx is None:
            return
        m, x = self.returns.get(ctx[0], (m, x))
        if (m, x) not in self.summary[ctx]:
            self.exit_site[(ctx, m, x)] = self._lastpc
            self.summary[ctx].add((m, x))
            for (ret_pc, pst, cctx, cm, cx) in list(self.waiters[ctx]):
                self.cont(ret_pc, m, x, pst, cctx, cm, cx, ctx[0])

    # ------------------------------------------------------------------
    def run(self):
        rom = self.rom
        kind = self.kind
        while self.work or self.deferred:
            if not self.work:
                self.deferred.sort(key=lambda d: (d[0], d[1]))
                (_to, off, bank, operand, m, x, pst, ctx, pc, nxt, is_call) = self.deferred.pop(0)
                self.pending_bases = set(d[0] for d in self.deferred)
                ents = self.read_table(bank, operand, m, x, off)
                old = self.tables.get(off)
                if old is None or len(ents) > len(old[1]):
                    self.tables[off] = ((bank << 16) | operand, ents, is_call)
                if is_call and not any(ents):
                    self.open_calls.append((off, m, x, nxt, pst, ctx, pc))
                for t in filter(None, ents):
                    if is_call:
                        self.call(t, m, x, nxt, pst, ctx, off, False, pc)
                    else:
                        self.work.append((t, m, x, pst, ctx, (pc, 'jtab', m, x)))
                continue
            pc, m, x, pst, ctx, origin = self.work.pop()
            prev_op = None
            hist = []
            while True:
                off = to_off(pc)
                if off is None:
                    self.diag["ran_into_ram"].append(pc)
                    break
                f = self.mxforce.get(pc)
                if f is not None:             # `setmx`: the state here is known, whatever the path says
                    m = m if f[0] is None else f[0]
                    x = x if f[1] is None else f[1]
                key = (pc, m, x, pst, ctx)
                if key in self.visited:
                    break
                if off in self.forbid:
                    self.diag["forbidden"].append((pc,))
                    break
                self.visited.add(key)
                if (pc, m, x) not in self.prov:
                    self.prov[(pc, m, x)] = origin
                op = rom[off]
                ln = oplen(op, m, x)
                bank = pc >> 16
                if off + ln > len(rom) or ((pc & 0xFFFF) + ln) > 0x10000:
                    self.diag["bank_overrun"].append(pc)
                    break
                # marking
                if kind[off] == 2 or off in self.params:
                    self.diag["overlap"].append((pc, m, x))
                fl = self.iflags.setdefault(off, set())
                if (m, x) not in fl:
                    fl.add((m, x))
                    md = OPS[op][1]
                    if (md == "im" and len(set(f[0] for f in fl)) > 1) or (md == "ix" and len(set(f[1] for f in fl)) > 1):
                        self.diag["flag_conflict"].append((pc, sorted(fl)))
                if kind[off] == 0:
                    kind[off] = 1
                    self.tier[off] = self.cur_tier
                    self.ibank[off] = bank
                elif kind[off] == 1 and self.ibank[off] != bank and off not in self.anybank and (off, bank) not in self._bankseen and (
                        op in BANK_JUMPS or not other_view(off, bank) and not other_view(off, self.ibank[off])):
                    self._bankseen.add((off, bank))
                    self.diag["bank_conflict"].append((pc, self.ibank[off]))
                for i in range(1, ln):
                    if kind[off + i] == 0:
                        kind[off + i] = 2
                        self.tier[off + i] = self.cur_tier
                    elif kind[off + i] == 1:
                        self.diag["overlap"].append((pc, m, x))
                operand = int.from_bytes(rom[off + 1:off + ln], "little")
                self._lastpc = pc
                pm, px = m, x
                hist.append((op, operand, m, x))
                nxt = (pc & 0xFF0000) | ((pc + ln) & 0xFFFF)

                if op in TRAPS:               # a deliberate stop: the path ends here
                    self.diag["trap"].append((pc, ctx[0] if ctx else None))
                    break
                if op in (0x00, 0x02) and self.service(off):
                    # a service of the game: parameters follow, and the code goes on behind them
                    size, _code, _data, returns, _banks = self.copargs[off] = self.service(off)
                    self.params.update(range(off + 2, off + 2 + size))
                    if any(kind[off + 2:off + 2 + size]):
                        self.diag["overlap"].append((pc, m, x))
                    for t in self.cop_targets(pc):
                        self.jmp_t[to_off(t)].add(off)
                        self.work.append((t, m, x, pst, ctx, (pc, 'cop', m, x)))
                    if not returns:
                        break
                    nxt = (pc & 0xFF0000) | ((nxt + size) & 0xFFFF)
                    hist = hist if size == 0 else []
                elif op in BAD:
                    self.diag["bad_" + BAD[op]].append((pc, ctx[0] if ctx else None))
                    self.badlog.append((pc, m, x, ctx))
                    if op != 0x42:
                        break
                if op == 0xC2:
                    if operand & 0x20: m = 0
                    if operand & 0x10: x = 0
                elif op == 0xE2:
                    if operand & 0x20: m = 1
                    if operand & 0x10: x = 1
                elif op == 0x08:
                    pst = (pst + ((m, x),))[-6:]
                elif op == 0x28:
                    if pst:
                        m, x = pst[-1]
                        pst = pst[:-1]
                    else:
                        self.diag["plp_unknown"].append(pc)
                elif op == 0xFB:
                    if prev_op == 0x38:
                        m, x = 1, 1
                elif op in COND:
                    t = (pc & 0xFF0000) | ((pc + 2 + (operand - 256 if operand > 127 else operand)) & 0xFFFF)
                    if pc not in self.nobranch:
                        self.work.append((t, m, x, pst, ctx, (pc, 'br', m, x)))
                elif op == 0x80:
                    pc = (pc & 0xFF0000) | ((pc + 2 + (operand - 256 if operand > 127 else operand)) & 0xFFFF)
                    prev_op = op
                    origin = (self._lastpc, 'jmp', pm, px)
                    continue
                elif op == 0x82:
                    pc = (pc & 0xFF0000) | ((pc + 3 + (operand - 65536 if operand > 32767 else operand)) & 0xFFFF)
                    prev_op = op
                    origin = (self._lastpc, 'jmp', pm, px)
                    continue
                elif op == 0x4C:
                    if to_off((pc & 0xFF0000) | operand) is None and 0x2000 <= operand < 0x8000 and not M.sa1_ram((pc & 0xFF0000) | operand):
                        self.diag["io_call"].append((pc, (pc & 0xFF0000) | operand))
                    pc = (pc & 0xFF0000) | operand
                    if to_off(pc) is not None:
                        self.jmp_t[to_off(pc)].add(off)
                    else:
                        self.open_ends[ctx].add(off)
                    prev_op = op
                    origin = (self._lastpc, 'jmp', pm, px)
                    continue
                elif op == 0x5C:
                    if to_off(operand) is None:
                        self.diag["jml_ram"].append((pc, operand))
                        self.open_ends[ctx].add(off)
                        break
                    self.jmp_t[to_off(operand)].add(off)
                    pc = operand
                    prev_op = op
                    origin = (self._lastpc, 'jmp', pm, px)
                    continue
                elif op == 0x20:
                    t = (pc & 0xFF0000) | operand
                    if to_off(t) is None:
                        self.ram_calls[t] += 1
                        if 0x2000 <= operand < 0x8000 and not M.sa1_ram(t):
                            self.diag["io_call"].append((pc, t))     # not RAM, not ROM: wrong bank or not code
                    elif to_off(t) in self.inline:
                        self.inline_table(t, m, x, nxt, pst, ctx, off, False, pc)
                        break
                    else:
                        self.call(t, m, x, nxt, pst, ctx, off, False, pc)
                        break
                elif op == 0x22:
                    if to_off(operand) is None:
                        self.ram_calls[operand] += 1
                    elif to_off(operand) in self.inline:
                        self.inline_table(operand, m, x, nxt, pst, ctx, off, True, pc)
                        break
                    else:
                        self.call(operand, m, x, nxt, pst, ctx, off, True, pc)
                        break
                elif op in (0x60, 0x6B):
                    if pc in self.noexit:
                        self.open_ends[ctx].add(off)
                        break
                    t = self.push_trick(hist, pc, op == 0x6B)
                    if t is not None:
                        self.diag["push_ret_trick"].append((pc, t))
                        self.jmp_t[to_off(t)].add(off) if to_off(t) is not None else None
                        if to_off(t) is None:
                            break
                        pc = t
                        hist = []
                        prev_op = op
                        origin = (self._lastpc, 'pushret', pm, px)
                        continue
                    if prev_op in (0x48, 0xDA, 0x5A, 0xF4, 0x62, 0xD4):
                        self.diag["rts_after_push"].append((pc,))
                    self.do_return(m, x, ctx)
                    break
                elif op == 0x40:
                    break
                elif op == 0x6C:
                    self.diag["jmp_ind"].append((pc, operand))
                    to = to_off(operand)          # the pointer is read from bank 0
                    if operand >= 0x8000 and to is not None:
                        t = rom[to] | (rom[to + 1] << 8)
                        pc = (pc & 0xFF0000) | t
                        prev_op = op
                        continue
                    if not self.pushed_next(hist, nxt):
                        self.open_ends[ctx].add(off)
                        break
                    hist = []                 # the callee took the address off the stack
                elif op == 0xDC:
                    self.diag["jml_ind"].append((pc, operand))
                    if not self.pushed_next(hist, nxt):
                        self.open_ends[ctx].add(off)
                        break
                    hist = []                 # the callee took the address off the stack
                elif op == 0x7C or op == 0xFC:
                    self.defer((bank << 16) | operand, m, x, pst, ctx, pc, off, nxt, op == 0xFC)
                    if op == 0x7C:
                        self.open_ends[ctx].add(off)
                    break
                elif op == 0xF4:
                    self.pea.append((pc, operand))
                elif op == 0x62:
                    self.pea.append((pc, (pc + 3 + (operand - 65536 if operand > 32767 else operand)) & 0xFFFF))
                prev_op = op
                origin = (pc, 'seq', pm, px)
                pc = nxt

    def pushed_next(self, hist, nxt):
        """`pea next-1 : jml [cell]` is a call through a pointer, and so are `per next-1 : jmp (cell)` and
        `ldx #next-1 : phx : jmp (cell)`: the code after it runs when the callee returns. The register widths there
        are taken to be those of the jump."""
        ops = [(0, 0, 0, 0), (0, 0, 0, 0)] + hist[-3:-1]
        op, operand, m, x = ops[-1]
        if op in (0xDA, 0x5A, 0x48) and not (m if op == 0x48 else x):
            op, operand = 0xF4 if ops[-2][0] == {0xDA: 0xA2, 0x5A: 0xA0, 0x48: 0xA9}[op] else 0, ops[-2][1]
        if op == 0x62:                        # relative to the jump behind it, which has three bytes
            op, operand = 0xF4, nxt - 3 + operand & 0xFFFF
        return op == 0xF4 and operand == (nxt - 1) & 0xFFFF

    # ------------------------------------------------------------------
    def table_data_bytes(self):
        """Mark jump-table bytes (not code) -> set of offsets."""
        s = set()
        for site, (tab, ents, _) in self.tables.items():
            o = to_off(tab)
            if o is None:
                continue
            for i in range(len(ents) * 2):
                s.add(o + i)
        return s

    def settle_returns(self, targets):
        """Routines that are called and have shown no return, because they end in a jump whose targets only the database knows
        (targets: {offset of the jump: [address]}): go on from there as a part of the routine. A `returns` line says at once
        what its callers go on with. -> True when there is new work"""
        for cctx in [c for c, ws in self.waiters.items() if ws and not self.summary[c]]:
            if cctx[0] in self.returns:
                self.do_return(*self.returns[cctx[0]], cctx)
                continue
            for site in sorted(self.open_ends.get(cctx, ())):
                for a in targets.get(site, ()):
                    o = to_off(a)
                    if (cctx, site, a) in self._settled or o is None or self.kind[o] == 2:
                        continue
                    self._settled.add((cctx, site, a))
                    self.work += [(a, m, x, (), cctx, (canon(site), "jind", m, x)) for m, x in sorted(self.iflags[o if self.kind[o] == 1 else site])]
        for c in self.open_calls:              # `jsr (table,x)` whose table was not read
            off, m, x, nxt, pst, ctx, pc = c
            if self.kind[to_off(nxt)] == 0 and c not in self._settled:
                self._settled.add(c)
                for a in targets.get(off, ()):
                    self.call(a, m, x, nxt, pst, ctx, off, False, pc)
        return bool(self.work)

    def noreturn_calls(self):
        """Call continuations never traced because the callee never returned."""
        out = []
        for cctx, ws in self.waiters.items():
            if not self.summary[cctx]:
                for (ret_pc, pst, ctx, cm, cx) in ws:
                    o = to_off(ret_pc)
                    if o is not None and self.kind[o] == 0:
                        out.append((ret_pc, cctx))
        return out

    def stats(self):
        code = sum(1 for k in self.kind if k)
        return code

    def why(self, pc, m, x, n=30):
        out = []
        cur = (pc, m, x)
        for _ in range(n):
            o = self.prov.get(cur)
            if o is None:
                out.append("  %06X m%d x%d <- (no provenance)" % cur)
                break
            out.append("  %06X m%d x%d <- %06X %s" % (cur[0], cur[1], cur[2], o[0], o[1]))
            if o[1] in ('seed',):
                break
            # find predecessor state: try the same flags first, then others
            src = o[0]
            if o[1].startswith('ret'):
                exits = sorted(set(e for k, v in self.summary.items() if k[0] == src for e in v))
                out.append("     (return from callee %06X; callee exit states seen: %s)" % (src, exits))
                # continue at the call instruction (3 or 4 bytes before)
                found = None
                for back in (3, 4):
                    for c in [(cur[0] - back, cur[1], cur[2])] + [(cur[0] - back, a, b) for a in (0, 1) for b in (0, 1)]:
                        if c in self.prov:
                            found = c
                            break
                    if found:
                        break
                if not found:
                    break
                cur = found
                continue
            if len(o) >= 4:
                cur = (src, o[2], o[3])
                if cur not in self.prov:
                    out.append("  %06X m%d x%d <- (no provenance)" % cur)
                    break
            else:
                break
        return out

    PUSH1 = {0x08: 1, 0x8B: 1, 0x4B: 1}
    PULL1 = {0x28: 1, 0xAB: 1}

    def push_trick(self, hist, pc, is_long):
        """RTS/RTL reached with a constant return address pushed earlier in this straight-line path
        and a net-positive stack balance since: return the address execution resumes at, else None."""
        bal = 0
        hs = hist[:-1][-24:]
        for i in range(len(hs) - 1, -1, -1):
            op, operand, m, x = hs[i]
            if op == 0x48:   # PHA
                if (not m) and i > 0 and hs[i - 1][0] == 0xA9:
                    # LDA #imm16 ; PHA  -> candidate return address
                    if bal >= 0:
                        addr = (hs[i - 1][1] + 1) & 0xFFFF
                        bank = pc >> 16
                        if is_long:
                            for j in range(i - 2, max(i - 8, 0), -1):
                                if hs[j][0] == 0x48 and hs[j][2] and hs[j - 1][0] == 0xA9:
                                    bank = hs[j - 1][1] & 0xFF
                                    break
                                if hs[j][0] == 0x4B:
                                    break
                        return (bank << 16) | addr
                    return None
                bal += 1 if m else 2
            elif op == 0xF4 or op == 0x62:   # PEA / PER
                if bal >= 0:
                    if op == 0xF4:
                        addr = (operand + 1) & 0xFFFF
                    else:
                        continue
                    bank = pc >> 16
                    if is_long and i > 0 and hs[i - 1][0] == 0xA9 and False:
                        pass
                    return (bank << 16) | addr
                return None
            elif op in (0xDA, 0x5A):     # PHX / PHY; LDY #return-1 : PHY : PHA : RTS calls what A holds
                if not x and bal >= 0 and i > 0 and hs[i - 1][0] == (0xA2 if op == 0xDA else 0xA0):
                    bank = pc >> 16
                    if is_long and i > 2 and hs[i - 2][0] == 0x48 and hs[i - 2][2] and hs[i - 3][0] == 0xA9:
                        bank = hs[i - 3][1] & 0xFF
                    t = (bank << 16) | (hs[i - 1][1] + 1) & 0xFFFF
                    if to_off(t) is not None and self.plausible(t, m, x):
                        return t
                bal += 1 if x else 2
            elif op in (0x0B, 0xD4):
                bal += 2
            elif op in self.PUSH1:
                bal += 1
            elif op == 0x68:
                bal -= 1 if m else 2
            elif op in (0xFA, 0x7A):
                bal -= 1 if x else 2
            elif op == 0x2B:
                bal -= 2
            elif op in self.PULL1:
                bal -= 1
            elif op in (0x1B, 0x9A):   # TCS / TXS : unknown stack
                return None
        return None

    SNAP_FIELDS = ("kind", "tier", "iflags", "visited", "work", "summary", "waiters", "jsr_t", "jsl_t", "jmp_t",
                   "tables", "diag", "func_tier", "ram_calls", "pea", "prov", "ibank", "exit_site", "badlog",
                   "deferred", "_deferred_seen", "_bankseen", "copargs", "params", "open_ends", "open_calls", "_settled")

    def snapshot(self):
        import copy
        return {f: copy.deepcopy(getattr(self, f)) for f in self.SNAP_FIELDS}

    def restore(self, snap):
        import copy
        for f, v in snap.items():
            setattr(self, f, copy.deepcopy(v))

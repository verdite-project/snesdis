/* origins.c -- where did the addresses come from that a program used?  (called by ../audit.py)

   origins CONFIG OUT PIPE|-

Reads the emulator's instruction trace (one fixed-width row per instruction, state before it runs)
and follows every byte from the place in the ROM it was loaded from: through the registers, work
RAM, the stack, block moves and DMA. When a byte is used in an address of the ROM (a pointer, an
index that holds the address, a jump through RAM, a return address, a DMA source) and the database
does not know that the byte in the ROM is part of an address, that is a finding.

CONFIG (little endian, written by audit.py): "ORG1", u32 ROM size, u32 page[2048] (file offset of each
8 KB page of the 24-bit address space, FFFFFFFF = not ROM), 256 bytes operation, 256 bytes address
mode (the enums below), u32 number of interrupt handlers, u32 handler[], u32 bank shift (16 or 15),
the ROM, one byte per ROM byte: 0 = the database says it is a number, 1 = part of an address, 2 + n =
part of a 16-bit address in the bank that starts at file offset n << shift. Then u32 number of moved builds
and for each: u32 size, its ROM, u32 new[ROM size] (file offset of each byte in it, FFFFFFFF = left out).
With a moved build, every address made of parts the database does know is also worked out for that
build: it has to reach the same byte there. If not, a table was cut (`apart`). A block that DMA reads has to be in one piece.

It is an account, not an emulation: values come from the trace, and only work RAM is kept beside it.
Loads from work RAM are compared with that copy; "mismatch" in the output counts where they differ.

A cartridge with an SA-1 has "ORG2" and one more u32 behind the bank shift, the size of its BW-RAM. Its trace holds the
rows of both processors, those of the SA-1 with a `+` in column 22. Each has registers of its own; the RAM is one: work RAM,
then the 2 KB of I-RAM, then BW-RAM. The rows are worked through in the order they came, but each needs the next one of its
processor, so they wait in a queue. An interrupt is known by the stack, since its vector may be in a register. */
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#ifdef _WIN32
#include <windows.h>
#include <io.h>
#include <fcntl.h>
#endif

typedef uint8_t u8; typedef uint16_t u16; typedef uint32_t u32; typedef uint64_t u64;
enum { ROW = 61, NONE = 0xFFFFFFFF };

/* the order is that of audit.OPERATIONS and audit.MODES */
enum { O_OTHER, O_LDA, O_LDX, O_LDY, O_STA, O_STX, O_STY, O_STZ, O_ADC, O_SBC, O_AND, O_ORA, O_EOR, O_CMP, O_CPX, O_CPY, O_BIT,
       O_INC, O_DEC, O_ASL, O_LSR, O_ROL, O_ROR, O_TSB, O_TRB, O_INX, O_DEX, O_INY, O_DEY,
       O_TAX, O_TAY, O_TXA, O_TYA, O_TXY, O_TYX, O_TCD, O_TDC, O_TCS, O_TSC, O_TXS, O_TSX, O_XBA,
       O_PHA, O_PHX, O_PHY, O_PHD, O_PHB, O_PHK, O_PHP, O_PLA, O_PLX, O_PLY, O_PLD, O_PLB, O_PLP,
       O_PEA, O_PEI, O_PER, O_MVN, O_MVP, O_JMP, O_JML, O_JSR, O_JSL, O_RTS, O_RTL, O_RTI };
enum { M_IMP, M_ACC, M_IMM, M_D, M_DX, M_DY, M_DI, M_DXI, M_DIY, M_DIL, M_DILY, M_SR, M_SRY, M_A, M_AX, M_AY, M_AL, M_ALX,
       M_AI, M_AXI, M_AIL, M_REL, M_BM };

/* what is known about a byte: k = where it comes from */
enum { K_NO, K_RAW, K_KNOWN, K_CODE };      /* nothing; ROM byte the database calls a number; ... an address; made by the CPU (return address) */
typedef struct { u32 org, by, sub; u16 subv; u8 k, arith, bank, subk; } Cell;
    /* org: file offset; by: the instruction that read it; bank: see CONFIG; sub: the place of a word of $100 or more that was
       subtracted from it, with its value and k (subk 0: none): the rest may be a distance and no address any more */

typedef struct { u32 pc; u8 b[4]; int n; u8 p, db; u16 s, d, a, x, y; int has_ea; u32 ea; int sa1; } Row;

/* use of an address; the order is that of audit.USES */
enum { U_POINTER, U_INDEX, U_OPERAND, U_JUMP, U_RETURN, U_DMA, U_HDMA, U_HDMA_IND, U_MOVE, U_COMPARE, U_BANK, U_SAME, U_WRONG, U_APART,
       U_LESS, U_SHOWN };
typedef struct { u32 use, pc, org, hi, bank, by, arith, tmin, tmax, vmin, first; u64 count; int used; } Find;

static u32 size, shift, page[2048];
static u8 op_of[256], mode_of[256], *rom, *known;
static u32 handlers[32], nhandlers;
enum { WRAM = 0x20000, IRAM = 0x800, RAM = WRAM + IRAM + 0x40000 };
static struct { Cell a[2], x[2], y[2], d[2], db; u32 prev_pc; } cpu[2] = {{.prev_pc = NONE}, {.prev_pc = NONE}};
static int me;                              /* the processor whose instruction is worked on: 0, or 1 for the SA-1 */
#define ca cpu[me].a
#define cx cpu[me].x
#define cy cpu[me].y
#define cd cpu[me].d
#define cdb cpu[me].db
#define prev_pc cpu[me].prev_pc
static Cell wram[RAM], io[0x80], sio[0x100];
static u8 val[RAM], held[RAM][33], iov[0x80], siov[0x100], exec_[1 << 23];      /* sio, siov: $2200-22FF of an SA-1 */
static u32 wmadd, *from_, ram_size = WRAM, bw_size; static int two;             /* two: the cartridge has an SA-1 */
static u64 rows, loads, mismatch, nframes;
static struct { u32 size, *to; u8 *rom; } builds[8]; static u32 nbuilds;
static Find *finds; static u32 nfind; enum { HASH = 1 << 21 };
static const Cell none;
static int strong(Cell c) { return c.k == K_KNOWN || c.k == K_CODE; }

static u32 rom_off(u32 a) { u32 p = page[(a >> 13) & 0x7FF]; return p == NONE ? NONE : p + (a & 0x1FFF); }
static u32 ram_off(u32 a) {
    u32 b = (a >> 16) & 0xFF, lo = a & 0xFFFF;
    if (!me && (b == 0x7E || b == 0x7F)) return a & 0x1FFFF;
    if (!me && !(b & 0x40) && lo < 0x2000) return a & 0x1FFF;
    if (!two) return NONE;
    if (b >= 0x40 && b < 0x50) return bw_size ? WRAM + IRAM + ((a & 0xFFFFF) & (bw_size - 1)) : NONE;
    if (b & 0x40) return NONE;
    if ((me && lo < IRAM) || (lo >= 0x3000 && lo < 0x3000 + IRAM)) return WRAM + (lo & (IRAM - 1));
    if (lo >= 0x6000 && lo < 0x8000 && bw_size) {                    /* the block chosen by $2224, for the SA-1 by $2225 */
        u8 m = siov[me ? 0x25 : 0x24];
        if (me && m & 0x80) return NONE;                             /* the view as single pixels */
        return WRAM + IRAM + (((m & 0x1Fu) << 13 | (lo & 0x1FFF)) & (bw_size - 1));
    }
    return NONE;
}
static int dma_reg(u32 a) { return !me && !(a & 0x400000) && (a & 0xFF80) == 0x4300 ? (int)(a & 0x7F) : -1; }

static Cell get(u32 a, u32 by) {
    Cell c = none; u32 o = ram_off(a);
    if (o != NONE) return wram[o];
    o = rom_off(a);
    if (o != NONE && o < size) { c.org = o; c.by = by; c.k = known[o] ? K_KNOWN : K_RAW; c.bank = known[o]; return c; }
    if (dma_reg(a) >= 0) return io[dma_reg(a)];
    return c;
}
static int peek(u32 a) {
    u32 o = ram_off(a);
    if (o != NONE) return val[o];
    o = rom_off(a);
    return o != NONE && o < size ? rom[o] : 0;
}
/* a word of RAM that holds an address: both halves of one, side by side; held[][bank] for the report */
static void note(u32 o) {
    Cell *l = &wram[o], *h = l + 1;
    if (o + 1 < ram_size && l->bank >= 2 && h->bank == l->bank && h->org == l->org + 1 && l->k >= K_KNOWN && h->k == l->k)
        held[o][l->bank >> 3] |= 1 << (l->bank & 7);
}
static void put(u32 a, Cell c, u8 v) {
    u32 o = ram_off(a); int r;
    if (o != NONE) { wram[o] = c; val[o] = v; if (c.bank >= 2) { note(o); if (o) note(o - 1); } return; }
    if (a & 0x400000) return;
    a &= 0xFFFF;
    r = dma_reg(a);
    if (r >= 0) { io[r] = c; iov[r] = v; return; }
    if (two && (a & 0xFF00) == 0x2200) { sio[a & 0xFF] = c; siov[a & 0xFF] = v; return; }
    if (me) return;
    if (a == 0x2180) { wram[wmadd] = c; val[wmadd] = v; wmadd = (wmadd + 1) & 0x1FFFF; }
    if (a == 0x2181) wmadd = (wmadd & 0x1FF00) | v;
    if (a == 0x2182) wmadd = (wmadd & 0x100FF) | v << 8;
    if (a == 0x2183) wmadd = (wmadd & 0xFFFF) | (u32)(v & 1) << 16;
}

static void found(int use, u32 pc, Cell lo, Cell hi, Cell bank, u32 target, u32 value) {
    u32 h, o = rom_off(pc);
    Find *f;
    if (o != NONE) pc = o; else pc |= 0x1000000;                     /* mirrors are one place; RAM is marked */
    if (lo.k == K_NO) { lo.org = NONE; hi.org = NONE; }
    h = (use * 0x9E3779B1u) ^ (pc * 0x85EBCA6Bu) ^ (lo.org * 0xC2B2AE35u);
    h ^= h >> 15;
    for (h &= HASH - 1; ; h = (h + 1) & (HASH - 1)) {
        f = &finds[h];
        if (!f->used) break;
        if (f->use == (u32)use && f->pc == pc && f->org == lo.org) {
            if (target < f->tmin) f->tmin = target;
            if (target > f->tmax) f->tmax = target;
            if (value < f->vmin) f->vmin = value;
            f->arith |= lo.arith;
            f->count++;
            return;
        }
    }
    if (nfind > HASH / 2) return;
    nfind++;
    f->used = 1; f->use = use; f->pc = pc; f->org = lo.org; f->hi = hi.k == K_NO ? NONE : hi.org;
    f->bank = bank.k == K_NO ? NONE : bank.org; f->by = lo.by; f->arith = lo.arith;
    f->tmin = f->tmax = target; f->vmin = value; f->count = 1; f->first = (u32)nframes;
}

/* A byte goes to the video memory or a register of the PPU. An address of the ROM has no business there: the database takes
   a number for an address, and a moved ROM shows something else. (A distance between two addresses is a number.) */
static void shown(u32 pc, Cell c, u32 reg, u32 from) {            /* from: where DMA took it, NONE for a store */
    if (c.k == K_KNOWN && !c.subk) found(U_SHOWN, pc, c, none, none, reg, from);
}

/* An address of the ROM was made of these parts (at most three). Right when one part is an address the
   database knows; otherwise the largest part with an origin is the one to name. */
typedef struct { int use; Cell lo, hi; u32 value; } Part;

/* How much larger this part is in a moved build; 0 = could not be told */
static int moved_by(int b, const Part *p, u16 *by) {
    const u32 *to = builds[b].to; u32 l = p->lo.org, h = p->hi.org;
    *by = 0;
    if (p->lo.k == K_CODE) {
        if (!(l & 0x80000000u) || p->hi.k != K_CODE) return 0;
        l = (l & 0x7FFFFFFF) >> 1;
        if (l >= size || to[l] == NONE) return 0;
        *by = to[l] - l;
        return 1;
    }
    if (p->lo.k != K_KNOWN) return p->hi.k != K_KNOWN && p->hi.k != K_CODE;    /* a number is the same in both */
    if (p->hi.k != K_KNOWN || to[l] == NONE || to[h] == NONE) return 0;
    *by = (builds[b].rom[to[l]] | builds[b].rom[to[h]] << 8) - (rom[l] | rom[h] << 8);
    return 1;
}
static void same_byte(u32 pc, Part *p, int n, int main_, u32 o, u32 target) {
    u32 b; int i;
    for (b = 0; b < nbuilds; b++) {
        u16 sum = 0, by; int ok = 1;
        for (i = 0; i < n && ok; i++) { ok = moved_by(b, &p[i], &by); sum += by; }
        if (ok && (builds[b].to[o] == NONE || (u16)(builds[b].to[o] - o) != sum)) {
            found(U_APART, pc, p[main_].lo, p[main_].hi, none, target, p[main_].value);
            return;
        }
    }
}
/* `sbc #base / tax / lda table,x`: a distance is added to an address the database knows. Both ends of the distance have
   to be addresses; name the one that is a number. */
static int distance(u32 pc, const Part *p, int n) {
    int i, j, any = 0;
    for (i = 0; i < n; i++) for (j = 0; j < n; j++) {
        Cell c = p[j].lo, s = none, h; u32 t;
        if (i == j || p[i].lo.k != K_KNOWN || p[i].lo.bank < 2 || !c.subk || c.k == K_CODE) continue;
        if (!strong(c) && c.subk == K_RAW && c.subv != (u16)p[i].value) continue;      /* two numbers: only when one is that address */
        t = (u32)(p[i].lo.bank - 2) << shift;
        s.org = c.sub; s.k = c.subk; s.by = pc; h = s; h.org++;
        if (c.subk == K_RAW) any = 1, found(U_LESS, pc, s, h, none, 0x1000000 | t | (c.subv & ((1u << shift) - 1)), c.subv);
        if (c.k == K_RAW && p[j].hi.k == K_RAW) {
            u16 v = rom[c.org] | rom[p[j].hi.org] << 8;
            if (v >= c.subv) any = 1, found(U_LESS, pc, c, p[j].hi, none, 0x1000000 | t | (v & ((1u << shift) - 1)), v);
        }
    }
    return any;
}
static void address(u32 pc, Part *p, int n, Cell bank, u32 target) {
    int i, best = -1, wrong = -1;
    u32 o = rom_off(target);
    if (o == NONE || o >= size) return;
    if (distance(pc, p, n)) return;
    if (bank.k == K_RAW) found(U_BANK, pc, bank, none, bank, target, target >> 16);
    for (i = 0; i < n; i++) {
        if (p[i].lo.k == K_KNOWN && p[i].lo.bank >= 2 && p[i].lo.bank - 2u != o >> shift &&
            !(bank.k == K_KNOWN && bank.org == p[i].lo.org + 2)) {       /* a long pointer may run into the next bank */
            wrong = i; continue; }
        if (p[i].lo.k == K_KNOWN || p[i].lo.k == K_CODE) { if (nbuilds) same_byte(pc, p, n, i, o, target); return; }
    }
    if (wrong >= 0) { found(U_WRONG, pc, p[wrong].lo, p[wrong].hi, bank, target, p[wrong].value); return; }
    for (i = 0; i < n; i++)
        if (p[i].lo.k == K_RAW && p[i].value >= 0x100 && (best < 0 || p[i].value > p[best].value)) best = i;
    if (best < 0)                                                    /* no part of it can be traced: the largest value */
        for (i = 0; i < n; i++)                                      /* of two zeroes the register, not the operand */
            if (best < 0 || p[i].value > p[best].value || (p[i].value == p[best].value && p[i].lo.k == K_RAW && p[best].use == U_OPERAND)) best = i;
    if (p[best].lo.k == K_RAW && p[best].value < 0x100) {            /* a small offset from the start of a bank: right while that stays */
        u32 b, moves = 0;
        for (b = 0; b < nbuilds; b++) moves |= builds[b].to[o] != o;
        if (!moves) return;
    }
    found(p[best].use, pc, p[best].lo, p[best].hi, bank, target, p[best].value);
}

static void push(u16 *s, Cell c, u8 v) { put(*s, c, v); (*s)--; }
/* the two halves of an address the CPU made */
static Cell code(u32 pc, int half) {
    Cell c = none; u32 o = rom_off(pc);
    c.k = K_CODE;
    if (o != NONE) { c.bank = 2 + (o >> shift); c.org = 0x80000000u | o * 2 | half; }
    return c;
}
static void push_code(u16 *s, u32 a) { push(s, code(a, 1), a >> 8); push(s, code(a, 0), a); }

/* A DMA reads its block in one go: in a moved build every byte has to be as far from the first as in the original.
   The first byte itself is what address() looks at. */
static void in_one_piece(u32 pc, const Part *p, u32 src, u32 n, int step) {
    u32 b, i, first = rom_off(src);
    if (first == NONE || first >= size || !step) return;
    for (b = 0; b < nbuilds; b++) {
        const u32 *to = builds[b].to;
        if (to[first] == NONE) continue;
        for (i = 1; i < n; i++) {
            u32 a = (src & 0xFF0000) | ((src + i * step) & 0xFFFF), o = rom_off(a);
            if (o == NONE || o >= size) break;                       /* it ran out of the ROM */
            if (to[o] == NONE || to[o] - to[first] != o - first) { found(U_APART, pc, p->lo, p->hi, none, a, p->value); return; }
        }
    }
}

/* the bytes a DMA or HDMA channel reads: its source address */
static void dma(const Row *r, u8 mask, int hdma) {
    int ch;
    for (ch = 0; ch < 8; ch++) {
        Cell *c = io + ch * 16; u8 *v = iov + ch * 16;
        u32 src = v[2] | v[3] << 8 | (u32)v[4] << 16, n = v[5] | v[6] << 8, i;
        int step = v[0] & 8 ? 0 : v[0] & 16 ? -1 : 1;
        Part p;
        if (!(mask >> ch & 1)) continue;
        p.use = hdma ? U_HDMA : U_DMA; p.lo = c[2]; p.hi = c[3]; p.value = src & 0xFFFF;
        if (hdma || !(v[0] & 0x80)) address(r->pc, &p, 1, c[4], src);
        if (hdma) {
            if (v[0] & 0x40)                                         /* the table holds addresses */
                for (i = 0; i < 0x700 && peek(src + i); i += 3) {
                    u32 q = peek(src + i + 1) | peek(src + i + 2) << 8;
                    p.use = U_HDMA_IND; p.lo = get(src + i + 1, r->pc); p.hi = get(src + i + 2, r->pc); p.value = q;
                    address(r->pc, &p, 1, c[7], (u32)v[7] << 16 | q);
                }
            if (v[1] < 0x40 && !(v[0] & 0x80)) {                     /* what the table sends, line by line */
                static const u8 unit[8] = {1, 2, 2, 4, 4, 4, 2, 4};
                u32 q = src & 0xFFFF, k, b = src & 0xFF0000, len;
                for (i = 0; i < 240 && (k = peek(b | q)) != 0; i += k & 0x7F ? k & 0x7F : 128) {
                    u32 from = b | ((q + 1) & 0xFFFF);
                    len = (k > 0x80 ? k & 0x7F : 1) * unit[v[0] & 7];
                    if (v[0] & 0x40) from = (u32)v[7] << 16 | peek(from) | peek(b | ((q + 2) & 0xFFFF)) << 8;
                    for (k = 0; k < len; k++) {
                        u32 a = (from & 0xFF0000) | ((from + k) & 0xFFFF);
                        shown(r->pc, get(a, r->pc), 0x2100 | v[1], a);
                    }
                    k = peek(b | q);
                    q = (q + (v[0] & 0x40 ? 3 : 1 + len)) & 0xFFFF;
                }
            }
            continue;
        }
        if (!n) n = 0x10000;
        if (nbuilds && !(v[0] & 0x80)) in_one_piece(r->pc, &p, src, n, step);
        if (!(v[0] & 0x80) && v[1] < 0x40)
            for (i = 0; i < n; i++) {
                u32 a = (src & 0xFF0000) | ((src + i * step) & 0xFFFF);
                shown(r->pc, get(a, r->pc), 0x2100 | v[1], a);
            }
        if (v[1] == 0x80 && !(v[0] & 0x80))
            for (i = 0; i < n; i++) {
                u32 a = (src & 0xFF0000) | ((src + i * step) & 0xFFFF);
                put(0x2180, get(a, r->pc), peek(a));
            }
        else if (v[1] == 0x80) wmadd = (wmadd + n) & 0x1FFFF;
        else if (v[0] & 0x80)                                        /* video memory etc. into RAM */
            for (i = 0; i < n; i++) put((src & 0xFF0000) | ((src + i * step) & 0xFFFF), none, 0);
        i = (src + n * step) & 0xFFFF; v[2] = i; v[3] = i >> 8; v[5] = v[6] = 0;
    }
}

/* the registers of an SA-1 that take an address: start and interrupt vectors, and the source of its own DMA */
static void second_chip(const Row *r, u32 reg) {
    static const u8 vectors[] = {0x04, 0x06, 0x08, 0x0D, 0x0F};      /* the upper half of each */
    u32 i, n, src, dst, to_bw;
    Part p;
    for (i = 0; i < sizeof vectors; i++) if (reg == vectors[i] && siov[reg] >= 0x80) {
        p.use = U_JUMP; p.lo = sio[reg - 1]; p.hi = sio[reg]; p.value = siov[reg - 1] | siov[reg] << 8;
        address(r->pc, &p, 1, none, p.value);
    }
    to_bw = siov[0x30] & 4;
    if ((siov[0x30] & 0xA0) != 0x80 || reg != (to_bw ? 0x37 : 0x36)) return;      /* off, or it makes tiles of a bitmap */
    src = siov[0x32] | siov[0x33] << 8 | (u32)siov[0x34] << 16; n = siov[0x38] | siov[0x39] << 8;
    dst = siov[0x35] | siov[0x36] << 8 | (u32)siov[0x37] << 16;
    if (to_bw && !bw_size) return;
    if (!(siov[0x30] & 3)) {
        p.use = U_DMA; p.lo = sio[0x32]; p.hi = sio[0x33]; p.value = src & 0xFFFF;
        address(r->pc, &p, 1, sio[0x34], src);
        if (nbuilds) in_one_piece(r->pc, &p, src, n, 1);
    }
    for (i = 0; i < n; i++) {
        u32 a = src + i, o = to_bw ? WRAM + IRAM + ((dst + i) & (bw_size - 1)) : WRAM + ((dst + i) & (IRAM - 1)); Cell c; u8 v;
        if ((siov[0x30] & 3) == 1) a = 0x400000 | (a & 0xFFFFF);
        if ((siov[0x30] & 3) == 2) a = 0x3000 | (a & (IRAM - 1));
        c = get(a & 0xFFFFFF, r->pc); v = peek(a & 0xFFFFFF);
        wram[o] = c; val[o] = v;
        if (c.bank >= 2) { note(o); if (o) note(o - 1); }
    }
}

static void store(const Row *r, u32 ea, const Cell *c, u16 v, int w) {
    int i;
    for (i = 0; i < w; i++) put(ea + i, c ? c[i] : none, v >> 8 * i);
    if (two && !(ea & 0x400000))
        for (i = 0; i < w; i++) if (((ea + i) & 0xFF00) == 0x2200) second_chip(r, (ea + i) & 0xFF);
    if (!me && !(ea & 0x400000))
        for (i = 0; i < w; i++) {
            if (((ea + i) & 0xFFC0) == 0x2100 && c) shown(r->pc, c[i], 0x2100 | ((ea + i) & 0x3F), NONE);
            if (((ea + i) & 0xFFFF) == 0x420B) dma(r, v >> 8 * i, 0);
            if (((ea + i) & 0xFFFF) == 0x420C) dma(r, v >> 8 * i, 1);
        }
}

/* the origin of A op M */
static void combine(int op, Cell *a, const Cell *m, u16 av, u16 mv, int w, int imm) {
    int i;
    if (op == O_ADC || op == O_SBC) {
        Cell less = none;
        if (op == O_SBC && w == 2 && mv >= 0x100 && m[0].k && m[0].k != K_CODE && m[1].k == m[0].k && m[1].org == m[0].org + 1) {
            less.sub = m[0].org; less.subv = mv; less.subk = m[0].k;
        }
        int pick;                                                    /* 0: A, 1: M, 2: neither */
        if (strong(a[0])) pick = op == O_SBC && strong(m[0]) ? 2 : 0;     /* address - address = distance */
        else if (strong(m[0])) pick = op == O_SBC ? a[0].k && less.subk ? 0 : 2 : 1;
        else if (a[0].k && m[0].k) pick = mv > av && op == O_ADC;
        else pick = a[0].k ? 0 : m[0].k && op == O_ADC ? 1 : 2;
        for (i = 0; i < w; i++) { a[i] = pick == 0 ? a[i] : pick == 1 ? m[i] : none; a[i].arith = 1; }
        if (pick == 0 && less.subk) for (i = 0; i < w; i++) { a[i].sub = less.sub; a[i].subv = less.subv; a[i].subk = less.subk; }
        return;
    }
    for (i = 0; i < w; i++) {
        u8 ab = av >> 8 * i, mb = mv >> 8 * i;
        if (op == O_AND && (!ab || !mb)) a[i] = none;
        else if (strong(a[i])) ;
        else if (strong(m[i]) || !a[i].k) a[i] = op == O_AND && imm ? a[i] : m[i];
        else if (op != O_AND && !ab) a[i] = m[i];
    }
}

static int vector_target(u32 pc) {
    u32 i;
    for (i = 0; i < nhandlers; i++) if (handlers[i] == (pc & 0x7FFFFF) || handlers[i] == pc) return 1;
    return 0;
}

/* S behind an instruction that no interrupt follows */
static u16 stack_after(const Row *r) {
    int a = r->p & 0x20 ? 1 : 2, x = r->p & 0x10 ? 1 : 2, n = 0;
    switch (op_of[r->b[0]]) {
    case O_PHA: n = -a; break;
    case O_PHX: case O_PHY: n = -x; break;
    case O_PLA: n = a; break;
    case O_PLX: case O_PLY: n = x; break;
    case O_PHB: case O_PHK: case O_PHP: n = -1; break;
    case O_PLB: case O_PLP: n = 1; break;
    case O_PHD: case O_PEA: case O_PEI: case O_PER: case O_JSR: n = -2; break;
    case O_PLD: case O_RTS: n = 2; break;
    case O_JSL: n = -3; break;
    case O_RTL: n = 3; break;
    case O_RTI: n = 4; break;
    case O_TCS: return r->a;
    case O_TXS: return r->x;
    }
    return r->s + n;
}

/* does an interrupt handler begin between the two? */
static int interrupted(const Row *r, const Row *nx) {
    return two ? nx->s == (u16)(stack_after(r) - 4) : vector_target(nx->pc);
}

/* The CPU has pushed P and the address it goes back to */
static void enter(const Row *r, const Row *nx) {
    /* a COP or BRK pushes the address behind its second byte, and the handler may read parameters there; for the
       others it is an address the CPU made, and which one is not told: behind an RTL it is in another bank */
    u8 op = r->b[0]; int soft = op == 0x00 || op == 0x02; u32 at = r->pc + (soft ? 2 : 0);
    Cell lo = code(at, 0), hi = code(at, 1);
    if (!soft) lo.org = hi.org = none.org;
    put(nx->s + 1, none, nx->p); put(nx->s + 2, lo, soft ? at : 0); put(nx->s + 3, hi, soft ? at >> 8 : 0);
    put(nx->s + 4, none, at >> 16);
    if (!me && ((nx->pc & 0x7FFFFF) == handlers[0] || (two && siov[0x09] & 0x10 && (nx->pc & 0x7FFFFF) == (siov[0x0C] | (u32)siov[0x0D] << 8)))) nframes++;
}

/* nx: the next row of the same processor. behind = 0: it has not come yet, and what needs it is left out */
static void step(const Row *r, const Row *nx, int behind) {
    u8 op = r->b[0]; int o = op_of[op], mode = mode_of[op];
    int m8 = r->p >> 5 & 1, x8 = r->p >> 4 & 1, wa = m8 ? 1 : 2, wx = x8 ? 1 : 2, w = wa, i;
    u32 opnd = r->b[1] | r->b[2] << 8, ea = r->ea, off = rom_off(r->pc);
    int mem = mode >= M_D && mode <= M_ALX && o != O_JMP && o != O_JML && o != O_JSR && o != O_JSL && o != O_PEA && o != O_PEI;
    Cell m[2] = {none, none}, imm[3], *reg; u16 mv = 0, s = r->s;
    Part p[3];
    int intr = behind && interrupted(r, nx), goes = behind && !intr;       /* goes: nx is where the instruction leads */
    rows++;
    if (off != NONE && off < size) {
        if (!exec_[off]) from_[off] = prev_pc;
        exec_[off] |= 1 << ((r->p >> 4) & 3);
    }
    prev_pc = r->pc;
    if (r->n > 1) for (i = 0; i < r->n - 1; i++) imm[i] = get((r->pc & 0xFF0000) | ((r->pc + 1 + i) & 0xFFFF), r->pc);
    if (o == O_LDX || o == O_LDY || o == O_STX || o == O_STY || o == O_CPX || o == O_CPY) w = wx;

    if (mem) {
        u32 dp = (r->d + r->b[1]) & 0xFFFF; int np = 0; Cell bank = cdb;
        if (!r->has_ea) ea = (opnd | (u32)r->b[3] << 16) + (mode == M_ALX ? r->x : 0);
        ea &= 0xFFFFFF;
#define PART(u, l, h, v) (p[np].use = u, p[np].lo = l, p[np].hi = h, p[np].value = (v) & 0xFFFF, np++)
        switch (mode) {
        case M_DXI: dp = (dp + r->x) & 0xFFFF;                       /* fall through */
        case M_DI: PART(U_POINTER, get(dp, r->pc), get(dp + 1, r->pc), ea); break;
        case M_DIL: bank = get(dp + 2, r->pc); PART(U_POINTER, get(dp, r->pc), get(dp + 1, r->pc), ea); break;
        case M_DILY: bank = get(dp + 2, r->pc);                      /* fall through */
        case M_DIY: PART(U_POINTER, get(dp, r->pc), get(dp + 1, r->pc), ea - r->y); PART(U_INDEX, cy[0], cy[1], r->y); break;
        case M_SRY: dp = (r->s + r->b[1]) & 0xFFFF;
            PART(U_POINTER, get(dp, r->pc), get(dp + 1, r->pc), ea - r->y); PART(U_INDEX, cy[0], cy[1], r->y); break;
        case M_A: PART(U_OPERAND, imm[0], imm[1], opnd); break;
        case M_AL: bank = imm[2]; PART(U_OPERAND, imm[0], imm[1], opnd); break;
        case M_AX: PART(U_OPERAND, imm[0], imm[1], opnd); PART(U_INDEX, cx[0], cx[1], r->x); break;
        case M_AY: PART(U_OPERAND, imm[0], imm[1], opnd); PART(U_INDEX, cy[0], cy[1], r->y); break;
        case M_ALX: bank = imm[2]; PART(U_OPERAND, imm[0], imm[1], opnd); PART(U_INDEX, cx[0], cx[1], r->x); break;
        }
        if (np) address(r->pc, p, np, bank, ea);
        for (i = 0; i < w; i++) { m[i] = get(ea + i, r->pc); mv |= peek(ea + i) << 8 * i; }
    } else if (mode == M_IMM) {
        for (i = 0; i < r->n - 1 && i < 2; i++) m[i] = imm[i];
        mv = r->n > 2 ? opnd : r->b[1];
    }

    switch (o) {
    case O_LDA: case O_LDX: case O_LDY:
        reg = o == O_LDA ? ca : o == O_LDX ? cx : cy;
        if (o != O_LDA) reg[1] = none;
        for (i = 0; i < w; i++) reg[i] = m[i];
        if (behind && mem && ram_off(ea) != NONE) {
            u16 got = o == O_LDA ? nx->a : o == O_LDX ? nx->x : nx->y;
            loads++;
            if (((got ^ mv) & (w == 1 ? 0xFF : 0xFFFF)) != 0) {
                mismatch++;
                for (i = 0; i < w; i++) { put(ea + i, none, got >> 8 * i); reg[i] = none; }
            }
        }
        break;
    case O_STA: store(r, ea, ca, r->a, w); break;
    case O_STX: store(r, ea, cx, r->x, w); break;
    case O_STY: store(r, ea, cy, r->y, w); break;
    case O_STZ: store(r, ea, 0, 0, w); break;
    case O_ADC: case O_SBC: case O_AND: case O_ORA: case O_EOR: combine(o, ca, m, r->a, mv, w, mode == M_IMM); break;
    case O_CMP: case O_CPX: case O_CPY:
        reg = o == O_CMP ? ca : o == O_CPX ? cx : cy;
        if (w == 2 && mv >= 0x100 && (reg[0].k == K_KNOWN || m[0].k == K_KNOWN)) {
            u16 v = o == O_CMP ? r->a : o == O_CPX ? r->x : r->y; int dist = (int)v - (int)mv;
            Cell *k = reg[0].k == K_KNOWN ? reg : m, *u = k == reg ? m : reg;
            /* the file offset of the address, marked; without a bank only its 16 bits */
            u32 t = k->bank >= 2 ? 0x1000000 | (u32)(k->bank - 2) << shift | (mv & ((1u << shift) - 1)) : mv;
            if (u[0].k == K_RAW && !dist) found(U_SAME, r->pc, u[0], u[1], none, t, mv);      /* a number equal to an address */
            else if (u[0].k == K_RAW && mode == M_IMM && dist > -0x800 && dist < 0x800)          /* or a constant near it */
                found(U_COMPARE, r->pc, u[0], u[1], none, t, mv);
        }
        break;
    case O_INC: case O_DEC: case O_ASL: case O_LSR: case O_ROL: case O_ROR: case O_TSB: case O_TRB: {
        u16 v = mv, full = w == 1 ? 0xFF : 0xFFFF, c = r->p & 1;
        if (!mem) {
            if (o == O_INC || o == O_DEC) ca[0].arith = ca[1].arith = 1;
            else for (i = 0; i < w; i++) ca[i] = none;
            break;
        }
        if (ram_off(ea) == NONE) break;
        v = o == O_INC ? v + 1 : o == O_DEC ? v - 1 : o == O_ASL ? v << 1 : o == O_LSR ? v >> 1 : o == O_ROL ? v << 1 | c
          : o == O_ROR ? v >> 1 | c << (8 * w - 1) : o == O_TSB ? v | r->a : v & ~r->a;
        v &= full;
        for (i = 0; i < w; i++) {
            Cell q = m[i]; q.arith = 1;
            if (o != O_INC && o != O_DEC && o != O_TSB && o != O_TRB) q = none;
            put(ea + i, q, v >> 8 * i);
        }
        break; }
    case O_INX: case O_DEX: cx[0].arith = cx[1].arith = 1; break;
    case O_INY: case O_DEY: cy[0].arith = cy[1].arith = 1; break;
    case O_TAX: cx[0] = ca[0]; cx[1] = x8 ? none : ca[1]; break;
    case O_TAY: cy[0] = ca[0]; cy[1] = x8 ? none : ca[1]; break;
    case O_TXA: ca[0] = cx[0]; if (!m8) ca[1] = cx[1]; break;
    case O_TYA: ca[0] = cy[0]; if (!m8) ca[1] = cy[1]; break;
    case O_TXY: cy[0] = cx[0]; cy[1] = cx[1]; break;
    case O_TYX: cx[0] = cy[0]; cx[1] = cy[1]; break;
    case O_TCD: cd[0] = ca[0]; cd[1] = ca[1]; break;
    case O_TDC: ca[0] = cd[0]; ca[1] = cd[1]; break;
    case O_TSC: ca[0] = ca[1] = none; break;
    case O_TSX: cx[0] = cx[1] = none; break;
    case O_XBA: { Cell t = ca[0]; ca[0] = ca[1]; ca[1] = t; break; }
    case O_PHA: if (!m8) push(&s, ca[1], r->a >> 8); push(&s, ca[0], r->a); break;
    case O_PHX: if (!x8) push(&s, cx[1], r->x >> 8); push(&s, cx[0], r->x); break;
    case O_PHY: if (!x8) push(&s, cy[1], r->y >> 8); push(&s, cy[0], r->y); break;
    case O_PHD: push(&s, cd[1], r->d >> 8); push(&s, cd[0], r->d); break;
    case O_PHB: push(&s, cdb, r->db); break;
    case O_PHP: push(&s, none, r->p); break;
    case O_PHK: { Cell c = none; c.k = K_CODE; push(&s, c, r->pc >> 16); break; }
    case O_PLA: ca[0] = get(s + 1, 0); if (!m8) ca[1] = get(s + 2, 0); break;
    case O_PLX: cx[0] = get(s + 1, 0); cx[1] = x8 ? none : get(s + 2, 0); break;
    case O_PLY: cy[0] = get(s + 1, 0); cy[1] = x8 ? none : get(s + 2, 0); break;
    case O_PLD: cd[0] = get(s + 1, 0); cd[1] = get(s + 2, 0); break;
    case O_PLB: cdb = get(s + 1, 0); break;
    case O_PEA: push(&s, imm[1], r->b[2]); push(&s, imm[0], r->b[1]); break;
    case O_PEI: { u32 dp = (r->d + r->b[1]) & 0xFFFF; Cell l = get(dp, r->pc), h = get(dp + 1, r->pc); u8 lv = peek(dp), hv = peek(dp + 1);
                  push(&s, h, hv); push(&s, l, lv); break; }
    case O_PER: case O_JSR: case O_JSL: case O_JMP: case O_JML: {
        u32 back = r->pc + r->n - 1, cell = NONE; Cell c = none, bank = none; c.k = K_CODE;
        if (mode == M_AI || mode == M_AIL) cell = opnd;
        if (mode == M_AXI) {                                         /* the jump table itself may be named by X */
            cell = (r->pc & 0xFF0000) | ((opnd + r->x) & 0xFFFF);
            p[0].use = U_INDEX; p[0].lo = cx[0]; p[0].hi = cx[1]; p[0].value = r->x;
            p[1].use = U_OPERAND; p[1].lo = imm[0]; p[1].hi = imm[1]; p[1].value = opnd;
            address(r->pc, p, opnd < 0x100 && imm[0].k != K_KNOWN ? 1 : 2, none, cell);
        }
        if (cell != NONE) {
            p[0].use = U_JUMP; p[0].lo = get(cell, r->pc); p[0].hi = get(cell + 1, r->pc); p[0].value = nx->pc & 0xFFFF;
            if (mode == M_AIL) bank = get(cell + 2, r->pc);
            if (goes) address(r->pc, p, 1, bank, nx->pc);
        }
        if ((mode == M_A || mode == M_AL) && ram_off(r->pc) != NONE && goes) {      /* an instruction built in RAM */
            p[0].use = U_JUMP; p[0].lo = imm[0]; p[0].hi = imm[1]; p[0].value = opnd;
            address(r->pc, p, 1, mode == M_AL ? imm[2] : none, nx->pc);
        }
        if (o == O_PER) back = r->pc + 3 + opnd;
        if (o == O_JSL) push(&s, c, back >> 16);
        if (o == O_JSR || o == O_JSL || o == O_PER) push_code(&s, back);
        break; }
    case O_RTS: case O_RTL:
        p[0].use = U_RETURN; p[0].lo = get(s + 1, 0); p[0].hi = get(s + 2, 0); p[0].value = nx->pc & 0xFFFF;
        if (goes) address(r->pc, p, 1, o == O_RTL ? get(s + 3, 0) : none, nx->pc);
        break;
    case O_RTI:                                                      /* P is on top; a handler may have put another address below it */
        p[0].use = U_RETURN; p[0].lo = get(s + 2, 0); p[0].hi = get(s + 3, 0); p[0].value = nx->pc & 0xFFFF;
        if (goes) address(r->pc, p, 1, get(s + 4, 0), nx->pc);
        break;
    case O_MVN: case O_MVP: {                                        /* one row for each byte */
        u32 src = (u32)r->b[2] << 16 | r->x, dst = (u32)r->b[1] << 16 | r->y; Cell c = get(src, r->pc);
        p[0].use = U_MOVE; p[0].lo = cx[0]; p[0].hi = cx[1]; p[0].value = r->x;
        address(r->pc, p, 1, imm[1], src);
        put(dst, c, peek(src));
        cx[0].arith = cx[1].arith = cy[0].arith = cy[1].arith = 1;
        ca[0] = ca[1] = none;
        cdb = imm[0];
        break; }
    }
    if (x8 || (behind && nx->p & 0x10)) cx[1] = cy[1] = none;

    if (intr && (two || (o != O_JSL && o != O_JML && o != O_JSR && o != O_JMP))) enter(r, nx);
}

/* The rows that wait for the next one of their processor, oldest first. One processor can stand still for long (WAI, a DMA) while
   the other goes on: when the queue is full, the oldest is worked through without knowing what follows. */
enum { QUEUE = 1 << 14 };
static Row queue[QUEUE]; static u32 head, tail, next_[QUEUE];         /* next_: the number of the next row, NONE while there is none */
static u32 newest[2] = {NONE, NONE}; static Row late[2]; static int is_late[2];
static void work(void) {                                             /* the oldest row */
    u32 k = head++ % QUEUE; Row *r = &queue[k];
    me = r->sa1;
    if (next_[k] != NONE) { step(r, &queue[next_[k] % QUEUE], 1); return; }
    step(r, r, 0);
    late[me] = *r; is_late[me] = 1; newest[me] = NONE;
}
static void arrive(const Row *r) {
    int c = r->sa1;
    if (tail - head == QUEUE) work();
    if (is_late[c]) {
        is_late[c] = 0; me = c;
        if (interrupted(&late[c], r)) enter(&late[c], r);
    }
    queue[tail % QUEUE] = *r; next_[tail % QUEUE] = NONE;
    if (newest[c] != NONE) next_[newest[c] % QUEUE] = tail;
    newest[c] = tail++;
    while (head != tail && next_[head % QUEUE] != NONE) work();
}

static int hexv[256];
static u32 hex(const char *p, int n) { u32 v = 0; while (n--) v = v << 4 | hexv[(u8)*p++]; return v; }
static void parse(const char *t, Row *r) {
    int i;
    r->pc = hex(t, 6); r->n = 0;
    for (i = 0; i < 4; i++) { r->b[i] = t[8 + 3 * i] == ' ' ? 0 : hex(t + 8 + 3 * i, 2); if (t[8 + 3 * i] != ' ') r->n = i + 1; }
    r->p = hex(t + 20, 2); r->s = hex(t + 23, 4); r->d = hex(t + 28, 4); r->db = hex(t + 33, 2);
    r->a = hex(t + 36, 4); r->x = hex(t + 41, 4); r->y = hex(t + 46, 4);
    r->sa1 = two && t[22] == '+';
    r->has_ea = t[51] == '['; r->ea = r->has_ea ? hex(t + 53, 6) : 0;
}

static void need(void *p, size_t n, FILE *f) { if (fread(p, 1, n, f) != n) { fprintf(stderr, "origins: short config\n"); exit(2); } }

int main(int argc, char **argv) {
    FILE *f; char magic[4]; static char buf[ROW << 16]; size_t have = 0, i; int first = 1;
    Row cur, nx;
    if (argc != 4 || !(f = fopen(argv[1], "rb"))) { fprintf(stderr, "origins CONFIG OUT PIPE|-\n"); return 2; }
    need(magic, 4, f);
    two = magic[3] == '2';
    if (memcmp(magic, "ORG", 3) || (magic[3] != '1' && !two)) { fprintf(stderr, "origins: not a config\n"); return 2; }
    need(&size, 4, f); need(page, sizeof page, f); need(op_of, 256, f); need(mode_of, 256, f); need(&nhandlers, 4, f);
    if (size > sizeof exec_ || nhandlers < 1 || nhandlers > 32) { fprintf(stderr, "origins: bad config\n"); return 2; }
    need(handlers, 4 * nhandlers, f); need(&shift, 4, f);
    if (two) {
        need(&bw_size, 4, f);
        if (bw_size > RAM - WRAM - IRAM || bw_size & (bw_size - 1)) { fprintf(stderr, "origins: bad config\n"); return 2; }
        ram_size = WRAM + IRAM + bw_size;
    }
    if (shift != 15 && shift != 16) { fprintf(stderr, "origins: bad config\n"); return 2; }
    rom = malloc(size); known = malloc(size); finds = calloc(HASH, sizeof *finds); from_ = calloc(size, 4);
    need(rom, size, f); need(known, size, f); need(&nbuilds, 4, f);
    if (nbuilds > 8) { fprintf(stderr, "origins: too many moved builds\n"); return 2; }
    for (i = 0; i < nbuilds; i++) {
        need(&builds[i].size, 4, f);
        builds[i].rom = malloc(builds[i].size); builds[i].to = malloc(4 * (size_t)size);
        need(builds[i].rom, builds[i].size, f); need(builds[i].to, 4 * (size_t)size, f);
    }
    fclose(f);
    if (size > sizeof exec_) { fprintf(stderr, "origins: ROM too large\n"); return 2; }
    for (i = 0; i < 256; i++) hexv[i] = i >= '0' && i <= '9' ? (int)i - '0' : i >= 'A' && i <= 'F' ? (int)i - 'A' + 10 : i >= 'a' && i <= 'f' ? (int)i - 'a' + 10 : 0;
#ifdef _WIN32
    HANDLE h = GetStdHandle(STD_INPUT_HANDLE);
    if (strcmp(argv[3], "-")) {
        h = CreateNamedPipeA(argv[3], PIPE_ACCESS_INBOUND, 0, 1, 1 << 20, 1 << 23, 0, 0);
        if (h == INVALID_HANDLE_VALUE) { fprintf(stderr, "origins: no pipe\n"); return 2; }
        printf("ready\n"); fflush(stdout);
        if (!ConnectNamedPipe(h, 0) && GetLastError() != ERROR_PIPE_CONNECTED) return 2;
    }
#endif
    for (;;) {
        size_t n, whole;
#ifdef _WIN32
        DWORD got = 0;
        if (!ReadFile(h, buf + have, (DWORD)(sizeof buf - have), &got, 0)) got = 0;
        n = got;
#else
        n = fread(buf + have, 1, sizeof buf - have, stdin);
#endif
        if (!n) break;
        have += n; whole = have / ROW;
        for (i = 0; i < whole; i++) {
            const char *t = buf + i * ROW;
            if (t[ROW - 1] != '\n' || t[6] != ' ') { fprintf(stderr, "origins: unexpected row layout\n"); return 2; }
            parse(t, &nx);
            if (two) { arrive(&nx); continue; }
            if (!first) step(&cur, &nx, 1);
            cur = nx; first = 0;
        }
        have -= whole * ROW;
        memmove(buf, buf + whole * ROW, have);
    }
    if (!(f = fopen(argv[2], "w"))) return 2;
    fprintf(f, "#rows\t%llu\tloads\t%llu\tmismatch\t%llu\tframes\t%llu\tfull\t%d\n", (unsigned long long)rows, (unsigned long long)loads,
            (unsigned long long)mismatch, (unsigned long long)nframes, nfind > HASH / 2);
    for (i = 0; i < size; i++) if (exec_[i]) fprintf(f, "X\t%X\t%d\t%X\n", (u32)i, exec_[i], from_[i]);
    for (i = 0; i < HASH; i++) if (finds[i].used) {
        Find *q = &finds[i];
        fprintf(f, "F\t%u\t%X\t%X\t%X\t%X\t%X\t%u\t%X\t%X\t%X\t%u\t%llu\n", q->use, q->pc, q->org, q->hi, q->bank, q->by, q->arith,
                q->tmin, q->tmax, q->vmin, q->first, (unsigned long long)q->count);
    }
    for (i = 0; i < ram_size; i++) { int k; for (k = 2; k < 264; k++) if (held[i][k >> 3] >> (k & 7) & 1) fprintf(f, "P\t%X\t%X\n", (u32)i, k - 2); }
    fclose(f);
    return 0;
}

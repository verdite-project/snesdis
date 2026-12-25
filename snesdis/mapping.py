"""CPU addresses and ROM file offsets: one table for every cartridge mapping.

    from snesdis.mapping import M            # the mapping of the game being worked on
    M.rom_off(0x808000)              # file offset, or None where the CPU sees no ROM
    M.canon(0x8000)                  # canonical address of a file offset
    M.size, M.bank_of(off), ...      # read them at the moment of use: M is filled in from the
                                     # game profile (profile.py), so a copy made at import is wrong

The address space is described in pages of 8 KB: `page[addr >> 13]` is the file offset of the
page, or -1. A ROM whose size is not a power of two repeats its last part the way the address
decoder of the cartridge does (3 MB: the third megabyte appears twice), see fold().

  mapping   ROM                                            canonical bank of the first byte
  hirom     $40-$7D, $C0-$FF whole banks; $00-$3F, $80-$BF:8000-FFFF        $C0 (or $40)
  lorom     $00-$7D, $80-$FF:8000-FFFF, 32 KB of the file per bank          $80 (or $00)
  exhirom   $C0-$FF and $80-$BF:8000 the first 4 MB, $40-$7D and $00-$3F:8000 the rest
                                                           $C0, and $40 from 4 MB on
  sa1       $C0-$FF whole banks, 1 MB for each of the four block registers ($2220-$2223, as they are at
            power-on); $00-$1F, $20-$3F, $80-$9F, $A0-$BF:8000-FFFF the same four megabytes in pieces of 32 KB     $C0

With sa1 the two views of a byte differ in the lower 16 bits as well: $01:8000 is $C0:8000, $00:8000 is $C0:0000.

The lower halves of LoROM banks $40-$6F and $C0-$EF differ from board to board (repeat of the
upper half, or nothing) and are taken as not ROM.

Save RAM: HiROM and ExHiROM $20-$3F, $A0-$BF:6000-7FFF, 8 KB per bank; LoROM $70-$7D,
$F0-$FF:0000-7FFF, 32 KB per bank; a smaller chip repeats. SA-1 (BW-RAM) $40-$4F whole banks; the window at
$00-$3F, $80-$BF:6000-7FFF shows a block that the program chooses ($2224, $2225) and has no fixed place.

I-RAM of the SA-1 (2 KB): $00-$3F, $80-$BF:3000-37FF for both processors, and :0000-07FF as well for the SA-1, which has no
work RAM there. Its name is the address both see, $00:3000-37FF.
"""

PAGE = 0x2000
IRAM, IRAM_SIZE = 0x003000, 0x800
MODES = ("hirom", "lorom", "exhirom", "sa1")
DEFAULT_CANONICAL = {"hirom": 0xC0, "lorom": 0x80, "exhirom": 0xC0, "sa1": 0xC0}
MAX_SIZE = {"hirom": 0x400000, "lorom": 0x400000, "exhirom": 0x7E0000, "sa1": 0x400000}


class MapError(ValueError):
    pass


def fold(off, size):
    """Offset in a ROM of `size` bytes that the address lines `off` select: the ROM is read as
    chips of falling powers of two, each repeated through the space its larger neighbour leaves."""
    base = 0
    bit = 1 << 23
    while off >= size:
        while not off & bit:
            bit >>= 1
        off -= bit
        if size > bit:
            size -= bit
            base += bit
        bit >>= 1
    return base + off


class Mapping:
    def __init__(self, mode=None, size=0, **kw):
        self.page = [-1] * 2048             # both lists keep their identity through configure()
        self._sram = [-1] * 2048
        self.mode = None
        self.size = 0
        if mode is not None:
            self.configure(mode, size, **kw)

    # ------------------------------------------------------------------ set-up
    def configure(self, mode, size, canonical=None, sram_size=0, sram_bank=None, mirrors=()):
        """`mirrors`: base banks through which code may also run ($00, $80), tried in this order."""
        if mode not in MODES:
            raise MapError("mapping %r is not supported (one of %s)" % (mode, ", ".join(MODES)))
        if size <= 0 or size % 0x8000:
            raise MapError("a ROM of %d bytes is not a whole number of 32 KB banks" % size)
        if size > MAX_SIZE[mode]:
            raise MapError("a %s ROM holds at most $%X bytes, not $%X" % (mode, MAX_SIZE[mode], size))
        if mode == "exhirom" and size <= 0x400000:
            raise MapError("an exhirom ROM is larger than 4 MB, this one has $%X bytes" % size)
        base = DEFAULT_CANONICAL[mode] if canonical is None else canonical
        if base not in {"hirom": (0xC0, 0x40), "lorom": (0x80, 0x00), "exhirom": (0xC0,), "sa1": (0xC0,)}[mode]:
            raise MapError("bank $%02X cannot be the first canonical bank of a %s ROM" % (base, mode))
        self.mode = mode
        self.size = size
        self.base = base
        self.bank_size = 0x8000 if mode == "lorom" else 0x10000
        self.mirrors = tuple(mirrors)
        for p in range(2048):
            self.page[p] = self._decode(p << 13)
        self.sram_size = sram_size
        self.sram_bank = {"lorom": 0x70, "sa1": 0x40}.get(mode, 0x30) if sram_bank is None else sram_bank
        for p in range(2048):
            self._sram[p] = self._decode_sram(p << 13)
        self._np = None
        # canonical bank of every bank-sized piece of the file
        self.canon_banks = [self._canonical_bank(i) for i in range(-(-size // self.bank_size))]
        for i, b in enumerate(self.canon_banks):
            a = b << 16 | (0x8000 if self.bank_size == 0x8000 else 0)
            for o in range(0, min(self.bank_size, size - i * self.bank_size), PAGE):
                if self.rom_off(a + o) != i * self.bank_size + o:
                    raise MapError("%s, $%X bytes: file offset $%06X has no address in bank $%02X" % (
                        mode, size, i * self.bank_size + o, b))
        self._bank_index = {b: i for i, b in enumerate(self.canon_banks)}
        return self

    def _decode(self, a24):
        b, a = a24 >> 16, a24 & 0xFFFF
        if b in (0x7E, 0x7F):
            return -1
        if self.mode == "lorom":
            if a < 0x8000:
                return -1
            return fold((b & 0x7F) << 15 | (a & 0x7FFF), self.size)
        if (b & 0x7F) < 0x40 and a < 0x8000:
            return -1
        if self.mode == "sa1" and b < 0xC0:
            return -1 if 0x40 <= b < 0x80 else fold((b >> 6 & 2 | b >> 5 & 1) << 20 | (b & 0x1F) << 15 | (a & 0x7FFF), self.size)
        o = (b & 0x3F) << 16 | a
        if self.mode == "exhirom" and b < 0x80:
            o |= 0x400000
        return fold(o, self.size)

    def _decode_sram(self, a24):
        if not self.sram_size:
            return -1
        b, a = a24 >> 16, a24 & 0xFFFF
        if self.mode == "lorom":
            if (b & 0x7F) < 0x70 or b in (0x7E, 0x7F) or a >= 0x8000:
                return -1
            return (b & 0x0F) << 15 | a
        if self.mode == "sa1":
            return (b & 0x0F) << 16 | a if 0x40 <= b < 0x50 else -1
        if not 0x20 <= (b & 0x7F) < 0x40 or not 0x6000 <= a < 0x8000:
            return -1
        return ((b & 0x1F) - (self.sram_bank & 0x1F)) % 0x20 << 13

    def _canonical_bank(self, i):
        if self.mode == "exhirom" and i >= 0x40:
            return i                                     # $40-$7D
        return self.base + i

    # ------------------------------------------------------------------ ROM
    def rom_off(self, a24):
        """File offset of the ROM byte the CPU sees at a24, or None."""
        p = self.page[(a24 >> 13) & 0x7FF]
        return None if p < 0 else p + (a24 & 0x1FFF)

    def canon(self, off):
        """Canonical address of a file offset."""
        if not 0 <= off < self.size:
            raise ValueError("offset %X outside the ROM" % off)
        if self.bank_size == 0x8000:
            return self.canon_banks[off >> 15] << 16 | 0x8000 | (off & 0x7FFF)
        return self.canon_banks[off >> 16] << 16 | (off & 0xFFFF)

    def canon_end(self, end):
        """Canonical address of an exclusive end: the address after the last byte before it."""
        return self.canon(end - 1) + 1

    def bank_of(self, off):
        """Canonical bank of a file offset."""
        return self.canon(off) >> 16

    def canon_bank(self, bank):
        """Canonical bank whose upper half the CPU sees in the upper half of `bank`, or None."""
        o = self.rom_off(bank << 16 | 0x8000)
        return None if o is None else self.bank_of(o)

    def bank_of_run(self, off, bank):
        """The address of a file offset seen through `bank`, or None when that bank does not show it."""
        a = bank << 16 | (self.canon(off) & 0xFFFF)
        return a if self.rom_off(a) == off else None

    def run_banks(self, off):
        """Banks code at a file offset may run in: the canonical one, then the profile's mirrors."""
        out = [self.bank_of(off)]
        i = off // self.bank_size
        for m in self.mirrors:
            b = m + (i & 0x3F if self.bank_size == 0x10000 else i)
            if b < 0x100 and b not in out and self.bank_of_run(off, b) is not None:
                out.append(b)
        return out

    def is_rom_bank(self, bank):
        """True for a bank number that by itself says ROM: a canonical bank, or for a mapping with
        whole banks the other view of one ($40+n for $C0+n)."""
        if bank in self._bank_index:
            return True
        return self.mode == "hirom" and bank ^ 0x80 in self._bank_index and bank not in (0x7E, 0x7F)

    def whole_bank(self, bank):
        """True when all the ROM a bank can show is there: both halves, or the upper one for LoROM.
        False for the banks whose lower half is RAM and registers ($00-$3F, $80-$BF with HiROM)."""
        return self.rom_off(bank << 16 | (0x8000 if self.mode == "lorom" else 0)) is not None

    @property
    def mirror_masks(self):
        """Bank masks that lead from a bank to its lower view, the usual one first. With LoROM only bit 7
        is no part of the ROM address, so a label may move into any bank under `& $7F`."""
        return (0x7F, 0x3F) if self.mode == "lorom" else (0x3F, 0x7F)

    def with_base(self, a24):
        """An address whose bank byte is stored without the bits of the first canonical bank."""
        return a24 | self.base << 16

    def rom_off_array(self, addr):
        """rom_off() for a numpy array: (is ROM, file offsets); the offset is 0 where it is not ROM."""
        import numpy as np
        if self._np is None:
            self._np = np.array(self.page, dtype=np.int64)
        p = self._np[(addr >> 13) & 0x7FF]
        ok = p >= 0
        return ok, np.where(ok, p + (addr & 0x1FFF).astype(np.int64), 0).astype(np.uint32)

    def order(self, a24):
        """Sort key for canonical addresses: the ROM in file order, then everything else."""
        o = self.rom_off(a24)
        return (1, a24) if o is None else (0, o)

    # ------------------------------------------------------------------ save RAM
    def sram_off(self, a24):
        """Offset in the save RAM of the byte the CPU sees at a24, or None."""
        p = self._sram[(a24 >> 13) & 0x7FF]
        return None if p < 0 else (p + (a24 & 0x1FFF)) % self.sram_size

    def sram_addr(self, off):
        """Canonical address of a save RAM offset."""
        if self.mode == "lorom":
            return (self.sram_bank << 16) + (off >> 15 << 16) + (off & 0x7FFF)
        if self.mode == "sa1":
            return (self.sram_bank << 16) + off
        return (self.sram_bank << 16) + (off >> 13 << 16) + 0x6000 + (off & 0x1FFF)

    def iram_off(self, a24, sa1=False):
        """Offset in the I-RAM of the byte at a24, or None; sa1: as the SA-1 sees it, not the main processor."""
        a = a24 & 0xFFFF
        if self.mode != "sa1" or a24 & 0x400000:
            return None
        if sa1 and a < IRAM_SIZE:
            return a
        return a - 0x3000 if 0x3000 <= a < 0x3000 + IRAM_SIZE else None

    def sa1_ram(self, a24):
        """Is the address in the RAM that an SA-1 cartridge brings (I-RAM, BW-RAM)? Programs run there too."""
        a, b = a24 & 0xFFFF, a24 >> 16
        return self.mode == "sa1" and (self.iram_off(a24) is not None or not b & 0x40 and 0x6000 <= a < 0x8000 or 0x40 <= b < 0x50)

    # ------------------------------------------------------------------ header
    @property
    def header(self):
        """File offset of the cartridge header ($00:FFC0)."""
        return self.rom_off(0x00FFC0)

    @property
    def vectors(self):
        """File offset of the native vectors ($00:FFE4)."""
        return self.rom_off(0x00FFE4)

    def checksum(self, rom):
        """The header checksum of an image: the sum of the bytes the cartridge shows in the smallest
        power of two that holds the ROM, so the last part of an odd size counts as often as it
        repeats. The checksum words must already be $FFFF / $0000."""
        full = 1 << (len(rom) - 1).bit_length()
        if full == len(rom):
            return sum(rom) & 0xFFFF
        step = len(rom) & -len(rom)
        part = [sum(rom[i:i + step]) for i in range(0, len(rom), step)]
        return sum(part[fold(i, len(rom)) // step] for i in range(0, full, step)) & 0xFFFF


M = Mapping()


# ---------------------------------------------------------------------------------- the file
MAP_MODES = {0x0: "lorom", 0x1: "hirom", 0x3: "sa1", 0x5: "exhirom"}
SPECIAL_MODES = {0x2: "S-DD1", 0xA: "SPC7110"}
CHIPS = {0x0: "DSP", 0x1: "SuperFX", 0x2: "OBC1", 0x3: "SA-1", 0x4: "S-DD1", 0x5: "S-RTC", 0xE: "a coprocessor",
         0xF: "a custom chip"}


def refuse_copier_header(data, what="the ROM"):
    if len(data) % 1024 == 512:
        raise MapError("%s has a 512-byte copier header (%d bytes): remove the first 512 bytes and use "
                       "that file" % (what, len(data)))


def check_header(rom, mapping, what="the ROM"):
    """Refuse what the static map cannot describe: a coprocessor cartridge other than SA-1, or a header that names
    another mapping than the profile."""
    h = mapping.header
    mode, kind = rom[h + 0x15], rom[h + 0x16]
    lo, hi = mode & 0x0F, kind >> 4
    if kind & 0x0F >= 3 and not (hi == 0x3 and lo == 0x3):      # SA-1 has a map of its own; 0-2: ROM, ROM + RAM, ROM + RAM + battery
        raise MapError("%s needs %s (cartridge type $%02X): coprocessor cartridges are not supported" % (
            what, CHIPS.get(hi, "a coprocessor"), kind))
    if lo in SPECIAL_MODES:
        raise MapError("%s has map mode $%02X (%s): coprocessor cartridges are not supported" % (
            what, mode, SPECIAL_MODES[lo]))
    if MAP_MODES.get(lo) != mapping.mode:
        raise MapError("%s has map mode $%02X in its header, the profile says %s (header_check = false in "
                       "[rom] accepts a wrong header)" % (what, mode, mapping.mode))

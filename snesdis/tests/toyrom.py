"""A made-up LoROM game for the tests: assembled with the toolchain into a temporary game root, with a
profile, a module map and seeds of its own, and worked on with the same commands as a real game."""
import hashlib
import os
import shutil
import stat
import subprocess
import tempfile

from snesdis import cli, toolchain

SIZE = 0x20000                                      # four banks of 32 KB: 80-83

SOURCE = r"""
.p816
.smart -
.segment "B0"                                       ; 80:8000
reset:  sei
        clc
        xce
        jml main
main:   rep #$30
.a16
.i16
        ldx #$1FFF
        txs
        lda #$0000
        tcd
        lda #.loword(handler)                       ; a 24-bit hook in RAM
        sta a:$0125
        sep #$20
.a8
        lda #^handler
        sta a:$0127
        phk
        plb
        jsl f:far                                   ; into the second 32 KB bank
        lda f:$700010                               ; save RAM
        inc a
        sta f:$700010
        rep #$20
.a16
        lda a:$0010
        and #$0003
        asl a
        tax
        jsr (.loword(jumps),x)
        sep #$20
.a8
        jmp [$0125]
jumps:  .word .loword(one), .loword(two), .loword(three), .loword(one)
one:    lda a:.loword(wordsA),x
        rts
two:    lda a:.loword(wordsB),x
        rts
three:  brk                                         ; a stop on purpose
        .byte $FF, $FF, $FF
wordsA: .word $1234, $5678
wordsB: .word $9ABC, $DEF0
nmi:    rti

.segment "B1"                                       ; 81:8000, file offset $8000
far:    php
        rep #$30
.a16
.i16
        lda #.loword(blob)                          ; a long pointer made of two immediates
        sta z:$20
        sep #$20
.a8
        lda #^blob
        sta z:$22
        ldy #$0003
        lda [$20],y
        ldx #$0002
        lda f:longs,x
        lda f:longs+4                               ; into the middle of a pointer
        jsr near
        plp
        rtl
near:   lda f:blob+1
        rts
handler: sep #$20
.a8
@loop:  lda f:$700010
        bra @loop

.segment "B2"                                       ; 82:8000
longs:  .faraddr blob, longs, far
blob:   .byte "MADE UP DATA", 0, 1, 2, 3, 4, 5, 6, 7

.segment "HEAD"                                     ; 80:FFC0
        .byte "TOOLKIT TEST GAME    "
        .byte $30, $02, $07, $03, $01, $00, $00
        .word $FFFF, $0000
        .word 0, 0, 0, 0, 0, .loword(nmi), 0, 0
        .word 0, 0, 0, 0, 0, .loword(nmi), .loword(reset), 0
"""

CONFIG = """
MEMORY {
  M0: start=$808000, size=$7FC0, fill=yes, fillval=$FF;
  MH: start=$80FFC0, size=$40, fill=yes, fillval=$FF;
  M1: start=$818000, size=$8000, fill=yes, fillval=$FF;
  M2: start=$828000, size=$8000, fill=yes, fillval=$FF;
  M3: start=$838000, size=$8000, fill=yes, fillval=$FF;
}
SEGMENTS { B3: load=M3, type=ro, optional=yes; B0: load=M0, type=ro; HEAD: load=MH, type=ro; B1: load=M1, type=ro; B2: load=M2, type=ro; }
"""

PROFILE = """
[rom]
name = "toy"
file = "toy-original.sfc"
sha1 = "%s"
size = 0x20000
map = "lorom"
[run]
mirrors = [0x00]
[sram]
size = 0x2000
[trace]
trap = ["BRK"]
[output]
expand = 0x40000
"""

MODULES = """
80:8000-80:FFC0 main main/bank80.s
80:FFC0-81:8000 main main/header.s run=00 fixed
81:8000-82:8000 far far/bank81.s
82:8000-83:8000 data data/bank82.s
83:8000-84:8000 data data/bank83.s
"""


# the same with HiROM: banks C0-C3, code in the upper half of C0 that runs in bank $80
HIROM_CONFIG = """
MEMORY {
  L0: start=$C00000, size=$8000, fill=yes, fillval=$FF;
  M0: start=$808000, size=$7FC0, fill=yes, fillval=$FF;
  MH: start=$80FFC0, size=$40, fill=yes, fillval=$FF;
  L1: start=$C10000, size=$8000, fill=yes, fillval=$FF;
  M1: start=$C18000, size=$8000, fill=yes, fillval=$FF;
  M2: start=$C20000, size=$10000, fill=yes, fillval=$FF;
  M3: start=$C30000, size=$10000, fill=yes, fillval=$FF;
}
SEGMENTS { LOW0: load=L0, type=ro, optional=yes; B0: load=M0, type=ro; HEAD: load=MH, type=ro; LOW1: load=L1, type=ro, optional=yes;
  B1: load=M1, type=ro, optional=yes; B2: load=M2, type=ro, optional=yes; B3: load=M3, type=ro, optional=yes; }
"""
HIROM_HEAD = SOURCE[SOURCE.index('.segment "HEAD"'):].replace(".byte $30, $02, $07", ".byte $31, $02, $08")
HIROM_PROFILE = PROFILE.replace("0x20000", "0x40000").replace("lorom", "hirom").replace("[0x00]", "[0x00, 0x80]").replace("expand = 0x40000", "expand = 0x80000")
HIROM_MODULES = """
C0:0000-C0:8000 data data/low0.s
C0:8000-C0:FFC0 main main/high0.s run=80
C0:FFC0-C1:0000 main main/header.s run=00 fixed
C1:0000-C1:8000 data data/low1.s
C1:8000-C2:0000 data data/high1.s run=81
C2:0000-C3:0000 data data/bank2.s
C3:0000-C4:0000 data data/bank3.s
"""

# an SA-1 cartridge: banks C0-C1, the vectors at C0:7FE0, which bank $00 shows at $FFE0. It has C0:0000 at $00:8000.
SA1_SOURCE = r"""
.p816
.smart -
.define LOW(addr) .loword(addr) & $7FFF | $8000
.segment "LOW0"                                     ; C0:0000
stop:   bra stop                                    ; the BRK vector
main:   rep #$30
.a16
.i16
        ldx #$1FFF
        txs
        lda #$0000
        tcd
        ldx #$2200
        lda #LOW start2                             ; where the SA-1 starts, in bank $00
        sta $03,x
        lda #$0008                                  ; its NMI: a JML in I-RAM
        sta $05,x
        lda #.loword(nmi2)
        sta a:$3009
        ldx #.loword(nmi)                           ; the NMI vector is $0008 in RAM: another JML
        stx $09
        sep #$20
.a8
        lda #$5C
        sta $08
        sta a:$3008
        lda #^nmi
        sta $0A + 1
        lda #^nmi2
        sta a:$300B
        lda f:$008000 | .loword(word)               ; C0:0000 and up through bank $00
        jml high
        .byte $60
nmi:    rep #$20
.a16
        pha
        pla
        rti
back:   bra back
word:   .word $1234
        .res 16, $12

.segment "HEAD"                                     ; C0:7F90
reset:  sei
        clc
        xce
        jml main
        .res 9, $FF
start2: sei                                         ; C0:7FA0
        clc
        xce
        jml main2
        .res 25, $FF
        .byte "TOOLKIT SA-1 GAME    "
        .byte $23, $35, $07, $03, $01, $00, $00
        .word $FFFF, $0000
        .word 0, 0, LOW stop, LOW stop, 0, $0008, 0, $000C
        .word 0, 0, 0, 0, 0, $0008, LOW reset, $000C

.segment "HIGH0"                                    ; C0:8000
.a8
high:   lda #$01
        .res 12, $EA
        brl back
        .byte $60
main2:  sep #$20
.a8
@loop:  lda $10
        bra @loop
nmi2:   rep #$20
.a16
        inc $10
        rti
        .res $5000, $11
"""
SA1_CONFIG = """
MEMORY {
  L0: start=$C00000, size=$7F90, fill=yes, fillval=$FF;
  MH: start=$C07F90, size=$70, fill=yes, fillval=$FF;
  M0: start=$C08000, size=$8000, fill=yes, fillval=$FF;
  M1: start=$C10000, size=$10000, fill=yes, fillval=$FF;
}
SEGMENTS { LOW0: load=L0, type=ro; HEAD: load=MH, type=ro; HIGH0: load=M0, type=ro; B1: load=M1, type=ro, optional=yes; }
"""
SA1_PROFILE = PROFILE.replace("lorom", "sa1").replace("[0x00]", "[]").replace("expand = 0x40000\n", "")
SA1_MODULES = """
C0:0000-C0:7F90 main main/low0.s
C0:7F90-C0:8000 main main/header.s fixed
C0:8000-C1:0000 main main/high0.s
C1:0000-C2:0000 data data/bank1.s
"""
MAPS = {"lorom": (CONFIG, PROFILE, MODULES), "hirom": (HIROM_CONFIG, HIROM_PROFILE, HIROM_MODULES), "sa1": (SA1_CONFIG, SA1_PROFILE, SA1_MODULES)}


def have_toolchain():
    return toolchain.is_ready()


def assemble(folder, source=SOURCE, config=CONFIG):
    """-> (image, {label: address})."""
    for name, text in (("t.s", source), ("t.cfg", config)):
        with open(os.path.join(folder, name), "w", encoding="ascii", newline="\n") as f:
            f.write(text)
    subprocess.run([toolchain.tool("ca65"), "-g", "t.s", "-o", "t.o"], cwd=folder, check=True)
    subprocess.run([toolchain.tool("ld65"), "-C", "t.cfg", "-Ln", "t.lbl", "-o", "t.bin", "t.o"], cwd=folder, check=True)
    with open(os.path.join(folder, "t.bin"), "rb") as f:
        rom = bytearray(f.read())
    names = {}
    with open(os.path.join(folder, "t.lbl"), encoding="ascii") as f:
        for line in f:
            _, addr, name = line.split()
            names[name.lstrip(".")] = int(addr, 16)
    # the linker writes the memory areas in the order of the file: B0, header, B1, ...
    at = 0x7FDC if len(rom) == SIZE else 0xFFDC
    total = (sum(rom) - sum(rom[at:at + 4]) + 0x1FE) & 0xFFFF
    rom[at:at + 4] = (total ^ 0xFFFF).to_bytes(2, "little") + total.to_bytes(2, "little")
    return bytes(rom), names


def at(addr):
    return "%02X:%04X" % (addr >> 16, addr & 0xFFFF)


def outside():
    """The environment without what a game's tools put there: for commands of another game or checkout."""
    return {k: v for k, v in os.environ.items() if k not in ("GAME_PROFILE", "SNESDIS_GAME", "SNESDIS_TOOLKIT") and not k.startswith("GIT_")}


def git(folder, *args):
    r = subprocess.run(["git", "-C", folder, "-c", "user.name=test", "-c", "user.email=test@example.invalid", "-c", "protocol.file.allow=always", *args],
                       env=outside(), capture_output=True, text=True, encoding="utf-8")
    if r.returncode:
        raise AssertionError("git %s: %s" % (" ".join(args), r.stderr))
    return r.stdout.strip()


def checkout(folder):
    """A git checkout of the toolkit in `folder`, with this package as it is now, committed or not, and the assembler."""
    shutil.copytree(cli.PACKAGE, os.path.join(folder, "snesdis"), ignore=shutil.ignore_patterns("__pycache__"))
    with open(os.path.join(folder, ".gitignore"), "w", encoding="utf-8") as f:
        f.write("/ext/\n__pycache__/\n")
    if not os.environ.get("SNESDIS_EXT"):
        shutil.copytree(toolchain.EXT, os.path.join(folder, "ext", "cc65"))
    git(folder, "init", "-q", "-b", "main")
    commit(folder)
    return folder


def commit(folder):
    git(folder, "add", "-A")
    git(folder, "commit", "-q", "-m", "test")
    return git(folder, "rev-parse", "HEAD")


def new_command(folder, rom, game, name):
    """Arguments of Python for `new`, from a checkout made in `folder`."""
    kit = checkout(os.path.join(folder, "kit"))
    return os.path.join(kit, "snesdis"), "new", os.path.join(folder, rom), game, "--name", name, "--url", kit


def remove(folder):
    """rmtree, with the read-only files of git."""
    def again(remove_it, path, _error):
        os.chmod(path, stat.S_IWRITE)
        remove_it(path)
    shutil.rmtree(folder, onerror=again)


class Game:
    """A temporary game root with the made-up ROM; run(command, *args) -> (exit code, text)."""

    def __init__(self, seeds=(), ram=(), source=SOURCE, profile="", modules="", files={}, hirom=False, mode=None):
        self.dir = tempfile.TemporaryDirectory(prefix="toygame")
        self.root = self.dir.name
        config, about, regions = MAPS[mode or ("hirom" if hirom else "lorom")]
        self.rom, self.names = assemble(self.root, source, config)
        self.write("toy-original.sfc", self.rom)
        self.write("game.toml", about % hashlib.sha1(self.rom).hexdigest() + profile)
        self.write("db/modules.txt", regions + modules)
        self.write("db/seeds.txt", "\n".join(seeds) + "\n")
        for rel, text in files.items():
            self.write(rel, text)
        self.write("db/global/ram.txt", "\n".join(ram) + "\n")

    def write(self, rel, data):
        path = os.path.join(self.root, *rel.split("/"))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as f:
            f.write(data if isinstance(data, bytes) else data.encode("utf-8"))

    def read(self, *parts):
        with open(os.path.join(self.root, *parts), encoding="utf-8") as f:
            return f.read()

    def run(self, name, *args):
        env = {k: v for k, v in os.environ.items() if not k.startswith("TOY_")}
        env["GAME_PROFILE"] = self.root
        env["PYTHONIOENCODING"] = "utf-8"
        p = subprocess.run(cli.command(name, *args), env=env,
                           cwd=self.root, capture_output=True, text=True, encoding="utf-8")
        return p.returncode, p.stdout + p.stderr

    def close(self):
        self.dir.cleanup()

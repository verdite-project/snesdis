# Export: the code map for a recompiler

[SNESRecomp](https://github.com/RetroPortingToolKit/snesrecomp) translates the 65816 code of a game into C and links it with a runtime for
the SNES hardware. To do that it has to find the code, the register widths and the targets of indirect jumps by itself. The database of a
disassembly has them.

```
python tools/export/snesrecomp.py --out ../my-port/recomp
```

| File | Holds |
|---|---|
| `disassembly-layout.json` | every instruction (address and length), typed data, routines with their widths, targets of indirect jumps. SHA-256 of the ROM, but no byte of it |
| `bankBB.cfg` | `func` lines: the routines by name. `bank00.cfg` has `auto_vectors` too |

SNESRecomp uses the layout by itself when it lies beside the `bankBB.cfg` files. The layout is written anew each time; a `bankBB.cfg` that is there
is kept, because a port adds lines to it (`--force` writes it over). A routine that is missing there still gets into the program, under a name made of its address.
Generate with `--cfg-roots`, so that every routine is a starting point.

SNESRecomp has a licence of its own (PolyForm Noncommercial). Nothing of it is in this toolkit or in what the export writes.

## What is left out

The export prints a count of each:

- **Code of tier 2 and 3.** It is a guess, and the recompiler takes the layout as fact. `--guesses` includes it.
- **Bytes nobody typed.** "Data" means "never code" to the recompiler, so only what is typed, belongs to a codec, or stands behind a `COP` is called data.
- **Programs that run from RAM** (`overlay` lines). The layout can only describe ROM.
- **Jumps through RAM whose targets no line gives**, and tables behind an `RTS` or `RTL`, for which the layout has no form. The recompiler looks these up at run time.

## COP and BRK with parameters

SNESRecomp goes on decoding right behind a `COP`. When parameters stand there, it meets bytes the layout calls data and leaves the whole routine, not
only the call, to its interpreter. That is correct but not translated: a game that calls its engine with `COP #n` runs mostly interpreted until SNESRecomp can be told the
length of the parameters. The export prints how many routines this concerns.

## What was tested

Made-up LoROM and HiROM games, with SNESRecomp `953078c` (2026-12-22): it accepts the layout, generates, and its `audit_disassembly.py` finds no
instruction that differs. No real game has been exported and run yet.

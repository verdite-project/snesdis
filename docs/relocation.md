# Moved ROMs

A source is relocatable when code and data can move and every address follows. This page says how that is checked, and what a passed check is worth.

## Three checks, each blind to something

| Check | Finds | Does not see |
|---|---|---|
| 1. `--shift` build (static) | a byte lost or changed outside an address; an address field with a wrong value | an address nobody told it about |
| 2. comparison in the emulator | such an address, when the code that uses it runs | code that did not run; a wrong value that shows nowhere |
| 3. work RAM explained (`wramptr.py`) | a wrong value that shows nowhere yet | RAM of runs not recorded |

## 1. Build moved ROMs

```
python tools/build.py --build-dir build/rot --shift rotate              # the first file of each bank goes to its end
python tools/build.py --build-dir build/pad --shift pad=16,data=16      # 16 bytes before routines and data, where there is room
python tools/build.py --build-dir build/one --shift rotate,areas=BANK_C1     # one bank: to narrow a fault down
python tools/build.py --build-dir build/at  --shift pad=16,at=C6:4000        # one place
python tools/dis/shiftcheck.py coverage build/rot build/pad             # address fields no build changed
```

`shift-report.txt` in the build directory has the areas, what moved, the fields by kind, and the plain numbers that look like addresses
(`raw`): read it, not only the last line. `SHIFTED BUILD OK` says that every original byte is placed or is
filler, every changed byte lies in an address field, and every address field, changed or not, holds the new place of what the original value
meant. That expected value is computed from the original bytes and the layout map, not from the source. A value it cannot resolve is a failure.

**Room for padding** is the free end of a bank, then runs of 32 or more equal `$00`/`$FF` bytes. A run at the end of an object may be the tail of a
table, so it is used only when the emulator never read it: `unreadfill.py --write --cdl FILE` records this in `db/unread_fill.txt`,
from the code/data log of the original's runs. Without the file no such run is used. A game may fill its banks with a pattern instead: name it with a `filler` line.

A bank without room does not move, and a bank that is one file does not rotate. The build says `not shifted for want of room` for the first,
and fails with `NOTHING MOVED` when no byte moved at all, but **read how many bytes moved, and in which banks**, before you call a comparison a proof.
Do both builds: a table cut in two wrongly by the database can stay together in one and fall apart in the other.

A base below an array, `lda $FFC8,x` with X never below `$38`, reaches work RAM and is not a ROM address. In the banks where that is so
(`$00-$3F`, `$80-$BF`), operands from `$FF00` with a 16-bit index are taken as such and listed as `neg-index` in the report. For a real table there, write a line in `data.txt`.

`align` and `unit` lines ([database.md](database.md#addresses-in-code-and-data)) are kept by every moved and modified build.

## 2. Compare

```
python tools/emu/compare.py --a baserom.sfc --b build/rot/NAME.sfc --inputs inputs/first.inp
python tools/emu/diverge.py --a baserom.sfc --b build/rot/NAME.sfc --inputs inputs/first.inp --frame N
```

`compare.py` names the first differing frame of each channel; `diverge.py` the first instruction at which the moved ROM took another path. The fault is
a little before it. Look in A, X and Y for a value that is the *same* address in both ROMs, and go back to where it was loaded:

| What you find | What was missing |
|---|---|
| a constant loaded and stored as an address | `ptrimm`, `ptrarg`, or an `operands.txt` line |
| a constant stored in a cell that is jumped through | `hook`, `immarg`, `immslot` |
| a word read from data | `ptrfield`, or a `ptr16` line in `data.txt` |
| a jump table that is read past its known end | `tablelen` |
| a pushed address and `rts` into the middle of something | an operand `.loword(label-1)` and a seed |
| a base and a computed offset | `unit`, or `fixed` |
| a test of low address bits | `align` |
| the processor stopped, or runs in data | go to an earlier frame; `diverge.py` does it by itself |

Then look for the same kind of thing everywhere else. After each fix: trace, reloc, build must `MATCH`, move again.

**Differences that are not faults**

- *Work RAM* holds return addresses and pointers. `compare.py` leaves out what `[emulator] wram_exclude` lists (channel `wram_safe`); `wram` compares all.
- *Timing.* Moved code takes some cycles more or less (page crossings). Single frames of `spc` differ while `spcio`, the sequence of values the sound CPU read, is equal;
  or `video` differs in a frame and `ppu` does not.
- *Stray reads of the original.* Code that reads past its table gets other bytes when the neighbour moved. Show it by the read
  address; the code stays as it is.

Write each one down with its evidence. "Probably timing" is not evidence.

## 3. Explain the work RAM

```
python tools/emu/wramptr.py decl --out build/x/ptrs.tsv
python tools/emu/wramptr.py record --rom baserom.sfc --inputs S.inp --out build/x/a.wd
python tools/emu/wramptr.py record --rom build/rot/NAME.sfc --inputs S.inp --out build/x/b.wd
python tools/emu/wramptr.py classify --a build/x/a.wd --b build/x/b.wd --map build/rot/shift-map.tsv --decl build/x/ptrs.tsv
```

Every differing byte of every frame must be a declared pointer that holds the moved address, a return address, or a copy of moved ROM. The rest is listed, and the exit
status is 0 only when there is none. `decl` finds most pointer cells from the code; the others are `wramptr` lines.

## What may be claimed

- *Proved:* code that a moved ROM executed, in a job that did what it says, with the expected result, in two layouts.
- *Checked:* address fields the static check resolved, and some layout changed.
- *Not proved:* everything else. List it: code that ran in the original only, code that never ran, branches that went one way only, fields no layout changed,
  files put in another bank with `--move`.

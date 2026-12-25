# Moved ROMs

A source is relocatable when code and data can move and every address follows. This page says how that is checked, and what a passed check is worth.

## Four checks, each blind to something

| Check | Finds | Does not see |
|---|---|---|
| 1. `--shift` build (static) | a byte lost or changed outside an address; an address field with a wrong value | an address nobody told it about |
| 2. the original, watched (`audit.py`) | an address the running game uses and the database calls a number; code outside the map | code that did not run; pieces that must stay together, unless `--moved` names a build that parted them |
| 3. comparison in the emulator | such an address, when the code that uses it runs | code that did not run; a wrong value that shows nowhere |
| 4. work RAM explained (`wramptr.py`) | a wrong value that shows nowhere yet | RAM of runs not recorded |

## 1. Build moved ROMs

```
python tools/build.py --build-dir build/rot --shift rotate              # the first file of each bank goes to its end
python tools/build.py --build-dir build/pad --shift pad=16,data=16      # 16 bytes before routines and data, where there is room
python tools/build.py --build-dir build/x --moved                      # both at once, in build/x-rot and build/x-pad; one last line for both
python tools/build.py --build-dir build/shf --shift shuffle=1           # routines and tables of each bank in another order: needs no room
python tools/build.py --build-dir build/one --shift rotate,areas=BANK_C1     # one bank: to narrow a fault down
python tools/build.py --build-dir build/at  --shift pad=16,at=C6:4000        # one place
python tools/build.py --build-dir build/r256 --shift rotate=256              # everything moves by a multiple of 256: see "Fault or timing?"
python tools/dis/shiftcheck.py coverage build/rot build/pad             # address fields no build changed
```

`shift-report.txt` in the build directory has the areas, what moved, the fields by kind, and the plain numbers that look like addresses
(`raw`): read it, not only the last line. `SHIFTED BUILD OK` says that every original byte is placed or is
filler, every changed byte lies in an address field, and every address field, changed or not, holds the new place of what the original value
meant. With `WARNING: nothing moved` it says nothing at all: a full ROM has no room for padding, and only `rotate` and `shuffle` test it. That expected value is computed from the original bytes and the layout map, not from the source. A value it cannot resolve is a failure.

**Room for padding** is the free end of a bank (16 or more equal `$00`/`$FF` bytes), then runs of 32 or more inside it. Such bytes can also be the end of a table, and nothing in the
ROM tells the two apart. So each run is judged, and the first line that fits decides:

| The run | is |
|---|---|
| is named by a `filler` line in `db/seeds.txt` | room |
| is part of a `unit` | data |
| was watched in the emulator (`db/unread_fill.txt`, or `cdl=FILE` in the `--shift` line) | room if the original never read it, data if it did |
| starts at a label: something points at it | data |
| comes right behind code, or behind data whose end is known (typed, or a codec's) | room |
| is `$FF` behind untyped data | room, **with a `WARNING` that names it**: empty ROM is `$FF`, but nothing proves it here |
| is `$00` behind untyped data | data: a table that ends in zeros looks the same |

A build that lacks room names the runs it did not take. Every such line ends with the two lines to choose from, `filler` or `unit`: look who reads the bytes, and write one of them.
A run in front of a label or of typed data is used only when the emulator never read it. `unreadfill.py --write --cdl FILE` writes `db/unread_fill.txt`
from the code/data log of the original's runs. "Never read" speaks for these runs only; the more of the game they play, the more it is worth. A game may fill its banks with a pattern instead: name it with a `filler` line.

**Data over a bank edge.** The first half has to stay at the end of its bank and the second at the start of the next. A `unit` line over the whole block says so: the moved build then leaves the banks' edge
alone, and any build that parts the halves is an error. Without the line the build only warns, `data that may be one block across a bank edge was parted`, when untyped data without a name goes on in the next bank.

A bank without room does not move, and a bank that is one file does not rotate. The build says `not shifted for want of room` for the first,
and fails with `NOTHING MOVED` when no byte moved at all, but **read how many bytes moved, and in which banks**, before you call a comparison a proof.
Do both builds: a table cut in two wrongly by the database can stay together in one and fall apart in the other. In a full ROM `shuffle` takes the place of the padded one.

**Another order: `shuffle=SEED`.** It cuts each bank into blocks and puts them in another order. SEED is any number and decides the order: the same number gives the same ROM, another number another
one, and no block follows the one it followed before. No byte is added, so a full bank moves like any other. A block starts at a routine, at a typed table, a jump table or a codec range (the places where
padding goes in, and every routine besides), and at named data behind code. These stay in one block:

- code that runs on into what follows, and everything between a short branch and its target, so no branch gets out of reach;
- a `unit`, the parameters of a service call, a pointer, and what an operand line calls `Label+N`;
- bytes that nothing names, with what is in front of them: untyped data, filler, code without a label.

These do not move: a `fixed` file; a block that goes on over the end of its file area, whether a `unit` line, running code or untyped data without a name says so; free space at the end of a bank. Under HiROM
no block goes from one half of a bank to the other, and the one over the middle stays, because the banks `$00-$3F` and `$80-$BF` show only the upper half.
The addresses change by any distance, odd ones too, so a test of low address bits shows. `align` lines are kept: the build either cuts such a bank only where every distance is a multiple of the number, or leaves the aligned blocks
where they are, whichever moves more.

| With it | |
|---|---|
| `shuffle=1,keep=16` | every byte moves by a multiple of 16 (or another number). Fewer places to cut are left, about one in 16 |
| `shuffle=1,labels` | cuts also at every name in untyped data. Strict: a table whose second column has a name of its own (`lda Table+2,x`) is parted too, and wants a `unit` line. Use it when the other builds are clean, for banks of data that `data.txt` does not describe yet |
| `shuffle=1,areas=BANK_C1` | one bank |
| `shuffle=1,without=BANK_E1+BANK_E2` | all banks but these |

`areas=` and `without=` go with every layout. A bank that is left out keeps all its bytes but the pointers in it, also those that a `filler` line gives up as room.

`shift-report.txt` says for each bank how many bytes moved, how many blocks there are, and which is the largest. A bank that is one block did not move: name and type what is in it.

`--moved` builds `rot` and `pad`. When `pad` moves no code, because only banks of data have free space or none has, it builds `shuffle=1` in its place, in `<build-dir>-shuffle`, and says so; `movedcheck.py` does the same (with an SA-1 it plays `shuffle=1,keep=2` in place of `rot`). When padding moves the code of only some banks
it stays as it is: build `shuffle=1` besides, by hand.

A base below an array, `lda $FFC8,x` with X never below `$38`, reaches work RAM and is not a ROM address. In the banks where that is so
(`$00-$3F`, `$80-$BF`), operands from `$FF00` with a 16-bit index are taken as such and listed as `neg-index` in the report. For a real table there, write a line in `data.txt`.

`align` and `unit` lines ([database.md](database.md#addresses-in-code-and-data)) are kept by every moved and modified build.

### A changed game that moves

`--mod --shift SPEC` builds the edited asset tree and moves it too: the hardest test of a codec, since a pointer it does not tell about, or an address that is computed somewhere, now has two reasons to be wrong.

```
python tools/build.py --build-dir build/x-mod-rot --mod --shift rotate
```

What did not change is checked as above. A changed range must hold what the codec built, and each pointer the build knows in it (`edited` in the report) the new place of what it named. What the build does **not** know is a pointer
among new bytes that the codec does not tell: it warns, and only the running game shows it. So play this ROM beside the one of `--mod` alone, with the same inputs. `shift-map.tsv` is written here too, and by `--mod` alone where
something behind an edited range moved: the plug-in finds the routines there. In it an edited range is one piece, which is exact for its start only. What got longer takes the free space first; a bank where that is not enough gets no padding. `rotate=N` and `keep=N` do not go with `--mod`.

## 2. Ask the running game

```
python tools/emu/audit.py --inputs inputs/first.inp --moved build/rot --moved build/pad
```

`MOVED` in front of a finding: its target has moved in one of these builds, so that build goes wrong there. Those come first.

| Section | Means | Write |
|---|---|---|
| code that ran and is not in the code map | the trace stopped before it | `tablelen`, `hook`, `immslot`, `seed`: look at the instruction it came from |
| words in data used as addresses | a table or record field nobody typed | the printed `ptrfield` lines, extended to the whole table by its shape |
| words in packed programs used as addresses | the packed bytes of an `overlay` hold a word that its source has as a number | a type in `data.txt` or a `ptrfield` line for the *unpacked* address. A word that the source has as an address is not listed: it follows |
| the same, "equal to an address in a comparison" | the word was only compared with a known address, never followed | the same |
| constants and operands used as addresses | | the printed `ptrimm` line |
| addresses the database has in another bank | a pointer table that runs on into something else, or a wrong `bank=`, `DB=` | correct that line; a `ptrfield` line of your own wins |
| addresses with no origin | computed: number * size in a block, usually | nothing, as long as the block is one piece (`unit`) |
| reads that reach another byte in the moved build (with `--moved`) | the address is known, but the table was cut: something moved in between, or its end was taken for free space | `unit` from the base to the end of the table |
| addresses in the database that are sent to the PPU | the other way round: a number was taken for an address, or a pointer table is too long | pin it in `operands.txt` (`C5:8010 $E080`), or end the table earlier |
| numbers compared with an address | often the end of a table | `ptrimm` |

**Which command when?** `dispatch.py` reads the code only: use it first, for jumps whose targets are unknown, played or not. `audit.py` watches the original run and lists every undeclared
address of the run at once: use it before any comparison, and again after each round with `--moved`. `compare.py` says whether something is still wrong, and
`diverge.py` shows one place, the first: use it for what `audit.py` cannot see. That is a value that went through a shift, `ror` or the multiplier (a table searched by halves, `number * size`,
a service number times 4), and a jump table read beyond the entries that this run used.

Repeat until it is clean: an address that is typed can bring out others that are compared with it. A finding that needs nothing goes in `db/audit_ok.txt` with its reason.

## 3. Compare

```
python tools/emu/compare.py --a baserom.sfc --b build/rot/NAME.sfc --inputs inputs/first.inp
python tools/emu/diverge.py --a baserom.sfc --b build/rot/NAME.sfc --inputs inputs/first.inp --frame N
```

`compare.py` names the first differing frame of each channel; `diverge.py` the first instruction at which the moved ROM took another path; when the path is the same, the first byte that differs of what is sent to the PPU, and the instruction that stored it. The fault is
a little before it. Look in A, X and Y for a value that is the *same* address in both ROMs, and go back to where it was loaded:

| What you find | What was missing |
|---|---|
| a constant loaded and stored as an address | `ptrimm`, `ptrarg`, or an `operands.txt` line |
| a constant stored in a cell that is jumped through | `hook`, `immarg`, `immslot` |
| a word read from data | `ptrfield`, or a `ptr16` line in `data.txt` |
| a word that is the end of a list or range (`--shift pad` alone goes wrong: the gap is read as data) | `ptrfield ... end`; a codec gives `(start, length)` as the target |
| a jump table that is read past its known end | `tablelen` |
| a pushed address and `rts` into the middle of something | an operand `.loword(label-1)` and a seed |
| a base and a computed offset | `unit`, or `fixed` |
| two typed ranges that are one record or one table, read through one address | `unit` over both |
| a loop that reads one entry more than the table has, so the next table supplies it (a last colour that is wrong, in no other channel but `ppu`) | `unit` over both |
| a picture copied from behind the end of its sheet; the bytes differ and the video does not | nothing: the game does not show them. Note it with the known bytes of the game's checks |
| an address one less than a routine, pushed for `rts` (it names the last byte of the code in front of it) | `codetable ... minus1`, not `ptrfield` |
| a header in front of code, which the loader steps over | `unit` from the header into the code |
| a test of low address bits | `align` |
| the processor stopped, or runs in data | go to an earlier frame; `diverge.py` does it by itself |

Then look for the same kind of thing everywhere else. After each fix: trace, reloc, build must `MATCH`, move again.

**Differences that are not faults**

- *Work RAM* holds return addresses and pointers. `compare.py` leaves out what `[emulator] wram_exclude` lists (channel `wram_safe`); `wram` compares all.
- *Timing.* Moved code takes some cycles more or less (page crossings; reads that run over the end of a bank). Single frames of `spc` differ while `spcio`, the sequence of values the sound CPU read, is equal;
  or `video` differs in a frame and `ppu` does not. When a load takes a frame more, all later frames differ; `compare.py` then says that the pictures and the writes to the sound ports are
  the same ones in the same order, only later.
- *Stray reads of the original.* Code that reads past its table gets other bytes when the neighbour moved. Show it by the read
  address; the code stays as it is.

Write each one down with its evidence. "Probably timing" is not evidence.

**Fault or timing?** A moved ROM can take another number of clocks for the same work, and a game that counts what it does while it waits then plays differently. Two
causes that are no fault of the build: a 16-bit read at the last byte of a bank takes its second byte from the next bank, at another memory speed; and code that
steps a pointer with `inc lo / bne / inc hi` runs the last instruction where the low byte wraps, which depends on the address. To tell, do not argue, measure:

1. **Which bank?** `--shift rotate,areas=BANK_8D` moves one bank only. Play one build for each bank; go on with those that differ.
2. **Which instruction?** Run `diverge.py` on that build, at the first differing frame. It passes over what comes from timing alone, and counts it: an interrupt that comes some
   instructions earlier or later, a loop that waits without storing anything, and the step of the upper byte of a pointer (`pointer carry`, with the address and the cell). `--strict` passes over nothing.
   - It stops at an address that is the same in both ROMs, or in data: a fault. Use the table above.
   - It stops in a loop that reads `$2140-$2143` or `$4212` and counts its rounds: the main processor was early or late there. That is timing, or follows from it.
   - It passed over carries and stops where a counter or a random number has another value: probably timing; step 3 decides.
3. **Does it depend on the low bytes?** Build the same bank with `--shift rotate=256,areas=BANK_8D`. Every byte moves by a multiple of 256, so every low byte of an address stays, carries come at the same places,
   and nearly all page crossings too. Compare again.

   | `rotate` | `rotate=256` | |
   |---|---|---|
   | differs | the same | the difference depends on the low bytes: timing, or a test of low address bits (`align`). With the carries that `diverge.py` listed it is explained |
   | differs | differs | not the carries. A fault, until something else explains it |
   | the same | differs | a fault in something only this cut moved or parted |

4. **Memory speed.** Switch fast ROM off in both ROMs (the value written to `$420D`; patch copies, not the build). A difference that is gone came from there.
5. **The SA-1.** In the emulator the time of its jumps depends on where they go: a jump, call or return to `8000-FFFF` of a bank takes one clock more than one to `0000-7FFF`, and so does a
   taken branch to an odd address in `8000-FFFF` (measured with the clock counter in the log). `rotate=256` moves code from one half of a bank to the other, so step 3 decides nothing for a bank with code of the
   SA-1. When the main processor counts frames while it waits for the SA-1, a scene then runs a frame earlier or later and its pictures differ from there on. It is timing when `diverge.py` finds the same
   instructions up to the first differing frame and `audit.py --moved` on that build, over the same input, lists nothing that moved.
   Better than to argue: `--shift shuffle=1,keep=2`. It moves everything by an even distance and, as `shuffle` does under HiROM, leaves each block in its half of the bank, so these clocks stay, and it still parts nearly as many
   neighbours as `shuffle=1`. In one game of 4 MB it moved 1.6 MB, the code of both processors with it, and 59 of 60 jobs of a sample were equal in every channel (in the
   last one the original itself runs data as code); `shuffle=1` gave 28 of them another picture.

What `rotate=256` cannot tell you: it cuts the bank at other places than `rotate`, so look in `shift-report.txt` whether the bytes you suspect moved in both. An address of which only the *low* byte is
missing in the database is right by luck in this build, so it replaces neither of the other two. It needs three places to cut that are a multiple of 256 apart, or free space; the build lists the banks
where it found none (`not moved`). Another multiple can be given (`rotate=16`). `--shift shuffle=1,keep=256` does the same with more than two pieces of a bank. In one full ROM of 3 MB, `shuffle=1` left the original at frame 9,688 of
13,584 behind a pointer carry, and `shuffle=1,keep=256`, with all seven banks of code moved, was equal to the end in every channel, the values the sound CPU read included. That alone proves no timing: `keep` parts fewer neighbours, so a parted table can vanish with it too.
Look for the read as well: `audit.py --moved` on the ROM that differs lists the reads that reach another byte.

What is left after these is a fault until something else explains it.

## 4. Explain the work RAM

```
python tools/emu/wramptr.py decl --seen build/emu/audit/ramptr.tsv --out build/x/ptrs.tsv
python tools/emu/wramptr.py record --rom baserom.sfc --inputs S.inp --out build/x/a.wd
python tools/emu/wramptr.py record --rom build/rot/NAME.sfc --inputs S.inp --out build/x/b.wd
python tools/emu/wramptr.py classify --a build/x/a.wd --b build/x/b.wd --map build/rot/shift-map.tsv --decl build/x/ptrs.tsv
```

Every differing byte of every frame must be a declared pointer that holds the moved address, a return address, or a copy of moved ROM. The rest is listed, and the exit
status is 0 only when there is none. `decl` finds most pointer cells from the code; `--seen` adds those that held an address while `audit.py` ran; the others are `wramptr` lines. The stack
needs a `wramstack` line. Bytes below the stack pointer are left over from returned calls, often half of an address: they are listed, and mean nothing.

## What may be claimed

- *Proved:* code that a moved ROM executed, in a job that did what it says, with the expected result, in two layouts.
- *Checked:* address fields the static check resolved, and some layout changed.
- *Not proved:* everything else. List it: code that ran in the original only, code that never ran, branches that went one way only, fields no layout changed,
  files put in another bank with `--move`.

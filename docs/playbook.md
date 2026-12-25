# Playbook: from an SNES ROM to a source you can change

What you end with: a source tree that assembles into the original ROM, byte for byte; every routine,
variable and table named for what it does, or listed as not understood; every address written as a
label, so code and data can move; graphics, text and music as files you can edit; and a list of what
is not proved.

Each stage has the **command**, the test that says it is **finished**, and the **traps**. The traps are
real: each one cost time or hid a fault in the first game done with this kit (a 2 MB HiROM action RPG, "game A"
below) or in the first look at a second one (3 MB HiROM, "game B").

- [Before you start](#before-you-start)
- [Stage 0: is it worth it, and what is the goal](#stage-0-is-it-worth-it-and-what-is-the-goal)
- [Stage 1: a build that matches, on day one](#stage-1-a-build-that-matches-on-day-one)
- [Stage 2: find the code](#stage-2-find-the-code)
- [Stage 3: make it move, early](#stage-3-make-it-move-early)
- [Stage 4: watch the game run](#stage-4-watch-the-game-run)
- [Stage 5: one thing from end to end](#stage-5-one-thing-from-end-to-end)
- [Stage 6: names](#stage-6-names)
- [Stage 7: data formats](#stage-7-data-formats)
- [Stage 8: prove the relocation](#stage-8-prove-the-relocation)
- [Stage 9: say what is not proved](#stage-9-say-what-is-not-proved)
- [Everyday work and milestones](#everyday-work-and-milestones)
- [What the kit does not support](#what-the-kit-does-not-support)

## Before you start

You need your own copy of the ROM, Python 3.11 or newer, git, and a C compiler for the assembler. The emulator
part needs Windows and the .NET 8 desktop runtime.

Rules that hold from the first commit to the last:

1. **No game content in the repository.** No ROM, no graphics, text, maps, music, scripts, not as hex
   either. Commit the code as assembly, the names, the tools and the descriptions of the formats; everything
   else is made from the reader's own ROM. The `.gitignore` of a new game keeps the usual files out.
   *Why:* content cannot be taken back out of a public history.
2. **The byte-identical build is the gate.** A change after which the ROM does not match is not done.
   *Why:* it is the only test that needs no judgement, and it takes seconds.
3. **No guessed names.** Name what the code does, when you can show it. Everything else keeps its automatic
   name (`sub_C01234`). *Why:* an automatic name says "nobody knows"; a wrong one is believed and copied into the
   next ten names.
4. **Every proof runs from tracked files.** Input scripts, job lists and expected results are committed the day
   they are first used; no proof depends on a save state or script that only one person has. *Why:* a result
   nobody can repeat is a story. Rebuilding it afterwards is work twice.
5. **Write down where a fact came from** if it is not your own reading, and check it against the ROM. Decide at the start
   whether you may look at other people's disassemblies of the game; if not, do not open them at all.

## Stage 0: is it worth it, and what is the goal

**Find out what the game was written in.** Nearly all SNES games of this era were written in 65816 assembly, by hand. For those the
original source *was* assembly, so good assembly is the goal; C that happens to compile to the same bytes is not
what the authors had, and no compiler will give it to you. Look for the signs of a compiler before you
choose: every function with the same prologue and epilogue, arguments always on the stack, values stored
and loaded again at once, one library of helpers for 16- and 32-bit arithmetic. Signs of a hand: results in the carry
flag, arguments in whatever register was free, routines that fall into the next one, routines that drop their
caller's return address, the direct page pointed at a record.

**Check that the cartridge is supported** ([list](#what-the-kit-does-not-support)). `new` refuses a coprocessor other than SA-1.

**Finished when** you can say in one sentence what will be delivered, and for whom: a readable source, a base for mods,
a base for a port. Mods need stages 7 and 8; a port also needs the list of dead code from stage 9.

## Stage 1: a build that matches, on day one

```
git clone https://github.com/verdite-project/snesdis
cd snesdis
python -m snesdis new "path/to/game.sfc" ../my-game --name mygame
cd ../my-game
make build
```

`new` reads the header, writes the profile (`game.toml`), a first database (`db/`), a Makefile, a README and a
`.gitignore`, copies the ROM as `baserom.sfc` (ignored by git), makes a git repository with the
toolkit as the submodule `toolkit/` (pinned to the commit you ran it from, [how that works](../README.md#the-link-in-a-game)), writes the commands in `tools/`, and builds. The first source is
nothing but `.incbin` lines and the vector table, and gives the original ROM.

**Finished when** the build prints `MATCH` with the SHA-1 of the ROM, there and in a fresh `git clone --recursive` on another machine (with the ROM put in
by hand, and `make setup`). It says that no byte was lost, and nothing about how much code was found. `make check` asks for more: it passes from the end of stage 2.

**Traps**

- *A 512-byte copier header* in front of the image. `new` says so; cut it off.
- *A wrong idea of the map.* All address arithmetic is in one file, `snesdis/mapping.py`, and
  is tested at the boundaries of each map. A second copy of the arithmetic, in a script of yours for example, is where the off-by-one-bank
  errors come from: import it. The mapper of the emulator's traces is that same file for the same reason.
- *Unpinned tools.* The assembler and the emulator are fetched at a fixed version and
  checked against a hash. Keep it so: the emulator's structures differ from version to version, and an assembler update can
  change the size of an operand.
- *Tests that need the ROM* cannot run in public CI. The package's tests use made-up ROMs and can:
  `python -m unittest discover -s toolkit/snesdis/tests -t toolkit`.

## Stage 2: find the code

```
python tools/dis/trace.py --set-run     # the first time; later without --set-run
python tools/dis/dispatch.py            # where it stopped, and why
python tools/dis/reloc.py
python tools/build.py --build-dir build/x
python tools/lint.py
```

`new` writes a `hook` line for each interrupt vector that points into RAM, where most programs build a `JML`; check that the trace finds the handler.

The tracer starts at the interrupt vectors and follows every branch, call and jump table, keeping the width of A and
of the index registers, without which the 65816 cannot be decoded. It stops where the program jumps through RAM. **`dispatch.py` lists those places**: every indirect jump and call, pushed
address with `rts` or `rtl`, and software interrupt whose targets the database does not know, with its routine, the table it probably reads, and a line for `db/seeds.txt` where one can be
guessed. A guess is a guess: read the code, above all for the length of the table. It also estimates how many untraced bytes look like code (`--untraced` lists them); `trace.py` ends with both
numbers. The rest of this stage is one line in `db/seeds.txt` for each place:

| You see | You write |
|---|---|
| `jmp ($0125)`, `jml [$0128]`, a jump into a RAM trampoline | `hook $0125 m8 x16`: every constant stored there is the start of code |
| a routine that takes a handler address in X, its bank in A | `immarg 80:8523 X bank=A m8 x16` |
| a record field that holds the address of a state routine | `immslot <code range> $008E m16 x16` |
| `jmp (table,x)` with the wrong number of entries | `tablelen <address of the jump> 101` |
| `lda table,x`, `pha`, `rts`; or a table of state routines copied into a record | `codetable <range> m16 x16 minus1 site=<the rts>`; without `minus1` if a `jmp ($cell)` follows |
| `COP #n` or `BRK #n` that comes back, listed as `not followed` | `cop any 0` when nothing is behind it; `cop $n <bytes> ...` for each number that has parameters; `when8=`, `when16=`, `table=` where their length depends on the first ([database.md](database.md#seeds)). When the handlers are read, one line each in `db/services.txt` instead: calls become `SRV_WAIT 60` in the source ([database.md](database.md#service-calls)) |
| data decoded as code | `notcode <range>` |

All forms: [database.md](database.md#seeds). Repeat until the trace finds no more; then
play the game under `python tools/emu/audit.py --inputs FILE`: it lists the code that ran and is not in the map, with the jump that led there, and the addresses in data that were used. Then
`python tools/dis/discover.py` proposes code in what is left by its statistics. Its finds are marked tier 2 and 3: probably code.

**Finished when** `make check` passes (that is: no operand-width conflict, no overlapping instructions, lint without errors,
the build matches), each place `dispatch.py` still lists has been read, and what is left as data has been looked at once, bank by bank.

**Traps**

- *A match proves nothing about the trace.* Bytes decoded as the wrong instructions still assemble to the same
  bytes. The build says that nothing was lost, not that it was understood.
- *Damage in the first trace is normal.* With the vectors alone the trace of game B ended in an overlap at one place; the missing hooks and
  table lengths removed it. It is a pointer to what is missing, so read it before you add seeds elsewhere.
- *A wrong seed at the highest tier is believed.* One wrong width in one seed of game B raised the
  operand-width conflicts from 0 to 3 and the instructions reached with more than one width from 27 to 263: the error spreads
  through every call. Write the proof in a comment on the line. `trace.py` refuses to write a map that lost more than 1 % of the code (`CODE LOST`): read what it lists before
  you use `--accept-drop`.
- *The vectors alone may find little.* Game C dispatches through pushed addresses and `rts`; the trace from its vectors gave a third of the code.
  `dispatch.py` shows the `pha` + `rts` it can follow back to a table; look for the others yourself, then for tables of words of `$8000` and up. The `data-ptr` lines in the shift report of a moved build
  are also a hint: many of them close together in "data" are usually code that was not traced.
- *Interrupt handlers have no width of their own:* they get that of the code they interrupt. The seeds
  `new` writes for them are a guess until the handler sets the flags itself.
- *Routines that do not return to their caller, or return with other widths.* If the code after a call decodes as rubbish, look
  at the routine that was called, not at the rubbish (`preserve`, `noexit`, `setmx`).
- *`BRK` and `STP`.* In some games they are traps, in some they are never used. If your trace runs into one, the path is
  wrong, unless the game sets traps on purpose: then list them in `[trace] trap`. If `BRK` or `COP` is everywhere in good code
  with a changing second byte, it is a call of the game's handler (sounds, or its whole system): `cop` and `brk` lines, next to the seeds.
- *Programs that run from RAM* (often packed). They need an `overlay` line and a codec for the
  packing, and have a map of their own. Do not count them with the ROM.

## Stage 3: make it move, early

```
make moved
python tools/emu/setup.py
python tools/emu/audit.py --inputs inputs/first.inp --moved build/default-rot --moved build/default-pad
python tools/emu/compare.py --a baserom.sfc --b build/default-rot/mygame.sfc --inputs inputs/first.inp
python tools/emu/diverge.py --a baserom.sfc --b build/default-rot/mygame.sfc --inputs inputs/first.inp --frame N
```

A source in which one address is a plain number breaks the first time somebody inserts a line. So build ROMs in which things *are* somewhere
else and run them. There are three kinds; you need the first, and the second or the third:

- `--shift rotate` moves the first file of each bank to its end. It needs no free space, so it moves
  something in every bank, by large distances.
- `--shift pad=16,data=16` puts 16 bytes in front of routines and data, where the bank has room. It moves less, but by a
  small distance and in many places, so it finds a table separated from its base, which rotate moves as one.
- `--shift shuffle=1` puts the routines and tables of each bank in another order. It needs no free space either, and it parts nearly all neighbours. `make moved` builds it in place of the padded ROM
  when that moves no code; then write `build/default-shuffle` for `build/default-pad` in the lines above.

Each build is checked first without running it: every byte is accounted for, and every address field must hold
the new address of what it meant. `SHIFTED BUILD OK` means that every address *the database knows* is right.
Then ask the original. **`audit.py` plays it once and lists what it used and the database does not know**: code outside the
map, words in data and constants that were used as addresses, addresses that were only compared, tables typed with the wrong bank. It gives the line for `seeds.txt` with
each ([relocation.md](relocation.md#2-ask-the-running-game)). Write those lines, extend each to the whole table, trace, build, and repeat until nothing is marked `MOVED`. Then
run the moved ROMs.

Do this as soon as there is a trace, not at the end. **Game B, rotated on its first day, passed the static check and stopped dead on
frame 6.** `diverge.py` names the first instruction at which the moved ROM leaves the original's path. One after
the other it led to these, each a kind of thing, not a single case:

1. interrupt vectors that were still plain bytes (`new` types them now);
2. a pushed return address in front of a jump through RAM (`pea next-1 : jml [cell]`; the tracer knows it now);
3. the upper half of a handler address, stored in a second instruction (a `hook` line);
4. two jump tables with empty entries, which the tracer had cut short (`tablelen`);
5. two unrolled loops entered by a computed `rts`.

After these the game booted, ran its title and its name screen, and had the original's picture for 652 frames; later scenes were black. That was where
`audit.py` took over. In one minute it listed eleven missing facts, all of them words the static check had no way to see: palette addresses in records and in scripts,
a table of 143 object kinds, four constants, a jump table cut short at its empty entries. Two more rounds gave a script address that the original only *compared* with a known one (so
the moved ROM loaded the same palette twice), and an automatic pointer table that ran on into records of another bank. Then the picture was
the original's for all 4,000 frames. The work also found code the trace
had missed: a moved ROM is a tool for reading the game, not only a test.

**Finished when** both moved ROMs run your first input script like the original in `video`, `apu` and `spc`, or every
difference has its reason written down.

**Traps**

- *The audit speaks for one input.* It sees the code that input ran. Run it again with every new input script; it plays the original only, so it needs no moved ROM.
  Give it the moved builds all the same (`--moved`): only then does it see a table that was cut. In this game 4,000 frames were clean and the same in both ROMs; at
  frame 4,400 of a longer script the padded ROM read 16 zeros at the end of a table that the build had taken for free space.
- *A padded build can move nothing.* That game's banks are full; without the false free space its padded build moved 0 bytes. Look at the number in the last line, and for `NO CODE MOVED`: free space in a bank of data moves that bank only. `make moved` then builds `shuffle=1` instead
  ([relocation.md](relocation.md#1-build-moved-roms)). On that game, whose rotated ROM had been cleaned up before, it stopped at once at a place rotate could not show: a record in data held the address of a routine less one,
  for `rts`, and was entered in the database as a plain address. That address names the last byte of the routine in front, so it is right as long as the two are neighbours.
- *A bank in one block.* Neither padding nor `shuffle` can part what the database does not divide. `shift-report.txt` names the largest block of each bank; a bank of untyped data is one, and stays where it is.
- *"OK" with thousands of raw candidates is not OK.* The report counts plain numbers that look like
  addresses. While that number is large, the verdict only says that the fields it knows are right.
- *One layout is not enough.* A fault shows only if the thing moved. `python tools/dis/shiftcheck.py coverage DIR...`
  counts the address fields that no build changed; those are untested.
- *Low bits of addresses can carry meaning* (a script that tells an address from a command by bit 0). Moving by an
  odd distance breaks it, by 16 does not. When found, it is an `align` line. Try a shift that is
  not a multiple of 16 where there is room (`pad=1`, `pad=3`).
- *Work RAM will differ*, rightly: it holds return addresses and pointers. Do not wave the whole
  channel away for it. List the cells that hold addresses (`[emulator] wram_exclude`), and at a milestone check with
  `tools/emu/wramptr.py` that each holds the *moved* address.
- *Free space that is none.* A table that ends in zeros looks like the filler behind it. The build takes no `$00` run on its look alone, and names each `$FF` run it does take: settle those with a `filler` or `unit` line.
- *Timing.* To tell it from a fault, build with `--shift rotate=256`, which leaves the low byte of every address as it is ([relocation.md](relocation.md#3-compare), "Fault or timing?"). A branch that now crosses a page takes a cycle more, and so does a 16-bit read of the last byte of a bank: its other half comes from the next bank, which may be slower
  (game B: a text moved to the end of its bank; two clock cycles, and 700 frames later a loading screen that took one turn of the game's loop more, with other random numbers from there on). A frame in which only the snapshot of the sound CPU
  differs is that, if the sequence of values it read from its ports (`spcio`) is identical. If that differs too, look.
- *Input is recorded by video frame.* If moved code makes the game miss one frame (a lag frame), every later button lands in another frame of
  the *game*, and a fight goes another way: thousands of differing frames from one harmless cycle. In game A eight jobs did this
  on one layout; given the same buttons by game frame, all eight kept the original's state to the end. The harness
  records and plays by video frame only; input by game frame (counted in the game's own main loop, so a matter for the plug-in) is the next step for it.

## Stage 4: watch the game run

```
python tools/emu/selftest.py                                             # once per machine
python tools/emu/run.py --rom baserom.sfc --inputs inputs/first.inp --shot-every 600 --trace
python tools/emu/coverage.py merge
python tools/emu/coverage.py report
python tools/emu/unexec.py --top 40
```

The emulator runs without window and sound, faster than real time, several at once, and the same input gives the same
run to the last bit. `--trace` records for every executed instruction the widths, the direct page, the data bank and the addresses it
used. That is the truth against which the static map is held: `coverage.py report` lists every place where the two disagree.

Start with a script from power-on to the first moment of control. Then longer play. Then **jobs**: a start state, a few bytes of RAM set,
an input, a number of frames, and what must have happened ([emulator.md](emulator.md#jobs)). Jobs reach the shop at the
far end of the game without playing up to it.

**Finished when** every disagreement of the report is settled (the static side is wrong nearly every time), and you know the
share of code bytes that has run.

**Traps**

- *Every job must prove that it reached what it claims.* A job made for a routine it never entered is
  identical on every ROM and proves nothing. When game A's jobs were first checked for this, more than twenty had not done
  what their name said: a chest that never opened, a second pad that was not plugged in, a spell that was not cast. So every job has a `require` list (this address was
  executed, this byte had this value), it is checked on *each* ROM, and a job that misses it has failed.
- *Bytes are not branches.* Game A once stood at 93.28 % of its code bytes (178,067 of 190,897)
  while about 8,500 conditional branches had no count of how many had gone both ways. `python tools/emu/jobcmp.py branches`
  gives the second number from the code/data log. Report both.
- *Keep apart how the code was reached:* by controller input alone, by an action started through the game's own
  mechanisms, by RAM forced to values the game may never have. The traces have separate sets; do not add them up into one number.
- *Count ROM code, RAM programs and sound CPU code separately.* One percentage over all three hides which is missing.
- *Random play walks into walls.* In game A all recorded play together ran about a quarter of the code bytes; jobs brought it over 90 %.

## Stage 5: one thing from end to end

Before spreading out, take one scene that touches input, script, graphics and sound, and one kind of data in it, and go all the way:
decode it into a file, edit it so that it gets *longer*, build with `--mod`, run it, see the change.

```
python tools/build.py --build-dir build/x-mod --mod
python tools/emu/run.py --rom build/x-mod/mygame.sfc --inputs inputs/first.inp --shot-every 300
```

Then the same edit in a moved ROM, `--mod --shift rotate` ([relocation.md](relocation.md#a-changed-game-that-moves)): it must look like the first.

**Finished when** the longer asset is in the game, what follows it has moved, and the unedited tree still builds to `MATCH`.

**Trap.** Editing bytes in place proves nothing; only a change of size tests the pointers. If this fails,
everything that is built on the same tools fails the same way later, a hundred times.

## Stage 6: names

```
python tools/show.py --modules               # how much is named
python tools/show.py --unnamed <module>      # most-called first
python tools/show.py C0:1234                 # a routine, its callers and callees
python tools/show.py C0:1234-C0:1400         # all that is there, code and data (or: C0:1234 +$1CC)
python tools/show.py 7E:0123                 # everything that reads or writes this address
python tools/show.py SRV_WAIT                # calls of a service (COP, BRK); FLAG_X: who tests or sets it
python tools/dis/relayout.py                 # cut the source into files by subsystem
```

Names, comments, record layouts and register contexts go in `db/`; the source is generated from it. Work from the leaves up: a routine is much easier to name when
what it calls has names. Good anchors: hardware registers, tables of a known shape, joypad reads, constants that are screen
sizes.

For each routine write what it does, what it takes and gives (registers, flags, widths, direct page, data bank), and what a
caller must know. **The bar:** a reader with only the routine and its header can see why the name is right.

**Read every use before you trust a name or a comment**, including your own from last week. A variable named from
one routine is a guess about all the others. `show.py <address>` lists them all, it takes a minute.

**Check with fresh eyes.** Give a sample of finished routines to somebody who gets the code *without* the names and headers and writes down what each does;
then compare. In game A the first such check found 10 wrong headers in 198. Correct, and take a new sample, until one comes back clean.

**Finished when** each routine is named or has a line saying why not; a fresh sample shows no wrong header; the
build matches and lint is clean.

**Traps**

- *Names that say where, not what* (`Menu_Helper3`). If "called from the menu" is all you know, leave the automatic name.
- *Two meanings of one address.* The low direct page is scratch space, with another meaning in each routine: name it per
  routine or family (`scope=`, `in=`), never once for the whole game.
- *Wiki names and labels in the game* are hints. The item a guide calls X may be used by the code for Y.
- *Several people at once:* one owner per module, builds in separate directories, and changes to the shared files
  (`modules.txt`, `seeds.txt`, `global/`) on their own.
- *Do not cut the source into files too early.* Boundaries follow the subsystems, and those are known when most routines have names. The cut is a table,
  and can be made again.

## Stage 7: data formats

Everything that is not code is `.incbin` until a **codec** turns it into something editable: a program of
your game that decodes the ROM range into a file and builds the same bytes back from it ([profile.md](profile.md#plug-ins)). The package has the general parts: tiles, palettes, PNG,
BRR samples, a sound CPU assembler and disassembler.

**Finished when**, for each codec: decode then encode gives the ROM's bytes; `python tools/build.py --strict-assets` uses
every range from the built files; an edited, longer file works in the game; and the format has a page.

**Traps**

- *A round trip that copies the original* when it cannot encode. It must fail instead. That is what `--strict-assets` is for.
- *Compression is not unique.* To get the same bytes you must make the same choices as the original
  packer: find its rule (longest match, earliest or latest one, lazy or not). Do not store the choices, unless nothing else works.
- *Pointers inside formats.* The check of moved ROMs cannot see an address in the middle of a packed
  or typed block; the codec has to report it (`pointer_fields`). One missed is a crash in the ROM of whoever edits a text.
- *Formats read with code you have not read.* A field whose reader is unknown is called `unknown_05`, not
  what its values look like.
- *A changed codec and somebody's edited files.* The build keeps a record of what was extracted, and refuses to overwrite an edit.

## Stage 8: prove the relocation

```
python tools/emu/jobcmp.py lint lists/all.jsonl
python tools/emu/movedcheck.py build/x --list lists/all.jsonl      # everything: once early, then to record results
make sample                                              # everyday
python tools/emu/movedcheck.py build/x --list lists/milestone.txt  # at a milestone
```

**A relocation is proved only for code that a moved ROM has run.** The static check covers what the database knows; an address that is computed, or
that looks like a number, is found by the ROM that uses it. So the list of jobs grows until the moved ROMs have run what the original has.

`jobcmp.py` plays every job on the original and on each moved ROM and compares picture, sound commands, sound memory, place and video
memory frame by frame. A difference is either a fault, to be fixed in `db/`, or it is proved harmless (timing, a stray read of the original
that shows other bytes now) and goes in the table of expected results with its reason in the documents.

**Run broadly once, early.** On a new game, as soon as a moved ROM starts and jobs can be made in bulk (one for each door, each event, each boss), run them all
once, a few hundred frames each, power-on and loading a saved game included. That run finds the gaps while they are many. The short lists below cannot
be chosen before it: they are made from its results and from the faults it found.

**Then choose the short lists by the faults they catch** ([emulator.md](emulator.md#faults-put-back)):

1. Write down every relocation fault that got past the static check, as a line that puts it back (`faults.tsv`), when it is fixed.
2. Add made-up faults of the same kinds, picked at random over the whole ROM with a fixed seed: some to choose by, about as many to measure with.
3. Build a moved ROM for each and play the jobs that read its bytes.
4. Take the cheapest jobs that catch every fault of the first two kinds, fill the rest of the time with the jobs that read the most address fields
   nobody read before, and cut each job where it stops adding.
5. Report which of the *other* faults the list catches. Those are the only ones that say how good it is.

What this showed in game A: 14 real faults and 57 made-up ones, 28 of these only to measure with. A sample of 40 jobs chosen by
features and code (159,000 frames for each ROM) caught 9 of the 14, and 12 of the 23 measuring faults that any of 1,039 jobs catches. The sample chosen by faults has 84,000
frames and catches 14 and 17, the milestone list 14 and 22. A job that read the bytes of a fault showed it in 414 of 463 runs, mostly within 30 frames: what a list *reads* is a good guide to
what it catches. Two faults, one of them real, lay where no job of the 1,033 went (the detail page of the status screen; the start of the
sound at power-on): the fault list showed the hole, and new jobs of a few minutes' work closed it. Five faults to measure with and seven to choose by are caught by no job at all; 41 % of the address fields a person or a rule had to find are never read.

**Finished when** both moved ROMs give the expected result in every job; each expected difference has its reason; and the code
that no moved ROM has run is listed by name.

**Traps**

- *A summary must fail on missing results.* A job that crashed, was never run, was run from
  an older definition or on another ROM must be an error, not a shorter table. `summary` compares with the wanted list, not with what it finds.
- *Start states cannot be carried over.* A save state holds return addresses and pointers of the ROM it was made on.
  Make it on each ROM by the same steps (`mkstate.py`).
- *A crash can look identical*, when both ROMs crash, or the screen is black in both. The `require` list catches it.
- *Many differing jobs are few faults.* `firstdiff.py` groups them by the instruction at which they leave the original's path.
- *An expected difference can hide a new one.* The expected table therefore holds the exact frames and channels, not "differs".
- *For each fault keep the smallest case that shows it*, as a job, and the line that puts it back. It costs seconds in every later run.
- *A fault nobody reads is caught by nobody.* `faults.py fields` counts the address fields a list reads. The others rest on the static check alone.
- *A wrong bank byte cannot show in a layout that moves nothing to another bank.* Say so, or make a layout that does.
- *Original bugs* appear here: reads past the end of a table, which now find another neighbour. Keep the bytes, document the bug.

## Stage 9: say what is not proved

Write two pages and keep them true:

- **Dead code**: what cannot run in this cartridge, with the evidence for each group (nothing refers to it; only dead code does; an opcode
  no script uses). Whoever ports the game can leave it out. "No run has reached it" is *not* evidence.
- **Not proved**: code that can run and no comparison has run; branches never taken; fields no layout changed; differences not
  explained; everything with a pinned address and why.

Every number stands next to the command that prints it. A number without a command is wrong after the next change.

**Finished when** a stranger can clone the repository, add the ROM, and get the same numbers.

## Everyday work and milestones

Tests that take hours are not run. The budget, and the default of this method:

| | Budget | Run | Measured in game A |
|---|---|---|---|
| after each edit of `db/` | seconds | `python tools/build.py --build-dir build/x`, `python tools/lint.py` | about 10 s |
| before each commit | a minute | `make check` | under a minute |
| every day, after a change that can touch an address | 3 minutes | `make sample` | 3 minutes: 114 jobs, 84,000 frames on each of two moved ROMs, 12 processes; 10 s when nothing changed |
| at a milestone, after a change of the tools | 15 to 20 minutes, 30 at most | the milestone list, a fresh `git clone --recursive` | 13 minutes: 286 jobs, 514,000 frames on each of two moved ROMs, 12 processes |

When a check outgrows its budget, make the list smaller, not the wait longer.

- **Use a sample every day.** Most of the time spent on a finished disassembly is emulator time. Before any fault is known, `jobcmp.py sample` picks
  the jobs that together hold every kind of action, requirement, start state and known difference, then
  fills up with those that run the most new code. Later `faults.py choose` picks them by the faults they catch (stage 8). Its output says it is a
  sample. It is not the proof.
- **Keep the milestone run short too.** A list grows by habit, and most of its jobs run code that others run already. Choose the milestone list in the same way
  with more frames, and count new code as well (`--code`). Run the whole list once, to record its results, and again only when the short one shows something new.
- **Do not play what has passed.** A change of names or documents gives the same moved ROMs. `movedcheck.py` builds them, sees that they passed with the
  same lists, results and tools, and says so (`--force` plays anyway).
- **Cut jobs, do not trim them.** Most of what a job shows, it shows at its start. The first part becomes a job of its own with its own recorded result, and
  the long one stays in the whole list.
- **Play the original once.** Its results are stored under a key made of everything they depend on, so
  only the moved ROMs are played.
- **Use the machine.** One job on one ROM is handed out at a time, the longest first, to as many processes as there are processors less two. Each needs about
  200 MB. Start full runs when nobody waits for them, and work on in another directory: a
  run stops when the harness changes under it.
- **Run independent checks at the same time:** build, lint and trace check, and the two moved builds, do not wait for each other.
- **Give each piece of work its own build directory.** Two builds in one directory spoil each other.

## What the kit does not support

- **Coprocessors**: SuperFX, DSP, S-DD1, SPC7110 and the others are refused. They change the map or have code of their own.
- **SA-1 is new.** The memory map, the names of its registers and its save RAM are there, and a project builds. `new` looks for the address
  that the program stores to `$2203`, where the second processor starts, and writes the `seed` line. When it finds none it says so in `db/seeds.txt`: look for a second start-up routine beside
  the one of the reset vector. The analysis follows which processor runs which code from the places where the SA-1 comes in ([how](database.md#addresses-in-code-and-data)):
  a program that starts it on routines through a cell needs `cpu=sa1` on that `hook` line, and `python tools/snesdis.py cpu` lists what came of it. Do this before you name RAM.
  The block registers `$2220-$2223` are taken as they are at power-on. The emulator tools record both processors
  ([how](emulator.md#a-cartridge-with-an-sa-1)).
- **ExHiROM is being tried on its first real game** (6 MB, FastROM): it builds, and is traced, audited and moved with the same tools. Expect faults, first in the rules that find pointers.
- **`--move` is not a proof.** Moving a file into a new bank changes every address in it that the database knows. Bank numbers
  that are computed or stand in data are not found. The build says `NOT PROVED`; test it in the emulator.
- **The emulator part runs on Windows only** (it loads the library of a pinned Mesen version). Building, tracing and checking do not need it.
- **The static check is blind to what nobody told it.** See stage 3.
- **Moved ROMs part only what the database divides.** `shuffle` needs no free space, but untyped data stays in one block (`labels` cuts it at every name), and data does not go to the other half of a HiROM bank.
- **Sound driver, scripts, packings, text:** every game has its own. The kit has a frame for them, not the codecs.
- **Compiled games.** Nothing here matches C.

# The emulator harness

Runs ROMs without window or sound, with scripted input, and says what they did. It loads the core of a pinned Mesen version into Python; one emulator per
process. Windows and the .NET 8 desktop runtime are needed.

```
python tools/emu/setup.py          # once: fetch the pinned emulator, checked against a hash
python tools/emu/selftest.py       # is the harness telling the truth here? (--quick: a part)
```

- [Runs](#runs)
- [Input scripts](#input-scripts)
- [Comparing two ROMs](#comparing-two-roms)
- [Work RAM of a moved ROM](#work-ram-of-a-moved-rom)
- [Audit](#audit)
- [Coverage](#coverage)
- [A cartridge with an SA-1](#a-cartridge-with-an-sa-1)
- [Jobs](#jobs)
- [Start states](#start-states)
- [The sample](#the-sample)
- [Faults put back](#faults-put-back)
- [What belongs to the game](#what-belongs-to-the-game)

## Runs

```
python tools/emu/run.py --rom ROM [--inputs S.inp] [--frames N] [--name NAME] [--trace] [--shot-every N] [--load-state F.mss] [--sram F.srm]
```

Output in `build/emu/runs/NAME/`: `frames.tsv` (one line per frame: pad, hashes of picture, sound commands, sound memory, work RAM), `inputs.inlog`
(the pad of each frame; `--inputs` takes it to repeat the run), `shots/`, `states/`, `summary.json` (with `cpu_stopped` when the processor ended in `STP`). The same
ROM and input give the same hashes on every run: RAM is zero at power-on.

## Input scripts

```
wait 300                 hold Right+B 40         press Start 3 9
mash A 200 10            repeat 5 ... end        include other.inp
shot title               save control            mark in_shop
random 6000 seed=1 profile=buttons
```

Buttons: `A B X Y L R Up Down Left Right Select Start`. `save NAME` writes a save state, `mark` a line in the summary.
`inputs.py frames S.inp` prints the length; `inputs.py compact A.inlog -o S.inp` makes a script from a recording. Keep scripts in the repository: they are part of
the proof.

## Comparing two ROMs

```
python tools/emu/compare.py --a A.sfc --b B.sfc --inputs S.inp [--frames N] [--channels ...] [--list]
```

Both get the same buttons. Exit status 0: equal. Default channels `video,apu,spc,wram_safe`.

| Channel | Compared |
|---|---|
| `video` | every pixel of every frame |
| `apu` | every write to the sound ports, value and order |
| `spc` | sound memory and DSP registers at each frame end |
| `wram`, `wram_safe` | work RAM; without the ranges of `[emulator] wram_exclude` |
| `ppu` | video memory, palette, sprites at each frame end |
| `spcio` | every value the sound CPU read from its ports, in order, whatever the frame |
| `sram` | the save RAM that both runs leave behind (on request, for a script that saves) |

The region comes from the header of the cartridge: a European game runs with 312 lines and 50 frames a second. All counts are in frames, so an input script is
good for one version of a game only.
`diverge.py --a A --b B --inputs S.inp --frame N` finds the first instruction that is not the same place in both, or else the first byte that is not the same on its way to the PPU ([relocation.md](relocation.md#3-compare)). `--sram FILE.srm` starts both with a battery file.

Each comparison writes to a folder of its own. When a second one starts while the first is running, it takes the next free name (`compare-2`) and says so; `--name` chooses one. The
same holds for `diverge.py`.

## Work RAM of a moved ROM

A moved ROM keeps moved addresses in work RAM: return addresses, pointers. Those bytes *must* differ, and nobody can know them all on the first day. So as long as the game has no list of them,
`compare.py` does not judge the work RAM of a moved ROM: the exit status comes from picture and sound, and the last line says `WORK RAM NOT CHECKED`. (B counts as moved when a `shift-map.tsv` is beside it.
Two ROMs of one layout, `--strict`, and channels you name yourself are always compared in full.) That is enough for the first runs. Then:

1. **The proof:** `wramptr.py decl`, `record` and `classify` ([relocation.md](relocation.md#4-explain-the-work-ram)) take every differing byte and say whether it is an address that moved, and to the right place.
   What is left over is a fault, or a cell that needs a `wramptr` line.
2. **The shortcut for every day:** let a comparison write the list, and name it in the profile.

   ```
   python tools/emu/compare.py --a baserom.sfc --b build/rot/NAME.sfc --inputs S.inp --learn db/wram_exclude.txt
   ```
   ```
   [emulator]
   wram_exclude = "db/wram_exclude.txt"
   ```

   From then on `wram_safe` compares everything but these pages, and a new difference is a failure. The list holds whole pages of 256 bytes that differed in this run, for whatever reason: **a fault that
   was there while it learned is in the list and will not be seen again.** So learn only from a run whose picture and sound are equal, and settle the list once with `classify`.

## Audit

```
python tools/emu/audit.py --inputs S.inp [--inputs T.inp] [--sram F.srm] [--moved build/rot] [--frames N] [--all] [--banks] [--seeds FILE]
python tools/emu/audit.py --list LIST [--ids ID,ID|@FILE] [--states DIR] ...        the jobs of a list; DIR: the start states of the original
```

Plays the original and follows every byte from the ROM through registers, work RAM, stack, block moves and DMA to the place where it is used in an address of the ROM.
Lists what the database does not know ([relocation.md](relocation.md#2-ask-the-running-game)); exit status 0 when there is nothing. About 1 minute for 4,000 frames. Its accounting is a
small C program, compiled once with the compiler that built the assembler. An input starts at power-on. A job
starts from a state, and the addresses that lie in it are of unknown origin: `80:1234 jump through it` under "no origin" can be such a one.

Not followed: values made by shifts and by the multiplier, addresses inside HDMA tables that are built in RAM by those, save RAM, and what the sound CPU does.

## Coverage

`--trace` records for each executed instruction its widths, D, DB, the addresses it used and its jump targets.

```
python tools/emu/coverage.py merge              # all traced runs into one file
python tools/emu/coverage.py show C01234        # what happened there
python tools/emu/coverage.py report             # against the code map: every disagreement
python tools/emu/unexec.py --top 40             # routines with most code not run
```

Runs are kept in two sets: *legit*, from controller input and the game's own mechanisms, and *forced*, with RAM set to values from
outside (`merged_forced.cov.tsv`).

## A cartridge with an SA-1

Two processors run 65816 code there at the same time, the main one and the SA-1. Every tool above records both:

- **Coverage** keeps them apart. `NAME.cov.tsv` is the main processor, `NAME.sa1.tsv` beside it the SA-1, each with its own widths, D, DB and jump targets; one address can be in
  both. `coverage.py cpu [ADDR-ADDR]` lists which of the two ran what, `show` prints both records, and the report has a section and a file (`cpu.tsv`) with it.
- **Addresses of the I-RAM.** The SA-1 has its 2 KB of I-RAM at `00:0000-07FF`, where the main processor has work RAM, and both have it at `00:3000-37FF`. A record gives the second
  address, so that a cell has one name. An address in the window `00:6000-7FFF` stays as it was used: which part of BW-RAM it shows is set in `$2224` and `$2225`.
- **RAM is compared whole:** `wram` and `wram_safe` are work RAM, I-RAM and BW-RAM. In lists of ranges, in `--watch`, in jobs and in the output of `wramptr.py`, work RAM is written as
  ever (`00100`, `7E0100`), the rest by its address in six digits: `003000-0037FF`, `400000-...`.
- **`diverge.py` and `firstdiff.py`** compare each processor with itself and name the one that leaves the path first. Waiting for the other is timing: a wait loop with
  another number of rounds is passed over.
- **`audit.py`** follows an address from one processor to the other through shared RAM, and through the DMA of the SA-1. An address of the ROM that is written to one of the vector registers
  (`$2203-$2208`, `$220C-$220F`) counts as used.

An interrupt of these processors begins at an address in a register. So it is recognised by the stack, four bytes lower than the instruction before it leaves it.
Not followed: the bitmap view of BW-RAM (`60:0000-6F:FFFF`, and the window with bit 7 of `$2225`), tiles made by the DMA of the SA-1, and the results of its multiplier.
A traced run holds the rows of both, and the SA-1 makes more of them: it is the faster one and seldom stops while it waits.

## Jobs

One JSON object per line:

```
{"id": "shop_open", "state": "control.mss", "frames": 900, "set": "forced",
 "inputs": "inputs/walk_in.inp", "pokes": [["7E0010", "05"]],
 "action": {"write": [["7E0012", "01"]], "when": [["7E0011", "FF", "00"]]},
 "require": [{"exec": "C1:2345", "why": "Shop_Open"}, {"ram": [["7E0010", "FF", "06"]]}]}
```

`python tools/emu/jobcmp.py lint LIST` checks a list without the emulator. Every field is described at the top of
`snesdis/emu/jobs.py`; an action needs a requirement. Requirement kinds for any game: `exec`, `not_exec`, `ram`; a plug-in adds its own. Addresses are those of the
original; on a moved ROM they go through its shift map.

```
python tools/emu/movedcheck.py build/x --list LIST            # everything: build, states, run, summary
python tools/emu/jobcmp.py run LIST OUT --states DIR --b rot=ROM --b pad=ROM
python tools/emu/jobcmp.py summary OUT --b rot --expect LIST_rot.tsv
```

- **Failed, missing, run twice, run from another definition: an error.** `summary` compares with the wanted jobs. A part is accepted only when asked for,
  and the output says `PARTIAL`.
- **The original is played once.** Its results are kept in `build/emu/base_store/` (`<NAME>_BASE_STORE` moves it) under a key of the ROM, the job, its state and input
  files, the emulator core and the harness code that makes results. `--fresh-base` plays it again and fails when anything differs.
- **`OUT/manifest.json`** holds the same facts; `run` goes on with a folder only when they are unchanged, and says what is not. Do not edit the
  package while a run is on: the workers notice and stop.
- **`--workers`** defaults to the number of processors less two. Each takes about 200 MB. One job on one ROM is handed out at a time, the longest first, so
  a long job is played on all moved ROMs at once.
- **A worker that dies** (the emulator's core can crash) is started again, up to `--respawns` times, and its job goes back to the others. A job without a result makes
  `run` and `summary` fail; the same command runs the rest. When `run` itself is killed, its workers finish the job they are on and end.
- **Work RAM** is the channel `wram_safe`: everything but the ranges of `[emulator] wram_exclude`. Without that list it is not recorded. A difference is shown ("not judged") and
  does not fail a job unless `--wram` is given to `run`, `summary` or `movedcheck.py`: jobs reach pointer cells that no script reached before, and those belong in the list first.
  `summary --wram --write-expect FILE` writes the column too, and a file that has it is compared with it every time.
- **A channel that cannot be judged.** A recorded row holds the exact number of differing frames and the first one. Where these change with every build, as the clocks of the sound
  commands do on a layout that moves code across page or word borders, a row written by hand can say `?`: this channel is not judged, or `?@N`: identical before frame N, not judged from
  there on (a random number drawn one frame later). The row `*` holds for every job of the list without a row of its own, and a file without the line `# rom` holds for any build. Each `?` is a
  thing that this layout does not prove: say why, and have another layout that judges it (`pad`).
- **Recorded rows of a sample** stand in the files of the lists it is taken from. A sample can have a file of its own instead, `SAMPLE_<name>.tsv` beside it. When few jobs differ, that is one short file: a row `*` with
  `?` for the frames and `=` for every channel, and a row for each job with a known difference.
- **Many jobs differ?** `python tools/emu/firstdiff.py OUT --states DIR --b rot=ROM` plays each of them again on both ROMs around the first differing frame and groups them by
  the instruction at which they leave the original's path, with the load that brought the other value. One group is mostly one fault: `diverge.py` for job lists.
  With `--channels video` it looks at the first other picture; commands to the sound CPU a few clocks apart often come long before it. Where the path is the same, it names the register that got
  another byte and the instruction that stored it, and begins the log earlier until that is in it.
- **Does an address still go wrong where nothing shows?** `python tools/emu/samereads.py LIST --b pad=ROM --states DIR` plays jobs on both ROMs with the trace and compares, for each
  instruction, which bytes of the ROM it reads. A read of padding or of left-out space is under `outside`; another entry than in the original is under `other`, a fault only on a layout that keeps
  the timing (`--strict`). It is slow, 40 frames a second in a process, so give it the jobs you want to know about (`--ids`), or a sample.
- `jobcmp.py cdl OUT FILE` merges the code/data logs, `jobcmp.py branches FILE` counts branches seen both ways.

## Start states

A save state belongs to the ROM it was made on. `mkstate.py --rom ROM --states DIR` makes each ROM its own by the same steps:
the input scripts named in the profile (`[emulator] boot`), whose `save NAME` lines are the states, and the recipes of the plug-in. A script that ends before one of its `save` lines, or a step that fails, is an error that names the states that are missing; the others are made, and
`DIR/made.json` lists both. An action that never begins, or is not over in time, is a failed step: the game hangs, and no state is written. `open:KIND:ARG` is for an action that
is meant to stay open (a menu that waits for an answer). `--only NAME,...` makes these states and those they are made from; `movedcheck.py` asks for the ones its jobs
begin from. One that cannot be made does not stop it: it names the state and the reason, plays all other jobs, and ends with NOT OK. A state file that is missing, empty or cut short is an error for the job that starts from it.

## The sample

```
python tools/emu/jobcmp.py sample LIST... --states DIR --out SAMPLE --jobs 50
python tools/emu/movedcheck.py build/x --sample
```

`jobcmp.py sample` takes the fewest frames in which every kind of action, requirement, start state, input profile, optional field, family of
ids and recorded kind of difference occurs once; then the jobs that add most code per frame. It needs nothing but a list that has been run, so it is
the way to a first sample. It does not say whether the sample finds a wrong pointer: for that see below. A sample is for every day. It is not the proof.

**Which moved ROMs?** Without `--layout` it is `rot=rotate` and `pad=pad=16,data=16`, as for `build.py --moved`. For a cartridge with an SA-1 it is `even=shuffle=1,keep=2` and `pad`: `rotate` moves code by odd
distances, which changes the clocks of the SA-1 and with them, after some frames, nearly every picture ([relocation.md](relocation.md), step 5). An even distance has a price: code that depends on bit 0 of an
address runs as before. `build.py --moved` still builds `rot`, whose static check does not depend on clocks.

**`movedcheck.py` does not play what has passed.** It always builds the moved ROMs. When they, their shift maps, the lists with every job and input
script, the recorded results, the package, the plug-in, the profile and the emulator core are all what they were at a run that passed, it prints
`PASSED BEFORE, NOTHING PLAYED` and ends. A change of names or documents is such a case. `--force` plays all the same. The start states of the moved ROMs are made
while the jobs that need none are already running.

## Faults put back

A list that runs much code need not notice a wrong pointer in it. Measure it with faults whose place is known:

```
python tools/emu/faults.py pick --rom build/rot --seed 1 --out made_up.tsv          # made-up faults, at random; add the real ones by hand
python tools/emu/faults.py build FAULTS build/f --rom rot=build/rot --shift rot=rotate       # a moved ROM and start states for each
python tools/emu/faults.py record LIST... --states DIR                              # once: what each job reads of the ROM, and when
python tools/emu/faults.py touch FAULTS LIST... --states DIR                        # which jobs can notice a fault at all
python tools/emu/faults.py play FAULTS LIST... --dir build/play --roms build/f --states DIR
python tools/emu/faults.py choose FAULTS LIST... --dir build/play --states DIR --rom rot=build/rot --frames 80000 --out SAMPLE --cuts CUT.jsonl
python tools/emu/faults.py table FAULTS SAMPLE LIST... --dir build/play             # fault by list
```

- **The faults** are real ones, put back one at a time (`old`: the bytes of the original; `bank`: the wrong bank; `db`: the database without a line),
  and made-up ones of the same kinds in other parts of the ROM. Every fault has a group. `known` and `choose` are for choosing the jobs; `measure` is
  not looked at when choosing, and only the share of *these* that the sample catches says how good it is.
- **Caught** means: the job does not give its recorded result on the faulty ROM, or does not do what it must, or a start state cannot be made. The job must have a
  recorded result on the ROM without the fault.
- **Only jobs that read the bytes are played.** A job that never reads or executes the bytes of a fault plays the same with and without it. `record`
  notes from the emulator's code/data log at which frame a job reads each byte first. A fault that no job reads is caught by no job: write a job for that
  place, or write down that it is not covered. (A fault of the *layout*, where many things move, has no such bytes: name the jobs with `--jobs`.)
- **`choose`** takes the cheapest set that catches all it can, then fills up to `--frames` with what reads the most address fields that no
  chosen job reads. With `--code` it counts new code as well (for the milestone list). A long job that is useful at its start only becomes a job
  of its own, `ID_cN`, in the list `--cuts`; the job it is cut from stays. Give the new list its recorded results from a run on good ROMs
  (`jobcmp.py run`, then `summary --write-expect FILE`).

## What belongs to the game

A plug-in, named in `game.toml` (`[plugins] emulator`), is an instance of a subclass of `EmuGame` (`snesdis/emu/game.py` describes each member; a new game has a
skeleton in `tools/game/emu.py`). It can tell the harness how to reach a playable state, when the game is ready, how to start an action in
it, what "reached" means, and which byte is the map number. Without one everything on this page works, except such actions; the generic one is
RAM writes at the moment RAM holds given values.

Its members get the RAM at a frame end as `w`: `w[0x0100]` is a byte of work RAM. On an SA-1 cartridge the I-RAM and the BW-RAM stand behind the work RAM in the same
bytes, and are `w.iram` and `w.bwram`. `ram.get(w, 0x003030, 2)` reads a number by its address, whatever RAM that is, and `ram.put(m, 0x402F58, data)` writes
(`from snesdis.emu import ram`).

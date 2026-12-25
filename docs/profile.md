# The game profile

`game.toml` holds what the tools must be told about the game. Every command of the toolkit works for any cartridge the address map below covers. The directory of `game.toml` is
the game root: `db/`, `src/`, `assets/`, `build/` and the ROM are there. The tools look for it beside
`toolkit/` and `tools/`; the environment variable `GAME_PROFILE` (a file, or a directory with a
`game.toml`) names another one, so one checkout of the tools can work on several games.

The tools need Python 3.11 or newer (`tomllib`).

| section | key | meaning |
|---|---|---|
| `[rom]` | `name` | short name (letters, digits, `_`): the outputs are `<name>.sfc`, `.map`, `.labels` and `src/<name>.cfg` |
| | `title` | full title (default: the name) |
| | `file` | the ROM image, relative to the game root (default `baserom.sfc`) |
| | `sha1`, `size` | the image must have this size, and a build must give this SHA-1 |
| | `map` | `hirom`, `lorom`, `exhirom` or `sa1` |
| | `canonical` | first canonical bank: `0xC0` (or `0x40`) for `hirom`, `0x80` (or `0x00`) for `lorom` |
| | `header_check` | `false` accepts a header whose map mode is wrong (default `true`) |
| `[names]` | `env` | prefix of the environment variables below (default: the name in capitals) |
| | `data_module` | the module that holds data only (default `data`) |
| `[run]` | `mirrors` | first banks of other views in which code may run (`0x00`, `0x80`), tried in this order |
| `[sram]` | `size`, `bank` | save RAM in bytes, and its first bank when it is not `$30` (`$70` for `lorom`, `$40` for `sa1`) |
| `[trace]` | `trap` | opcodes that only stop the game (`["BRK", "STP"]`; also `COP`, `WDM`): one byte, and the trace ends there. Without it (the default) they are instructions like any other, and code that reaches one is suspect. A game that calls its handler with `COP` or `BRK` needs `cop` or `brk` lines in `db/seeds.txt` ([database.md](database.md#seeds)) |
| | `max_drop` | percentage of the recorded code that a new trace may lose before `trace.py` stops (default 1) |
| `[pointers]` | `ffff_is_end` | a `$FFFF` word in a pointer table is an end marker, not a pointer (default `false`) |
| | `bank_without_base` | tables may hold a bank byte without the bits of the first canonical bank, which the code adds (default `false`) |
| | `number_cells` | cells of work RAM (`[0x00, 0x20]`) in which some routines take an address and others two numbers, such as a place on the screen: `lda #$0080 : sta $00 : lda #$0040 : sta $02`. A constant stored there counts as an address only in a routine that itself uses the cell as `[$00]`; for a routine that hands an address on write `ptrarg` or `ptrimm`. Look at the constants `reloc.py` finds: many of them just behind the start of a bank are a sign |
| `[output]` | `expand` | size of a larger output ROM for `build.py --move` when `--expand` is not given |
| | `numbers` | data that no codec describes is written as numbers when a piece of it (up to the next label or pointer) has at most so many bytes, in every file (default 0: only tables beside code, up to 16 bytes untyped and 256 typed; the rest is an `.incbin` of the ROM). Leave it out when the generated source is kept in git |
| | `codec_steps` | how many `!build` steps of the manifests run at the same time (default 1: one after the other, in the order of the manifests). More only when no step reads what another one writes into the build directory |
| `[plugins]` | `codecs`, `overlays`, `emulator` | Python files of the game, relative to the game root (see below) |
| `[emulator]` | `boot` | steps of `mkstate.py` that lead from power-on to a playable state; `mkstate.py --states` saves it as `boot.mss` (a game with an `emulator` plug-in names its states there instead) |
| | `wram_exclude` | file of RAM ranges that hold addresses of the code and so differ between two layouts; `run.py` leaves them out of the RAM hash |
| | `sample` | the job list, or choice of jobs, that `movedcheck.py` runs by default |

Environment variables, with the prefix of the profile (`MYGAME_DB` for `env = "MYGAME"`): `_DB` another
database, `_ROMREAD` another record of ROM reads, `_COV_MERGED_DIR` another place for merged coverage,
`_MAX_OBJECTS` files per link, and `_ASSETS`, `_MOD`, which the build sets for the codec steps.

## Addresses

`snesdis/mapping.py` is the only place that turns a CPU address into a file offset or back. The
database writes every ROM address in its canonical bank:

| map | ROM the CPU sees | canonical |
|---|---|---|
| `hirom` | `$40-$7D`, `$C0-$FF` whole banks; `$00-$3F`, `$80-$BF` at `8000-FFFF` | `$C0` + offset / 64 KB |
| `lorom` | `$00-$7D`, `$80-$FF` at `8000-FFFF` | `$80` + offset / 32 KB, addresses `8000-FFFF` |
| `exhirom` | `$C0-$FF` and `$80-$BF:8000` the first 4 MB, `$40-$7D` and `$00-$3F:8000` the rest | `$C0` + n, and `$40` + n from 4 MB on |
| `sa1` | `$C0-$FF` whole banks; `$00-$3F`, `$80-$BF` at `8000-FFFF` in pieces of 32 KB | `$C0` + offset / 64 KB |

* A ROM whose size is not a power of two repeats its last part, as the cartridge does: with 3 MB,
  banks `$F0-$FF` show the third megabyte again.
* Save RAM: `hirom` and `exhirom` `$20-$3F`, `$A0-$BF` at `6000-7FFF`; `lorom` `$70-$7D`, `$F0-$FF` at
  `0000-7FFF`; `sa1` `$40-$4F` whole banks (its window at `6000-7FFF` is set by the program and has no fixed place).
* With `sa1` the two views of a byte differ in the lower 16 bits too: `$01:8000` is `$C0:8000`, and `$00:8000` is `$C0:0000`. The map is the one of
  power-on; a game that writes `$2220-$2223` to swap blocks is not described.
* The lower halves of LoROM banks `$40-$6F` and `$C0-$EF` differ between boards and are taken as not ROM.
* Refused, with a message that says why: an image with a 512-byte copier header, a cartridge with a
  coprocessor other than SA-1 (DSP, SuperFX, S-DD1, SPC7110, ...), a header that names another map than the
  profile, and a size that is not a whole number of 32 KB.

`python -m unittest discover -s snesdis/tests -t .` tests the conversion at the
boundaries of every map with made-up ROMs.

## Plug-ins

All are optional. Without `codecs`, every data range comes from the database or the ROM; without
`overlays`, a database may hold no `overlay` line; without `emulator`, the harness can still run and
compare ROMs, trace them, and play jobs made of RAM writes and inputs
([emulator.md](emulator.md#what-belongs-to-the-game)).

**`codecs`**: a module with `CODECS`, an instance of a subclass of `snesdis.codec.registry.Codecs`
(`snesdis/codec/registry.py`):

| member | meaning |
|---|---|
| `names` | the codecs; each has a directory in the asset tree and a manifest `db/assets/<codec>.txt` |
| `sources` | files and directories whose change can alter what a codec extracts, shared code included: the stamp of the extraction record covers them |
| `whole` | codecs whose ranges are one object each |
| `labels_command` | the command that rewrites `db/assets/labels/` |
| `extract_command(codec)` | command line that extracts it into the asset tree |
| `padding(codec)` | byte that may follow a shorter built file in a modified build, or `None`. It fills the range up, so nothing behind it moves, unless another range of the bank grew and needs the room |
| `renames()` | renamed text labels, per codec |
| `pointer_fields(rom)` | `(address, target, evidence)` of the 16-bit words in codec ranges that the codec writes from labels. The target is an address or `(start of a codec range, offset in it)`; with the length of the range as offset it means the end of that range, and not what stands behind it (`end` in [`ptrfield`](database.md#addresses-in-code-and-data)). A fourth item for other forms: `"ptr24"`, `"ptr24 lin=86"`, `"ptr24 base=D9 flags=$800000"` ([packed pointers](database.md#addresses-in-code-and-data)) |
| `edited_fields(codec, address, data, tree)` | for `--mod`: all pointers in the new bytes of the edited range at this address, or `None`. `(offset, target)` or `(offset, target, form)`, the form as above. The target is an address of the original ROM, or `(start of a codec range, offset in its new bytes)`. The bytes hold what they would if each range still began at its old address |
| `label_files(database)`, `text_labels(codec, rom, tree)` | labels the codec provides |

**`overlays`**: a module with `PACKINGS = {"lz": packing}`. The name is the second word of an `overlay`
line. A packing has `unpack(data, offset) -> (bytes, packed length)`, `pack(bytes) -> bytes` and `fill`,
the byte after a packed program shorter than its slot. The program is linked at its RAM address, packed
and put into its slot, and the link is repeated until it is stable. The slot is a line of a manifest in
`db/assets/` (its `!build` line may be missing) and the program has its own files in `db/modules.txt`
with `image=NAME`. With `--mod` the slot is as long as the file the codec made for it, or as the packed program when that is longer.

A packing whose blocks an asset tree can change also has `contents(bytes) -> bytes`: `pack()` is given the linked program, and this says what
it packs in its place, the block of the tree with the addresses of this link, which the linked one tells. Without a change it returns
the same bytes. The check of a build that moves compares the packed bytes with it and names the program: the addresses in
bytes of its own are the packing's word.

**`emulator`**: a module with `GAME`, an instance of a subclass of `snesdis.emu.game.EmuGame`
(`snesdis/emu/game.py`, which describes every member): how to reach a playable state, the named start
states, extra job actions, job fields and requirement kinds, input profiles that read the game's RAM,
and which number says where the player is. `sources` names further files whose change can alter a
result: the stored results of the original ROM are keyed by them.

## A new game

`python -m snesdis new ROM DIR` writes all of it (the [playbook](playbook.md#stage-1-a-build-that-matches-on-day-one)). By hand, a directory with the
ROM, a `game.toml`, `db/modules.txt` (one line per bank is enough) and `db/seeds.txt` (the handlers of the
interrupt vectors) is a start. The package can work on it from anywhere:

```
export GAME_PROFILE=/path/to/game
python -m snesdis trace --set-run
python -m snesdis reloc
python -m snesdis build --build-dir build/first      # must print MATCH
```

`snesdis/tests/toyrom.py` holds a complete small example, with LoROM banks, save RAM, a RAM hook and traps.

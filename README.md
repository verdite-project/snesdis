# snesdis

Tools and a method to turn an SNES ROM into a source tree that builds back into the same ROM, byte for byte, and that can be changed: named,
with code and data that can move, checked in an emulator.

**Read [docs/playbook.md](docs/playbook.md) first.** It goes from the ROM to the finished disassembly, stage by stage.

```
git clone https://github.com/verdite-project/snesdis
cd snesdis
python -m snesdis new "path/to/game.sfc" ../my-game --name mygame     # a new game: must end with MATCH
cd ../my-game
python tools/dis/trace.py --set-run      # find the code
python tools/dis/reloc.py                # find the addresses
make build                               # still MATCH
```

Needs Python 3.11 or newer and a C compiler (gcc or clang; the assembler, cc65, is fetched and built once). The emulator part
needs Windows and the .NET 8 desktop runtime.

You need your own copy of the game. This repository holds no game, and what it makes keeps the game out of yours.

| Read | For |
|---|---|
| [docs/playbook.md](docs/playbook.md) | the method, and what is not supported |
| [docs/profile.md](docs/profile.md) | `game.toml`, address maps, plug-ins of a game |
| [docs/database.md](docs/database.md) | the files in `db/`: seeds, labels, comments, RAM, records, types |
| [docs/relocation.md](docs/relocation.md) | moved ROMs: what the check proves and how to find a fault |
| [docs/emulator.md](docs/emulator.md) | runs, comparisons, coverage, jobs, the sample, faults put back |

`python -m snesdis` lists all commands, `python -m snesdis COMMAND -h` explains one.

## The link in a game

A game has this repository as the git submodule `toolkit/`, pinned to one commit, and thin files in `tools/` that call it. `new` sets that up.
The assembler and the emulator are put in the game's own `tools/ext/`; nothing but Python's caches is written into `toolkit/`.

```
git clone --recursive <game>             # or, in a clone or a new worktree where toolkit/ is empty: git submodule update --init
git submodule update                     # after a pull that moved the pin
python tools/kit.py verify               # toolkit/ is the pinned commit, unmodified (part of `make check`)
python tools/kit.py sync                 # pin the newest commit of main here; or: sync COMMIT, sync ../snesdis
```

- GitHub's "Download ZIP" of a game leaves `toolkit/` out. Such a folder does not build; clone it.
- A workflow of GitHub Actions needs `submodules: true` for `actions/checkout`.
- `git worktree remove` wants `--force` for a worktree with a submodule.
- The game's own scripts use `from snesdis import ...` with `tools/` on `sys.path`: `tools/snesdis.py` finds the package.

`sync` stages the new pin and the thin files and commits nothing.

**A game that still holds a copy** in `tools/snesdis/` is linked with one command, from a checkout of this repository at the commit to be pinned:

```
python -m snesdis kit link ../my-game
```

It removes the copy, changes the paths in the game's files, stages everything, and lists the lines that need a person.

**To try a change of the toolkit in a game**, work in a checkout of this repository, not in `toolkit/`, and name it in the environment:

```
SNESDIS_TOOLKIT=/path/to/snesdis make build          # PowerShell: $env:SNESDIS_TOOLKIT = "C:\path\to\snesdis"
```

Every command and script of the game then takes the package from there, uncommitted changes included. `kit.py verify` fails as long as it is set.

Make changes here as a pull request against `main`. A change must pass the tests here and, in at least one game, `make check` and the hashes of the moved ROMs.

## Tests

```
python -m unittest discover -s snesdis/tests -t .
```

They use small made-up ROMs and need no game; those that assemble need `python -m snesdis setup` once.

MIT licence, see [LICENSE](LICENSE). cc65 and Mesen are fetched from their own projects and have their own licences.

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
| [docs/export.md](docs/export.md) | the code map as input for the recompiler SNESRecomp |

`python -m snesdis` lists all commands, `python -m snesdis COMMAND -h` explains one.

## The copy in a game

A game holds a copy of `snesdis/` in `tools/snesdis/`, and thin files in `tools/` that call it, so that it builds in ten years
from its own repository. `tools/snesdis.version` says which commit of this toolkit it is, with a hash of every file.

```
python tools/kit.py verify               # the copy is unmodified (part of `make check`)
python tools/kit.py sync ../snesdis     # take the toolkit's current commit
```

Make changes here, not in the copy, as a pull request against `main`. A change must pass the tests here and, in at least one game, `make check` and the hashes of the moved ROMs.

## Tests

```
python -m unittest discover -s snesdis/tests -t .
```

They use small made-up ROMs and need no game; those that assemble need `python -m snesdis setup` once.

MIT licence, see [LICENSE](LICENSE). cc65 and Mesen are fetched from their own projects and have their own licences.

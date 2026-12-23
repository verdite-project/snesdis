# @TITLE@: disassembly

A disassembly that builds back into the original ROM, byte for byte. The ROM is not here and is not
derivable from what is: you need your own copy of `@TITLE@`, SHA-1
`@SHA1@`, as `@ROM@` in this directory.

The tools are the submodule `toolkit/`: clone with `git clone --recursive`, or run `git submodule update --init` in a clone or
worktree that has it empty. GitHub's "Download ZIP" leaves it out, so that archive does not build.

```
python tools/setup.py                          # once: the pinned assembler and linker
python tools/build.py --build-dir build/x      # must print MATCH
make check                                     # everything that has to stay true, once the code map is traced
```

Needs Python 3.11 or newer and a C compiler (gcc, clang) for `setup.py`.

| Place | Holds |
|---|---|
| `game.toml` | what the tools are told about this cartridge |
| `db/` | everything known about the game, as text: module map, seeds, names, comments, types |
| `build/` | generated source and ROMs; never committed |
| `toolkit/` | the toolkit [snesdis](https://github.com/verdite-project/snesdis), a submodule at a fixed commit; not edited here (`python tools/kit.py verify`) |
| `tools/` | thin commands that call it, and what is made for this game alone |

The source is generated from the ROM and `db/`: change `db/`, not the output.

## Where it stands

Fill this in, and keep it true: code bytes traced, routines named, what no run has executed, what the
moved ROMs did. Every number with the command that prints it.

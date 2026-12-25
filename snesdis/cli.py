"""cli.py -- the commands of the package, and the thin files that call them from a game's tools/.

A command is a module with `main(argv)`. A game repository has a small file for each one that starts
with `tools/` below (`kit sync` writes them), so `python tools/build.py` and `python -m snesdis build`
are the same.
"""
import argparse
import errno
import importlib
import os
import sys

PACKAGE = os.path.dirname(os.path.abspath(__file__))
PARENT = os.path.dirname(PACKAGE)


def game():
    """Root of the game these tools work for, None in a checkout of the toolkit alone. The package is in <root>/toolkit/, or
    anywhere when the game's tools/snesdis.py was told so; that file names the root."""
    for d in (os.environ.get("SNESDIS_GAME"), os.path.dirname(PARENT)):
        if d and os.path.isfile(os.path.join(d, "game.toml")):
            return os.path.abspath(d)
    return None


# command -> (module, thin file under tools/, what it does)
COMMANDS = {
    "new": ("kit.new", None, "start a game: read the ROM's header, write the profile, the first db/ and a Makefile"),
    "kit": ("kit.link", "kit.py", "the toolkit as a submodule of a game: verify, sync, link"),
    "setup": ("toolchain", "setup.py", "fetch and build the pinned assembler and linker"),
    "trace": ("trace.run", "dis/trace.py", "find the code from the seeds, with register widths"),
    "dispatch": ("trace.dispatch", "dis/dispatch.py", "jumps with unknown targets, lines for them, and how much code is not traced"),
    "discover": ("trace.discover", "dis/discover.py", "propose seeds for code that nothing known reaches"),
    "reloc": ("model.reloc", "dis/reloc.py", "direct page, data bank and pointer operands for a source that can move"),
    "cpu": ("model.cpu", None, "SA-1 cartridges: which processor runs which code"),
    "build": ("build.build", "build.py", "generate the source, assemble, link, compare; --shift, --mod, --move"),
    "modbuild": ("build.modbuild", "modbuild.py", "room for growth of every memory area"),
    "assettree": ("build.assettree", "assettree.py", "edited assets against a new extraction"),
    "shiftcheck": ("build.shiftcheck", "dis/shiftcheck.py", "self-test and field coverage of the check of moved ROMs"),
    "unreadfill": ("build.unreadfill", "dis/unreadfill.py", "the fill runs a padded ROM may use"),
    "lint": ("lint", "lint.py", "problems in the database"),
    "unrefcheck": ("unrefcheck", "unrefcheck.py", "labels nothing refers to: gaps in the relocation, or dead"),
    "show": ("show", "show.py", "a routine, its callers, the uses of an address"),
    "relayout": ("source.relayout", "dis/relayout.py", "cut the source into other files and modules"),
    "relayout_text": ("source.relayout_text", "dis/relayout_text.py", "old module names in the documents after that"),
    "relayout_verify": ("source.relayout_verify", "dis/relayout_verify.py", "nothing was lost by that"),
    "layoutdoc": ("source.layoutdoc", "dis/layoutdoc.py", "docs/layout.md"),
    "spc700 asm": ("spc700.asm", "spc700/asm.py", "assembler for the sound CPU"),
    "spc700 disasm": ("spc700.disasm", "spc700/disasm.py", "listing of a sound CPU program"),
    "spc700 gensrc": ("spc700.gensrc", "spc700/gensrc.py", "source of a sound CPU program from a map file"),
    "spc700 selftest": ("spc700.selftest", "spc700/selftest.py", "every sound CPU instruction there and back"),
    "emu setup": ("emu.setup", "emu/setup.py", "fetch the pinned emulator"),
    "emu selftest": ("emu.selftest", "emu/selftest.py", "is the harness telling the truth on this machine?"),
    "emu run": ("emu.run", "emu/run.py", "one run with scripted input: pictures, states, trace"),
    "emu inputs": ("emu.inputs", "emu/inputs.py", "input scripts: compact, frames"),
    "emu compare": ("emu.compare", "emu/compare.py", "two ROMs with the same input, frame by frame"),
    "emu diverge": ("emu.diverge", "emu/diverge.py", "the first instruction at which a moved ROM leaves the original's path"),
    "emu firstdiff": ("emu.firstdiff", "emu/firstdiff.py", "the first instruction at which each differing job leaves the original's path, in groups"),
    "emu audit": ("emu.audit", "emu/audit.py", "play the original: code and pointers it uses that the database does not know"),
    "emu mkstate": ("emu.mkstate", "emu/mkstate.py", "start states, by the same steps on any ROM"),
    "emu jobcmp": ("emu.jobcmp", "emu/jobcmp.py", "job lists on the original and on moved ROMs"),
    "emu movedcheck": ("emu.movedcheck", "emu/movedcheck.py", "build the moved ROMs, play the sample, say yes or no"),
    "emu samereads": ("emu.samereads", "emu/samereads.py", "whether each instruction reads the same bytes in a moved ROM"),
    "emu faults": ("emu.faults", "emu/faults.py", "put relocation bugs back and see which jobs notice"),
    "emu batch": ("emu.batch", "emu/batch.py", "traced jobs, for coverage"),
    "emu coverage": ("emu.coverage", "emu/coverage.py", "merge and read coverage files"),
    "emu dbreport": ("emu.dbreport", "emu/dbreport.py", "coverage against the code map"),
    "emu unexec": ("emu.unexec", "emu/unexec.py", "routines no run reached"),
    "emu probe": ("emu.probe", "emu/probe.py", "one job, watched"),
    "emu mkpatch": ("emu.mkpatch", "emu/mkpatch.py", "a copy of a ROM with some bytes changed"),
    "emu wramptr": ("emu.wramptr", "emu/wramptr.py", "RAM that holds addresses of the code"),
}

WRAPPER = '''"""Thin command: %s.

The same as `python -m snesdis %s` (the code: toolkit/snesdis/%s)."""
import os
import sys

TOOLS = %s
if os.path.abspath(sys.path[0]) != TOOLS:
    sys.path[0] = TOOLS
from snesdis import cli           # noqa: E402

if __name__ == "__main__":
    sys.exit(cli.run("%s", sys.argv[1:]))
'''


# tools/snesdis.py of a game: with a __path__ this file is the package, for the thin commands and for the game's own scripts
LINK = '''"""The package `snesdis` for everything in tools/: it lies in toolkit/, a git submodule with
https://github.com/verdite-project/snesdis at a fixed commit.

`python tools/snesdis.py` lists its commands. For work on the toolkit itself, SNESDIS_TOOLKIT=<folder of
a checkout> takes the package from there instead."""
import os
import sys

GAME = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TOOLKIT = os.path.abspath(os.environ.get("SNESDIS_TOOLKIT") or os.path.join(GAME, "toolkit"))
if not os.path.isfile(os.path.join(TOOLKIT, "snesdis", "cli.py")):
    if os.environ.get("SNESDIS_TOOLKIT"):
        raise SystemExit("SNESDIS_TOOLKIT: no checkout of the toolkit in %s" % TOOLKIT)
    if not os.path.exists(os.path.join(GAME, ".git")):
        raise SystemExit("toolkit/ is empty: a downloaded ZIP does not hold it. Use: git clone --recursive")
    raise SystemExit("toolkit/ is empty. Run: git submodule update --init")
os.environ["SNESDIS_GAME"] = GAME
__path__ = [os.path.join(TOOLKIT, "snesdis")]

if __name__ == "__main__":
    from snesdis import cli
    sys.exit(cli.main(sys.argv[1:]))
'''


def wrapper(name):
    """The text of the thin file of a command."""
    module, path, what = COMMANDS[name]
    here = "os.path.dirname(os.path.abspath(__file__))"
    for _ in range(path.count("/")):
        here = "os.path.dirname(%s)" % here
    return WRAPPER % (what, name, module.replace(".", "/") + ".py", here, name)


def wrappers():
    """{path under tools/: text}"""
    return {"snesdis.py": LINK, **{path: wrapper(name) for name, (_, path, _w) in COMMANDS.items() if path}}


def command(name, *args):
    """Command line that runs a command of this package in a process of its own."""
    return [sys.executable, PACKAGE] + name.split() + list(args)


def parser(doc):
    """Command line of a tool: its own text as the help, and nothing it does not know is accepted."""
    return argparse.ArgumentParser(description=doc, formatter_class=argparse.RawDescriptionHelpFormatter, allow_abbrev=False)


def run(name, argv):
    module = importlib.import_module("snesdis." + COMMANDS[name][0])
    try:
        status = module.main(argv)
        sys.stdout.flush()
        return status
    except OSError as e:                        # `... | head`: a broken pipe, in Windows also "Invalid argument" without a file name
        if not isinstance(e, BrokenPipeError) and (e.errno != errno.EINVAL or e.filename is not None):
            raise
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())      # Python shall not try again at its end
        return 0


def usage():
    return "usage: python -m snesdis COMMAND [...]\n\n" + "".join(
        "  %-17s %s\n" % (n, what) for n, (_, _p, what) in COMMANDS.items())


def main(argv):
    for n in (2, 1):
        name = " ".join(argv[:n])
        if len(argv) >= n and name in COMMANDS:
            sys.argv[:] = ["snesdis " + name] + argv[n:]
            return run(name, argv[n:])
    print(usage(), end="")
    return 0 if argv[:1] in ([], ["-h"], ["--help"]) else 2

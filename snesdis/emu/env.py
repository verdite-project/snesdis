"""env.py -- the game profile for the emulator tools (docs/profile.md).

    from snesdis.emu.env import P, M, ROOT, ROM

P = the profile, M = the cartridge mapping (addresses <-> file offsets), ROOT = the game's
directory, where build/emu/ is, ROM = the path of its ROM.
"""
import os

from snesdis import profile
from snesdis.mapping import M           # noqa: F401

P = profile.current()
ROOT = P.root
ROM = P.rom_path

_held = []                              # open lock files: a claim lasts as long as the process


def claim(path):
    """A name for output that no other running process uses: `path`, or path-2, path-3, ... while others hold
    those. The system drops the lock when the process ends, however it ends."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    for n in range(1, 100):
        name = path if n == 1 else "%s-%d" % (path, n)
        f = open(name + ".lock", "a+b")
        try:
            f.seek(0)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            f.close()
            continue
        _held.append(f)
        return name
    raise SystemExit("%s: 99 runs use this name" % path)

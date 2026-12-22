"""env.py -- the game profile for the emulator tools (docs/profile.md).

    from snesdis.emu.env import P, M, ROOT, ROM

P = the profile, M = the cartridge mapping (addresses <-> file offsets), ROOT = the game's
directory, where build/emu/ is, ROM = the path of its ROM.
"""
from snesdis import profile
from snesdis.mapping import M           # noqa: F401

P = profile.current()
ROOT = P.root
ROM = P.rom_path

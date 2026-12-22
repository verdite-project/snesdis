"""What the emulator tools need to know about this game (docs/emulator.md of the toolkit).

Nothing here is needed for runs, comparisons, traces, coverage and jobs made of RAM writes and input.
Name this file in game.toml when the first member below is filled in:

    [plugins]
    emulator = "tools/game/emu.py"
"""
from snesdis.emu.game import EmuGame


class Game(EmuGame):
    # ((input script from power-on, (names of the states it saves with `save NAME`)), ...)
    boot = ()

    # def room(self, w):
    #     """The number of the map or level: w is the 128 KB of work RAM."""
    #     return w[0x0000]

    # def ready(self, w):
    #     """True when an action can start: the player has control and nothing is loading."""

    # def compile_action(self, action): ...    a job's "action", checked
    # def start(self, m, compiled): ...        make the game do it


GAME = Game()

"""explore.py -- seeded pseudo-random play for `random N seed=S profile=P` script lines and jobs.

make(profile, seed, frames, options) returns a factory; the factory is called with the run
context (ctx.m = emulator, ctx.frame) and returns a generator yielding one pad bitmask per
frame. `buttons` knows nothing about any game; the others are the game's (emu/game.py `profiles`).
"""
import random

from snesdis.emu.inputs import BIT, DIRS8, _hold, _press, parse_buttons
from snesdis.emu.game import GAME

def profile_buttons(rng, ctx, opt):
    """Directions held, buttons pressed, pauses: no knowledge of the game. opt["start"]: the share of
    presses that are Start or Select (default 0.08)."""
    rare = float(opt.get("start", 0.08))
    while True:
        r = rng.random()
        if r < 0.45:
            yield from _hold(parse_buttons(rng.choice(DIRS8)), rng.randint(6, 60))
        elif r < 0.60:                    # a direction with a button
            d = parse_buttons(rng.choice(DIRS8))
            yield from _hold(d, rng.randint(2, 12))
            yield from _press(d | BIT[rng.choice("ABXY")], rng.randint(2, 20), rng.randint(4, 20))
        elif r < 0.90:
            for _ in range(rng.randint(1, 5)):
                b = rng.choice(["Start", "Select"]) if rng.random() < rare else rng.choice(["A", "B", "A", "B", "X", "Y", "L", "R"])
                yield from _press(BIT[b], 3, rng.randint(6, 25))
        else:
            yield from _hold(0, rng.randint(5, 50))


PROFILES = {"buttons": profile_buttons, **GAME.profiles}
REACTIVE = tuple(GAME.reactive)    # profiles that read emulated RAM (compare.py replays these from a log)
DEFAULT = GAME.default_profile


def make(profile, seed, frames, options):
    fn = PROFILES[profile]

    def factory(ctx):
        return fn(random.Random(seed), ctx, options)
    return factory

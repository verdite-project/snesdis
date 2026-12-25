"""game.py -- the game as the emulator tools see it.

The generic tools run a ROM, feed it input, write its RAM and compare what two ROMs do. What a
game adds to that (how it is made to open a door, when it is ready for that, which map it shows)
is in a module the profile names ([plugins] emulator in game.toml) with

    GAME = an instance of a subclass of EmuGame

Every member below has a default, so a game without such a module still has: runs with scripted,
recorded or seeded input, comparisons on every channel, coverage, traces, and jobs made of RAM
writes and input with the requirements `exec`, `not_exec` and `ram`.

`w` is always the 128 KB of work RAM as bytes, at a frame end; `m` the emulator (mesen.Mesen). On an SA-1 cartridge the
I-RAM and the BW-RAM follow in `w`, and are `w.iram` and `w.bwram`. In snesdis/emu/ram.py are get(w, address, bytes), a number
from any RAM, and put(m, address, data), which writes there.
"""
from snesdis.emu.env import P


class Requirement:
    """One kind of requirement a job may name (jobs.Require)."""

    def prepare(self, value, rom, image):
        """What the checks below need, as a dict. rom: the bytes of the ROM that runs; image(address
        of the original) -> file offset in that ROM. A bad value raises ValueError."""
        return {"value": value}

    def frame(self, it, w):
        """True when the requirement is met at this frame end (frames after the action fired)."""
        return False

    def finish(self, it, cdl):
        """After the run, with the emulator's code/data log: True / False, or None to keep what
        frame() found."""
        return None


class EmuGame:
    sources = ()                # files (relative to the game root) that decide what a job does or records;
    #                             a change to one makes stored results unusable. The plug-in itself counts anyway
    profiles = {}               # name -> generator function(rng, ctx, options) of pad masks (explore.py)
    reactive = ()               # profiles that read emulated RAM
    default_profile = "buttons"     # of `random` lines and of jobs that name none
    requirements = {}           # kind -> Requirement
    job_fields = ()             # fields of a job that job_frame() handles
    boot = ()                   # ((input script, (state names,)), ...): run from power-on, each `save NAME`
    #                             of the script named here is a start state (default: [emulator] boot, all of them)
    recipes = ()                # ((state, made from, (steps,)), ...) for mkstate.py
    confirm = ()                # buttons pressed in turn while mkstate.py waits for an action to end
    wild_from = 0xFFC0          # a run whose program counter is in bank 0 from here on has crashed
    selftest = {}               # facts for selftest.py (see its docstring)

    def use_rom(self, rom_path, shift_map):
        """Called before a ROM runs. shift_map: wramptr.ShiftMap of a moved ROM, or None."""

    def room(self, w):
        """Number of the place the game shows (map, level): the `map` channel. 0 when unknown."""
        return 0

    def ready(self, w):
        """True when an action can start."""
        return True

    def settled(self, w):
        """True when nothing an action started is still going on (mkstate.py)."""
        return self.ready(w)

    def compile_action(self, action):
        """A job's "action" in the form start() takes; ValueError when it is none of this game's."""
        raise ValueError("unknown action %r" % (action,))

    def start(self, m, compiled):
        """Make the game run the action (ready() was true at this frame end)."""

    def step_action(self, kind, arg):
        """The action a step `kind:arg` of mkstate.py stands for, or None."""
        return None

    def new_run(self, job):
        """Data of one run, passed to the calls below."""
        return {}

    def watch(self, st, w, f):
        """Every frame end f, before anything is written."""

    def job_frame(self, m, st, job, w, rel):
        """Every frame from the action on (rel frames after it): the writes of job_fields."""

    def result(self, st, w):
        """Fields to add to the job's result."""
        return {}

    def lint_job(self, job):
        """What is wrong with a job, as texts."""
        return []

    def describe_rom(self):
        """A line about what use_rom() found, or ''."""
        return ""


def _load():
    mod = P.plugin("emulator")
    return EmuGame() if mod is None else mod.GAME


GAME = _load()

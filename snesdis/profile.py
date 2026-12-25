"""The game profile: everything the tools must be told about the game (docs/profile.md).

`game.toml` lies at the top of the game's repository; that directory is the game root, where db/,
src/, assets/, build/ and the ROM are. The tools find the profile in the environment variable
GAME_PROFILE, else at the root of the game they belong to (cli.game()), else above the current directory.

    from snesdis import profile as gameprofile
    P = gameprofile.current()        # loads the profile and sets up mapping.M on the first call
    P.root, P.name, P.sha1, P.env("DB"), P.output("sfc"), P.read_rom()
"""
import importlib.machinery
import importlib.util
import os
import re
import sys

if sys.version_info < (3, 11):
    raise SystemExit("these tools need Python 3.11 or newer (this is %d.%d)" % sys.version_info[:2])

import tomllib

from snesdis import cli, hardware, mapping
from snesdis.mapping import M, MapError

FILE = "game.toml"

# section -> {key: (type, default)}; a default of ... = required
KEYS = {
    "rom": {"name": (str, ...), "title": (str, ""), "file": (str, "baserom.sfc"), "sha1": (str, ...),
            "size": (int, ...), "map": (str, ...), "canonical": (int, None), "header_check": (bool, True)},
    "names": {"env": (str, None), "data_module": (str, "data")},
    "run": {"mirrors": (list, [])},
    "sram": {"size": (int, 0), "bank": (int, None)},
    "trace": {"trap": (list, []), "max_drop": (float, 1.0)},
    "pointers": {"ffff_is_end": (bool, False), "bank_without_base": (bool, False), "number_cells": (list, [])},
    "output": {"expand": (int, 0), "numbers": (int, 0), "codec_steps": (int, 1)},
    "plugins": {"codecs": (str, None), "overlays": (str, None), "emulator": (str, None)},
    "emulator": {"boot": (list, []), "wram_exclude": (str, None), "sample": (str, None)},
}
TRAP_OPS = {"BRK": 0x00, "COP": 0x02, "WDM": 0x42, "STP": 0xDB}


class _FromSource(importlib.machinery.SourceFileLoader):
    """Loads a plug-in from its source, never from __pycache__. Python takes a cached file for current when the time of
    the source (in whole seconds) and its size are the same, so an edit of the same length within a second is not seen."""

    def get_code(self, fullname):
        path = self.get_filename(fullname)
        return self.source_to_code(self.get_data(path), path)


class ProfileError(SystemExit):
    pass


class Profile:
    def __init__(self, data, root, path=None):
        self.root = os.path.abspath(root)
        self.path = path
        where = path or FILE
        for sec, body in data.items():
            if sec not in KEYS or not isinstance(body, dict):
                raise ProfileError("%s: unknown section [%s]" % (where, sec))
            for k in body:
                if k not in KEYS[sec]:
                    raise ProfileError("%s: unknown key %s in [%s]" % (where, k, sec))
        val = {}
        for sec, keys in KEYS.items():
            for k, (typ, default) in keys.items():
                v = data.get(sec, {}).get(k, default)
                if v is ...:
                    raise ProfileError("%s: [%s] needs %s" % (where, sec, k))
                if typ is float and type(v) is int:
                    v = float(v)
                if v is not default and type(v) is not typ:
                    raise ProfileError("%s: [%s] %s must be %s" % (where, sec, k, typ.__name__))
                val[sec, k] = v
        self.name = val["rom", "name"]
        if not self.name.replace("_", "").isalnum() or not self.name.isascii():
            raise ProfileError("%s: [rom] name %r must be letters, digits and _" % (where, self.name))
        self.title = val["rom", "title"] or self.name
        self.rom_file = val["rom", "file"]
        self.sha1 = val["rom", "sha1"].lower()
        self.size = val["rom", "size"]
        self.map = val["rom", "map"]
        self.canonical = val["rom", "canonical"]
        self.header_check = val["rom", "header_check"]
        self.env_prefix = val["names", "env"] or self.name.upper()
        self.data_module = val["names", "data_module"]
        self.mirrors = val["run", "mirrors"]
        self.sram_size, self.sram_bank = val["sram", "size"], val["sram", "bank"]
        self.traps = []
        for t in val["trace", "trap"]:
            if t not in TRAP_OPS:
                raise ProfileError("%s: [trace] trap %r is not one of %s" % (where, t, ", ".join(TRAP_OPS)))
            self.traps.append(TRAP_OPS[t])
        self.max_drop = val["trace", "max_drop"]
        self.ffff_is_end = val["pointers", "ffff_is_end"]
        self.bank_without_base = val["pointers", "bank_without_base"]
        self.number_cells = frozenset(val["pointers", "number_cells"])
        if not all(isinstance(c, int) and 0 <= c <= 0xFFFF for c in self.number_cells):
            raise ProfileError("%s: [pointers] number_cells: want addresses of work RAM, 0 to 0xFFFF" % where)
        self.expand = val["output", "expand"]
        self.numbers = val["output", "numbers"]
        self.codec_steps = val["output", "codec_steps"]
        if self.codec_steps < 1:
            raise ProfileError("%s: [output] codec_steps must be 1 or more" % where)
        self.plugin_files = {k: val["plugins", k] for k in KEYS["plugins"]}
        self.boot, self.wram_exclude, self.sample = (val["emulator", k] for k in ("boot", "wram_exclude", "sample"))
        self._plugins = {}

    # ------------------------------------------------------------------ places and names
    def at(self, *parts):
        return os.path.join(self.root, *parts)

    @property
    def rom_path(self):
        return self.at(self.rom_file)

    @property
    def db_dir(self):
        return self.env("DB") or self.at("db")

    def var(self, name):
        """Name of an environment variable of this game's tools: <NAME>_DB for DB."""
        return "%s_%s" % (self.env_prefix, name)

    def env(self, name, default=None):
        return os.environ.get(self.var(name), default)

    def output(self, ext):
        """File name of a build output: <name>.sfc for sfc."""
        return "%s.%s" % (self.name, ext)

    # ------------------------------------------------------------------ the ROM
    def configure(self, m):
        m.configure(self.map, self.size, self.canonical, self.sram_size, self.sram_bank, self.mirrors)
        return m

    def expanded(self, size):
        """A mapping for an output ROM of `size` bytes."""
        return mapping.Mapping(self.map, size, canonical=self.canonical, sram_size=self.sram_size,
                               sram_bank=self.sram_bank, mirrors=self.mirrors)

    def read_rom(self, path=None):
        """The bytes of the ROM (or of another image of the same size), checked against the profile."""
        path = path or self.rom_path
        what = os.path.basename(path)
        try:
            with open(path, "rb") as f:
                rom = f.read()
        except OSError as e:
            raise ProfileError("%s: %s" % (path, e.strerror))
        try:
            mapping.refuse_copier_header(rom, what)
            if len(rom) != self.size:
                raise MapError("%s: expected %d bytes, it has %d" % (path, self.size, len(rom)))
            if self.header_check:
                mapping.check_header(rom, M, what)
        except MapError as e:
            raise ProfileError(str(e))
        return rom

    # ------------------------------------------------------------------ plug-ins
    def plugin(self, kind):
        """The module the profile names for `kind` ("codecs", "overlays", "emulator"), or None."""
        if kind not in self._plugins:
            rel = self.plugin_files[kind]
            mod = None
            if rel is not None:
                path = self.at(*rel.split("/"))
                if not os.path.isfile(path):
                    raise ProfileError("%s: [plugins] %s = %s: no such file" % (self.path, kind, rel))
                spec = importlib.util.spec_from_file_location("game_" + kind, path, loader=_FromSource("game_" + kind, path))
                mod = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(mod)
            self._plugins[kind] = mod
        return self._plugins[kind]


def addr_in_name(name):
    """True when a symbol name holds the address of the thing it names (ROM bank or WRAM + 4 digits,
    or 4 to 6 digits at the end). A word such as Fade, Add8 or fade is none."""
    banks = "|".join("%02X" % b for b in M.canon_banks + [0x7E, 0x7F])
    return re.search(r"(?:^|_)(?:%s)[0-9A-F]{4}(?:_|$)|_(?!(?:[A-Z][a-z]{2,}[0-9]*|[a-z]+)$)[0-9A-Fa-f]{4,6}$" % banks, name) is not None


_current = None
_hooks = []


def find():
    p = os.environ.get("GAME_PROFILE")
    if p:
        return os.path.abspath(os.path.join(p, FILE) if os.path.isdir(p) else p)
    if cli.game():
        return os.path.join(cli.game(), FILE)
    d = os.getcwd()                             # the package is not in a game: the directory it is run from
    while True:
        if os.path.isfile(os.path.join(d, FILE)):
            return os.path.join(d, FILE)
        if os.path.dirname(d) == d:
            raise ProfileError("no %s here or above, and GAME_PROFILE is not set (a new game: python -m snesdis new)" % FILE)
        d = os.path.dirname(d)


def load(path):
    try:
        with open(path, "rb") as f:
            data = tomllib.load(f)
    except OSError as e:
        raise ProfileError("game profile %s: %s" % (path, e.strerror))
    except tomllib.TOMLDecodeError as e:
        raise ProfileError("game profile %s: %s" % (path, e))
    return Profile(data, os.path.dirname(path), path)


def use(profile):
    """Make `profile` the current one: sets up mapping.M and what on_change() registered."""
    global _current
    try:
        profile.configure(M)
    except MapError as e:
        raise ProfileError("%s: %s" % (profile.path or FILE, e))
    _current = profile
    hardware.use(profile.map == "sa1")
    for h in _hooks:
        h(profile)
    return profile


def on_change(hook):
    """Call hook(profile) now and whenever another profile is put in use."""
    _hooks.append(hook)
    hook(current())


def current():
    if _current is None:
        use(load(find()))
    return _current

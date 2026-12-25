"""mesen.py -- minimal headless host for the Mesen 2.1.1 emulation core (MesenCore.dll).

The emulator's own front end (Mesen.exe --testrunner) drives the core through a flat C
interface exported by MesenCore.dll. This module calls the same interface with ctypes, so
the core runs inside the Python process:

  * no window: InitializeEmu() is called with null window handles, and in that case the
    core creates no renderer, no sound device and no keyboard/mouse device at all
    (InteropDLL/EmuApiWrapper.cpp: everything is inside `if(windowHandle != nullptr && ...)`).
  * no audio output: no sound device object exists; samples are mixed and dropped.
  * no desktop input: no key manager exists. Controller input is supplied per frame through
    the debugger's "input override" call, which only sets the emulated pad state.

Why not Mesen.exe --testrunner + Lua alone: the Lua API cannot see CPU registers per
instruction at a usable cost (emu.getState() serialises the whole console), and it cannot
turn on the core's trace logger. The trace logger (register state per instruction, written
by native code) is what coverage tracing needs, and only the C interface exposes it.

Struct layouts below mirror Core/Shared/SettingTypes.h and friends of the 2.1.1 tag; they
are only valid for the pinned version. `python tools/emu/selftest.py` verifies the ones that matter.

One emulator per process (the DLL has one global instance).
"""
import atexit
import ctypes as C
import os
import shutil
import sys
import threading
import time

from snesdis.emu.ram import Ram
from snesdis.toolchain import EXT_ROOT

EXT_DIR = os.path.join(EXT_ROOT, "mesen")
DLL_PATH = os.path.join(EXT_DIR, "MesenCore.dll")
EXPECTED_VERSION = (2, 1, 1)

# ---- enums (values from the 2.1.1 headers) -------------------------------------------
CPU_SNES, CPU_SPC, CPU_SA1 = 0, 1, 3
MEM_SNES, MEM_SPC = 0, 1                       # CPU address spaces (24-bit / 16-bit)
(MEM_PRGROM, MEM_WRAM, MEM_SRAM, MEM_VRAM, MEM_OAM, MEM_CGRAM, MEM_REG,
 MEM_SPCRAM, MEM_SPCROM, MEM_DSPREG) = range(14, 24)
MEM_IRAM = 27                                  # the 2 KB inside an SA-1; no other cartridge has it
FLAG_MAXSPEED, FLAG_CONSOLEMODE = 0x04, 0x10
(N_GAME_LOADED, N_STATE_LOADED, N_GAME_RESET, N_GAME_PAUSED, N_GAME_RESUMED, N_CODE_BREAK,
 N_DEBUGGER_RESUMED, N_PPU_FRAME_DONE) = range(8)
CONTROLLER_NONE, CONTROLLER_SNES, CONTROLLER_MULTITAP = 0, 1, 4
PORT2_KINDS = ("none", "pad", "multitap")      # what Mesen(port2=...) can put in controller port 2
RAM_RANDOM, RAM_ZEROS, RAM_ONES = 0, 1, 2

BUTTONS = ("A", "B", "X", "Y", "L", "R", "U", "D", "Up", "Down", "Left", "Right", "Select", "Start")
# U and D are not SNES buttons (other consoles); kept so the struct layout matches.


class KeyMapping(C.Structure):
    _fields_ = [(n, C.c_uint16) for n in (
        "A", "B", "X", "Y", "L", "R", "Up", "Down", "Left", "Right", "Start", "Select", "U", "D",
        "TurboA", "TurboB", "TurboX", "TurboY", "TurboL", "TurboR", "TurboSelect", "TurboStart",
        "GenericKey1")] + [("CustomKeys", C.c_uint16 * 100)]


class KeyMappingSet(C.Structure):
    _fields_ = [("Mapping1", KeyMapping), ("Mapping2", KeyMapping), ("Mapping3", KeyMapping),
                ("Mapping4", KeyMapping), ("TurboSpeed", C.c_uint32)]


class ControllerConfig(C.Structure):
    _fields_ = [("Keys", KeyMappingSet), ("Type", C.c_int32)]


class OverscanDimensions(C.Structure):
    _fields_ = [("Left", C.c_uint32), ("Right", C.c_uint32), ("Top", C.c_uint32), ("Bottom", C.c_uint32)]


class SnesConfig(C.Structure):
    _fields_ = [
        ("Port1", ControllerConfig), ("Port2", ControllerConfig),
        ("Port1SubPorts", ControllerConfig * 4), ("Port2SubPorts", ControllerConfig * 4),
        ("Region", C.c_int32),
        ("AllowInvalidInput", C.c_bool), ("BlendHighResolutionModes", C.c_bool),
        ("HideBgLayer1", C.c_bool), ("HideBgLayer2", C.c_bool), ("HideBgLayer3", C.c_bool),
        ("HideBgLayer4", C.c_bool), ("HideSprites", C.c_bool),
        ("DisableFrameSkipping", C.c_bool), ("ForceFixedResolution", C.c_bool),
        ("Overscan", OverscanDimensions),
        ("InterpolationType", C.c_int32),
        ("ChannelVolumes", C.c_uint32 * 8),
        ("EnableRandomPowerOnState", C.c_bool), ("EnableStrictBoardMappings", C.c_bool),
        ("RamPowerOnState", C.c_int32),
        ("SpcClockSpeedAdjustment", C.c_int32),
        ("PpuExtraScanlinesBeforeNmi", C.c_uint32), ("PpuExtraScanlinesAfterNmi", C.c_uint32),
        ("GsuClockSpeed", C.c_uint32),
        ("BsxCustomDate", C.c_int64),
    ]


_DEBUG_BOOLS_1 = (
    "BreakOnUninitRead", "ShowJumpLabels", "DrawPartialFrame", "ShowVerifiedData",
    "DisassembleVerifiedData", "ShowUnidentifiedData", "DisassembleUnidentifiedData",
    "UseLowerCaseDisassembly", "ShowMemoryValues", "AutoResetCdl", "UsePredictiveBreakpoints",
    "SingleBreakpointPerInstruction",
    "SnesBreakOnBrk", "SnesBreakOnCop", "SnesBreakOnWdm", "SnesBreakOnStp",
    "SnesBreakOnInvalidPpuAccess", "SnesBreakOnReadDuringAutoJoy", "SnesUseAltSpcOpNames",
    "SnesIgnoreDspReadWrites",
    "SpcBreakOnBrk", "SpcBreakOnStpSleep",
    "GbBreakOnInvalidOamAccess", "GbBreakOnInvalidVramAccess", "GbBreakOnDisableLcdOutsideVblank",
    "GbBreakOnInvalidOpCode", "GbBreakOnNopLoad", "GbBreakOnOamCorruption",
    "NesBreakOnBrk", "NesBreakOnUnofficialOpCode", "NesBreakOnUnstableOpCode", "NesBreakOnCpuCrash",
    "NesBreakOnBusConflict", "NesBreakOnDecayedOamRead", "NesBreakOnPpuScrollGlitch",
    "NesBreakOnExtOutputMode", "NesBreakOnInvalidVramAccess", "NesBreakOnInvalidOamWrite",
    "NesBreakOnDmaInputRead",
    "PceBreakOnBrk", "PceBreakOnUnofficialOpCode", "PceBreakOnInvalidVramAddress",
    "SmsBreakOnNopLoad",
    "GbaBreakOnNopLoad", "GbaBreakOnInvalidOpCode", "GbaBreakOnUnalignedMemAccess",
)


class DebugConfig(C.Structure):
    _fields_ = ([(n, C.c_bool) for n in _DEBUG_BOOLS_1] + [
        ("GbaDisMode", C.c_uint8),
        ("WsBreakOnInvalidOpCode", C.c_bool),
        ("ScriptAllowIoOsAccess", C.c_bool), ("ScriptAllowNetworkAccess", C.c_bool),
        ("ScriptTimeout", C.c_uint32)])


class PreferencesConfig(C.Structure):
    _fields_ = [(n, C.c_bool) for n in (
        "ShowFps", "ShowFrameCounter", "ShowGameTimer", "ShowLagCounter", "ShowDebugInfo",
        "DisableOsd", "AllowBackgroundInput", "PauseOnMovieEnd", "ShowMovieIcons",
        "ShowTurboRewindIcons", "DisableGameSelectionScreen")] + [
        ("HudSize", C.c_int32), ("AutoSaveStateDelay", C.c_uint32), ("RewindBufferSize", C.c_uint32),
        ("SaveFolderOverride", C.c_char_p), ("SaveStateFolderOverride", C.c_char_p),
        ("ScreenshotFolderOverride", C.c_char_p)]


class TraceLoggerOptions(C.Structure):
    _fields_ = [("Enabled", C.c_bool), ("IndentCode", C.c_bool), ("UseLabels", C.c_bool),
                ("Condition", C.c_char * 1000), ("Format", C.c_char * 1000)]


class DebugControllerState(C.Structure):
    _fields_ = [(n, C.c_bool) for n in BUTTONS]


class SnesCpuState(C.Structure):
    _fields_ = [("CycleCount", C.c_uint64), ("A", C.c_uint16), ("X", C.c_uint16), ("Y", C.c_uint16),
                ("SP", C.c_uint16), ("D", C.c_uint16), ("PC", C.c_uint16), ("K", C.c_uint8),
                ("DBR", C.c_uint8), ("PS", C.c_uint8), ("EmulationMode", C.c_bool),
                ("_rest", C.c_uint8 * 64)]


# only Windows has WINFUNCTYPE. The core runs nowhere else, but --help and the tests import this file everywhere
NOTIFY_CB = getattr(C, "WINFUNCTYPE", C.CFUNCTYPE)(None, C.c_int, C.c_void_p)

_redirected = False


def _redirect_native_stdout(path):
    """The core's debugger prints diagnostics ("Uninitialized memory read: ...") straight
    to the process's standard output. Send file descriptor 1 to a log file and give Python
    a private duplicate of the real stdout. Must run before the DLL is loaded."""
    global _redirected
    if _redirected:
        return
    import sys
    sys.stdout.flush()
    keep = os.dup(1)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC)
    os.dup2(fd, 1)
    os.close(fd)
    sys.stdout = os.fdopen(keep, "w", buffering=1, encoding="utf-8", errors="replace")
    _redirected = True


def _no_power_throttling():
    """Windows 11 runs a process without a window that has been busy for a few seconds in its
    power-saving mode (lower clock, slower cores): about a third slower. Ask for normal speed for this
    process; nothing else about it changes, and a Windows that does not know the call ignores it."""
    class State(C.Structure):
        _fields_ = [("Version", C.c_ulong), ("ControlMask", C.c_ulong), ("StateMask", C.c_ulong)]
    try:
        k32 = C.WinDLL("kernel32")
        k32.GetCurrentProcess.restype = C.c_void_p
        k32.SetProcessInformation.argtypes = [C.c_void_p, C.c_int, C.c_void_p, C.c_ulong]
        st = State(1, 1, 0)                 # PROCESS_POWER_THROTTLING_EXECUTION_SPEED, off
        k32.SetProcessInformation(k32.GetCurrentProcess(), 4, C.byref(st), C.sizeof(st))
    except (AttributeError, OSError):
        pass


class Mesen:
    """One headless emulator instance. Typical use:

        m = Mesen(home)                 # home: scratch dir for this run (battery saves etc.)
        m.load(rom_path)                # power-on, paused
        m.run(on_frame, max_frames)     # on_frame(m, frame) is called once per video frame
        m.close()

    on_frame runs on the emulation thread at the PPU end-of-frame notification (start of
    vertical blank, just before the pad state for the next frame is latched). It may call
    set_input(), read memory, rotate the trace file and request a savestate. Returning
    True (or reaching max_frames) ends the run.

    port2: what is plugged into controller port 2. False / "none": nothing; True / "pad": a
    second SNES pad (set_input(..., port=1)); "multitap": a multitap with an SNES pad in each
    of its four sockets (the game's multitap detection finds it; set_input(..., port=1) drives
    the first pad behind it).
    """

    made = None         # home of the one of this process: a second one would crash in the DLL, also after close()

    def __init__(self, home, ram_fill=RAM_ZEROS, allow_lua_io=True, quiet_native=True, port2=False):
        if Mesen.made is not None:
            raise RuntimeError("one emulator per process: this one has had one with the home %s; start another process" % Mesen.made)
        if not os.path.exists(DLL_PATH):
            raise RuntimeError("MesenCore.dll not found; run: python tools/emu/setup.py")
        self.home = Mesen.made = os.path.abspath(home)
        os.makedirs(self.home, exist_ok=True)
        _no_power_throttling()
        if quiet_native:
            _redirect_native_stdout(os.path.join(self.home, "native_stdout.log"))
        self.dll = C.CDLL(DLL_PATH)
        d = self.dll
        d.GetMesenVersion.restype = C.c_uint32
        v = d.GetMesenVersion()
        self.version = ((v >> 16) & 0xFF, (v >> 8) & 0xFF, v & 0xFF)
        if self.version != EXPECTED_VERSION:
            raise RuntimeError("MesenCore.dll is version %r, bindings are for %r" % (self.version, EXPECTED_VERSION))
        d.InitializeEmu.argtypes = [C.c_char_p, C.c_void_p, C.c_void_p, C.c_bool, C.c_bool, C.c_bool, C.c_bool]
        d.LoadRom.argtypes = [C.c_char_p, C.c_char_p]
        d.LoadRom.restype = C.c_bool
        d.IsRunning.restype = C.c_bool
        d.IsPaused.restype = C.c_bool
        d.SetEmulationFlag.argtypes = [C.c_int, C.c_bool]
        d.SetSnesConfig.argtypes = [SnesConfig]
        d.SetDebugConfig.argtypes = [DebugConfig]
        d.SetPreferences.argtypes = [PreferencesConfig]
        d.RegisterNotificationCallback.argtypes = [NOTIFY_CB]
        d.RegisterNotificationCallback.restype = C.c_void_p
        d.UnregisterNotificationCallback.argtypes = [C.c_void_p]
        d.SaveStateFile.argtypes = [C.c_char_p]
        d.LoadStateFile.argtypes = [C.c_char_p]
        d.GetLog.argtypes = [C.c_char_p, C.c_uint32]
        d.SetTraceOptions.argtypes = [C.c_uint8, TraceLoggerOptions]
        d.StartLogTraceToFile.argtypes = [C.c_char_p]
        d.SetInputOverrides.argtypes = [C.c_uint32, DebugControllerState]
        d.GetCpuState.argtypes = [C.c_void_p, C.c_uint8]
        d.GetMemorySize.argtypes = [C.c_int]
        d.GetMemorySize.restype = C.c_uint32
        d.GetMemoryState.argtypes = [C.c_int, C.c_void_p]
        d.GetMemoryValue.argtypes = [C.c_int, C.c_uint32]
        d.GetMemoryValue.restype = C.c_uint8
        d.GetMemoryValues.argtypes = [C.c_int, C.c_uint32, C.c_uint32, C.c_void_p]
        d.SetMemoryValue.argtypes = [C.c_int, C.c_uint32, C.c_uint8]
        d.GetCdlData.argtypes = [C.c_uint32, C.c_uint32, C.c_int, C.c_void_p]
        d.LoadScript.argtypes = [C.c_char_p, C.c_char_p, C.c_char_p, C.c_int32]
        d.LoadScript.restype = C.c_int32
        d.RemoveScript.argtypes = [C.c_int32]
        d.GetScriptLog.argtypes = [C.c_int32, C.c_char_p, C.c_uint32]
        d.IsDebuggerRunning.restype = C.c_bool
        d.IsExecutionStopped.restype = C.c_bool
        d.ResetCdl.argtypes = [C.c_int]

        d.InitDll()
        # null window handles: no renderer / sound device / key manager is created
        d.InitializeEmu(self.home.encode("utf-8"), None, None, True, True, True, True)
        d.SetEmulationFlag(FLAG_CONSOLEMODE, True)

        self._ram_fill = ram_fill
        self.set_port2(port2)

        dbg = DebugConfig()                          # all break-on-X options off
        dbg.ScriptAllowIoOsAccess = bool(allow_lua_io)
        dbg.ScriptAllowNetworkAccess = False
        dbg.ScriptTimeout = 3600
        d.SetDebugConfig(dbg)

        pref = PreferencesConfig()
        pref.DisableOsd = True
        pref.DisableGameSelectionScreen = True
        pref.AutoSaveStateDelay = 0                  # no periodic auto savestate
        pref.RewindBufferSize = 0                    # no rewind history
        d.SetPreferences(pref)

        self._cb = NOTIFY_CB(self._notify)           # keep a reference alive
        self._listener = d.RegisterNotificationCallback(self._cb)
        self.frame = 0
        self._on_frame = None
        self._max_frames = 0
        self._done = threading.Event()
        self._stopped = threading.Event()            # emulation thread is held in _hold()
        self._go = threading.Event()                 # lets it leave _hold()
        self._unloading = False
        self._finished = False
        self.error = None
        self._wram = (C.c_uint8 * 0x20000)()
        self._bufs = {}
        self._scripts = []
        self._loaded = False
        self.sa1 = False                             # the ROM that is loaded has a second processor (load)
        self._trace_on = False
        self._state_loaded = False                   # the core has said so (_notify)
        atexit.register(self._at_exit)

    def set_port2(self, port2):
        """Say what is plugged into controller port 2 (see the class). It reaches the ROM that is loaded
        next."""
        kind = {False: "none", None: "none", True: "pad"}.get(port2, port2)
        if kind not in PORT2_KINDS:
            raise ValueError("port2 must be one of %s, not %r" % (", ".join(PORT2_KINDS), port2))
        self.port2 = kind
        snes = SnesConfig()
        snes.Port1.Type = CONTROLLER_SNES
        snes.Port2.Type = {"none": CONTROLLER_NONE, "pad": CONTROLLER_SNES, "multitap": CONTROLLER_MULTITAP}[kind]
        if kind == "multitap":
            for i in range(4):
                snes.Port1SubPorts[i].Type = CONTROLLER_SNES
                snes.Port2SubPorts[i].Type = CONTROLLER_SNES
        snes.Region = 0                              # auto: from the region byte of the header
        snes.DisableFrameSkipping = True             # render every frame even at max speed
        snes.Overscan.Top, snes.Overscan.Bottom = 7, 8
        snes.InterpolationType = 0
        for i in range(8):
            snes.ChannelVolumes[i] = 100
        snes.EnableRandomPowerOnState = False
        snes.RamPowerOnState = self._ram_fill
        snes.SpcClockSpeedAdjustment = 40            # Mesen UI default
        snes.GsuClockSpeed = 100
        snes.BsxCustomDate = -1
        self.dll.SetSnesConfig(snes)

    def _at_exit(self):
        """If the interpreter exits while the emulator is still loaded (an exception or a
        timeout skipped close()), the core's emulation thread is still alive and the DLL's
        unload code waits for it for ever in a busy loop: the process stays behind using a
        whole core, and it can no longer be stopped with taskkill (seen twice during
        development). So end the process without running any unload code. os._exit is not
        enough: it still goes through ExitProcess."""
        if not self._loaded:
            return
        for f in (sys.stdout, sys.stderr):
            try:
                f.flush()
            except Exception:
                pass
        k32 = C.WinDLL("kernel32")
        k32.GetCurrentProcess.restype = C.c_void_p
        k32.TerminateProcess.argtypes = [C.c_void_p, C.c_uint]
        k32.TerminateProcess(k32.GetCurrentProcess(), 3)

    # ---- lifecycle ---------------------------------------------------------------
    def _wait_for(self, cond, what, timeout=20.0):
        t0 = time.time()
        while not cond():
            if time.time() - t0 > timeout:
                raise RuntimeError("emulator did not " + what)
            time.sleep(0.0005)

    def _hold(self):
        """On the emulation thread, at the core's CodeBreak notification: keep the thread here,
        inside our own callback, for as long as the emulator is stopped.

        The core marks itself stopped before the emulation thread has finished with the stop:
        after the flags (IsExecutionStopped, IsPaused) are set, the thread sends this
        notification and then walks the list of loaded Lua scripts, without a lock, to give each
        one its codeBreak event. RemoveScript and LoadScript trust the flags and change that list
        from the calling thread. Called in that moment they pulled a script from under the walk:
        an access violation on the emulation thread. While the thread is held here it cannot be
        in the walk, so between load() / run() returning and _release() any call is safe
        (docs/emulator.md, "Jobs")."""
        if self._unloading:
            return
        self._stopped.set()
        self._go.wait()
        self._go.clear()

    def _release(self):
        """Let a held emulation thread go on. No script may be loaded or removed from another
        thread after this until _stopped is set again."""
        if self._stopped.is_set():
            self._stopped.clear()
            self._go.set()

    def _unload(self):
        """Stop the emulation thread and unload the ROM (the core writes its battery RAM and
        code/data log to the home folder while doing so)."""
        self._unloading = True          # nothing may be held any more: Stop() joins the thread
        self._go.set()
        self.dll.Stop()
        self._unloading = self._loaded = False
        self._stopped.clear()
        self._go.clear()

    def load(self, rom_path, state=None, sram=None, debugger=True):
        """Power on rom_path, stopped at its first instruction. The save RAM is `sram`, or all
        zero: nothing is carried over from a ROM this instance ran before."""
        rom_path = os.path.abspath(rom_path)
        self.rom_path = rom_path
        d = self.dll
        if self._loaded:
            # Unload first, so that LoadRom has no old ROM left to save: it writes the old ROM's
            # battery RAM to Saves/<file name>.srm and then reads the new ROM's from there, and
            # two ROMs with the same file name (or one ROM loaded twice) share that file. The new
            # ROM would start with the old one's save RAM, even in place of `sram`.
            self._unload()
        base = os.path.splitext(os.path.basename(rom_path))[0]
        srm = os.path.join(self.home, "Saves", base + ".srm")
        if sram:
            os.makedirs(os.path.dirname(srm), exist_ok=True)
            shutil.copyfile(sram, srm)
        for p in (os.path.join(self.home, "Debugger", base + ".cdl"),) + (() if sram else (srm,)):
            if os.path.exists(p):
                os.remove(p)
        # LoadRom brings the new ROM up stopped at its first instruction only if the core
        # reports "paused" at that moment. No ROM is loaded here, so this is the plain pause
        # flag. (With a debugger Pause() is "step one instruction", which clears the paused
        # report for a moment; a LoadRom in that moment started the new ROM running freely:
        # docs/emulator.md, "Runs".)
        d.Pause()
        self._wait_for(d.IsPaused, "pause before LoadRom")
        if not d.LoadRom(rom_path.encode("utf-8"), None):
            raise RuntimeError("LoadRom failed: " + rom_path)
        self._loaded = True
        self._bufs.clear()                 # sizes of the ROM before
        self.sa1 = bool(d.GetMemorySize(MEM_IRAM))
        self.debugger = debugger
        if debugger:
            d.InitializeDebugger()
        d.SetEmulationFlag(FLAG_MAXSPEED, True)
        if debugger:
            self._wait_for(self._stopped.is_set, "stop at the first instruction of the loaded ROM")
        if state:
            self.load_state(state)

    def run(self, on_frame, max_frames, poll=0.005, timeout=None):
        """Run until on_frame returns True or max_frames more frames have completed.

        On return the emulator is stopped at the first instruction boundary after the last
        frame's end-of-frame point (the debugger's pause), so save_state()/load_state() are
        valid and run() may be called again. self.frame restarts at 0 for each call."""
        if self.debugger and not self._stopped.is_set():
            # frames are counted from a stopped emulator; one that is running here has
            # already executed an unknown number of them
            raise RuntimeError("emulator is not stopped at the start of run(): the run would not be reproducible")
        self._on_frame = on_frame
        self._max_frames = max_frames
        self.frame = 0
        self._done.clear()
        self._finished = False
        t0 = time.time()
        self.dll.Resume()
        self._release()
        while not self._done.wait(poll):
            if timeout and time.time() - t0 > timeout:
                self.error = self.error or RuntimeError("timeout after %.0f s at frame %d" % (timeout, self.frame))
                self._finished = True
                break
        while self.debugger and not self.error and not self._stopped.wait(0.5):
            if time.time() - t0 > (timeout or 1e9) + 30:
                self.error = RuntimeError("emulator did not pause")
        self.wall = time.time() - t0
        if self.error:
            raise self.error
        return self.frame

    def save_state(self, path):
        """Savestate now. Only between run() calls (the emulator is paused at an instruction boundary)."""
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        if os.path.exists(path):
            os.remove(path)
        self.dll.SaveStateFile(os.path.abspath(path).encode("utf-8"))
        if not os.path.isfile(path) or not os.path.getsize(path):
            raise RuntimeError("the savestate was not written: %s" % path)

    def load_state(self, path):
        """Load a savestate. Only before the first run() or between run() calls. The core says nothing when the file is
        missing or no whole state: the machine then stays as it was. Its notification tells."""
        if not os.path.isfile(path):
            raise RuntimeError("no savestate %s" % path)
        self._state_loaded = False
        self.dll.LoadStateFile(os.path.abspath(path).encode("utf-8"))
        if not self._state_loaded:
            raise RuntimeError("not a savestate, or not a whole one: %s" % path)

    def reset_cdl(self):
        self.dll.ResetCdl(MEM_PRGROM)

    def close(self):
        d = self.dll
        try:
            if self._trace_on:
                d.StopLogTraceToFile()
            self._unload()
            if self._listener:
                d.UnregisterNotificationCallback(self._listener)
                self._listener = None
            d.Release()
        finally:
            self._loaded = False

    def _notify(self, ntype, param):
        if ntype == N_CODE_BREAK:
            self._hold()
            return
        if ntype == N_STATE_LOADED:
            self._state_loaded = True
        if ntype != N_PPU_FRAME_DONE or self._finished or self._on_frame is None:
            return
        try:
            self.frame += 1
            stop = self._on_frame(self, self.frame)
            if stop or self.frame >= self._max_frames:
                self._end_run()
        except BaseException as e:      # never let an exception unwind into native code
            self.error = e
            self._end_run()

    def _end_run(self):
        self._finished = True
        if self.debugger:
            # ask the debugger to break at the next instruction (does not block; we are on
            # the emulation thread, in the middle of an instruction)
            self.dll.Pause()
        self._done.set()

    # ---- input -------------------------------------------------------------------
    def set_input(self, buttons, port=0):
        """buttons: iterable of names from BUTTONS (SNES: A B X Y L R Up Down Left Right Select Start)."""
        st = DebugControllerState()
        for b in buttons:
            setattr(st, b, True)
        self.dll.SetInputOverrides(port, st)

    # ---- memory / cpu -------------------------------------------------------------
    def wram(self):
        """Copy of the 128 KB work RAM ($7E0000-$7FFFFF) as bytes."""
        self.dll.GetMemoryState(MEM_WRAM, self._wram)
        return bytes(self._wram)

    def ram(self):
        """The RAM as one image (ram.py): the work RAM, and with an SA-1 its I-RAM and BW-RAM behind it."""
        if not self.sa1:
            return self.wram()
        return Ram(self.wram() + bytes(self.view(MEM_IRAM)) + bytes(self.view(MEM_SRAM)))

    def mem(self, memtype):
        n = self.dll.GetMemorySize(memtype)
        buf = (C.c_uint8 * n)()
        self.dll.GetMemoryState(memtype, buf)
        return bytes(buf)

    def view(self, memtype):
        """The same as mem(), in a buffer that the next view() of that memory overwrites (to hash it)."""
        buf = self._bufs.get(memtype)
        if buf is None:
            buf = self._bufs[memtype] = (C.c_uint8 * self.dll.GetMemorySize(memtype))()
        self.dll.GetMemoryState(memtype, buf)
        return buf

    def read(self, addr, memtype=MEM_SNES):
        return self.dll.GetMemoryValue(memtype, addr)

    def read_range(self, start, length, memtype=MEM_SNES):
        buf = (C.c_uint8 * length)()
        self.dll.GetMemoryValues(memtype, start, start + length - 1, buf)
        return bytes(buf)

    def write(self, addr, value, memtype=MEM_SNES):
        self.dll.SetMemoryValue(memtype, addr, value)

    def cpu(self, which=CPU_SNES):
        """Registers of the main processor, or of the other one that runs 65816 code (CPU_SA1)."""
        st = SnesCpuState()
        self.dll.GetCpuState(C.byref(st), which)
        return st

    def cdl(self):
        """Mesen's own code/data log for the PRG ROM: one flag byte per ROM byte
        (1 code, 2 data, 4 jump target, 8 sub entry, $10 X=8-bit, $20 M=8-bit)."""
        n = self.dll.GetMemorySize(MEM_PRGROM)
        buf = (C.c_uint8 * n)()
        self.dll.GetCdlData(0, n, MEM_PRGROM, buf)
        return bytes(buf)

    # ---- trace logger -------------------------------------------------------------
    def trace_options(self, fmt, enabled=True, cpu=CPU_SNES):
        o = TraceLoggerOptions()
        o.Enabled = enabled
        o.IndentCode = False
        o.UseLabels = False
        o.Condition = b""
        o.Format = fmt.encode("ascii")
        self.dll.SetTraceOptions(cpu, o)

    def trace_both(self, fmt, mark):
        """Trace what runs 65816 code in rows of one format: the main processor, and the SA-1 when there is one. In the rows
        of the SA-1 the blank between the first occurrence of `mark` (two fields of the format) is a `+`."""
        self.trace_options(fmt)
        if self.sa1:
            self.trace_options(fmt.replace(mark, mark.replace("] [", "]+["), 1), cpu=CPU_SA1)

    def trace_start(self, path):
        if self._trace_on:
            self.dll.StopLogTraceToFile()
        self.dll.StartLogTraceToFile(os.path.abspath(path).encode("utf-8"))
        self._trace_on = True

    def trace_stop(self):
        if self._trace_on:
            self.dll.StopLogTraceToFile()
            self._trace_on = False

    # ---- Lua ---------------------------------------------------------------------
    def load_script(self, name, source):
        sid = self.dll.LoadScript(name.encode("utf-8"), self.home.encode("utf-8"), source.encode("utf-8"), -1)
        self._scripts.append(sid)
        return sid

    def remove_script(self, sid):
        self.dll.RemoveScript(sid)
        if sid in self._scripts:
            self._scripts.remove(sid)

    def script_log(self, sid):
        buf = C.create_string_buffer(1 << 16)
        self.dll.GetScriptLog(sid, buf, len(buf))
        return buf.value.decode("utf-8", "replace")

    def log(self):
        buf = C.create_string_buffer(1 << 16)
        self.dll.GetLog(buf, len(buf))
        return buf.value.decode("utf-8", "replace")

    def request_savestate(self, path):
        """Write a savestate at the first instruction boundary after the current point.
        Savestates are only valid between two instructions of the main CPU, and on_frame
        runs in the middle of one, so the save is done by a one-shot Lua exec callback
        (the emulator's documented way). The file exists once the next frame begins."""
        p = os.path.abspath(path).replace("\\", "/")
        os.makedirs(os.path.dirname(p), exist_ok=True)
        src = (
            "local done = false\n"
            "local ref\n"
            "ref = emu.addMemoryCallback(function()\n"
            "  if done then return end\n"
            "  done = true\n"
            "  local s = emu.createSavestate()\n"
            "  local f = io.open(%r, 'wb')\n"
            "  f:write(s)\n"
            "  f:close()\n"
            "  emu.removeMemoryCallback(ref, emu.callbackType.exec, 0, 0xFFFFFF)\n"
            "end, emu.callbackType.exec, 0, 0xFFFFFF)\n" % p)
        return self.load_script("savestate", src)

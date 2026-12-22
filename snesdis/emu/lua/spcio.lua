-- spcio.lua -- the sound CPU's input, for tools/emu (run.py --spcio, compare.py channel `spcio`).
-- Loaded with one global prepended:
--   OUT_PATH   file to write to
-- The SPC700 is a closed machine: its program, its timers and the DSP run off its own clock,
-- and the only thing that reaches it from outside is the value it gets when it reads one of
-- the four ports $F4-$F7. Two runs in which every such read returns the same value, in the
-- same order, have executed the same SPC700 instructions cycle for cycle and produced the
-- same sound. This script keeps a running hash over every port read (port, value) and writes
-- a checkpoint line every BLOCK reads:
--   <reads so far> <hash, 16 hex> <frame the checkpoint fell in>
-- The checkpoints are numbered by reads, not by frames, so they do not depend on where in the
-- SPC program a video frame happens to end (the per-frame `spc` hash does). The frame number
-- is only a hint for finding the place; it is not part of the comparison. The last line
-- (`end ...`) is the state when the script was removed.

local BLOCK = 1024
local out = assert(io.open(OUT_PATH, "w"))
local frame = 0
local hash = 0x1234567
local count = 0

emu.addMemoryCallback(function(address, value)
  hash = (hash * 1000003) ~ ((address & 3) << 8 | value)
  count = count + 1
  if count % BLOCK == 0 then
    out:write(string.format("%d %016x %d\n", count, hash, frame + 1))
  end
end, emu.callbackType.read, 0xF4, 0xF7, emu.cpuType.spc, emu.memType.spcMemory)

emu.addEventCallback(function()
  frame = frame + 1
  if frame % 600 == 0 then out:flush() end
end, emu.eventType.endFrame)

emu.addEventCallback(function()
  out:write(string.format("end %d %016x %d\n", count, hash, frame))
  out:flush()
end, emu.eventType.scriptEnded)

-- framehash.lua -- per-frame video hash and APU port write log for tools/emu.
-- Loaded by tools/emu/run.py with three globals prepended:
--   OUT_PATH   file to append one line per frame to
--   VIDEO      true to hash the full frame buffer every frame
--   APU        true to log CPU writes to the APU ports $2140-$2143
-- Line format: <frame> <video hash, 16 hex> <apu hash, 16 hex> <apu write count>
-- The video hash covers every pixel of the frame the PPU just finished (RGB, after the
-- emulator's 15-bit to 24-bit conversion, before any display filter). The APU hash is a
-- running hash over every (port, value) written since power-on, in order.

local out = assert(io.open(OUT_PATH, "w"))
local frame = 0
local apuHash = 0x1234567
local apuCount = 0

if APU then
  -- A port write is seen as a CPU write to $xx:2140-$xx:2143 in any bank that maps the
  -- registers ($00-$3F, $80-$BF). One range covers all of them; filter on the low word.
  emu.addMemoryCallback(function(address, value)
    local lo = address & 0xFFFF
    if lo >= 0x2140 and lo <= 0x217F and (address & 0x400000) == 0 then
      apuHash = (apuHash * 1000003) ~ ((lo & 3) << 8 | value)
      apuCount = apuCount + 1
    end
  end, emu.callbackType.write, 0x000000, 0xBFFFFF)
end

emu.addEventCallback(function()
  frame = frame + 1
  local h = 0
  if VIDEO then
    local buf = emu.getScreenBuffer()
    local n = #buf
    local whole = n - n % 8
    h = n
    for i = 1, whole, 8 do             -- eight pixels a turn: the loop itself costs as much as the hash
      h = (((((((((((((((h * 1000003) ~ buf[i]) * 1000003) ~ buf[i + 1]) * 1000003) ~ buf[i + 2]) * 1000003)
          ~ buf[i + 3]) * 1000003) ~ buf[i + 4]) * 1000003) ~ buf[i + 5]) * 1000003) ~ buf[i + 6]) * 1000003) ~ buf[i + 7]
    end
    for i = whole + 1, n do
      h = (h * 1000003) ~ buf[i]
    end
  end
  out:write(string.format("%d %016x %016x %d\n", frame, h, apuHash, apuCount))
  if frame % 600 == 0 then out:flush() end
end, emu.eventType.endFrame)

emu.addEventCallback(function()
  out:flush()
end, emu.eventType.scriptEnded)

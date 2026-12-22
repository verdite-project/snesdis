"""BRR (SNES bit-rate-reduction) sample helpers: validation and a WAV preview decoder.

The .brr files written by the extractor are the raw 9-byte blocks exactly as the game
stores them (no header); they are the source of truth.  The .wav next to each one is a
listening aid only and is never read back.
"""
import struct
import wave

BLOCK = 9


def check(data, where):
    """A sample is a whole number of 9-byte blocks; returns the index of the first block
    with the END flag, or None."""
    if len(data) % BLOCK:
        raise ValueError("%s: length %d is not a multiple of 9" % (where, len(data)))
    for i in range(0, len(data), BLOCK):
        if data[i] & 1:
            return i // BLOCK
    return None


def decode(data):
    """Decode BRR blocks to a list of signed 16-bit samples for the WAV previews.
    Follows the S-DSP filter formulas closely but is not checked against hardware;
    no Gaussian interpolation, stops after the first END block."""
    out = []
    p1 = p2 = 0
    for i in range(0, len(data) - BLOCK + 1, BLOCK):
        head = data[i]
        shift, filt = head >> 4, (head >> 2) & 3
        for k in range(16):
            byte = data[i + 1 + k // 2]
            nib = (byte >> 4) if k % 2 == 0 else (byte & 15)
            if nib >= 8:
                nib -= 16
            s = (nib << shift) >> 1 if shift <= 12 else (-2048 if nib < 0 else 0)
            if filt == 1:
                s += p1 - (p1 >> 4)
            elif filt == 2:
                s += (p1 << 1) + ((-((p1 << 1) + p1)) >> 5) - p2 + (p2 >> 4)
            elif filt == 3:
                s += (p1 << 1) + ((-(p1 + (p1 << 2) + (p1 << 3))) >> 6) - p2 + (((p2 << 1) + p2) >> 4)
            s = max(-32768, min(32767, s))
            s = ((s << 1) & 0xFFFF)
            if s >= 0x8000:
                s -= 0x10000
            s >>= 1                      # 15-bit wrap, as the DSP does
            p2, p1 = p1, s
            out.append(max(-32768, min(32767, s << 1)))
        if head & 1:
            break
    return out


def write_wav(path, data, rate=32000):
    pcm = decode(data)
    with wave.open(path, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(struct.pack("<%dh" % len(pcm), *pcm))

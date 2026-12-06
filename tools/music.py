"""合成无版权背景音乐（三角波 pad + 钢琴感琶音 + 轻混响）。

不依赖任何素材文件：纯 numpy 合成，直接写 48k/16bit 立体声 WAV。
"""
from __future__ import annotations

import math
import struct
import wave

import numpy as np

SR = 48000


def _env(n: int, attack: float, decay: float) -> np.ndarray:
    """简单包络：快速淡入 + 指数衰减。"""
    t = np.arange(n) / SR
    a = np.clip(t / max(attack, 1e-4), 0, 1)
    d = np.exp(-t / max(decay, 1e-4))
    return a * d


def _note(freq: float, dur: float, amp: float = 0.2, decay: float = 0.9) -> np.ndarray:
    """钢琴感音符：基频 + 两个泛音，指数衰减。"""
    n = int(SR * dur)
    t = np.arange(n) / SR
    wave_ = (
        np.sin(2 * math.pi * freq * t)
        + 0.35 * np.sin(2 * math.pi * freq * 2 * t)
        + 0.12 * np.sin(2 * math.pi * freq * 3 * t)
    )
    return amp * _env(n, 0.012, decay) * wave_


def _pad(freq: float, dur: float, amp: float = 0.08) -> np.ndarray:
    """柔和 pad：轻微失谐的两个三角波。"""
    n = int(SR * dur)
    t = np.arange(n) / SR
    a = 2 * np.abs(2 * ((t * freq) % 1) - 1) - 1
    b = 2 * np.abs(2 * ((t * freq * 1.003) % 1) - 1) - 1
    return amp * _env(n, 0.6, dur) * (a + b) / 2


def _reverb(x: np.ndarray, taps=(0.09, 0.17, 0.26, 0.37), gains=(0.35, 0.22, 0.14, 0.08)) -> np.ndarray:
    out = x.copy()
    for tap, gain in zip(taps, gains):
        d = int(tap * SR)
        if d < len(x):
            out[d:] += x[:-d] * gain
    return out


def _add(buf: np.ndarray, start_s: float, sig: np.ndarray) -> None:
    """把一段音频叠加到总线上（越界自动截断，避免长度不齐报错）。"""
    s = int(start_s * SR)
    if s >= len(buf) or s < 0:
        return
    n = min(len(sig), len(buf) - s)
    if n > 0:
        buf[s:s + n] += sig[:n]


def render(seconds: float, seed: int = 7) -> np.ndarray:
    """生成一段循环感的环境音乐，返回 (n, 2) 浮点数组。"""
    rnd = np.random.default_rng(seed)
    total = int(SR * seconds)
    buf = np.zeros(total + SR, dtype=np.float64)

    # A 小调走向：Am - F - C - G
    chords = [(220.00, 261.63, 329.63), (174.61, 220.00, 261.63),
              (196.00, 246.94, 329.63), (196.00, 246.94, 293.66)]
    bar = 3.2                       # 每小节秒数（约 75 BPM）
    t0 = 0.0
    idx = 0
    while t0 < seconds:
        chord = chords[idx % len(chords)]
        # pad
        for f in chord:
            _add(buf, t0, _pad(f, bar * 1.05))
        # 琶音（八分音符）
        pattern = [chord[0], chord[2], chord[1], chord[2] * 2, chord[0] * 2, chord[1]]
        for k, f in enumerate(pattern):
            start = t0 + k * (bar / len(pattern))
            amp = 0.16 + float(rnd.uniform(-0.02, 0.02))
            _add(buf, start, _note(f * 2, 1.4, amp=amp, decay=0.7))
        t0 += bar
        idx += 1

    # 低音铺底
    for i, t in enumerate(np.arange(0, seconds, bar)):
        _add(buf, float(t), _pad(chords[i % len(chords)][0] / 2, bar) * 0.9)

    buf = _reverb(buf[:total])

    # 整体淡入淡出 + 归一化
    fade = int(SR * 1.2)
    buf[:fade] *= np.linspace(0, 1, fade)
    buf[-fade:] *= np.linspace(1, 0, fade)
    peak = float(np.max(np.abs(buf))) or 1.0
    buf = buf / peak * 0.72

    # 轻微立体声展开
    left = buf
    right = np.roll(buf, int(SR * 0.01)) * 0.98
    return np.stack([left, right], axis=1)


def write_wav(path: str, seconds: float, seed: int = 7) -> str:
    data = render(seconds, seed=seed)
    pcm = np.clip(data, -1.0, 1.0)
    ints = (pcm * 32767).astype("<i2")
    with wave.open(path, "wb") as fh:
        fh.setnchannels(2)
        fh.setsampwidth(2)
        fh.setframerate(SR)
        fh.writeframes(ints.tobytes())
    return path


if __name__ == "__main__":
    import sys

    secs = float(sys.argv[1]) if len(sys.argv) > 1 else 40
    out = sys.argv[2] if len(sys.argv) > 2 else "music.wav"
    write_wav(out, secs)
    print("written", out, struct.calcsize("h") * 2 * SR * secs / 1e6, "MB approx")

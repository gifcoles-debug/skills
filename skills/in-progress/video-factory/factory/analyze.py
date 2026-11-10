"""Footage analysis: silences, loudness curve, scene cuts, and an LLM-readable transcript."""

from __future__ import annotations

import re
import wave
from pathlib import Path

from .util import TOOLS, fmt_clock, log, run

try:
    import numpy as np
except ImportError:  # numpy ships with faster-whisper; keep analysis importable without it
    np = None


def detect_silences(wav: Path, noise_db: float = -35, min_d: float = 0.4) -> list[list[float]]:
    proc = run([TOOLS["ffmpeg"], "-hide_banner", "-nostdin", "-i", str(wav), "-af",
                f"silencedetect=noise={noise_db}dB:d={min_d}", "-f", "null", "-"], check=False)
    out, start = [], None
    for line in (proc.stderr or "").splitlines():
        m = re.search(r"silence_start: (-?[\d.]+)", line)
        if m:
            start = max(0.0, float(m.group(1)))
        m = re.search(r"silence_end: ([\d.]+)", line)
        if m and start is not None:
            out.append([round(start, 3), round(float(m.group(1)), 3)])
            start = None
    return out


def loudness_curve(wav: Path, hop: float = 0.5) -> list[float]:
    """Loudness in dBFS per `hop` seconds."""
    with wave.open(str(wav), "rb") as wf:
        sr, n = wf.getframerate(), wf.getnframes()
        raw = wf.readframes(n)
    if np is None:
        return []
    data = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
    step = max(1, int(sr * hop))
    usable = (len(data) // step) * step
    if usable == 0:
        return []
    frames = data[:usable].reshape(-1, step)
    rms = np.sqrt(np.mean(frames ** 2, axis=1) + 1e-12)
    return [round(float(x), 1) for x in 20 * np.log10(rms)]


def detect_scenes(src: Path, threshold: float = 0.32) -> list[float]:
    proc = run([TOOLS["ffmpeg"], "-hide_banner", "-nostdin", "-i", str(src), "-an", "-vf",
                f"fps=6,scale=256:-2,select='gt(scene,{threshold})',metadata=print:file=-", "-f", "null", "-"],
               check=False)
    times = []
    for line in (proc.stdout or "").splitlines():
        m = re.search(r"pts_time:([\d.]+)", line)
        if m:
            t = float(m.group(1))
            if not times or t - times[-1] > 1.0:
                times.append(round(t, 2))
    return times


def loud_peaks(curve: list[float], hop: float, top: int = 15) -> list[dict]:
    if not curve or np is None:
        return []
    arr = np.array(curve)
    voiced = arr[arr > -50]
    if len(voiced) < 4:
        return []
    med = float(np.median(voiced))
    win = max(1, int(2 / hop))
    smooth = np.convolve(arr, np.ones(win) / win, mode="same")
    idx = np.argsort(-smooth)
    peaks: list[dict] = []
    for i in idx:
        t = i * hop
        if smooth[i] - med < 4:
            break
        if all(abs(t - p["t"]) > 20 for p in peaks):
            peaks.append({"t": round(t, 1), "db_over": round(float(smooth[i] - med), 1)})
        if len(peaks) >= top:
            break
    return sorted(peaks, key=lambda p: p["t"])


def analyze(src: Path, wav: Path, transcript: dict, meta: dict) -> dict:
    log("  分析停頓、音量、場景切換…")
    hop = 0.5
    silences = detect_silences(wav)
    curve = loudness_curve(wav, hop)
    scenes = detect_scenes(src)
    duration = float(meta["duration"])
    speech = sum(s["end"] - s["start"] for s in transcript.get("segments", []))
    return {
        "duration": duration,
        "width": meta["width"],
        "height": meta["height"],
        "fps": meta["fps"],
        "orientation": meta["orientation"],
        "clips": meta.get("clips", []),
        "speech_ratio": round(min(1.0, speech / max(duration, 0.1)), 3),
        "silences": silences,
        "scenes": scenes,
        "loudness_hop": hop,
        "loudness": curve,
        "peaks": loud_peaks(curve, hop),
        "language": transcript.get("language", ""),
    }


def transcript_markdown(name: str, analysis: dict, transcript: dict, candidates: dict | None = None) -> str:
    segs = transcript.get("segments", [])
    lines = [
        f"# 逐字稿與分析：{name}",
        "",
        f"- 長度：{fmt_clock(analysis['duration'])}（{analysis['duration']:.1f} 秒）",
        f"- 畫面：{analysis['width']}x{analysis['height']}（{'橫式' if analysis['orientation'] == 'landscape' else '直式'}），"
        f"{analysis['fps']} fps",
        f"- 說話佔比：{analysis['speech_ratio'] * 100:.0f}%｜語言：{analysis.get('language') or '未知'}",
        f"- 素材段數：{max(1, len(analysis.get('clips') or []))}",
        "",
        "格式：`[S段落編號 開始秒-結束秒] 文字`。時間是來源影片的秒數。",
        "",
        "## 逐字稿",
        "",
    ]
    scenes = list(analysis.get("scenes") or [])
    clip_starts = [c["start"] for c in (analysis.get("clips") or [])[1:]]
    peaks = {round(p["t"]) for p in analysis.get("peaks") or []}
    prev_end = 0.0
    for i, seg in enumerate(segs):
        gap = seg["start"] - prev_end
        while clip_starts and clip_starts[0] <= seg["start"]:
            lines.append(f"  📎 第 {len(analysis['clips']) - len(clip_starts) + 1} 段素材開始 @ {clip_starts.pop(0):.1f}")
        while scenes and scenes[0] <= seg["start"]:
            t = scenes.pop(0)
            lines.append(f"  🎬 場景切換 @ {t:.1f}")
        if gap >= 1.5:
            lines.append(f"  ⏸ 停頓 {gap:.1f} 秒")
        mark = " 🔊" if any(seg["start"] - 1 <= p <= seg["end"] + 1 for p in peaks) else ""
        lines.append(f"[S{i} {seg['start']:.1f}-{seg['end']:.1f}] {seg['text'].strip()}{mark}")
        prev_end = seg["end"]
    if not segs:
        lines.append("（這支影片沒有偵測到說話，可能是純畫面、音樂或環境音。）")
        if scenes:
            lines.append("")
            lines.append("場景切換時間：" + "、".join(f"{t:.1f}" for t in scenes[:200]))
    if analysis.get("peaks"):
        lines += ["", "## 🔊 音量高點（情緒高點、笑聲、強調）", ""]
        lines += [f"- {fmt_clock(p['t'])}（{p['t']:.1f} 秒）比平常大聲 {p['db_over']} dB" for p in analysis["peaks"]]
    if candidates:
        lines += ["", "## 內建規則挑出的候選（參考用，可以不採用）", ""]
        for key, label in (("shorts", "短片候選"), ("highlights", "精華候選")):
            items = candidates.get(key) or []
            if not items:
                continue
            lines += [f"### {label}", ""]
            for j, c in enumerate(items, 1):
                lines.append(f"{j}. {c['start']:.1f}-{c['end']:.1f}（{c['end'] - c['start']:.0f} 秒）"
                             f"分數 {c.get('score', 0):.1f}：{c.get('preview', '')}")
            lines.append("")
    return "\n".join(lines) + "\n"

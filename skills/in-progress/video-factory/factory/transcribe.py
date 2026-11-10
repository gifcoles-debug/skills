"""Speech-to-text with word timings (faster-whisper / mlx-whisper), SRT import, 繁體 conversion."""

from __future__ import annotations

import os
import platform
import re
import shutil
import subprocess
from functools import lru_cache
from pathlib import Path

from .util import FactoryError, is_wide, log, read_json, write_json

# Phrases Whisper likes to invent over silence/music in Chinese & English.
HALLUCINATIONS = [
    "明鏡", "點點欄目", "Amara", "字幕由", "字幕提供", "訂閱 轉發", "订阅", "請不吝", "优优独播", "優優獨播",
    "感謝觀看", "谢谢观看", "Thanks for watching", "thank you for watching", "中文字幕", "字幕組",
]

PUNCT_ATTACH = set("，。、！？；：」』）》…～,.!?;:")

FILLERS = {"嗯", "呃", "啊", "欸", "額", "恩", "唔", "噢", "喔", "誒", "um", "uh", "erm", "hmm", "uhm", "ah"}

MLX_REPOS = {
    "large-v3-turbo": "mlx-community/whisper-large-v3-turbo",
    "turbo": "mlx-community/whisper-large-v3-turbo",
    "large-v3": "mlx-community/whisper-large-v3-mlx",
    "large": "mlx-community/whisper-large-v3-mlx",
    "medium": "mlx-community/whisper-medium-mlx",
    "small": "mlx-community/whisper-small-mlx",
    "base": "mlx-community/whisper-base-mlx",
    "tiny": "mlx-community/whisper-tiny-mlx",
}


# ── hardware → model recommendation ────────────────────────────────────────

def _ram_gb() -> float:
    try:
        if platform.system() == "Darwin":
            out = subprocess.run(["sysctl", "-n", "hw.memsize"], capture_output=True, text=True).stdout
            return int(out.strip()) / 1024 ** 3
        if platform.system() == "Windows":
            import ctypes

            class MS(ctypes.Structure):
                _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                            ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                            ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                            ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                            ("sullAvailExtendedVirtual", ctypes.c_ulonglong)]
            ms = MS()
            ms.dwLength = ctypes.sizeof(MS)
            ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(ms))
            return ms.ullTotalPhys / 1024 ** 3
        with open("/proc/meminfo") as fh:
            for line in fh:
                if line.startswith("MemTotal"):
                    return int(line.split()[1]) / 1024 ** 2
    except Exception:
        pass
    return 8.0


def _nvidia() -> dict | None:
    if not shutil.which("nvidia-smi"):
        return None
    try:
        out = subprocess.run(["nvidia-smi", "--query-gpu=name,memory.total", "--format=csv,noheader,nounits"],
                             capture_output=True, text=True, timeout=10).stdout.strip().splitlines()
        if out:
            name, mem = [x.strip() for x in out[0].split(",", 1)]
            return {"name": name, "vram_gb": round(float(mem) / 1024, 1)}
    except Exception:
        return None
    return None


def _cuda_usable() -> bool:
    try:
        import ctranslate2
        return ctranslate2.get_cuda_device_count() > 0
    except Exception:
        return False


def _has_module(name: str) -> bool:
    import importlib.util
    return importlib.util.find_spec(name) is not None


@lru_cache(maxsize=1)
def detect_hardware() -> dict:
    system = platform.system()
    machine = platform.machine().lower()
    apple = system == "Darwin" and machine in ("arm64", "aarch64")
    return {
        "os": {"Darwin": "macOS", "Windows": "Windows"}.get(system, system),
        "arch": machine,
        "apple_silicon": apple,
        "cpu_cores": os.cpu_count() or 4,
        "ram_gb": round(_ram_gb(), 1),
        "nvidia": _nvidia(),
        "cuda_ready": _cuda_usable() if _nvidia() else False,
        "mlx_whisper": _has_module("mlx_whisper"),
        "faster_whisper": _has_module("faster_whisper"),
    }


def recommend(hw: dict | None = None) -> dict:
    hw = hw or detect_hardware()
    gpu = hw.get("nvidia")
    if gpu and hw.get("cuda_ready"):
        if gpu["vram_gb"] >= 8:
            return {"engine": "faster-whisper", "model": "large-v3", "device": "cuda", "compute_type": "float16",
                    "reason": f"NVIDIA {gpu['name']}（{gpu['vram_gb']} GB）：用最準的 large-v3"}
        if gpu["vram_gb"] >= 4:
            return {"engine": "faster-whisper", "model": "large-v3-turbo", "device": "cuda", "compute_type": "float16",
                    "reason": f"NVIDIA {gpu['name']}：large-v3-turbo 速度和準確度平衡"}
        return {"engine": "faster-whisper", "model": "medium", "device": "cuda", "compute_type": "int8_float16",
                "reason": "顯卡記憶體較小：medium"}
    if hw.get("apple_silicon"):
        if hw.get("mlx_whisper"):
            return {"engine": "mlx-whisper", "model": "large-v3-turbo", "device": "mps", "compute_type": "float16",
                    "reason": "Apple 晶片＋mlx-whisper：用 GPU 跑 large-v3-turbo，最快"}
        model = "large-v3-turbo" if hw["ram_gb"] >= 16 else "medium" if hw["ram_gb"] >= 8 else "small"
        return {"engine": "faster-whisper", "model": model, "device": "cpu", "compute_type": "int8",
                "reason": "Apple 晶片（建議再裝 mlx-whisper 會快很多）"}
    ram, cores = hw["ram_gb"], hw["cpu_cores"]
    if ram >= 16 and cores >= 8:
        model = "large-v3-turbo"
    elif ram >= 8:
        model = "medium"
    else:
        model = "small"
    return {"engine": "faster-whisper", "model": model, "device": "cpu", "compute_type": "int8",
            "reason": f"一般 CPU（{cores} 核、{ram} GB RAM）"}


def resolve_settings(cfg: dict) -> dict:
    tc = cfg.get("transcribe") or {}
    rec = recommend()
    engine = tc.get("engine") or "auto"
    if engine == "auto":
        engine = rec["engine"]
    model = tc.get("model") or "auto"
    if model == "auto":
        model = rec["model"]
    device = tc.get("device") or "auto"
    compute = tc.get("compute_type") or "auto"
    if engine == "faster-whisper":
        if device == "auto":
            device = rec["device"] if rec["engine"] == "faster-whisper" else "cpu"
        if compute == "auto":
            compute = "float16" if device == "cuda" else "int8"
    return {"engine": engine, "model": model, "device": device, "compute_type": compute}


# ── 繁體 conversion ───────────────────────────────────────────────────────

@lru_cache(maxsize=1)
def _opencc():
    try:
        import opencc
    except ImportError:
        log("⚠️ 沒有安裝 opencc，字幕不會自動轉繁體（pip install opencc）")
        return None
    for name in ("s2twp", "s2twp.json"):
        try:
            return opencc.OpenCC(name)
        except Exception:
            continue
    return None


def to_traditional(text: str) -> str:
    cc = _opencc()
    return cc.convert(text) if cc else text


# ── transcription ──────────────────────────────────────────────────────────

def _clean_words(raw_segments: list[dict], lang: str, traditional: bool) -> list[dict]:
    segments = []
    for seg in raw_segments:
        text = (seg.get("text") or "").strip()
        if not text or any(h.lower() in text.lower() for h in HALLUCINATIONS):
            continue
        words = []
        for w in seg.get("words") or []:
            token = str(w.get("word", ""))
            if not token.strip():
                continue
            if traditional and lang.startswith("zh"):
                token = to_traditional(token)
            s, e = float(w.get("start", seg["start"])), float(w.get("end", seg["end"]))
            words.append({"w": token, "s": round(s, 3), "e": round(max(e, s + 0.02), 3)})
        if not words:
            continue
        if traditional and lang.startswith("zh"):
            text = to_traditional(text)
        segments.append({"start": words[0]["s"], "end": words[-1]["e"], "text": text, "words": words})
    # keep timings monotonic
    last = 0.0
    for seg in segments:
        for w in seg["words"]:
            if w["s"] < last:
                w["s"] = last
            if w["e"] < w["s"]:
                w["e"] = w["s"] + 0.02
            last = w["s"]
        seg["start"], seg["end"] = seg["words"][0]["s"], seg["words"][-1]["e"]
    return segments


def _faster_whisper(wav: Path, settings: dict, lang: str | None, prompt: str | None, duration: float) -> tuple[list, str]:
    try:
        from faster_whisper import WhisperModel
    except ImportError as e:
        raise FactoryError("沒有安裝 faster-whisper（重新執行安裝程式，或 pip install faster-whisper）") from e
    log(f"  載入語音模型 {settings['model']}（{settings['device']}/{settings['compute_type']}），第一次會自動下載…")
    try:
        model = WhisperModel(settings["model"], device=settings["device"], compute_type=settings["compute_type"])
    except Exception as e:
        if settings["device"] != "cpu":
            log(f"  ⚠️ {settings['device']} 無法使用（{e}），改用 CPU")
            model = WhisperModel(settings["model"], device="cpu", compute_type="int8")
        else:
            raise FactoryError(f"語音模型載入失敗（第一次使用要連網下載模型，請確認能連到 huggingface.co）：{e}") from e
    seg_iter, info = model.transcribe(
        str(wav), language=lang, task="transcribe", beam_size=5, word_timestamps=True, vad_filter=True,
        vad_parameters={"min_silence_duration_ms": 400}, initial_prompt=prompt,
        condition_on_previous_text=False,
    )
    out = []
    next_report = 60.0
    for seg in seg_iter:
        out.append({"start": seg.start, "end": seg.end, "text": seg.text,
                    "words": [{"word": w.word, "start": w.start, "end": w.end} for w in (seg.words or [])]})
        if seg.end >= next_report:
            pct = min(99, int(seg.end / max(duration, 1) * 100))
            log(f"  辨識中… {pct}%")
            next_report = seg.end + 60
    return out, info.language or (lang or "")


def _mlx_whisper(wav: Path, settings: dict, lang: str | None, prompt: str | None) -> tuple[list, str]:
    try:
        import mlx_whisper
    except ImportError as e:
        raise FactoryError("沒有安裝 mlx-whisper（pip install mlx-whisper）") from e
    repo = MLX_REPOS.get(settings["model"], settings["model"])
    log(f"  使用 mlx-whisper（{repo}），第一次會自動下載模型…")
    kwargs = dict(path_or_hf_repo=repo, word_timestamps=True, language=lang, initial_prompt=prompt,
                  condition_on_previous_text=False, verbose=None)
    try:
        r = mlx_whisper.transcribe(str(wav), hallucination_silence_threshold=2.0, **kwargs)
    except TypeError:
        r = mlx_whisper.transcribe(str(wav), **kwargs)
    return r.get("segments", []), r.get("language") or (lang or "")


def _srt_segments(srt: Path) -> list[dict]:
    text = srt.read_text(encoding="utf-8-sig", errors="replace").replace("\r\n", "\n")
    blocks = re.split(r"\n\s*\n", text.strip())
    out = []
    tre = re.compile(r"(\d+):(\d+):(\d+)[,.](\d+)\s*-->\s*(\d+):(\d+):(\d+)[,.](\d+)")
    for b in blocks:
        lines = [l for l in b.strip().split("\n") if l.strip()]
        for i, line in enumerate(lines):
            m = tre.search(line)
            if not m:
                continue
            g = [int(x) for x in m.groups()]
            s = g[0] * 3600 + g[1] * 60 + g[2] + g[3] / 10 ** len(m.group(4))
            e = g[4] * 3600 + g[5] * 60 + g[6] + g[7] / 10 ** len(m.group(8))
            body = re.sub(r"<[^>]+>|\{[^}]*\}", "", " ".join(lines[i + 1:])).strip()
            if body and e > s:
                out.append({"start": s, "end": e, "text": body, "words": _spread_words(body, s, e)})
            break
    return out


def _spread_words(text: str, s: float, e: float) -> list[dict]:
    """Split a cue into tokens (each CJK char, or each Latin word) with proportional timings."""
    toks: list[str] = []
    for m in re.finditer(r"[A-Za-z0-9'’\-]+|\S", text):
        t = m.group(0)
        if toks and (t in PUNCT_ATTACH or (len(t) == 1 and not t.isalnum() and not is_wide(t))):
            toks[-1] += t  # punctuation sticks to the previous token
            continue
        if toks and t[0].isascii() and t[0].isalnum() and m.start() > 0 and text[m.start() - 1] == " ":
            t = " " + t
        toks.append(t)
    if not toks:
        return []
    weights = [1.0 if is_wide(t.strip()[0]) else max(1.0, len(t.strip()) * 0.4) for t in toks]
    total = sum(weights) or 1
    out, cur = [], s
    for t, wgt in zip(toks, weights):
        d = (e - s) * wgt / total
        out.append({"word": t, "start": cur, "end": cur + d})
        cur += d
    return out


def transcribe(wav: Path, out_json: Path, cfg: dict, duration: float, srt_hint: Path | None = None) -> dict:
    cached = read_json(out_json)
    if cached:
        return cached
    lang_cfg = str(cfg.get("language") or "zh")
    lang = None if lang_cfg == "auto" else lang_cfg
    traditional = bool(cfg.get("traditional_chinese", True))
    tc = cfg.get("transcribe") or {}
    if srt_hint and srt_hint.exists() and tc.get("use_existing_srt", True):
        log(f"  使用現成字幕檔：{srt_hint.name}")
        raw, detected, engine, model = _srt_segments(srt_hint), lang or "zh", "srt", srt_hint.name
    else:
        settings = resolve_settings(cfg)
        prompt = tc.get("initial_prompt") if (lang or "").startswith("zh") else None
        if settings["engine"] == "mlx-whisper":
            try:
                raw, detected = _mlx_whisper(wav, settings, lang, prompt)
            except FactoryError:
                raise
            except Exception as e:
                log(f"  ⚠️ mlx-whisper 失敗（{e}），改用 faster-whisper")
                settings = {**settings, "engine": "faster-whisper", "device": "cpu", "compute_type": "int8"}
                raw, detected = _faster_whisper(wav, settings, lang, prompt, duration)
        else:
            raw, detected = _faster_whisper(wav, settings, lang, prompt, duration)
        engine, model = settings["engine"], settings["model"]
    detected = detected or "zh"
    segments = _clean_words(raw, detected, traditional)
    data = {"language": detected, "engine": engine, "model": model, "segments": segments}
    write_json(out_json, data)
    n_chars = sum(len(s["text"]) for s in segments)
    log(f"  ✅ 逐字稿完成：{len(segments)} 句、約 {n_chars} 字（{engine} / {model}）")
    return data


def preload_model(cfg: dict) -> str:
    """Download the recommended model ahead of time (used by `vf models --download`)."""
    settings = resolve_settings(cfg)
    if settings["engine"] == "mlx-whisper":
        from huggingface_hub import snapshot_download
        repo = MLX_REPOS.get(settings["model"], settings["model"])
        snapshot_download(repo)
        return repo
    from faster_whisper import WhisperModel
    WhisperModel(settings["model"], device="cpu", compute_type="int8")
    return settings["model"]


def combine_srts(parts: list[tuple[Path, float]], out: Path) -> None:
    """Merge per-clip .srt files into one, shifting each by where its clip starts in the joined source."""
    from .util import fmt_srt_time, write_text
    blocks = []
    for srt, offset in parts:
        for seg in _srt_segments(srt):
            blocks.append((seg["start"] + offset, seg["end"] + offset, seg["text"]))
    blocks.sort()
    write_text(out, "\n".join(f"{i + 1}\n{fmt_srt_time(s)} --> {fmt_srt_time(e)}\n{t}\n"
                              for i, (s, e, t) in enumerate(blocks)))


def flat_words(data: dict) -> list[dict]:
    words = []
    for si, seg in enumerate(data.get("segments", [])):
        for w in seg["words"]:
            words.append({**w, "seg": si})
    return words


def is_filler(token: str) -> bool:
    t = re.sub(r"[\s，。、,.!?！？…~～]+", "", token).lower()
    return t in FILLERS

"""Subtitle building: map words onto the edited timeline, group into cues, write SRT and styled ASS."""

from __future__ import annotations

import platform
import re
import shutil
import subprocess
from functools import lru_cache
from pathlib import Path

from .util import fmt_ass_time, fmt_srt_time, is_wide, text_width, write_text

STRIP_INNER = re.compile(r"[，、,；;：:]")
STRIP_END = re.compile(r"[。．.！!？?…～~，,、；;：:]+$")
SENT_BREAK = tuple("。！？!?；;…")
SOFT_BREAK = tuple("，,、：:")


class Timeline:
    """Pieces of source time laid end to end on the output timeline."""

    def __init__(self) -> None:
        self.pieces: list[tuple[float, float, float]] = []  # (src_start, src_end, out_start)

    def add(self, src_s: float, src_e: float, out_s: float) -> None:
        self.pieces.append((src_s, src_e, out_s))

    def map_word(self, w: dict) -> dict | None:
        best = None
        for s, e, o in self.pieces:
            ov = min(e, w["e"]) - max(s, w["s"])
            if ov > 0 and (best is None or ov > best[0]):
                best = (ov, s, e, o)
        if best is None:
            return None
        ov, s, e, o = best
        if ov < 0.5 * (w["e"] - w["s"]) and ov < 0.08:
            return None
        ws, we = max(w["s"], s), min(w["e"], e)
        return {"w": w["w"], "s": o + (ws - s), "e": o + (we - s)}

    def map_words(self, words: list[dict]) -> list[dict]:
        out = [m for m in (self.map_word(w) for w in words) if m]
        out.sort(key=lambda w: w["s"])
        return out


@lru_cache(maxsize=1)
def default_font() -> str:
    system = platform.system()
    if system == "Darwin":
        return "PingFang TC"
    if system == "Windows":
        return "Microsoft JhengHei"
    if shutil.which("fc-list"):
        try:
            out = subprocess.run(["fc-list", ":lang=zh-tw", "family"], capture_output=True, text=True, timeout=10).stdout
        except Exception:
            out = ""
        for pref in ("Noto Sans CJK TC", "Noto Sans TC", "Source Han Sans TC", "Noto Sans CJK JP", "WenQuanYi Zen Hei"):
            if pref in out:
                return pref
        first = out.strip().splitlines()[:1]
        if first:
            return first[0].split(",")[0].strip()
    return "Sans"


def font_name(cfg: dict) -> str:
    f = str((cfg.get("subtitles") or {}).get("font") or "auto")
    return default_font() if f == "auto" else f


def _join(words: list[dict]) -> str:
    # Whisper puts the space *inside* Latin tokens (" hello"); CJK tokens carry none.
    return re.sub(r"\s+", " ", "".join(w["w"] for w in words)).strip()


def clean_text(text: str, strip_punct: bool) -> str:
    if strip_punct:
        text = STRIP_END.sub("", text.strip())
        text = STRIP_INNER.sub(" ", text)
        text = re.sub(r"[。！？!?…]+", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def _balanced_split(words: list[dict], n: int) -> list[list[dict]]:
    """Split a phrase into n pieces of similar display width, breaking only between words."""
    widths = [text_width(w["w"].strip()) for w in words]
    total = sum(widths) or 1
    pieces, cur, acc, k = [], [], 0.0, 1
    for w, wd in zip(words, widths):
        if cur and k < n and acc + wd / 2 > total * k / n:
            pieces.append(cur)
            cur, k = [], k + 1
        cur.append(w)
        acc += wd
    if cur:
        pieces.append(cur)
    return pieces


def build_cues(words: list[dict], max_width: float, gap_break: float = 0.6, max_dur: float = 5.5,
               min_dur: float = 0.7) -> list[dict]:
    # 1) phrases: break at punctuation and at pauses
    phrases: list[list[dict]] = []
    cur: list[dict] = []
    for w in words:
        if cur and w["s"] - cur[-1]["e"] > gap_break:
            phrases.append(cur)
            cur = []
        cur.append(w)
        if w["w"].strip().endswith(SENT_BREAK + SOFT_BREAK):
            phrases.append(cur)
            cur = []
    if cur:
        phrases.append(cur)
    # 2) glue short comma-phrases back together when they fit on one line
    glued: list[list[dict]] = []
    for ph in phrases:
        if glued:
            prev = glued[-1]
            soft_end = prev[-1]["w"].strip().endswith(SOFT_BREAK)
            close = ph[0]["s"] - prev[-1]["e"] <= 0.35
            fits = text_width(_join(prev + ph)) <= max_width and ph[-1]["e"] - prev[0]["s"] <= max_dur
            if soft_end and close and fits:
                glued[-1] = prev + ph
                continue
        glued.append(ph)
    # 3) phrases that are still too long are split into balanced pieces
    cues: list[dict] = []
    for ph in glued:
        width = text_width(_join(ph))
        dur = ph[-1]["e"] - ph[0]["s"]
        n = max(1, int(-(-width // max_width)), int(-(-dur // max_dur)))
        for piece in (_balanced_split(ph, n) if n > 1 and len(ph) > 1 else [ph]):
            cues.append({"start": piece[0]["s"], "end": piece[-1]["e"], "words": piece})
    # timing polish: minimum duration, small hold after speech, no overlaps
    for i, c in enumerate(cues):
        nxt = cues[i + 1]["start"] if i + 1 < len(cues) else c["end"] + 2
        c["end"] = min(max(c["end"] + 0.25, c["start"] + min_dur), nxt - 0.02)
        if c["end"] <= c["start"]:
            c["end"] = c["start"] + 0.3
    return cues


def write_srt(cues: list[dict], path: Path, strip_punct: bool) -> None:
    out = []
    n = 0
    for c in cues:
        text = clean_text(_join(c["words"]), strip_punct)
        if not text:
            continue
        n += 1
        out.append(f"{n}\n{fmt_srt_time(c['start'])} --> {fmt_srt_time(c['end'])}\n{text}\n")
    write_text(path, "\n".join(out))


def ass_color(hex_color: str, alpha: int = 0) -> str:
    h = (hex_color or "#FFFFFF").lstrip("#")
    if len(h) != 6:
        h = "FFFFFF"
    r, g, b = h[0:2], h[2:4], h[4:6]
    return f"&H{alpha:02X}{b}{g}{r}".upper()


def ass_escape(text: str) -> str:
    return text.replace("\\", "＼").replace("{", "｛").replace("}", "｝").replace("\n", "\\N")


def _wrap(text: str, max_width: float) -> str:
    """Break a title into balanced lines no wider than max_width."""
    if text_width(text) <= max_width:
        return text
    lines, cur = [], ""
    for ch in text:
        if text_width(cur + ch) > max_width and cur:
            lines.append(cur)
            cur = ch.lstrip()
        else:
            cur += ch
    if cur:
        lines.append(cur)
    return "\\N".join(ass_escape(l) for l in lines[:3])


class AssWriter:
    def __init__(self, w: int, h: int, font: str) -> None:
        self.w, self.h, self.font = w, h, font
        self.styles: list[str] = []
        self.events: list[str] = []

    def style(self, name: str, size: float, primary: str = "#FFFFFF", secondary: str = "#FFFFFF",
              outline_color: str = "#000000", back: str = "#000000", back_alpha: int = 128, bold: bool = True,
              border_style: int = 1, outline: float = 3.0, shadow: float = 1.0, align: int = 2, margin_v: int = 40,
              margin_lr: int = 40) -> None:
        self.styles.append(
            f"Style: {name},{self.font},{int(size)},{ass_color(primary)},{ass_color(secondary)},"
            f"{ass_color(outline_color)},{ass_color(back, back_alpha)},{-1 if bold else 0},0,0,0,100,100,0,0,"
            f"{border_style},{outline:.1f},{shadow:.1f},{align},{margin_lr},{margin_lr},{margin_v},1")

    def event(self, start: float, end: float, style: str, text: str, layer: int = 0) -> None:
        if end - start < 0.05:
            return
        self.events.append(f"Dialogue: {layer},{fmt_ass_time(start)},{fmt_ass_time(end)},{style},,0,0,0,,{text}")

    def save(self, path: Path) -> None:
        head = (
            "[Script Info]\nScriptType: v4.00+\n"
            f"PlayResX: {self.w}\nPlayResY: {self.h}\nWrapStyle: 2\nScaledBorderAndShadow: yes\nYCbCr Matrix: TV.709\n\n"
            "[V4+ Styles]\nFormat: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
            "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, "
            "Alignment, MarginL, MarginR, MarginV, Encoding\n"
        )
        body = "\n".join(self.styles) + "\n\n[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
        write_text(path, head + body + "\n".join(self.events) + "\n")


def long_form_ass(path: Path, w: int, h: int, cues: list[dict], cfg: dict, title: str | None,
                  burn_subs: bool) -> None:
    sc = cfg.get("subtitles") or {}
    scale = float(sc.get("size", 1.0))
    short = min(w, h)
    ass = AssWriter(w, h, font_name(cfg))
    ass.style("Sub", short * 0.058 * scale, outline=short * 0.0035 + 1, shadow=1.2, margin_v=int(h * 0.055))
    ass.style("Title", short * 0.095, outline=short * 0.004 + 1, shadow=2, align=5, margin_v=0)
    if title and cfg["long"].get("title_card", True):
        ass.event(0.15, 3.4, "Title", "{\\fad(350,450)}" + _wrap(ass_escape(title), 14 if w >= h else 9))
    if burn_subs:
        strip = bool(sc.get("strip_punctuation", True))
        for c in cues:
            text = clean_text(_join(c["words"]), strip)
            if text:
                ass.event(c["start"], c["end"], "Sub", ass_escape(text))
    ass.save(path)


def short_form_ass(path: Path, w: int, h: int, words: list[dict], cfg: dict, hook: str | None,
                   duration: float, title_override: dict | None = None) -> None:
    sc = cfg.get("subtitles") or {}
    shc = cfg["shorts"]
    scale = float(sc.get("size", 1.0))
    ass = AssWriter(w, h, font_name(cfg))
    size = w * 0.085 * scale
    style = str(shc.get("caption_style") or "karaoke")
    hi = shc.get("caption_color") or "#FFE600"
    if style == "karaoke":
        ass.style("Cap", size, primary=hi, secondary="#FFFFFF", outline=w * 0.007 + 2, shadow=2, align=2,
                  margin_v=int(h * 0.27))
    else:
        ass.style("Cap", size, primary="#FFFFFF", outline=w * 0.007 + 2, shadow=2, align=2, margin_v=int(h * 0.27))
    box = shc.get("title_box_color") or "#E5262B"
    ass.style("Hook", w * 0.072, primary=shc.get("title_color") or "#FFFFFF", outline_color=box, back=box, back_alpha=0,
              border_style=3, outline=w * 0.018, shadow=0, align=8, margin_v=int(h * 0.12), margin_lr=int(w * 0.06))
    if hook and shc.get("hook_title", True):
        ass.event(0.0, duration, "Hook", "{\\fad(200,0)}" + _wrap(ass_escape(hook), 9), layer=1)
    max_w = float(sc.get("max_chars_portrait", 8))
    cues = build_cues(words, max_w, gap_break=0.45, max_dur=2.6, min_dur=0.35)
    strip = bool(sc.get("strip_punctuation", True))
    for c in cues:
        if style == "karaoke":
            parts = []
            for i, wd in enumerate(c["words"]):
                nxt = c["words"][i + 1]["s"] if i + 1 < len(c["words"]) else c["end"]
                cs = max(1, int(round((nxt - wd["s"]) * 100)))
                lead = " " if (i > 0 and wd["w"][:1].isspace()) else ""
                token = lead + clean_text(wd["w"], strip)
                parts.append(f"{{\\k{cs}}}{ass_escape(token)}")  # empty syllables keep the timing intact
            text = "".join(parts)
            if not re.sub(r"\{[^}]*\}", "", text).strip():
                continue
            ass.event(c["start"], c["end"], "Cap", "{\\fscx92\\fscy92\\t(0,90,\\fscx100\\fscy100)}" + text)
        else:
            text = clean_text(_join(c["words"]), strip)
            if not text:
                continue
            anim = "{\\fad(60,0)\\fscx80\\fscy80\\t(0,110,\\fscx100\\fscy100)}" if style == "pop" else ""
            ass.event(c["start"], c["end"], "Cap", anim + ass_escape(text))
    ass.save(path)


def reel_title_ass(path: Path, w: int, h: int, title: str, cfg: dict) -> None:
    ass = AssWriter(w, h, font_name(cfg))
    ass.style("Title", min(w, h) * 0.09, outline=min(w, h) * 0.004 + 1, shadow=2, align=5, margin_v=0)
    ass.event(0.1, 2.8, "Title", "{\\fad(300,400)}" + _wrap(ass_escape(title), 14 if w >= h else 9))
    ass.save(path)

"""Rendering: long-form edit, vertical shorts, highlight reel — one ffmpeg pass each."""

from __future__ import annotations

import hashlib
import shutil
from pathlib import Path

from . import captions
from .media import (AUDIO_ARGS, FINAL_ARGS, apply_look, even, filter_script_args, look_chain, media_duration,
                    safe_transition, venc_args, video_info)
from .plan import assign_chapters, intersect, keep_ranges
from .transcribe import flat_words
from .util import FactoryError, ffmpeg, log, write_text

MUSIC_EXTS = {".mp3", ".m4a", ".wav", ".aac", ".flac", ".ogg"}
FONT_EXTS = {".ttf", ".otf", ".ttc"}


def fq(t: float, fps: int) -> float:
    return round(t * fps) / fps


class Graph:
    def __init__(self) -> None:
        self.lines: list[str] = []
        self.inputs: list[list[str]] = []

    def add_input(self, args: list[str]) -> int:
        self.inputs.append([str(a) for a in args])
        return len(self.inputs) - 1

    def append(self, line: str) -> None:
        self.lines.append(line)

    def __iadd__(self, line: str):
        self.lines.append(line)
        return self

    def input_args(self) -> list[str]:
        return [a for inp in self.inputs for a in inp]

    def script(self) -> str:
        return ";\n".join(self.lines)


class Sequence:
    def __init__(self, v: str, a: str, duration: float, timeline: captions.Timeline, group_starts: list[float]):
        self.v, self.a, self.duration, self.timeline, self.group_starts = v, a, duration, timeline, group_starts


def build_sequence(g: Graph, groups: list[list[list[float]]], fps: int, transitions: list[str], tdur: float,
                   offset: float, v_in: str, a_in: str, tag: str) -> Sequence:
    """trim+concat each group of source ranges, then join groups with xfade/acrossfade (or plain concat)."""
    half = 0.25 / fps
    qgroups = []
    for grp in groups:
        q = []
        for s, e in grp:
            qs, qe = fq(s - offset, fps), fq(e - offset, fps)
            if qe - qs >= 2 / fps:
                q.append((qs, qe))
        if q:
            qgroups.append(q)
    if not qgroups:
        raise FactoryError("沒有可以用的片段（可能整段都被判定為停頓）")
    # groups too short for a transition are folded into their neighbour
    if tdur > 0:
        merged = [qgroups[0]]
        for grp in qgroups[1:]:
            glen = sum(e - s for s, e in grp)
            plen = sum(e - s for s, e in merged[-1])
            if glen < tdur * 2 + 0.2 or plen < tdur * 2 + 0.2:
                merged[-1] = merged[-1] + grp
            else:
                merged.append(grp)
        qgroups = merged
    n = sum(len(grp) for grp in qgroups)
    if n == 1:
        g += f"[{v_in}]null[{tag}v0]"
        g += f"[{a_in}]anull[{tag}a0]"
    else:
        g += f"[{v_in}]split={n}" + "".join(f"[{tag}v{i}]" for i in range(n))
        g += f"[{a_in}]asplit={n}" + "".join(f"[{tag}a{i}]" for i in range(n))
    timeline = captions.Timeline()
    group_labels = []
    group_lens = []
    idx = 0
    for gi, grp in enumerate(qgroups):
        seg_labels = []
        for s, e in grp:
            d = e - s
            fade = min(0.012, d / 4)
            g += f"[{tag}v{idx}]trim=start={s - half:.6f}:end={e - half:.6f},setpts=PTS-STARTPTS[{tag}sv{idx}]"
            g += (f"[{tag}a{idx}]atrim=start={s:.6f}:end={e:.6f},asetpts=PTS-STARTPTS,"
                  f"afade=t=in:d={fade:.3f},afade=t=out:st={max(0, d - fade):.6f}:d={fade:.3f}[{tag}sa{idx}]")
            seg_labels.append((f"{tag}sv{idx}", f"{tag}sa{idx}", s, e))
            idx += 1
        if len(seg_labels) == 1:
            gv, ga = seg_labels[0][0], seg_labels[0][1]
        else:
            gv, ga = f"{tag}gv{gi}", f"{tag}ga{gi}"
            g += "".join(f"[{v}][{a}]" for v, a, _, _ in seg_labels) + f"concat=n={len(seg_labels)}:v=1:a=1[{gv}][{ga}]"
        group_labels.append((gv, ga, grp))
        group_lens.append(sum(e - s for s, e in grp))

    acc_v, acc_a = group_labels[0][0], group_labels[0][1]
    acc_len = group_lens[0]
    starts = [0.0]
    for gi in range(1, len(group_labels)):
        gv, ga, _ = group_labels[gi]
        glen = group_lens[gi]
        trans = transitions[(gi - 1) % len(transitions)] if transitions else "none"
        nv, na = f"{tag}xv{gi}", f"{tag}xa{gi}"
        if trans != "none" and tdur > 0:
            off = acc_len - tdur
            g += f"[{acc_v}]settb=AVTB[{tag}tb{gi}a];[{gv}]settb=AVTB[{tag}tb{gi}b]"
            g += f"[{tag}tb{gi}a][{tag}tb{gi}b]xfade=transition={trans}:duration={tdur:.3f}:offset={off:.6f}[{nv}]"
            g += f"[{acc_a}][{ga}]acrossfade=d={tdur:.3f}:c1=tri:c2=tri[{na}]"
            starts.append(acc_len - tdur)
            acc_len = acc_len + glen - tdur
        else:
            g += f"[{acc_v}][{acc_a}][{gv}][{ga}]concat=n=2:v=1:a=1[{nv}][{na}]"
            starts.append(acc_len)
            acc_len += glen
        acc_v, acc_a = nv, na
    for gi, (_, _, grp) in enumerate(group_labels):
        out = starts[gi]
        for s, e in grp:
            timeline.add(s + offset, e + offset, out)
            out += e - s
    return Sequence(acc_v, acc_a, acc_len, timeline, starts)


def pad_boundaries(groups: list[list[list[float]]], tdur: float, words: list[dict]) -> None:
    """Borrow silence from the gap at each chapter boundary so the crossfade never overlaps two voices.

    Only true silence is borrowed: the padding stops short of any word (e.g. a removed "嗯")."""
    for k in range(len(groups) - 1):
        prev_end, nxt = groups[k][-1][1], groups[k + 1][0][0]
        if nxt <= prev_end:
            continue
        inside = [w for w in words if w["e"] > prev_end and w["s"] < nxt]
        room_after = (min(w["s"] for w in inside) - prev_end - 0.05) if inside else (nxt - prev_end) / 2
        room_before = (nxt - max(w["e"] for w in inside) - 0.05) if inside else (nxt - prev_end) / 2
        ext_a = max(0.0, min(tdur, room_after, (nxt - prev_end) / 2))
        ext_b = max(0.0, min(tdur, room_before, (nxt - prev_end) / 2))
        groups[k][-1][1] = prev_end + ext_a
        groups[k + 1][0][0] = nxt - ext_b


def silent_clip_spans(analysis: dict, transcript: dict) -> list[list[float]]:
    """In multi-clip projects, clips nobody talks in are b-roll: keep them whole."""
    clips = analysis.get("clips") or []
    if len(clips) < 2:
        return []
    words = flat_words(transcript)
    out = []
    for c in clips:
        if not any(w["e"] > c["start"] and w["s"] < c["end"] for w in words):
            out.append([float(c["start"]), float(c["end"])])
    return out


def split_broll(groups, chap_of, broll):
    """Give each b-roll range its own group so it gets a transition in and out."""
    if not broll:
        return groups, chap_of, [False] * len(groups)
    out: list[tuple[list, int, bool]] = []
    for grp, ci in zip(groups, chap_of):
        cur: list = []
        for r in grp:
            if any(b[0] - 0.05 <= r[0] and r[1] <= b[1] + 0.05 for b in broll):
                if cur:
                    out.append((cur, ci, False))
                    cur = []
                out.append(([r], ci, True))
            else:
                cur.append(r)
        if cur:
            out.append((cur, ci, False))
    return [o[0] for o in out], [o[1] for o in out], [o[2] for o in out]


# ── assets ─────────────────────────────────────────────────────────────────

def pick_music(cfg: dict, assets: Path | None, seed: str, enabled: bool) -> Path | None:
    if not enabled:
        return None
    m = str((cfg.get("audio") or {}).get("music") or "auto")
    if m in ("off", "none", "false", "False"):
        return None
    if m != "auto":
        p = Path(m).expanduser()
        if not p.is_absolute() and assets:
            p = assets / "音樂" / m
        return p if p.exists() else None
    if not assets or not (assets / "音樂").exists():
        return None
    files = sorted(p for p in (assets / "音樂").iterdir() if p.suffix.lower() in MUSIC_EXTS and not p.name.startswith("."))
    if not files:
        return None
    h = int(hashlib.md5(seed.encode("utf-8")).hexdigest(), 16)
    return files[h % len(files)]


def find_logo(cfg: dict, assets: Path | None) -> Path | None:
    v = str((cfg.get("branding") or {}).get("logo") or "auto")
    if v in ("off", "none", "false", "False"):
        return None
    if v != "auto":
        p = Path(v).expanduser()
        if not p.is_absolute() and assets:
            p = assets / v
        return p if p.exists() else None
    if not assets:
        return None
    for name in ("logo.png", "Logo.png", "LOGO.png", "logo.webp", "logo.jpg"):
        if (assets / name).exists():
            return assets / name
    return None


def find_bumper(cfg: dict, assets: Path | None, key: str, names: list[str]) -> Path | None:
    v = str((cfg.get("branding") or {}).get(key) or "auto")
    if v in ("off", "none", "false", "False"):
        return None
    folder = assets / "片頭片尾" if assets else None
    if v != "auto":
        p = Path(v).expanduser()
        if not p.is_absolute() and folder:
            p = folder / v
        return p if p.exists() else None
    if not folder or not folder.exists():
        return None
    for n in names:
        for ext in (".mp4", ".mov", ".m4v"):
            if (folder / f"{n}{ext}").exists():
                return folder / f"{n}{ext}"
    return None


def prepare_fonts(assets: Path | None, workdir: Path) -> str:
    """Copy custom fonts next to the .ass file and return the subtitles filter's fontsdir option."""
    if not assets or not (assets / "字型").exists():
        return ""
    fonts = [p for p in (assets / "字型").iterdir() if p.suffix.lower() in FONT_EXTS]
    if not fonts:
        return ""
    dst = workdir / "fonts"
    dst.mkdir(exist_ok=True)
    for f in fonts:
        if not (dst / f.name).exists():
            shutil.copyfile(f, dst / f.name)
    return ":fontsdir=fonts"


def add_logo(g: Graph, v: str, logo: Path | None, w: int, h: int, cfg: dict, tag: str) -> str:
    if not logo:
        return v
    bc = cfg.get("branding") or {}
    lw = even(w * float(bc.get("logo_width", 0.12)))
    m = int(min(w, h) * 0.035)
    pos = {"top-right": f"W-w-{m}:{m}", "top-left": f"{m}:{m}", "bottom-right": f"W-w-{m}:H-h-{m}",
           "bottom-left": f"{m}:H-h-{m}"}.get(str(bc.get("logo_position") or "top-right"), f"W-w-{m}:{m}")
    idx = g.add_input(["-i", str(logo)])
    g += f"[{idx}:v]scale={lw}:-1,format=rgba,colorchannelmixer=aa=0.85[{tag}logo]"
    g += f"[{v}][{tag}logo]overlay={pos}:format=auto[{tag}vlogo]"
    return f"{tag}vlogo"


def add_music(g: Graph, a: str, music: Path | None, duration: float, cfg: dict, mode: str, tag: str) -> str:
    if not music or mode == "original":
        return a
    ac = cfg.get("audio") or {}
    vol = float(ac.get("music_volume", 0.12)) if mode == "mix" else 0.9
    idx = g.add_input(["-stream_loop", "-1", "-i", str(music)])
    fade_out = max(0.0, duration - 2.5)
    g += (f"[{idx}:a]aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo,volume={vol:.3f},"
          f"atrim=duration={duration:.3f},afade=t=in:d=1,afade=t=out:st={fade_out:.3f}:d=2.5[{tag}bgm]")
    if mode == "music":
        return f"{tag}bgm"
    if ac.get("ducking", True):
        g += f"[{a}]asplit=2[{tag}sc][{tag}vo]"
        g += f"[{tag}bgm][{tag}sc]sidechaincompress=threshold=0.03:ratio=8:attack=20:release=400[{tag}duck]"
        g += f"[{tag}vo][{tag}duck]amix=inputs=2:duration=first:dropout_transition=0:normalize=0[{tag}mix]"
    else:
        g += f"[{a}][{tag}bgm]amix=inputs=2:duration=first:dropout_transition=0:normalize=0[{tag}mix]"
    return f"{tag}mix"


def finish_audio(g: Graph, a: str, cfg: dict, tag: str) -> str:
    lufs = float((cfg.get("audio") or {}).get("loudness", -14))
    g += f"[{a}]loudnorm=I={lufs:.1f}:TP=-1.5:LRA=11,aresample=48000,aformat=channel_layouts=stereo[{tag}aout]"
    return f"{tag}aout"


def encode(g: Graph, v: str, a: str, out: Path, cfg: dict, w: int, h: int, workdir: Path, label: str) -> Path:
    script = workdir / f"{out.stem}.filter.txt"
    write_text(script, g.script())
    g_v = f"[{v}]"
    args = [*g.input_args(), *filter_script_args(script.name), "-map", g_v, "-map", f"[{a}]",
            *venc_args(cfg, w, h), *AUDIO_ARGS, *FINAL_ARGS, out.name]
    log(f"  🎞️ 算圖：{label}…")
    ffmpeg(args, cwd=workdir)
    return out


# ── reframing to vertical ──────────────────────────────────────────────────

def face_center(src: Path, ranges: list[list[float]]) -> float | None:
    """Median horizontal face position (0..1) across sampled frames, or None."""
    try:
        import cv2
    except ImportError:
        return None
    cascade_file = Path(getattr(getattr(cv2, "data", None), "haarcascades", "") or "") / "haarcascade_frontalface_default.xml"
    if not cascade_file.exists():
        return None
    cascade = cv2.CascadeClassifier(str(cascade_file))
    total = sum(e - s for s, e in ranges)
    if total <= 0:
        return None
    n = 14
    times = []
    for k in range(n):
        target = (k + 0.5) * total / n
        acc = 0.0
        for s, e in ranges:
            if acc + (e - s) >= target:
                times.append(s + (target - acc))
                break
            acc += e - s
    cap = cv2.VideoCapture(str(src))
    hits = []
    try:
        for t in times:
            cap.set(cv2.CAP_PROP_POS_MSEC, t * 1000)
            ok, frame = cap.read()
            if not ok or frame is None:
                continue
            fh, fw = frame.shape[:2]
            scale = 480 / fw
            small = cv2.resize(frame, (480, max(1, int(fh * scale))))
            gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)
            faces = cascade.detectMultiScale(gray, scaleFactor=1.1, minNeighbors=5, minSize=(28, 28))
            if len(faces):
                x, y, fw_, fh_ = max(faces, key=lambda f: f[2] * f[3])
                hits.append((x + fw_ / 2) / 480)
    finally:
        cap.release()
    if len(hits) < max(2, int(len(times) * 0.3)):
        return None
    hits.sort()
    return hits[len(hits) // 2]


def to_vertical(g: Graph, v: str, src_w: int, src_h: int, out_w: int, out_h: int, mode: str, center: float | None,
                tag: str) -> str:
    if src_w * 16 <= src_h * 9 + 8:  # already vertical
        g += (f"[{v}]scale={out_w}:{out_h}:force_original_aspect_ratio=decrease,"
              f"pad={out_w}:{out_h}:(ow-iw)/2:(oh-ih)/2:color=black,setsar=1[{tag}vert]")
        return f"{tag}vert"
    if mode == "blur":
        g += f"[{v}]split=2[{tag}bgs][{tag}fgs]"
        g += (f"[{tag}bgs]scale={out_w}:{out_h}:force_original_aspect_ratio=increase,crop={out_w}:{out_h},"
              f"boxblur=28:4,eq=brightness=-0.08[{tag}bg]")
        g += f"[{tag}fgs]scale={out_w}:-2[{tag}fg]"
        g += f"[{tag}bg][{tag}fg]overlay=(W-w)/2:(H-h)/2,setsar=1[{tag}vert]"
        return f"{tag}vert"
    cw = even(src_h * 9 / 16)
    cx = 0.5 if center is None else center
    x = int(min(max(0, cx * src_w - cw / 2), src_w - cw))
    x -= x % 2
    g += f"[{v}]crop={cw}:{src_h}:{x}:0,scale={out_w}:{out_h}:flags=lanczos,setsar=1[{tag}vert]"
    return f"{tag}vert"


def vertical_size(cfg: dict) -> tuple[int, int]:
    w = even(min(1080, int(cfg["video"].get("resolution") or 1080)))
    return w, even(w * 16 / 9)


# ── the three products ─────────────────────────────────────────────────────

def render_long(source: Path, workdir: Path, plan: dict, transcript: dict, analysis: dict, cfg: dict,
                assets: Path | None) -> dict | None:
    lc = cfg["long"]
    duration = analysis["duration"]
    fps = int(analysis["fps"])
    w, h = analysis["width"], analysis["height"]
    broll = silent_clip_spans(analysis, transcript)
    ranges = keep_ranges(transcript, duration, lc.get("pace", "normal"), lc.get("remove_fillers", True),
                         plan.get("removes"), keep_always=broll)
    if not ranges:
        log("  ⚠️ 長片沒有可用片段，略過")
        return None
    chapters = plan.get("chapters") if lc.get("chapters", True) else None
    chapters = sorted(chapters or [{"start": 0.0, "title": ""}], key=lambda c: float(c["start"]))
    groups = assign_chapters(ranges, chapters)
    # chapter index of each group (decided before any padding moves the boundaries)
    chap_of = [max([i for i, c in enumerate(chapters) if float(c["start"]) <= grp[0][0] + 0.05] or [0])
               for grp in groups]
    groups, chap_of, is_broll = split_broll(groups, chap_of, broll)
    trans = str(lc.get("transition") or "none")
    tdur = float(lc.get("transition_duration", 0.6)) if trans != "none" else 0.0
    trans = safe_transition(trans) if trans != "none" else "none"
    if tdur > 0:
        pad_boundaries(groups, tdur, flat_words(transcript))
    g = Graph()
    g.add_input(["-i", str(source)])
    seq = build_sequence(g, groups, fps, [trans], tdur, 0.0, "0:v", "0:a", "L")
    look = look_chain(cfg, workdir, assets)
    apply_look(g, seq.v, "Llooked", look, "L")
    v = "Llooked"
    mode = str(lc.get("subtitles") or "burn")
    words = seq.timeline.map_words(flat_words(transcript))
    max_w = float(cfg["subtitles"].get("max_chars_landscape", 18)) if w >= h else \
        float(cfg["subtitles"].get("max_chars_portrait", 8)) * 1.5
    cues = captions.build_cues(words, max_w)
    strip = bool(cfg["subtitles"].get("strip_punctuation", True))
    srt_path = None
    if mode in ("burn", "file") and cues:
        srt_path = workdir / "長片.srt"
        captions.write_srt(cues, srt_path, strip)
    title = (plan.get("title") or "").strip() if lc.get("title_card", True) else ""
    if (mode == "burn" and cues) or title:
        captions.long_form_ass(workdir / "long.ass", w, h, cues, cfg, title, burn_subs=(mode == "burn"))
        g += f"[{v}]subtitles=long.ass{prepare_fonts(assets, workdir)}[Lsubs]"
        v = "Lsubs"
    v = add_logo(g, v, find_logo(cfg, assets), w, h, cfg, "L")
    a = add_music(g, seq.a, pick_music(cfg, assets, plan.get("name", "") + "long", bool(cfg["audio"].get("long_music"))),
                  seq.duration, cfg, "mix", "L")
    # intro / outro bumpers
    intro = find_bumper(cfg, assets, "intro", ["片頭", "intro", "Intro"])
    outro = find_bumper(cfg, assets, "outro", ["片尾", "outro", "Outro"])
    intro_len = 0.0
    if intro or outro:
        parts = []
        for key, path in (("in", intro), ("main", None), ("out", outro)):
            if key == "main":
                parts.append((v, a))
                continue
            if not path:
                continue
            info = video_info(path)
            idx = g.add_input(["-i", str(path)])
            g += (f"[{idx}:v]scale={w}:{h}:force_original_aspect_ratio=decrease,pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,"
                  f"fps={fps},setsar=1,format=yuv420p[L{key}v]")
            if info["has_audio"]:
                g += f"[{idx}:a]aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo[L{key}a]"
            else:
                sidx = g.add_input(["-f", "lavfi", "-t", f"{info['duration']:.3f}", "-i", "anullsrc=r=48000:cl=stereo"])
                g += f"[{sidx}:a]aformat=sample_fmts=fltp:channel_layouts=stereo[L{key}a]"
            parts.append((f"L{key}v", f"L{key}a"))
            if key == "in":
                intro_len = info["duration"]
        g += f"[{v}]format=yuv420p[Lmainv]"
        parts = [("Lmainv", pa) if pv == v else (pv, pa) for pv, pa in parts]
        g += "".join(f"[{pv}][{pa}]" for pv, pa in parts) + f"concat=n={len(parts)}:v=1:a=1[Lbv][Lba]"
        v, a = "Lbv", "Lba"
    a = finish_audio(g, a, cfg, "L")
    out = encode(g, v, a, workdir / "long.mp4", cfg, w, h, workdir, "長片")
    # chapter times on the output timeline
    chapter_marks = []
    if lc.get("chapters", True) and plan.get("chapters"):
        seen = set()
        for grp, ci, br in zip(groups, chap_of, is_broll):
            if br or ci in seen:
                continue
            seen.add(ci)
            src = grp[0][0]
            m = seq.timeline.map_word({"w": "", "s": src, "e": src + 0.05})
            chapter_marks.append({"time": (m["s"] if m else 0.0) + intro_len, "title": chapters[ci].get("title", ""),
                                  "src": src})
        if chapter_marks:
            chapter_marks[0]["time"] = 0.0
    kept = sum(e - s for s, e in ranges)
    return {"video": out, "srt": srt_path, "duration": media_duration(out), "source_kept": kept,
            "chapters": chapter_marks, "cuts": len(ranges)}


def render_short(k: int, short: dict, source: Path, workdir: Path, plan: dict, transcript: dict, analysis: dict,
                 cfg: dict, assets: Path | None) -> dict | None:
    sc = cfg["shorts"]
    duration = analysis["duration"]
    fps = int(analysis["fps"])
    w, h = analysis["width"], analysis["height"]
    s, e = float(short["start"]), float(short["end"])
    ranges = []
    if transcript.get("segments") and analysis.get("speech_ratio", 0) >= 0.15:
        all_keep = keep_ranges(transcript, duration, sc.get("pace", "tight"), cfg["long"].get("remove_fillers", True),
                               plan.get("removes"), keep_always=silent_clip_spans(analysis, transcript))
        ranges = intersect(all_keep, s, e)
    if not ranges:
        ranges = [[s, e]]
    offset = fq(max(0.0, ranges[0][0] - 1.0), fps)
    span = ranges[-1][1] - offset + 1.0
    g = Graph()
    g.add_input(["-ss", f"{offset:.6f}", "-t", f"{span:.3f}", "-i", str(source)])
    tag = f"S{k}"
    seq = build_sequence(g, [ranges], fps, [], 0.0, offset, "0:v", "0:a", tag)
    ow, oh = vertical_size(cfg)
    mode = str(sc.get("reframe") or "smart")
    center = face_center(source, ranges) if mode == "smart" and w > h else None
    if mode == "smart" and w > h:
        log(f"  {'👤 追蹤到人臉，自動構圖' if center is not None else '沒追蹤到人臉，置中裁切'}")
    v = to_vertical(g, seq.v, w, h, ow, oh, "blur" if mode == "blur" else "crop", center, tag)
    apply_look(g, v, f"{tag}looked", look_chain(cfg, workdir, assets), tag)
    v = f"{tag}looked"
    words = seq.timeline.map_words(flat_words(transcript))
    ass_name = f"short{k + 1}.ass"
    captions.short_form_ass(workdir / ass_name, ow, oh, words, cfg, short.get("hook") or short.get("title"),
                            seq.duration)
    g += f"[{v}]subtitles={ass_name}{prepare_fonts(assets, workdir)}[{tag}subs]"
    v = add_logo(g, f"{tag}subs", find_logo(cfg, assets), ow, oh, cfg, tag)
    music = pick_music(cfg, assets, f"{plan.get('name', '')}short{k}", bool(cfg["audio"].get("shorts_music", True)))
    a = add_music(g, seq.a, music, seq.duration, cfg, "mix", tag)
    a = finish_audio(g, a, cfg, tag)
    out = encode(g, v, a, workdir / f"short{k + 1}.mp4", cfg, ow, oh, workdir, f"短片 {k + 1}")
    srt = workdir / f"short{k + 1}.srt"
    captions.write_srt(captions.build_cues(words, float(cfg["subtitles"].get("max_chars_portrait", 8)) * 1.5), srt,
                       bool(cfg["subtitles"].get("strip_punctuation", True)))
    return {"video": out, "srt": srt, "duration": media_duration(out), "short": short}


def render_highlights(source: Path, workdir: Path, plan: dict, analysis: dict, cfg: dict,
                      assets: Path | None) -> dict | None:
    hc = cfg["highlights"]
    clips = (plan.get("highlights") or {}).get("clips") or []
    if not clips:
        return None
    fps = int(analysis["fps"])
    w, h = analysis["width"], analysis["height"]
    clips = sorted(clips, key=lambda c: c["start"])
    offset = fq(max(0.0, clips[0]["start"] - 1.0), fps)
    span = clips[-1]["end"] - offset + 1.0
    g = Graph()
    g.add_input(["-ss", f"{offset:.6f}", "-t", f"{span:.3f}", "-i", str(source)])
    transitions = [safe_transition(t) for t in (hc.get("transitions") or ["fade"])] or ["fade"]
    tdur = float(hc.get("transition_duration", 0.5))
    spans = [[float(c["start"]), float(c["end"])] for c in clips]
    for i, sp in enumerate(spans):  # give each clip a little air so crossfades don't clip words
        lo = 0.0 if i == 0 else (clips[i - 1]["end"] + sp[0]) / 2
        hi = analysis["duration"] if i + 1 == len(spans) else (sp[1] + clips[i + 1]["start"]) / 2
        sp[0], sp[1] = max(lo, sp[0] - tdur / 2), min(hi, sp[1] + tdur / 2)
    offset = fq(max(0.0, spans[0][0] - 1.0), fps)
    g.inputs[0] = ["-ss", f"{offset:.6f}", "-t", f"{spans[-1][1] - offset + 1.0:.3f}", "-i", str(source)]
    seq = build_sequence(g, [[sp] for sp in spans], fps, transitions, tdur, offset, "0:v", "0:a", "H")
    v, ow, oh = seq.v, w, h
    if str(hc.get("aspect") or "same") == "9:16" and w > h:
        ow, oh = vertical_size(cfg)
        mode = str(cfg["shorts"].get("reframe") or "smart")
        center = face_center(source, [[c["start"], c["end"]] for c in clips]) if mode == "smart" else None
        v = to_vertical(g, v, w, h, ow, oh, "blur" if mode == "blur" else "crop", center, "H")
    apply_look(g, v, "Hlooked", look_chain(cfg, workdir, assets), "H")
    v = "Hlooked"
    title = ((plan.get("highlights") or {}).get("title") or "").strip()
    if title:
        captions.reel_title_ass(workdir / "highlights.ass", ow, oh, title, cfg)
        g += f"[{v}]subtitles=highlights.ass{prepare_fonts(assets, workdir)}[Hsubs]"
        v = "Hsubs"
    v = add_logo(g, v, find_logo(cfg, assets), ow, oh, cfg, "H")
    mode = str(hc.get("audio") or "mix")
    music = pick_music(cfg, assets, plan.get("name", "") + "hl", mode in ("mix", "music"))
    a = add_music(g, seq.a, music, seq.duration, cfg, mode if music else "original", "H")
    a = finish_audio(g, a, cfg, "H")
    out = encode(g, v, a, workdir / "highlights.mp4", cfg, ow, oh, workdir, "精華")
    return {"video": out, "duration": media_duration(out), "clips": clips}


def contact_sheet(video: Path, out_png: Path, count: int = 12, cols: int = 4) -> list[float]:
    d = media_duration(video)
    if d <= 0:
        raise FactoryError(f"讀不到影片長度：{video}")
    rows = max(1, (count + cols - 1) // cols)
    ffmpeg(["-i", str(video), "-vf", f"fps={count}/{d:.3f},scale=480:-2,tile={cols}x{rows}:padding=4:margin=4",
            "-frames:v", "1", "-update", "1", str(out_png)])
    return [round((i + 0.5) * d / count, 1) for i in range(count)]

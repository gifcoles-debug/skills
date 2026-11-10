"""ffprobe / ffmpeg wrappers: probing, encoder choice, conforming footage, looks."""

from __future__ import annotations

import json
import platform
import re
import shutil
from functools import lru_cache
from pathlib import Path

from .util import TOOLS, FactoryError, ffmpeg, log, natural_key, run

HDR_TRANSFERS = {"smpte2084", "arib-std-b67"}
STD_FPS = [24, 25, 30, 50, 60]


# ── probing ────────────────────────────────────────────────────────────────

def probe(path: Path) -> dict:
    proc = run([TOOLS["ffprobe"], "-v", "error", "-print_format", "json", "-show_format", "-show_streams", str(path)])
    try:
        return json.loads(proc.stdout or "{}")
    except json.JSONDecodeError as e:
        raise FactoryError(f"讀不懂這個檔案：{path.name}") from e


def _rate(s: str | None) -> float:
    if not s or s in ("0/0", "0"):
        return 0.0
    if "/" in s:
        a, b = s.split("/", 1)
        try:
            return float(a) / float(b) if float(b) else 0.0
        except ValueError:
            return 0.0
    try:
        return float(s)
    except ValueError:
        return 0.0


def video_info(path: Path) -> dict:
    data = probe(path)
    streams = data.get("streams", [])
    v = next((s for s in streams if s.get("codec_type") == "video" and not (s.get("disposition") or {}).get("attached_pic")), None)
    a = next((s for s in streams if s.get("codec_type") == "audio"), None)
    if v is None:
        raise FactoryError(f"這個檔案沒有影像：{path.name}")
    w, h = int(v.get("width") or 0), int(v.get("height") or 0)
    rotation = 0
    for sd in v.get("side_data_list", []) or []:
        if "rotation" in sd:
            try:
                rotation = int(float(sd["rotation"]))
            except (TypeError, ValueError):
                pass
    if not rotation:
        try:
            rotation = int((v.get("tags") or {}).get("rotate", 0))
        except ValueError:
            rotation = 0
    if abs(rotation) % 180 == 90:
        w, h = h, w
    sar = v.get("sample_aspect_ratio") or "1:1"
    try:
        sn, sd_ = [int(x) for x in sar.split(":")]
        if sn > 0 and sd_ > 0 and sn != sd_:
            w = int(round(w * sn / sd_))
    except ValueError:
        pass
    fmt = data.get("format", {})
    duration = float(fmt.get("duration") or v.get("duration") or 0)
    fps = _rate(v.get("avg_frame_rate")) or _rate(v.get("r_frame_rate")) or 30.0
    tags = {**(fmt.get("tags") or {}), **(v.get("tags") or {})}
    return {
        "path": str(path),
        "width": w,
        "height": h,
        "fps": fps,
        "duration": duration,
        "has_audio": a is not None,
        "transfer": v.get("color_transfer") or "",
        "codec": v.get("codec_name") or "",
        "creation_time": tags.get("creation_time") or tags.get("com.apple.quicktime.creationdate") or "",
    }


def media_duration(path: Path) -> float:
    proc = run([TOOLS["ffprobe"], "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)])
    try:
        return float((proc.stdout or "0").strip())
    except ValueError:
        return 0.0


# ── capabilities ───────────────────────────────────────────────────────────

@lru_cache(maxsize=1)
def ffmpeg_version() -> tuple[int, int]:
    proc = run([TOOLS["ffmpeg"], "-hide_banner", "-version"], check=False)
    m = re.search(r"ffmpeg version (?:n)?(\d+)\.(\d+)", proc.stdout or "")
    if m:
        return int(m.group(1)), int(m.group(2))
    m = re.search(r"ffmpeg version (?:N-|git-)", proc.stdout or "")
    return (99, 0) if m else (0, 0)


@lru_cache(maxsize=1)
def available_filters() -> frozenset:
    proc = run([TOOLS["ffmpeg"], "-hide_banner", "-filters"], check=False)
    names = set()
    for line in (proc.stdout or "").splitlines():
        parts = line.split()
        if len(parts) >= 3 and re.fullmatch(r"[A-Z.|]{2,4}", parts[0]):
            names.add(parts[1])
    return frozenset(names)


def has_filter(name: str) -> bool:
    return name in available_filters()


@lru_cache(maxsize=1)
def xfade_transitions() -> frozenset:
    proc = run([TOOLS["ffmpeg"], "-hide_banner", "-h", "filter=xfade"], check=False)
    names = set()
    capture = False
    for line in (proc.stdout or "").splitlines():
        if re.match(r"\s+transition\s", line):
            capture = True
            continue
        if capture:
            m = re.match(r"\s{2,}([a-z]+)\s+-?\d*\s", line)
            if m:
                names.add(m.group(1))
            elif re.match(r"\s+[a-z_]+\s+<", line):
                break
    return frozenset(names or {"fade", "fadeblack", "wipeleft", "slideleft", "dissolve", "circleopen"})


def safe_transition(name: str) -> str:
    name = (name or "fade").strip()
    return name if name in xfade_transitions() else "fade"


def filter_script_args(path: Path) -> list[str]:
    major, _ = ffmpeg_version()
    return ["-/filter_complex", str(path)] if major >= 7 else ["-filter_complex_script", str(path)]


def _nvidia_present() -> bool:
    return shutil.which("nvidia-smi") is not None


_encoder_cache: dict[str, str] = {}


def _encoder_works(name: str) -> bool:
    proc = ffmpeg(["-f", "lavfi", "-i", "color=c=black:s=320x240:d=0.2", "-frames:v", "3", "-c:v", name,
                   "-pix_fmt", "yuv420p", "-f", "null", "-"], check=False)
    return proc.returncode == 0


def pick_encoder(cfg: dict) -> str:
    want = str(cfg["video"].get("encoder") or "auto")
    if want != "auto":
        return want
    if "auto" in _encoder_cache:
        return _encoder_cache["auto"]
    candidates = []
    if platform.system() == "Darwin":
        candidates.append("h264_videotoolbox")
    if _nvidia_present():
        candidates.append("h264_nvenc")
    chosen = "libx264"
    for c in candidates:
        if _encoder_works(c):
            chosen = c
            break
    _encoder_cache["auto"] = chosen
    return chosen


def venc_args(cfg: dict, w: int, h: int, intermediate: bool = False) -> list[str]:
    enc = pick_encoder(cfg)
    q = "inter" if intermediate else str(cfg["video"].get("quality") or "high")
    mp = (w * h) / (1920 * 1080)
    if enc == "h264_videotoolbox":
        mbps = {"standard": 8, "high": 12, "max": 20, "inter": 24}.get(q, 12) * max(mp, 0.35)
        args = ["-c:v", enc, "-b:v", f"{mbps:.1f}M", "-maxrate", f"{mbps * 1.5:.1f}M", "-bufsize", f"{mbps * 2:.1f}M",
                "-profile:v", "high"]
    elif enc == "h264_nvenc":
        cq = {"standard": 24, "high": 20, "max": 17, "inter": 16}.get(q, 20)
        args = ["-c:v", enc, "-preset", "p5", "-rc", "vbr", "-cq", str(cq), "-b:v", "0", "-profile:v", "high"]
    else:
        crf = {"standard": 23, "high": 20, "max": 17, "inter": 16}.get(q, 20)
        preset = {"standard": "veryfast", "high": "fast", "max": "slow", "inter": "veryfast"}.get(q, "fast")
        args = ["-c:v", "libx264", "-preset", preset, "-crf", str(crf)]
        if not intermediate:
            args += ["-profile:v", "high"]
    args += ["-pix_fmt", "yuv420p", "-colorspace", "bt709", "-color_primaries", "bt709", "-color_trc", "bt709"]
    return args


AUDIO_ARGS = ["-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2"]
FINAL_ARGS = ["-movflags", "+faststart"]


# ── canvas & conform ───────────────────────────────────────────────────────

def even(x: float) -> int:
    v = int(round(x))
    return v - (v % 2)


def canvas_for(orientation: str, short_side: int) -> tuple[int, int]:
    long_side = even(short_side * 16 / 9)
    return (long_side, short_side) if orientation == "landscape" else (short_side, long_side)


def nearest_std_fps(fps: float) -> int:
    if fps <= 0:
        return 30
    return min(STD_FPS, key=lambda s: abs(s - fps))


def order_clips(paths: list[Path], infos: dict[str, dict]) -> list[Path]:
    if all(re.match(r"^\d", p.name) for p in paths):
        return sorted(paths, key=lambda p: natural_key(p.name))
    if all(infos[str(p)].get("creation_time") for p in paths):
        return sorted(paths, key=lambda p: (infos[str(p)]["creation_time"], natural_key(p.name)))
    return sorted(paths, key=lambda p: natural_key(p.name))


def _fit_graph(info: dict, W: int, H: int, fps: int, fill: str, in_label: str, out_label: str) -> str:
    pre = []
    if info.get("transfer") in HDR_TRANSFERS:
        if has_filter("zscale") and has_filter("tonemap"):
            pre.append("zscale=t=linear:npl=100,format=gbrpf32le,zscale=p=bt709,tonemap=tonemap=hable:desat=0,"
                       "zscale=t=bt709:m=bt709:r=tv")
        else:
            log("⚠️ 這段是 HDR 影片，但 ffmpeg 缺少 zscale，顏色可能偏灰（vf doctor 可看安裝建議）")
    pre.append(f"fps={fps}")
    src_ar = info["width"] / max(1, info["height"])
    dst_ar = W / H
    base = ",".join(pre)
    if fill == "blur" and abs(src_ar - dst_ar) / dst_ar > 0.05:
        return (f"[{in_label}]{base},split=2[bgsrc][fgsrc];"
                f"[bgsrc]scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},boxblur=24:4,eq=brightness=-0.06[bg];"
                f"[fgsrc]scale={W}:{H}:force_original_aspect_ratio=decrease[fg];"
                f"[bg][fg]overlay=(W-w)/2:(H-h)/2,setsar=1,format=yuv420p[{out_label}]")
    return (f"[{in_label}]{base},scale={W}:{H}:force_original_aspect_ratio=decrease,"
            f"pad={W}:{H}:(ow-iw)/2:(oh-ih)/2:color=black,setsar=1,format=yuv420p[{out_label}]")


def conform(inputs: list[Path], out: Path, cfg: dict, workdir: Path) -> dict:
    """Normalise one or more clips into a single CFR H.264 source with consistent size."""
    infos = {str(p): video_info(p) for p in inputs}
    clips = order_clips(inputs, infos)
    vcfg = cfg["video"]
    total = sum(infos[str(p)]["duration"] for p in clips) or 1.0
    land = sum(infos[str(p)]["duration"] for p in clips if infos[str(p)]["width"] >= infos[str(p)]["height"])
    orientation = vcfg.get("orientation") or "auto"
    if orientation not in ("landscape", "portrait"):
        orientation = "landscape" if land >= total / 2 else "portrait"
    short_side = int(vcfg.get("resolution") or 1080)
    # Never upscale beyond the footage's own short side by more than one step.
    src_short = max(min(infos[str(p)]["width"], infos[str(p)]["height"]) for p in clips)
    if src_short < short_side and src_short >= 480:
        short_side = even(src_short)
    W, H = canvas_for(orientation, short_side)
    if vcfg.get("fps") not in (None, "auto"):
        fps = int(vcfg["fps"])
    else:
        by_fps: dict[int, float] = {}
        for p in clips:
            i = infos[str(p)]
            k = nearest_std_fps(i["fps"])
            by_fps[k] = by_fps.get(k, 0) + i["duration"]
        fps = max(by_fps, key=by_fps.get)
    fill = vcfg.get("mismatch_fill") or "blur"

    parts = []
    clip_ranges = []
    t = 0.0
    workdir.mkdir(parents=True, exist_ok=True)
    for idx, p in enumerate(clips):
        info = infos[str(p)]
        part = out if len(clips) == 1 else workdir / f"conform_{idx:03d}.mp4"
        log(f"  整理素材 {idx + 1}/{len(clips)}：{p.name}（{info['width']}x{info['height']}，{info['duration']:.0f} 秒）")
        args = ["-i", str(p)]
        if not info["has_audio"]:
            args += ["-f", "lavfi", "-t", f"{info['duration']:.3f}", "-i", "anullsrc=r=48000:cl=stereo"]
        graph = _fit_graph(info, W, H, fps, fill, "0:v", "v")
        a_in = "0:a" if info["has_audio"] else "1:a"
        graph += f";[{a_in}]aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo[a]"
        args += ["-filter_complex", graph, "-map", "[v]", "-map", "[a]", "-t", f"{info['duration']:.3f}",
                 *venc_args(cfg, W, H, intermediate=True), "-g", str(fps * 2), *AUDIO_ARGS,
                 "-video_track_timescale", str(fps * 1000), "-movflags", "+faststart", str(part)]
        ffmpeg(args)
        d = media_duration(part)
        clip_ranges.append({"file": p.name, "start": round(t, 3), "end": round(t + d, 3)})
        t += d
        parts.append(part)
    if len(parts) > 1:
        lst = workdir / "conform_list.txt"
        lst.write_text("".join(f"file '{pp.name}'\n" for pp in parts), encoding="utf-8")
        ffmpeg(["-f", "concat", "-safe", "0", "-i", lst.name, "-c", "copy", "-movflags", "+faststart", str(out)], cwd=workdir)
        for pp in parts:
            pp.unlink(missing_ok=True)
    duration = media_duration(out)
    return {"width": W, "height": H, "fps": fps, "duration": duration, "orientation": orientation,
            "clips": clip_ranges, "hdr": any(infos[str(p)]["transfer"] in HDR_TRANSFERS for p in clips)}


def extract_audio(src: Path, wav: Path) -> None:
    ffmpeg(["-i", str(src), "-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", str(wav)])


# ── looks (filters / colour) ───────────────────────────────────────────────

LOOKS = {
    "none": "",
    "natural": "eq=contrast=1.04:saturation=1.07",
    "warm": "colorbalance=rs=0.05:gs=0.01:bs=-0.05:rm=0.04:bm=-0.04:rh=0.02:bh=-0.03,eq=contrast=1.06:saturation=1.1",
    "cool": "colorbalance=rs=-0.04:bs=0.05:rm=-0.03:bm=0.05,eq=contrast=1.05:saturation=0.96",
    "fresh": "eq=brightness=0.03:contrast=0.98:saturation=1.12:gamma=1.04,colorbalance=bs=0.02:bm=0.02",
    "vivid": "eq=contrast=1.1:saturation=1.3",
    "cinematic": "colorbalance=rs=-0.05:gs=0.02:bs=0.06:rh=0.06:gh=0.01:bh=-0.06,eq=contrast=1.1:saturation=1.05",
    "vintage": "curves=preset=vintage,eq=saturation=0.85,noise=alls=7:allf=t,vignette=angle=PI/5",
    "bw": "hue=s=0,eq=contrast=1.15:brightness=0.01",
}
LOOK_ALIASES = {"自然": "natural", "暖色": "warm", "冷調": "cool", "清新": "fresh", "鮮豔": "vivid", "電影": "cinematic",
                "復古": "vintage", "黑白": "bw", "原色": "none", "無": "none"}


def look_chain(cfg: dict, workdir: Path, assets: Path | None) -> str:
    """Filter chain (comma-joined) for the configured look; may copy a LUT into workdir as look.cube."""
    lc = cfg.get("look") or {}
    name = str(lc.get("filter") or "none").strip()
    name = LOOK_ALIASES.get(name, name)
    chain = []
    if lc.get("denoise"):
        chain.append("hqdn3d=1.5:1.5:6:6")
    grade = ""
    if name == "lut":
        lut_name = str(lc.get("lut_file") or "").strip()
        lut_path = None
        if lut_name:
            cand = Path(lut_name).expanduser()
            if not cand.is_absolute() and assets:
                cand = assets / "LUT" / lut_name
            lut_path = cand if cand.exists() else None
        elif assets and (assets / "LUT").exists():
            cubes = sorted((assets / "LUT").glob("*.cube"))
            lut_path = cubes[0] if cubes else None
        if lut_path:
            shutil.copyfile(lut_path, workdir / "look.cube")
            grade = "lut3d=look.cube"
        else:
            log("⚠️ 找不到 LUT 檔（04_素材庫/LUT/*.cube），改用 natural 濾鏡")
            grade = LOOKS["natural"]
    else:
        if name not in LOOKS:
            log(f"⚠️ 不認識的濾鏡「{name}」，改用 natural")
            name = "natural"
        grade = LOOKS[name]
    if grade:
        try:
            intensity = float(lc.get("intensity", 1.0))
        except (TypeError, ValueError):
            intensity = 1.0
        intensity = max(0.0, min(1.0, intensity))
        if intensity >= 0.99:
            chain.append(grade)
        elif intensity > 0.01:
            # handled by the caller via split/blend: mark with a sentinel
            chain.append(f"@BLEND:{intensity:.2f}:{grade}")
    sharpen = str(lc.get("sharpen") or "off")
    if sharpen == "light":
        chain.append("unsharp=5:5:0.4:5:5:0.0")
    elif sharpen == "strong":
        chain.append("unsharp=5:5:0.8:5:5:0.0")
    return "|".join(chain)


def apply_look(graph: list[str], in_label: str, out_label: str, look: str, tag: str) -> None:
    """Append filtergraph lines taking [in_label] through the look to [out_label]."""
    parts = [p for p in look.split("|") if p]
    cur = in_label
    for i, p in enumerate(parts):
        nxt = out_label if i == len(parts) - 1 else f"{tag}lk{i}"
        if p.startswith("@BLEND:"):
            _, amount, grade = p.split(":", 2)
            graph.append(f"[{cur}]split=2[{tag}o{i}][{tag}g{i}]")
            graph.append(f"[{tag}g{i}]{grade}[{tag}gg{i}]")
            graph.append(f"[{tag}gg{i}][{tag}o{i}]blend=all_mode=normal:all_opacity={amount}[{nxt}]")
        else:
            graph.append(f"[{cur}]{p}[{nxt}]")
        cur = nxt
    if not parts:
        graph.append(f"[{in_label}]null[{out_label}]")

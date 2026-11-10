"""Small shared helpers: logging, subprocess, time formatting, paths."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

SKILL_DIR = Path(__file__).resolve().parent.parent
HOME_DIR = Path(os.environ.get("VIDEO_FACTORY_HOME", "~/.video-factory")).expanduser()

VIDEO_EXTS = {
    ".mp4", ".mov", ".m4v", ".mkv", ".avi", ".mts", ".m2ts", ".webm", ".3gp", ".mpg", ".mpeg", ".wmv", ".flv",
}

# Executables. Overridable from 設定.yaml (tools.ffmpeg / tools.ffprobe) via configure_tools().
TOOLS = {"ffmpeg": "ffmpeg", "ffprobe": "ffprobe"}


class FactoryError(Exception):
    """An error with a message meant for the person running the factory."""


_log_files: list[Path] = []


def add_log_file(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    _log_files.append(path)


def remove_log_file(path: Path) -> None:
    if path in _log_files:
        _log_files.remove(path)


def log(msg: str) -> None:
    line = f"[{time.strftime('%H:%M:%S')}] {msg}"
    try:
        print(line, flush=True)
    except UnicodeEncodeError:  # Windows consoles without UTF-8
        print(line.encode(sys.stdout.encoding or "utf-8", "replace").decode(sys.stdout.encoding or "utf-8"), flush=True)
    for f in list(_log_files):
        try:
            with open(f, "a", encoding="utf-8") as fh:
                fh.write(time.strftime("%Y-%m-%d ") + line + "\n")
        except OSError:
            pass


def configure_tools(cfg: dict) -> None:
    tools = (cfg or {}).get("tools") or {}
    for key in ("ffmpeg", "ffprobe"):
        val = tools.get(key)
        if val:
            TOOLS[key] = str(Path(val).expanduser()) if ("/" in str(val) or "\\" in str(val)) else str(val)


def run(cmd: list, cwd: Path | None = None, check: bool = True, timeout: float | None = None,
        input_text: str | None = None) -> subprocess.CompletedProcess:
    cmd = [str(c) for c in cmd]
    try:
        proc = subprocess.run(
            cmd, cwd=str(cwd) if cwd else None, input=input_text, capture_output=True,
            text=True, encoding="utf-8", errors="replace", timeout=timeout,
        )
    except FileNotFoundError as e:
        raise FactoryError(f"找不到程式：{cmd[0]}（請先執行 vf doctor 檢查安裝）") from e
    if check and proc.returncode != 0:
        tail = "\n".join((proc.stderr or proc.stdout or "").strip().splitlines()[-25:])
        raise FactoryError(f"指令失敗（{Path(cmd[0]).name}，代碼 {proc.returncode}）：\n{tail}")
    return proc


def ffmpeg(args: list, cwd: Path | None = None, check: bool = True) -> subprocess.CompletedProcess:
    return run([TOOLS["ffmpeg"], "-hide_banner", "-nostdin", "-y", *args], cwd=cwd, check=check)


def read_json(path: Path, default=None):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except FileNotFoundError:
        return default


def write_json(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(obj, fh, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(text)


def fmt_clock(sec: float) -> str:
    """03:21 or 1:03:21 — for people and YouTube chapters."""
    sec = max(0, int(round(sec)))
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def fmt_srt_time(sec: float) -> str:
    ms = max(0, int(round(sec * 1000)))
    h, rem = divmod(ms, 3600_000)
    m, rem = divmod(rem, 60_000)
    s, ms = divmod(rem, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def fmt_ass_time(sec: float) -> str:
    cs = max(0, int(round(sec * 100)))
    h, rem = divmod(cs, 360_000)
    m, rem = divmod(rem, 6000)
    s, cs = divmod(rem, 100)
    return f"{h}:{m:02d}:{s:02d}.{cs:02d}"


def parse_time(value) -> float | None:
    """Accept 12.5, "12.5", "03:21", "1:03:21.5"."""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    s = str(value).strip()
    if not s:
        return None
    try:
        return float(s)
    except ValueError:
        pass
    parts = s.split(":")
    try:
        nums = [float(p) for p in parts]
    except ValueError:
        return None
    total = 0.0
    for n in nums:
        total = total * 60 + n
    return total


_BAD_NAME = re.compile(r'[\\/:*?"<>|\x00-\x1f]+')


def safe_name(s: str, limit: int = 40) -> str:
    s = _BAD_NAME.sub(" ", str(s or "")).strip().strip(".")
    s = re.sub(r"\s+", " ", s)
    return s[:limit].strip() or "影片"


def is_wide(ch: str) -> bool:
    o = ord(ch)
    return (0x1100 <= o <= 0x115F or 0x2E80 <= o <= 0xA4CF or 0xAC00 <= o <= 0xD7A3 or
            0xF900 <= o <= 0xFAFF or 0xFE30 <= o <= 0xFE4F or 0xFF00 <= o <= 0xFF60 or
            0xFFE0 <= o <= 0xFFE6 or 0x20000 <= o <= 0x3FFFD)


def text_width(s: str) -> float:
    """Display width in 'CJK character' units (Latin letters count ~0.55)."""
    return sum(1.0 if is_wide(c) else 0.55 for c in s)


def natural_key(s: str):
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", s)]


def is_video(path: Path) -> bool:
    return path.is_file() and path.suffix.lower() in VIDEO_EXTS and not path.name.startswith((".", "~$"))

#!/usr/bin/env python3
"""AI 影視剪輯工廠 installer (macOS / Windows / Linux).

    python3 install.py                       # interactive
    python3 install.py --yes                 # also run brew/winget for ffmpeg without asking
    python3 install.py --factory "<folder>"  # where 01_毛片 / 03_成品 should live (e.g. inside Google Drive)

What it does:
  1. checks Python and ffmpeg (installs ffmpeg with brew/winget when allowed)
  2. creates a private Python environment in ~/.video-factory/venv and installs the libraries
  3. picks the speech model that fits this computer and downloads it
  4. links the skill into ~/.claude/skills (and Codex's skill folders when present)
  5. creates the factory folder and a `vf` command in ~/.video-factory/bin
"""

from __future__ import annotations

import argparse
import glob
import os
import platform
import shutil
import subprocess
import sys
from pathlib import Path

SKILL = Path(__file__).resolve().parent
HOME = Path(os.environ.get("VIDEO_FACTORY_HOME", "~/.video-factory")).expanduser()
VENV = HOME / "venv"
SYSTEM = platform.system()
IS_WIN = SYSTEM == "Windows"
IS_MAC = SYSTEM == "Darwin"
APPLE_SILICON = IS_MAC and platform.machine().lower() in ("arm64", "aarch64")


def say(msg: str = "") -> None:
    try:
        print(msg, flush=True)
    except UnicodeEncodeError:
        print(msg.encode("ascii", "replace").decode(), flush=True)


def sh(cmd: list[str], check: bool = True, quiet: bool = False) -> subprocess.CompletedProcess:
    if not quiet:
        say("   $ " + " ".join(cmd))
    return subprocess.run(cmd, check=check, text=True, capture_output=quiet)


def ask(question: str, yes: bool) -> bool:
    if yes:
        return True
    if not sys.stdin.isatty():
        return False
    try:
        return input(f"{question} [Y/n] ").strip().lower() in ("", "y", "yes", "是", "好")
    except EOFError:
        return False


def venv_python() -> Path:
    return VENV / ("Scripts/python.exe" if IS_WIN else "bin/python")


# ── 1. ffmpeg ──────────────────────────────────────────────────────────────

def ffmpeg_ok() -> tuple[bool, str]:
    ff = shutil.which("ffmpeg")
    if not ff:
        return False, "沒有安裝 ffmpeg"
    out = subprocess.run([ff, "-hide_banner", "-filters"], capture_output=True, text=True).stdout
    missing = [f for f in ("subtitles", "xfade", "loudnorm", "lut3d") if f" {f} " not in out]
    if missing:
        return False, f"ffmpeg 缺少 {', '.join(missing)}（需要含 libass 的完整版）"
    return True, ff


def ensure_ffmpeg(yes: bool) -> bool:
    ok, info = ffmpeg_ok()
    if ok:
        say(f"✅ ffmpeg：{info}")
        return True
    say(f"⚠️ {info}")
    if IS_MAC and shutil.which("brew"):
        if ask("要用 Homebrew 安裝 ffmpeg 嗎？", yes):
            sh(["brew", "install", "ffmpeg"], check=False)
            ok, info = ffmpeg_ok()
            if not ok:
                say("   一般版缺少字幕元件，改裝完整版 ffmpeg…")
                sh(["brew", "tap", "homebrew-ffmpeg/ffmpeg"], check=False)
                sh(["brew", "install", "homebrew-ffmpeg/ffmpeg/ffmpeg"], check=False)
                ok, info = ffmpeg_ok()
    elif IS_MAC:
        say("   請先安裝 Homebrew（https://brew.sh），再執行：brew install ffmpeg")
    elif IS_WIN and shutil.which("winget"):
        if ask("要用 winget 安裝完整版 ffmpeg（Gyan.FFmpeg）嗎？", yes):
            sh(["winget", "install", "--id", "Gyan.FFmpeg", "-e", "--accept-source-agreements",
                "--accept-package-agreements"], check=False)
            say("   ⚠️ Windows 裝完 ffmpeg 後，請關掉並重新開啟終端機，再執行一次安裝程式。")
            return False
    elif IS_WIN:
        say("   請到 https://www.gyan.dev/ffmpeg/builds/ 下載 full 版，或安裝 winget 後執行：winget install Gyan.FFmpeg")
    else:
        say("   請執行：sudo apt install -y ffmpeg   （Fedora：sudo dnf install ffmpeg）")
    if ok:
        say(f"✅ ffmpeg：{info}")
    return ok


# ── 2. Python environment ──────────────────────────────────────────────────

def ensure_venv() -> Path:
    py = venv_python()
    if not py.exists():
        say(f"📦 建立 Python 環境：{VENV}")
        HOME.mkdir(parents=True, exist_ok=True)
        sh([sys.executable, "-m", "venv", str(VENV)])
    sh([str(py), "-m", "pip", "install", "--upgrade", "pip", "-q"], check=False)
    say("📦 安裝套件（faster-whisper、opencc、opencv…，第一次約 1–3 分鐘）")
    reqs = ["faster-whisper>=1.1", "numpy", "pyyaml", "opencv-python-headless<5"]
    sh([str(py), "-m", "pip", "install", "-q", *reqs])
    if sh([str(py), "-m", "pip", "install", "-q", "opencc"], check=False).returncode != 0:
        sh([str(py), "-m", "pip", "install", "-q", "opencc-python-reimplemented"], check=False)
    if APPLE_SILICON:
        say("🍎 Apple 晶片：加裝 mlx-whisper（用 GPU 做語音辨識，快很多）")
        sh([str(py), "-m", "pip", "install", "-q", "mlx-whisper"], check=False)
    return py


# ── 3. command wrapper & skill links ───────────────────────────────────────

def write_wrapper(py: Path) -> Path:
    bindir = HOME / "bin"
    bindir.mkdir(parents=True, exist_ok=True)
    if IS_WIN:
        w = bindir / "vf.cmd"
        w.write_text(f'@echo off\r\nchcp 65001 >nul\r\nset PYTHONIOENCODING=utf-8\r\n"{py}" "{SKILL / "vf.py"}" %*\r\n',
                     encoding="utf-8")
    else:
        w = bindir / "vf"
        w.write_text(f'#!/bin/sh\nexport PYTHONIOENCODING=utf-8\nexec "{py}" "{SKILL / "vf.py"}" "$@"\n', encoding="utf-8")
        w.chmod(0o755)
    return w


def link_skill() -> list[str]:
    done = []
    targets = [Path.home() / ".claude" / "skills"]
    for extra in (Path.home() / ".agents" / "skills", Path.home() / ".codex" / "skills"):
        if extra.parent.exists():
            targets.append(extra)
    for t in targets:
        t.mkdir(parents=True, exist_ok=True)
        dst = t / "video-factory"
        if dst.is_symlink() or dst.exists():
            if dst.is_symlink() and Path(os.readlink(dst)).resolve() == SKILL:
                done.append(str(dst))
                continue
            if dst.is_symlink() or dst.is_file():
                dst.unlink()
            else:
                shutil.rmtree(dst)
        try:
            dst.symlink_to(SKILL, target_is_directory=True)
        except OSError:
            if IS_WIN:
                subprocess.run(["cmd", "/c", "mklink", "/J", str(dst), str(SKILL)], capture_output=True)
            if not dst.exists():
                shutil.copytree(SKILL, dst, ignore=shutil.ignore_patterns("__pycache__"))
        done.append(str(dst))
    return done


# ── 4. where should the factory live? ─────────────────────────────────────

def cloud_folders() -> list[tuple[str, Path]]:
    home = Path.home()
    found = []
    if IS_MAC:
        for d in glob.glob(str(home / "Library" / "CloudStorage" / "GoogleDrive-*")):
            for sub in ("我的雲端硬碟", "My Drive", "我的云端硬盘"):
                if (Path(d) / sub).exists():
                    found.append(("Google 雲端硬碟", Path(d) / sub))
        icloud = home / "Library" / "Mobile Documents" / "com~apple~CloudDocs"
        if icloud.exists():
            found.append(("iCloud 雲碟", icloud))
        for d in glob.glob(str(home / "Library" / "CloudStorage" / "Dropbox*")):
            found.append(("Dropbox", Path(d)))
        for d in glob.glob(str(home / "Library" / "CloudStorage" / "OneDrive*")):
            found.append(("OneDrive", Path(d)))
    if IS_WIN:
        for letter in "GHIJKLMNOPQRSTUVWXYZ":
            for sub in ("我的雲端硬碟", "My Drive"):
                p = Path(f"{letter}:/{sub}")
                if p.exists():
                    found.append(("Google 雲端硬碟", p))
        if os.environ.get("OneDrive"):
            found.append(("OneDrive", Path(os.environ["OneDrive"])))
    for name, p in (("Dropbox", home / "Dropbox"), ("Google 雲端硬碟", home / "Google Drive"),
                    ("OneDrive", home / "OneDrive")):
        if p.exists() and all(p != q for _, q in found):
            found.append((name, p))
    return found


def main() -> int:
    ap = argparse.ArgumentParser(description="安裝 AI 影視剪輯工廠")
    ap.add_argument("--factory", help="工廠資料夾位置（建議放在 Google 雲端硬碟裡，手機就能上傳）")
    ap.add_argument("--yes", action="store_true", help="需要安裝 ffmpeg 時不再詢問")
    ap.add_argument("--skip-model", action="store_true", help="先不要下載語音模型")
    args = ap.parse_args()

    say("══════ 安裝 AI 影視剪輯工廠 ══════")
    if sys.version_info < (3, 10):
        say(f"❌ Python {platform.python_version()} 太舊，需要 3.10 以上。")
        say("   Mac：brew install python@3.12　　Windows：winget install Python.Python.3.12")
        return 1
    say(f"✅ Python {platform.python_version()}（{SYSTEM} {platform.machine()}）")
    ff = ensure_ffmpeg(args.yes)
    py = ensure_venv()
    wrapper = write_wrapper(py)
    links = link_skill()
    say("🔗 技能已連結到：" + "、".join(links))

    clouds = cloud_folders()
    if args.factory:
        factory = Path(args.factory).expanduser()
    else:
        factory = Path.home() / "AI影視工廠"
    sh([str(py), str(SKILL / "vf.py"), "init", str(factory)], check=False)

    if not args.skip_model and ff:
        say("🎙️ 依這台電腦的硬體挑選並下載語音模型（約 0.5–3 GB，只需要一次）…")
        sh([str(py), str(SKILL / "vf.py"), "--factory", str(factory), "models", "--download"], check=False)

    say("")
    sh([str(py), str(SKILL / "vf.py"), "--factory", str(factory), "doctor"], check=False)
    say("")
    say("══════ 安裝完成 ══════")
    say(f"指令：{wrapper}")
    if not IS_WIN:
        say(f"   （想直接打 vf：在 ~/.zshrc 加一行  export PATH=\"{wrapper.parent}:$PATH\"）")
    say(f"工廠資料夾：{factory}")
    if clouds and not args.factory:
        say("")
        say("📱 想用手機上傳？這台電腦有這些雲端同步資料夾，可以把工廠建在裡面：")
        for name, p in clouds:
            say(f"   - {name}：{p}")
        say(f'   例如：{wrapper} init "{clouds[0][1] / "AI影視工廠"}"')
    say("")
    say("下一步：把影片丟進 01_毛片，然後在 Claude Code 說「幫我剪 01_毛片 的影片」，")
    say(f"或執行 {wrapper} watch 讓它自動監看（手機上傳也會自動剪）。")
    return 0


if __name__ == "__main__":
    sys.exit(main())

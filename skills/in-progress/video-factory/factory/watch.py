"""Watch 01_毛片 and run the factory on anything that lands there (computer or phone upload)."""

from __future__ import annotations

import os
import platform
import shutil
import subprocess
import sys
import time
from pathlib import Path

from .config import FOLDERS, load_config
from .pipeline import create_job, run_job
from .util import HOME_DIR, SKILL_DIR, add_log_file, is_video, log, natural_key, read_json, write_json, write_text

STATE = HOME_DIR / "watch_state.json"
PARTIAL_SUFFIXES = (".part", ".crdownload", ".download", ".tmp", ".partial", ".icloud", ".gdoc", ".opdownload")


def _files(entry: Path) -> list[Path]:
    return [entry] if entry.is_file() else [f for f in entry.rglob("*") if f.is_file()]


def signature(entry: Path) -> list:
    out = []
    for f in _files(entry):
        try:
            st = f.stat()
        except OSError:
            continue
        rel = f.name if entry.is_file() else str(f.relative_to(entry))
        out.append([rel, st.st_size, int(st.st_mtime)])
    return sorted(out)


def _icloud_download(entry: Path) -> None:
    if platform.system() == "Darwin" and shutil.which("brctl"):
        subprocess.run(["brctl", "download", str(entry)], capture_output=True)


def pending_reason(entry: Path) -> str | None:
    """Why an inbox entry is not ready yet (still syncing), or None."""
    for f in _files(entry):
        n = f.name
        if n.endswith(".icloud"):
            _icloud_download(f)
            return "等待 iCloud 下載"
        if n.lower().endswith(PARTIAL_SUFFIXES) or n.startswith((".~", "~$")):
            return "上傳/同步中"
    return None


def candidates(inbox: Path) -> list[Path]:
    out = []
    for entry in sorted(inbox.iterdir(), key=lambda p: natural_key(p.name)):
        if entry.name.startswith(".") and not entry.name.endswith(".icloud"):
            continue
        if entry.name.endswith(".icloud"):
            _icloud_download(entry)
            continue
        if entry.is_file() and not is_video(entry):
            continue
        if entry.is_dir() and not any(is_video(f) or f.name.endswith(".icloud") for f in entry.rglob("*")):
            continue
        out.append(entry)
    return out


def _unique(dst: Path) -> Path:
    if not dst.exists():
        return dst
    stem, suf, n = dst.stem, dst.suffix, 2
    while (dst.with_name(f"{stem}_{n}{suf}")).exists():
        n += 1
    return dst.with_name(f"{stem}_{n}{suf}")


def process_entry(entry: Path, factory: Path, cfg: dict, state: dict) -> bool:
    sig = signature(entry)
    try:
        job = create_job(entry, cfg, factory)
        run_job(job, cfg, factory, use_ai=bool((cfg.get("ai") or {}).get("enabled", True)))
    except Exception as e:
        log(f"❌ {entry.name} 失敗：{str(e).splitlines()[0] if str(e) else e}")
        state.setdefault("failed", {})[entry.name] = sig
        write_json(STATE, state)
        return False
    if str(cfg["watch"].get("after_done") or "move") == "move":
        done_dir = factory / FOLDERS["done"]
        done_dir.mkdir(exist_ok=True)
        srt = entry.with_suffix(".srt") if entry.is_file() else None
        shutil.move(str(entry), str(_unique(done_dir / entry.name)))
        if srt and srt.exists():
            shutil.move(str(srt), str(_unique(done_dir / srt.name)))
    else:
        state.setdefault("done", {})[entry.name] = sig
    state.get("failed", {}).pop(entry.name, None)
    write_json(STATE, state)
    return True


def watch(factory: Path, once: bool = False) -> None:
    inbox = factory / FOLDERS["inbox"]
    if not inbox.exists():
        raise SystemExit(f"找不到 {inbox}，請先執行 vf init")
    add_log_file(HOME_DIR / "logs" / "watch.log")
    state = read_json(STATE, {}) or {}
    seen: dict[str, tuple[list, float]] = {}
    waiting_msg: dict[str, str] = {}
    log(f"👀 AI 影視工廠開始監看：{inbox}")
    log("   把影片（或一整個資料夾）丟進 01_毛片 就會自動開始。按 Ctrl+C 停止。")
    while True:
        cfg = load_config(factory)  # re-read each round so edits to 設定.yaml apply immediately
        stable_for = 3.0 if once else float(cfg["watch"].get("stable_seconds", 60))
        now = time.time()
        for entry in candidates(inbox):
            key = entry.name
            reason = pending_reason(entry)
            if reason:
                if waiting_msg.get(key) != reason:
                    log(f"⏳ {key}：{reason}")
                    waiting_msg[key] = reason
                continue
            sig = signature(entry)
            if state.get("done", {}).get(key) == sig or state.get("failed", {}).get(key) == sig:
                continue
            prev = seen.get(key)
            if not prev or prev[0] != sig:
                seen[key] = (sig, now)
                if not once:
                    log(f"📥 收到：{key}（等檔案傳完 {int(stable_for)} 秒沒變動就開始）")
                continue
            if now - prev[1] < stable_for:
                continue
            seen.pop(key, None)
            process_entry(entry, factory, cfg, state)
        if once:
            pending = [e for e in candidates(inbox) if e.name in seen]
            if not pending:
                break
            time.sleep(1.5)
            continue
        time.sleep(max(2.0, float(cfg["watch"].get("interval_seconds", 10))))


# ── start automatically at login ───────────────────────────────────────────

LABEL = "com.ai-video-factory.watch"


def _cmd(factory: Path) -> list[str]:
    return [sys.executable, str(SKILL_DIR / "vf.py"), "watch", "--factory", str(factory)]


def autostart(action: str, factory: Path | None) -> str:
    system = platform.system()
    if system == "Darwin":
        plist = Path.home() / "Library" / "LaunchAgents" / f"{LABEL}.plist"
        if action == "remove":
            subprocess.run(["launchctl", "unload", str(plist)], capture_output=True)
            plist.unlink(missing_ok=True)
            return "已取消開機自動監看"
        assert factory
        claude = shutil.which("claude")
        path_env = ":".join(dict.fromkeys(
            [str(Path(sys.executable).parent), *( [str(Path(claude).parent)] if claude else []),
             "/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin", "/usr/sbin", "/sbin"]))
        args = "".join(f"<string>{a}</string>" for a in _cmd(factory))
        logs = HOME_DIR / "logs"
        logs.mkdir(parents=True, exist_ok=True)
        xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
<key>Label</key><string>{LABEL}</string>
<key>ProgramArguments</key><array>{args}</array>
<key>EnvironmentVariables</key><dict><key>PATH</key><string>{path_env}</string>
<key>PYTHONIOENCODING</key><string>utf-8</string></dict>
<key>RunAtLoad</key><true/><key>KeepAlive</key><true/>
<key>StandardOutPath</key><string>{logs / 'launchd.out.log'}</string>
<key>StandardErrorPath</key><string>{logs / 'launchd.err.log'}</string>
</dict></plist>
"""
        plist.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(["launchctl", "unload", str(plist)], capture_output=True)
        write_text(plist, xml)
        subprocess.run(["launchctl", "load", str(plist)], capture_output=True)
        return (f"已設定開機自動監看（{plist}）。\n"
                "如果工廠資料夾在 Google 雲端硬碟/iCloud，macOS 可能會跳出「允許存取」的視窗，請按允許；"
                "若沒反應，到 系統設定 → 隱私權與安全性 → 完整磁碟取用權限，加入 Python。")
    if system == "Windows":
        startup = Path(os.environ.get("APPDATA", "")) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup"
        bat = startup / "AI影視工廠監看.cmd"
        if action == "remove":
            bat.unlink(missing_ok=True)
            return "已取消開機自動監看"
        assert factory
        cmd = " ".join(f'"{a}"' for a in _cmd(factory))
        write_text(bat, f"@echo off\r\nchcp 65001 >nul\r\nstart \"AI影視工廠\" /min {cmd}\r\n")
        return f"已設定開機自動監看（{bat}）"
    cmd = " ".join(f"'{a}'" for a in _cmd(factory)) if factory else "vf watch"
    return f"Linux 請把這行加到 crontab -e：\n@reboot {cmd} >> {HOME_DIR / 'logs' / 'watch.log'} 2>&1"

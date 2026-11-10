"""`vf doctor`: what this computer has, what's missing, which speech model fits."""

from __future__ import annotations

import importlib.util
import platform
import shutil
import sys
from pathlib import Path

from . import media
from .captions import default_font
from .transcribe import detect_hardware, recommend, resolve_settings
from .util import TOOLS

REQUIRED_FILTERS = {"subtitles": "燒字幕（需要 libass）", "xfade": "轉場", "loudnorm": "音量標準化",
                    "lut3d": "LUT 調色", "sidechaincompress": "背景音樂自動閃避", "boxblur": "模糊背景"}
OPTIONAL_FILTERS = {"zscale": "iPhone HDR 影片轉色（沒有的話 HDR 影片會偏灰）"}

PY_PACKAGES = {"faster_whisper": "語音辨識", "opencc": "繁體轉換", "yaml": "設定檔", "numpy": "聲音分析",
               "cv2": "人臉追蹤（直式構圖）"}


def install_hint(what: str) -> str:
    system = platform.system()
    if what == "ffmpeg":
        if system == "Darwin":
            return "brew install ffmpeg（若缺 libass/zscale：brew install ffmpeg-full，並在設定.yaml 的 tools 填它的路徑）"
        if system == "Windows":
            return "winget install Gyan.FFmpeg（完整版，含 libass）"
        return "sudo apt install ffmpeg"
    return f"{sys.executable} -m pip install {what}"


def collect() -> dict:
    hw = detect_hardware()
    rep: dict = {"hardware": hw, "problems": [], "warnings": [], "ok": []}
    ff = shutil.which(TOOLS["ffmpeg"]) or (TOOLS["ffmpeg"] if Path(TOOLS["ffmpeg"]).exists() else None)
    if not ff:
        rep["problems"].append(f"沒有 ffmpeg → {install_hint('ffmpeg')}")
    else:
        major, minor = media.ffmpeg_version()
        rep["ffmpeg"] = {"path": ff, "version": f"{major}.{minor}"}
        if (major, minor) < (6, 0):
            rep["problems"].append(f"ffmpeg 版本太舊（{major}.{minor}），需要 6.0 以上 → {install_hint('ffmpeg')}")
        for f, why in REQUIRED_FILTERS.items():
            if not media.has_filter(f):
                rep["problems"].append(f"ffmpeg 缺少 {f}（{why}）→ {install_hint('ffmpeg')}")
        for f, why in OPTIONAL_FILTERS.items():
            if not media.has_filter(f):
                rep["warnings"].append(f"ffmpeg 缺少 {f}：{why}")
        rep["encoder"] = media.pick_encoder({"video": {"encoder": "auto"}})
    if sys.version_info < (3, 10):
        rep["problems"].append(f"Python 版本 {platform.python_version()} 太舊，需要 3.10 以上")
    for mod, why in PY_PACKAGES.items():
        if importlib.util.find_spec(mod) is None:
            pkg = {"cv2": "'opencv-python-headless<5'", "yaml": "pyyaml", "faster_whisper": "faster-whisper"}.get(mod, mod)
            (rep["problems"] if mod in ("faster_whisper", "yaml", "numpy") else rep["warnings"]).append(
                f"缺少 {pkg}（{why}）→ {install_hint(pkg)}")
    if importlib.util.find_spec("cv2"):
        import cv2
        cascade = Path(getattr(getattr(cv2, "data", None), "haarcascades", "") or "") / "haarcascade_frontalface_default.xml"
        if not cascade.exists():
            rep["warnings"].append("OpenCV 沒有人臉模型（OpenCV 5 移除了），直式構圖會改成置中 → "
                                   + install_hint("'opencv-python-headless<5'"))
    if hw["apple_silicon"] and not hw["mlx_whisper"]:
        rep["warnings"].append("Apple 晶片 Mac：裝 mlx-whisper 語音辨識會快 3~5 倍 → " + install_hint("mlx-whisper"))
    if hw["nvidia"] and not hw["cuda_ready"]:
        rep["warnings"].append("有 NVIDIA 顯卡但 CUDA 沒有準備好，語音辨識會用 CPU（較慢）。"
                               "可安裝 CUDA 12 + cuDNN 9（pip install nvidia-cublas-cu12 nvidia-cudnn-cu12）")
    claude = shutil.which("claude")
    rep["claude"] = claude
    if not claude:
        rep["warnings"].append("找不到 claude 指令：自動監看時 AI 剪輯師（挑精華、下標題）無法使用，會改用內建規則")
    rep["font"] = default_font()
    try:
        free_gb = shutil.disk_usage(Path.home()).free / 1024 ** 3
    except OSError:
        free_gb = None
    rep["disk_free_gb"] = round(free_gb, 1) if free_gb else None
    if free_gb is not None and free_gb < 20:
        rep["warnings"].append(f"硬碟剩 {free_gb:.0f} GB，剪長片建議至少留 20 GB")
    rep["recommendation"] = recommend(hw)
    return rep


def render_text(rep: dict, cfg: dict | None = None) -> str:
    hw = rep["hardware"]
    rec = rep["recommendation"]
    gpu = f"，NVIDIA {hw['nvidia']['name']} {hw['nvidia']['vram_gb']} GB" if hw.get("nvidia") else ""
    lines = ["══ AI 影視工廠　電腦健康檢查 ══", "",
             f"電腦：{hw['os']} {hw['arch']}{'（Apple 晶片）' if hw['apple_silicon'] else ''}，"
             f"{hw['cpu_cores']} 核心，{hw['ram_gb']} GB 記憶體{gpu}"]
    if rep.get("ffmpeg"):
        lines.append(f"ffmpeg：{rep['ffmpeg']['version']}（{rep['ffmpeg']['path']}）｜影片編碼器：{rep.get('encoder')}")
    lines.append(f"字幕字型：{rep['font']}｜AI 剪輯師：{'✅ claude' if rep.get('claude') else '❌ 未安裝'}"
                 + (f"｜硬碟剩餘 {rep['disk_free_gb']} GB" if rep.get("disk_free_gb") else ""))
    lines += ["", f"🎙️ 推薦語音模型：{rec['engine']} / {rec['model']}（{rec['reason']}）"]
    if cfg:
        cur = resolve_settings(cfg)
        lines.append(f"   目前設定會使用：{cur['engine']} / {cur['model']}（{cur.get('device', '')}）")
    lines.append("")
    if rep["problems"]:
        lines.append("❌ 必須處理：")
        lines += [f"   - {p}" for p in rep["problems"]]
    if rep["warnings"]:
        lines.append("⚠️ 建議處理：")
        lines += [f"   - {w}" for w in rep["warnings"]]
    if not rep["problems"]:
        lines.append("✅ 必要元件都齊全，可以開始剪片！")
    return "\n".join(lines)

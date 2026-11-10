"""Config loading and the factory folder layout."""

from __future__ import annotations

import os
import shutil
from pathlib import Path

import yaml

from .util import HOME_DIR, SKILL_DIR, FactoryError, configure_tools, write_text

DEFAULT_CONFIG = SKILL_DIR / "config.default.yaml"
CONFIG_NAME = "設定.yaml"

FOLDERS = {
    "inbox": "01_毛片",
    "processing": "02_處理中",
    "output": "03_成品",
    "assets": "04_素材庫",
    "done": "05_已完成毛片",
}
ASSET_FOLDERS = ["LUT", "音樂", "片頭片尾", "字型"]

FACTORY_POINTER = HOME_DIR / "factory_path.txt"

README_TEXT = """AI 影視剪輯工廠　使用方式
================================

1. 把毛片（原始影片）丟進「01_毛片」
   - 一個檔案 = 一支影片
   - 一個資料夾 = 多段素材合成一支影片（例如「2026-11-10 露營」資料夾裡放 5 段手機影片）
   - 手機：把這整個工廠資料夾放在 Google 雲端硬碟 / iCloud / Dropbox，用手機 App 上傳到 01_毛片

2. 工廠自動開始（電腦要開著，並執行 vf watch），或在 Claude Code 說「幫我剪 01_毛片 的影片」

3. 「02_處理中」會出現進度檔，做完後成品在「03_成品/影片名稱/」：
   - 長片_xxx.mp4  　完整版（剪掉停頓、加字幕、轉場、濾鏡）
   - 短片1_xxx.mp4 　直式短影音（大字幕、上方標題）
   - 精華_xxx.mp4  　精華剪輯
   - 章節.txt / 短片文案.txt / 報告.html

4. 04_素材庫：
   - LUT/       放 .cube 調色檔（設定 look.filter: lut）
   - 音樂/      放背景音樂（mp3/m4a/wav，請用有授權的音樂）
   - 片頭片尾/  放 片頭.mp4、片尾.mp4
   - 字型/      放自己的字型檔
   - logo.png   放了就自動加浮水印

5. 想改風格：打開「設定.yaml」，或直接跟 Claude 說你要什麼。
"""


def deep_merge(base: dict, over: dict) -> dict:
    out = dict(base)
    for k, v in (over or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def load_config(factory: Path | None) -> dict:
    with open(DEFAULT_CONFIG, encoding="utf-8") as fh:
        cfg = yaml.safe_load(fh) or {}
    if factory:
        user_path = factory / CONFIG_NAME
        if user_path.exists():
            try:
                with open(user_path, encoding="utf-8") as fh:
                    user = yaml.safe_load(fh) or {}
            except yaml.YAMLError as e:
                raise FactoryError(f"設定.yaml 格式有誤，請檢查縮排或冒號：{e}") from e
            cfg = deep_merge(cfg, user)
    configure_tools(cfg)
    return cfg


def resolve_factory(arg: str | None) -> Path | None:
    if arg:
        return Path(arg).expanduser().resolve()
    env = os.environ.get("VIDEO_FACTORY_DIR")
    if env:
        return Path(env).expanduser().resolve()
    if FACTORY_POINTER.exists():
        p = FACTORY_POINTER.read_text(encoding="utf-8").strip()
        if p:
            return Path(p).expanduser()
    return None


def folder(factory: Path, key: str) -> Path:
    return factory / FOLDERS[key]


def init_factory(path: Path, remember: bool = True) -> Path:
    path = path.expanduser().resolve()
    path.mkdir(parents=True, exist_ok=True)
    for name in FOLDERS.values():
        (path / name).mkdir(exist_ok=True)
    for name in ASSET_FOLDERS:
        (path / FOLDERS["assets"] / name).mkdir(exist_ok=True)
    cfg_path = path / CONFIG_NAME
    if not cfg_path.exists():
        shutil.copyfile(DEFAULT_CONFIG, cfg_path)
    readme = path / "使用說明.txt"
    if not readme.exists():
        write_text(readme, README_TEXT)
    if remember:
        write_text(FACTORY_POINTER, str(path) + "\n")
    return path


def work_root(cfg: dict) -> Path:
    return Path(str(cfg["watch"]["work_dir"])).expanduser()

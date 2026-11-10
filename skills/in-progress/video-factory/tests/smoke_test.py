#!/usr/bin/env python3
"""End-to-end smoke test with synthetic footage (no microphone or speech model needed).

Builds a fake talking-head video whose "speech" is tone bursts lined up with a Chinese .srt,
plus a silent vertical clip, then runs the whole factory with the built-in rules (no AI).

    python tests/smoke_test.py [--keep] [--ai]
"""

from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

SKILL = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(SKILL))

LINES = [
    "大家好，歡迎回到我的頻道。",
    "今天要跟大家分享三個拍片的秘訣。",
    "很多人都問我，為什麼我的影片看起來特別專業？",
    "其實關鍵不是器材，而是光線。",
    "第一個秘訣，一定要面對窗戶拍攝。",
    "自然光是最便宜也最好看的光源。",
    "嗯",
    "第二個秘訣是收音。",
    "觀眾可以接受畫面普通，但是聲音不清楚就會直接滑走。",
    "所以我建議大家買一支領夾式麥克風。",
    "這個我剛剛講錯了，重來。",
    "所以我建議大家先買一支領夾式麥克風，大概一千塊就有了。",
    "第三個秘訣，也是最重要的！",
    "剪輯的節奏要快，停頓一定要剪掉！",
    "你知道嗎？短影音前三秒決定了觀眾會不會留下來。",
    "所以開頭一定要先講結論。",
    "好，接下來我們實際示範一次。",
    "先把手機架在窗戶旁邊。",
    "打開網格線，讓眼睛放在畫面上三分之一。",
    "然後按下錄影，自然地講話就可以了。",
    "是不是很簡單？",
    "如果這支影片對你有幫助，記得訂閱跟分享。",
    "我們下次見，掰掰！",
]


def build_fixture(dirpath: Path) -> tuple[Path, Path]:
    talk = dirpath / "01_拍片秘訣.mp4"
    srt = talk.with_suffix(".srt")
    t = 1.2
    srt_blocks, audio_parts = [], []
    for i, line in enumerate(LINES):
        dur = max(0.6, len(line) * 0.22)
        gap = 0.25 if i % 3 else 1.4
        if i == 13:
            gap = 3.2  # a long pause → chapter break
        audio_parts.append(("silence", gap if i else t))
        loud = 2.2 if "最重要" in line or "停頓" in line else 1.0
        audio_parts.append(("tone", dur, loud, 180 + (i % 5) * 35))
        start = sum(p[1] for p in audio_parts[:-1])
        srt_blocks.append((start, start + dur, line))
    audio_parts.append(("silence", 2.0))
    total = sum(p[1] for p in audio_parts)

    def ts(x):
        ms = int(round(x * 1000))
        return f"{ms // 3600000:02d}:{ms // 60000 % 60:02d}:{ms // 1000 % 60:02d},{ms % 1000:03d}"

    srt.write_text("\n".join(f"{i + 1}\n{ts(s)} --> {ts(e)}\n{txt}\n" for i, (s, e, txt) in enumerate(srt_blocks)),
                   encoding="utf-8")
    # audio: tone bursts with tremolo (speech-ish envelope) and silences
    inputs, labels = [], []
    for k, p in enumerate(audio_parts):
        if p[0] == "silence":
            inputs += ["-f", "lavfi", "-t", f"{p[1]:.3f}", "-i", "anullsrc=r=48000:cl=stereo"]
            labels.append(f"[{k}:a]")
        else:
            _, d, loud, f = p
            inputs += ["-f", "lavfi", "-t", f"{d:.3f}", "-i", f"sine=f={f}:r=48000"]
            labels.append(f"[{k}:a]")
    n = len(audio_parts)
    chain = "".join(f"{labels[k]}aformat=channel_layouts=stereo[s{k}];" for k in range(n))
    chain += "".join(f"[s{k}]" for k in range(n)) + f"concat=n={n}:v=0:a=1,tremolo=f=5:d=0.7,volume=0.6[aout]"
    # louder bursts: apply per-part volume via a second pass is overkill; use one global loud section instead
    wav = dirpath / "talk.wav"
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", *inputs, "-filter_complex", chain,
                    "-map", "[aout]", str(wav)], check=True)
    loud_start = srt_blocks[12][0]
    loud_end = srt_blocks[13][1]
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
                    f"testsrc2=s=1920x1080:r=29.97:d={total:.3f}", "-i", str(wav), "-filter_complex",
                    f"[1:a]volume='if(between(t,{loud_start:.2f},{loud_end:.2f}),3,1)':eval=frame[a]",
                    "-map", "0:v", "-map", "[a]", "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
                    "-c:a", "aac", "-shortest", str(talk)], check=True)
    wav.unlink()
    vert = dirpath / "02_直式空景.mp4"
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
                    "testsrc=s=1080x1920:r=30:d=12", "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
                    str(vert)], check=True)
    return talk, vert


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--keep", action="store_true", help="保留測試資料夾")
    ap.add_argument("--ai", action="store_true", help="也測試 AI 剪輯師（需要 claude 指令）")
    args = ap.parse_args()
    from factory.config import FOLDERS, init_factory, load_config
    from factory.pipeline import create_job, run_job
    from factory.media import video_info

    root = Path(tempfile.mkdtemp(prefix="vf-smoke-"))
    factory = init_factory(root / "工廠", remember=False)
    cfg_text = (factory / "設定.yaml").read_text(encoding="utf-8")
    cfg_text = cfg_text.replace('work_dir: "~/.video-factory/work"', f'work_dir: "{(root / "work").as_posix()}"')
    cfg_text = cfg_text.replace("  min_chapter_seconds: 60", "  min_chapter_seconds: 20")
    cfg_text = cfg_text.replace("  target_seconds: 60 ", "  target_seconds: 20 ")
    cfg_text = cfg_text.replace("  count: 3 ", "  count: 2 ")
    cfg_text = cfg_text.replace("  resolution: 1080", "  resolution: 720")
    (factory / "設定.yaml").write_text(cfg_text, encoding="utf-8")
    cfg = load_config(factory)

    talk, vert = build_fixture(factory / FOLDERS["inbox"])
    print(f"測試素材：{talk.name}、{vert.name}")
    job = create_job(talk, cfg, factory)
    out = run_job(job, cfg, factory, use_ai=args.ai)
    assert out and out.exists(), "沒有成品資料夾"
    vids = sorted(out.glob("*.mp4"))
    names = [v.name for v in vids]
    print("成品：", names)
    assert any(n.startswith("長片_") for n in names), "缺長片"
    assert any(n.startswith("短片") for n in names), "缺短片"
    assert any(n.startswith("精華_") for n in names), "缺精華"
    for v in vids:
        info = video_info(v)
        print(f"  {v.name}: {info['width']}x{info['height']} {info['duration']:.1f}s")
        if v.name.startswith("短片"):
            assert info["height"] > info["width"], "短片不是直式"
    assert (out / "報告.html").exists() and (out / "短片文案.txt").exists()
    # multi-clip project: landscape talk + vertical b-roll → one video
    proj = factory / FOLDERS["inbox"] / "多段素材"
    proj.mkdir()
    shutil.copy(talk, proj / "01_拍片秘訣.mp4")
    shutil.copy(talk.with_suffix(".srt"), proj / "01_拍片秘訣.srt")
    shutil.copy(vert, proj / "02_直式空景.mp4")
    (proj / "02_直式空景.srt").write_text("", encoding="utf-8")  # silent clip: empty subtitles
    cfg["shorts"]["enabled"] = False
    cfg["highlights"]["enabled"] = False
    job2 = create_job(proj, cfg, factory)
    out2 = run_job(job2, cfg, factory, use_ai=False)
    longs = list(out2.glob("長片_*.mp4"))
    assert longs, "多段素材沒有長片"
    print(f"多段素材長片：{video_info(longs[0])['duration']:.1f}s")
    print("\n✅ 冒煙測試通過")
    if args.keep:
        print(f"測試資料夾：{root}")
    else:
        shutil.rmtree(root, ignore_errors=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())

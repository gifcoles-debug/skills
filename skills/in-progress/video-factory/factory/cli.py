"""Command line: `vf <command>`."""

from __future__ import annotations

import argparse
import json
import shutil
import sys
from pathlib import Path

from .config import FOLDERS, init_factory, load_config, resolve_factory, work_root
from .util import FactoryError, fmt_clock, log, read_json

HELP = """AI 影視剪輯工廠

常用指令：
  vf init <資料夾>          建立工廠資料夾（01_毛片、03_成品…）
  vf doctor                 檢查電腦、推薦語音模型
  vf models --download      先下載語音辨識模型
  vf run <影片或資料夾>      剪一支（長片＋短片＋精華）
  vf inbox                  把 01_毛片 裡現有的全部剪完
  vf watch                  持續監看 01_毛片（手機上傳也會自動剪）
  vf status                 看工作清單
  vf plan <工作> --ai 檔案   套用 AI 寫好的剪輯計畫
  vf render <工作>          依 plan.json 重新算圖
  vf preview <影片>         產生縮圖總覽（檢查畫面、字幕）
  vf autostart install      開機自動監看
"""


def _factory(args) -> Path | None:
    f = resolve_factory(getattr(args, "factory", None))
    return f if f and f.exists() else None


def cmd_init(args) -> None:
    path = Path(args.path or (Path.home() / "AI影視工廠")).expanduser()
    f = init_factory(path)
    print(f"✅ 工廠建好了：{f}")
    for key, name in FOLDERS.items():
        print(f"   {name}")
    print("   設定.yaml、使用說明.txt")


def cmd_doctor(args) -> None:
    from . import doctor
    factory = _factory(args)
    cfg = load_config(factory)
    rep = doctor.collect()
    if args.json:
        print(json.dumps(rep, ensure_ascii=False, indent=2, default=str))
    else:
        print(doctor.render_text(rep, cfg))
        if factory:
            print(f"\n工廠資料夾：{factory}")
        else:
            print("\n還沒有工廠資料夾 → vf init <資料夾>")
    if rep["problems"]:
        sys.exit(1)


def cmd_models(args) -> None:
    from .transcribe import preload_model, resolve_settings
    cfg = load_config(_factory(args))
    s = resolve_settings(cfg)
    print(f"語音模型：{s['engine']} / {s['model']}（{s['device']}）")
    if args.download:
        print("下載中（large 模型約 1.5–3 GB，請稍候）…")
        name = preload_model(cfg)
        print(f"✅ 模型已就緒：{name}")


def _only(args) -> set[str] | None:
    if not getattr(args, "only", None):
        return None
    alias = {"長片": "long", "短片": "shorts", "精華": "highlights", "short": "shorts", "highlight": "highlights"}
    return {alias.get(x.strip(), x.strip()) for x in args.only.split(",") if x.strip()}


def cmd_run(args) -> None:
    from .pipeline import create_job, run_job
    factory = _factory(args)
    cfg = load_config(factory)
    src = Path(args.input).expanduser().resolve()
    if not src.exists():
        raise FactoryError(f"找不到：{src}")
    job = create_job(src, cfg, factory, args.name)
    print(f"工作資料夾：{job.root}")
    out = run_job(job, cfg, factory, use_ai=not args.no_ai, until=args.until, only=_only(args), replan=args.replan)
    if out:
        print(f"\n成品資料夾：{out}")


def cmd_plan(args) -> None:
    from .pipeline import find_job, run_job
    factory = _factory(args)
    cfg = load_config(factory)
    job = find_job(args.job, cfg)
    ai_file = Path(args.ai).expanduser().resolve() if args.ai else None
    run_job(job, cfg, factory, use_ai=not args.no_ai, until="plan", ai_file=ai_file, replan=True)
    plan = read_json(job.plan)
    print(json.dumps({k: plan[k] for k in ("title", "chapters", "shorts", "highlights", "removes", "notes")},
                     ensure_ascii=False, indent=2))


def cmd_render(args) -> None:
    from .pipeline import find_job, run_job
    factory = _factory(args)
    cfg = load_config(factory)
    job = find_job(args.job, cfg)
    out = run_job(job, cfg, factory, use_ai=False, only=_only(args))
    if out:
        print(f"\n成品資料夾：{out}")


def cmd_preview(args) -> None:
    from .render import contact_sheet
    video = Path(args.video).expanduser().resolve()
    out = Path(args.out).expanduser() if args.out else video.with_name(video.stem + "_縮圖.png")
    times = contact_sheet(video, out, count=args.count)
    print(f"縮圖總覽：{out}")
    print("每格時間（秒）：" + "、".join(str(t) for t in times))


def cmd_watch(args) -> None:
    from .watch import watch
    factory = _factory(args)
    if not factory:
        raise FactoryError("還沒有工廠資料夾，請先 vf init <資料夾>")
    watch(factory, once=args.once)


def cmd_inbox(args) -> None:
    args.once = True
    cmd_watch(args)


def cmd_status(args) -> None:
    factory = _factory(args)
    cfg = load_config(factory)
    root = work_root(cfg)
    if factory:
        print(f"工廠：{factory}")
        inbox = factory / FOLDERS["inbox"]
        waiting = [p.name for p in inbox.iterdir() if not p.name.startswith(".")] if inbox.exists() else []
        print(f"01_毛片 等待中：{len(waiting)} 個" + (f"（{'、'.join(waiting[:8])}）" if waiting else ""))
    jobs = sorted([p for p in root.iterdir() if (p / "job.json").exists()], key=lambda p: p.stat().st_mtime,
                  reverse=True) if root.exists() else []
    if not jobs:
        print("還沒有任何工作。")
        return
    print(f"\n工作清單（{root}）：")
    for p in jobs[:30]:
        m = read_json(p / "job.json", {})
        dur = (m.get("media") or {}).get("duration")
        state = "✅ 完成" if m.get("finished") else ("❌ 失敗" if m.get("error") else "… 進行中/未完成")
        print(f"  {state}  {p.name}" + (f"（{fmt_clock(dur)}）" if dur else "") +
              (f"\n          成品：{m['output']}" if m.get("output") else ""))


def cmd_clean(args) -> None:
    cfg = load_config(_factory(args))
    root = work_root(cfg)
    freed = 0
    for p in (root.iterdir() if root.exists() else []):
        m = read_json(p / "job.json", {}) if (p / "job.json").exists() else None
        if m is None or (not m.get("finished") and not args.all):
            continue
        targets = [p] if args.all else [p / "source.mp4", p / "audio.wav", p / "render"]
        for t in targets:
            if t.exists():
                freed += sum(f.stat().st_size for f in ([t] if t.is_file() else t.rglob("*")) if f.is_file())
                shutil.rmtree(t) if t.is_dir() else t.unlink()
    print(f"已清出 {freed / 1024 ** 3:.1f} GB" + ("" if args.all else "（保留逐字稿與剪輯計畫，之後仍可重新規劃）"))


def cmd_autostart(args) -> None:
    from .watch import autostart
    factory = _factory(args)
    if args.action == "install" and not factory:
        raise FactoryError("還沒有工廠資料夾，請先 vf init <資料夾>")
    print(autostart(args.action, factory))


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="vf", description=HELP, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--factory", help="工廠資料夾（預設用 vf init 建立的那個）")
    sub = p.add_subparsers(dest="cmd")

    s = sub.add_parser("init", help="建立工廠資料夾")
    s.add_argument("path", nargs="?")
    s.set_defaults(func=cmd_init)

    s = sub.add_parser("doctor", help="檢查電腦環境")
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_doctor)

    s = sub.add_parser("models", help="查看/下載語音模型")
    s.add_argument("--download", action="store_true")
    s.set_defaults(func=cmd_models)

    s = sub.add_parser("run", help="剪一支影片")
    s.add_argument("input")
    s.add_argument("--name")
    s.add_argument("--no-ai", action="store_true", help="不用 AI，只用內建規則")
    s.add_argument("--until", choices=["analyze", "plan"], help="做到這一步就停（給 Claude 互動剪輯用）")
    s.add_argument("--only", help="只輸出 long,shorts,highlights 其中幾種")
    s.add_argument("--replan", action="store_true", help="重新規劃（忽略舊的 plan.json）")
    s.set_defaults(func=cmd_run)

    s = sub.add_parser("plan", help="（重新）產生剪輯計畫")
    s.add_argument("job")
    s.add_argument("--ai", help="AI 寫好的剪輯計畫 JSON 檔")
    s.add_argument("--no-ai", action="store_true")
    s.set_defaults(func=cmd_plan)

    s = sub.add_parser("render", help="依 plan.json 算圖")
    s.add_argument("job")
    s.add_argument("--only")
    s.set_defaults(func=cmd_render)

    s = sub.add_parser("preview", help="縮圖總覽")
    s.add_argument("video")
    s.add_argument("--out")
    s.add_argument("--count", type=int, default=12)
    s.set_defaults(func=cmd_preview)

    s = sub.add_parser("watch", help="監看 01_毛片")
    s.add_argument("--once", action="store_true", help="把現在有的處理完就結束")
    s.set_defaults(func=cmd_watch)

    s = sub.add_parser("inbox", help="把 01_毛片 現有的全部處理完")
    s.set_defaults(func=cmd_inbox)

    s = sub.add_parser("status", help="工作清單")
    s.set_defaults(func=cmd_status)

    s = sub.add_parser("clean", help="清掉已完成工作的暫存大檔")
    s.add_argument("--all", action="store_true", help="連逐字稿和計畫一起刪")
    s.set_defaults(func=cmd_clean)

    s = sub.add_parser("autostart", help="開機自動監看")
    s.add_argument("action", choices=["install", "remove"])
    s.set_defaults(func=cmd_autostart)
    return p


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except Exception:
            pass
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "func", None):
        parser.print_help()
        return 0
    try:
        args.func(args)
    except FactoryError as e:
        log(f"❌ {e}")
        return 1
    except KeyboardInterrupt:
        log("已停止。")
        return 130
    return 0

"""The production line: prepare → transcribe → analyze → plan → render → deliver."""

from __future__ import annotations

import html
import shutil
import time
import traceback
from pathlib import Path

from . import analyze as analyze_mod
from . import media, plan as plan_mod, render
from .config import FOLDERS, work_root
from .util import (FactoryError, add_log_file, fmt_clock, is_video, log, read_json, remove_log_file, safe_name,
                   write_json, write_text)

STEPS = ["prepare", "transcribe", "analyze", "plan", "render"]
STEP_LABELS = {"prepare": "整理素材", "transcribe": "語音辨識（字幕）", "analyze": "分析畫面與聲音",
               "plan": "規劃剪輯（挑精華、下標題）", "render": "算圖輸出"}


class Job:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.source = root / "source.mp4"
        self.audio = root / "audio.wav"
        self.transcript = root / "transcript.json"
        self.analysis = root / "analysis.json"
        self.markdown = root / "transcript.md"
        self.plan = root / "plan.json"
        self.ai_plan = root / "ai_plan.json"
        self.meta_path = root / "job.json"
        self.workdir = root / "render"
        self.log_path = root / "log.txt"

    @property
    def meta(self) -> dict:
        return read_json(self.meta_path, {}) or {}

    def save_meta(self, **updates) -> None:
        m = self.meta
        m.update(updates)
        write_json(self.meta_path, m)

    @property
    def name(self) -> str:
        return self.meta.get("name") or self.root.name


def collect_inputs(path: Path) -> list[Path]:
    if path.is_dir():
        vids = sorted([p for p in path.rglob("*") if is_video(p)])
        if not vids:
            raise FactoryError(f"資料夾裡沒有影片：{path}")
        return vids
    if not is_video(path):
        raise FactoryError(f"不是影片檔：{path}")
    return [path]


def find_job(ref: str, cfg: dict) -> Job:
    p = Path(ref).expanduser()
    if (p / "job.json").exists():
        return Job(p.resolve())
    cand = work_root(cfg) / ref
    if (cand / "job.json").exists():
        return Job(cand)
    raise FactoryError(f"找不到這個工作：{ref}（可用 vf status 看工作清單）")


def create_job(source: Path, cfg: dict, factory: Path | None, name: str | None = None) -> Job:
    inputs = collect_inputs(source)
    base = safe_name(name or (source.name if source.is_dir() else source.stem))
    root_dir = work_root(cfg)
    root_dir.mkdir(parents=True, exist_ok=True)
    sig = [[str(p), p.stat().st_size] for p in inputs]
    cand, n = base, 1
    while (root_dir / cand / "job.json").exists():
        if (read_json(root_dir / cand / "job.json") or {}).get("signature") == sig:
            log(f"接續之前的工作：{cand}")
            return Job(root_dir / cand)
        n += 1
        cand = f"{base}_{n}"
    job = Job(root_dir / cand)
    job.root.mkdir(parents=True, exist_ok=True)
    srts = [p.with_suffix(".srt") for p in inputs]
    srt_hints = [str(s) if s.exists() else None for s in srts]
    job.save_meta(name=cand, inputs=[str(p) for p in inputs], source_path=str(source), signature=sig,
                  factory=str(factory) if factory else "", srt_hints=srt_hints, created=time.strftime("%Y-%m-%d %H:%M"))
    return job


# ── status file visible in 02_處理中 (also on the phone) ─────────────────

class Status:
    def __init__(self, factory: Path | None, name: str) -> None:
        self.path = factory / FOLDERS["processing"] / f"{name}.txt" if factory else None
        self.name = name
        self.started = time.time()

    def update(self, step: str, extra: str = "") -> None:
        if not self.path:
            return
        idx = STEPS.index(step) + 1 if step in STEPS else 0
        lines = [f"🎬 {self.name}", f"進度：{idx}/{len(STEPS)}　{STEP_LABELS.get(step, step)}", extra,
                 f"開始時間：{time.strftime('%H:%M', time.localtime(self.started))}", "（完成後這個檔案會自動消失）"]
        try:
            write_text(self.path, "\n".join(l for l in lines if l) + "\n")
        except OSError:
            pass

    def done(self) -> None:
        if self.path:
            self.path.unlink(missing_ok=True)

    def failed(self, err: str) -> None:
        if not self.path:
            return
        fail = self.path.with_name(f"{self.name}_失敗.txt")
        write_text(fail, f"❌ {self.name} 處理失敗\n\n{err}\n\n修正後把毛片重新放回 01_毛片，或在 Claude Code 說「重試 {self.name}」。\n")
        self.path.unlink(missing_ok=True)


# ── steps ──────────────────────────────────────────────────────────────────

def step_prepare(job: Job, cfg: dict) -> dict:
    meta = job.meta
    if job.source.exists() and meta.get("media"):
        return meta["media"]
    inputs = [Path(p) for p in meta["inputs"]]
    log(f"① 整理素材（{len(inputs)} 個檔案）")
    tmp = job.root / "source.partial.mp4"
    info = media.conform(inputs, tmp, cfg, job.root / "conform")
    tmp.replace(job.source)
    shutil.rmtree(job.root / "conform", ignore_errors=True)
    job.save_meta(media=info)
    return info


def step_transcribe(job: Job, cfg: dict, info: dict) -> dict:
    from .transcribe import transcribe
    if not job.audio.exists():
        media.extract_audio(job.source, job.audio)
    if job.transcript.exists():
        return read_json(job.transcript)
    log("② 語音辨識，產生逐字稿與字幕")
    meta = job.meta
    hints = meta.get("srt_hints") or []
    hint = None
    if hints and all(hints):
        if len(hints) == 1:
            hint = Path(hints[0])
        else:  # every clip came with its own subtitles: line them up on the joined timeline
            by_name = {Path(i).name: Path(h) for i, h in zip(meta["inputs"], hints)}
            parts = [(by_name[c["file"]], c["start"]) for c in info.get("clips", []) if c["file"] in by_name]
            if len(parts) == len(hints):
                from .transcribe import combine_srts
                hint = job.root / "combined.srt"
                combine_srts(parts, hint)
    return transcribe(job.audio, job.transcript, cfg, info["duration"], hint)


def step_analyze(job: Job, cfg: dict, info: dict, transcript: dict) -> dict:
    cached = read_json(job.analysis)
    if cached:
        return cached
    log("③ 分析停頓、音量高點、場景切換")
    data = analyze_mod.analyze(job.source, job.audio, transcript, info)
    write_json(job.analysis, data)
    return data


def step_plan(job: Job, cfg: dict, transcript: dict, analysis: dict, use_ai: bool, ai_file: Path | None = None) -> dict:
    log("④ 規劃剪輯")
    cands = plan_mod.candidates_for_prompt(transcript, analysis, cfg)
    md = analyze_mod.transcript_markdown(job.name, analysis, transcript, cands)
    write_text(job.markdown, md)
    plan = plan_mod.heuristic_plan(job.name, transcript, analysis, cfg)
    ai = None
    if ai_file:
        ai = read_json(ai_file)
        if ai is None:
            raise FactoryError(f"讀不到 AI 剪輯計畫：{ai_file}")
        log(f"  使用 AI 剪輯計畫：{ai_file.name}")
    elif use_ai and (cfg.get("ai") or {}).get("enabled", True):
        try:
            ai = plan_mod.ask_ai(plan_mod.build_ai_prompt(md, analysis, cfg), cfg)
            write_json(job.ai_plan, ai)
        except Exception as e:  # never let the AI step stop the factory
            log(f"  ⚠️ AI 規劃失敗，改用內建規則：{e}")
            plan.setdefault("notes", []).append(f"AI 規劃失敗（{str(e)[:120]}），這次用內建規則")
    if ai:
        plan = plan_mod.apply_ai(plan, ai, transcript, analysis, cfg)
    write_json(job.plan, plan)
    log(f"  剪輯計畫：{len(plan.get('chapters') or [])} 個章節、{len(plan.get('shorts') or [])} 支短片、"
        f"{len((plan.get('highlights') or {}).get('clips') or [])} 個精華片段（{ '🤖 AI' if plan['planner'] == 'ai' else '內建規則'}）")
    return plan


def step_render(job: Job, cfg: dict, plan: dict, transcript: dict, analysis: dict, assets: Path | None,
                only: set[str] | None) -> dict:
    log("⑤ 算圖輸出")
    job.workdir.mkdir(parents=True, exist_ok=True)
    results: dict = {"long": None, "shorts": [], "highlights": None, "errors": []}

    def want(kind: str) -> bool:
        return only is None or kind in only

    if want("long") and cfg["long"].get("enabled", True):
        try:
            results["long"] = render.render_long(job.source, job.workdir, plan, transcript, analysis, cfg, assets)
        except FactoryError as e:
            results["errors"].append(f"長片：{e}")
            log(f"  ❌ 長片失敗：{e}")
    if want("shorts") and cfg["shorts"].get("enabled", True):
        for k, short in enumerate(plan.get("shorts") or []):
            try:
                r = render.render_short(k, short, job.source, job.workdir, plan, transcript, analysis, cfg, assets)
                if r:
                    results["shorts"].append(r)
            except FactoryError as e:
                results["errors"].append(f"短片 {k + 1}：{e}")
                log(f"  ❌ 短片 {k + 1} 失敗：{e}")
    if want("highlights") and cfg["highlights"].get("enabled", True):
        try:
            results["highlights"] = render.render_highlights(job.source, job.workdir, plan, analysis, cfg, assets)
        except FactoryError as e:
            results["errors"].append(f"精華：{e}")
            log(f"  ❌ 精華失敗：{e}")
    return results


# ── delivery & report ──────────────────────────────────────────────────────

def _move(src: Path, dst: Path) -> Path:
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.exists():
        dst.unlink()
    shutil.move(str(src), str(dst))
    return dst


def deliver(job: Job, cfg: dict, factory: Path | None, plan: dict, results: dict, analysis: dict) -> Path:
    out_dir = (factory / FOLDERS["output"] / job.name) if factory else (job.root / "成品")
    out_dir.mkdir(parents=True, exist_ok=True)
    delivered: dict = {"long": None, "shorts": [], "highlights": None}
    title = safe_name(plan.get("title") or job.name, 30)
    stale_prefixes = []
    if results.get("long"):
        stale_prefixes.append("長片_")
    if results.get("shorts"):
        stale_prefixes.append("短片")
    if results.get("highlights"):
        stale_prefixes.append("精華_")
    for p in out_dir.iterdir():
        if p.is_file() and p.name.startswith(tuple(stale_prefixes)):
            p.unlink()
    if results.get("long"):
        r = results["long"]
        v = _move(r["video"], out_dir / f"長片_{title}.mp4")
        srt = _move(r["srt"], out_dir / f"長片_{title}.srt") if r.get("srt") and Path(r["srt"]).exists() else None
        delivered["long"] = {**r, "video": v, "srt": srt}
        marks = r.get("chapters") or []
        good = len(marks) >= 3 and all(b["time"] - a["time"] >= 10 for a, b in zip(marks, marks[1:]))
        if marks:
            body = "\n".join(f"{fmt_clock(m['time'])} {m['title'] or f'第 {i + 1} 段'}" for i, m in enumerate(marks))
            note = "" if good else "\n\n（YouTube 需要至少 3 個章節、每章 10 秒以上才會顯示章節）"
            write_text(out_dir / "章節.txt", "把下面貼到 YouTube 影片說明欄，就會自動產生章節：\n\n" + body + note + "\n")
    for k, r in enumerate(results.get("shorts") or []):
        s = r["short"]
        stem = f"短片{k + 1}_{safe_name(s.get('title') or job.name, 20)}"
        v = _move(r["video"], out_dir / f"{stem}.mp4")
        srt = _move(r["srt"], out_dir / f"{stem}.srt") if Path(r["srt"]).exists() else None
        delivered["shorts"].append({**r, "video": v, "srt": srt})
    if results.get("highlights"):
        hl_title = safe_name((plan.get("highlights") or {}).get("title") or job.name, 30)
        v = _move(results["highlights"]["video"], out_dir / f"精華_{hl_title}.mp4")
        delivered["highlights"] = {**results["highlights"], "video": v}
    # products not re-rendered this time keep their earlier files; list them in the report too
    if not delivered["long"]:
        old_long = sorted(out_dir.glob("長片_*.mp4"))
        if old_long:
            delivered["long"] = {"video": old_long[0], "duration": media.media_duration(old_long[0])}
    if not delivered["highlights"]:
        old_hl = sorted(out_dir.glob("精華_*.mp4"))
        if old_hl:
            delivered["highlights"] = {"video": old_hl[0], "duration": media.media_duration(old_hl[0]), "clips": []}
    if delivered["shorts"]:
        blocks = []
        for k, r in enumerate(delivered["shorts"]):
            s = r["short"]
            tags = " ".join(f"#{t}" for t in s.get("hashtags") or [])
            blocks.append(f"【短片 {k + 1}】{s.get('title', '')}\n{s.get('caption', '')}\n{tags}".strip())
        write_text(out_dir / "短片文案.txt", "\n\n".join(blocks) + "\n")
    write_report(out_dir, job, plan, delivered, analysis, results.get("errors") or [])
    return out_dir


def write_report(out_dir: Path, job: Job, plan: dict, d: dict, analysis: dict, errors: list[str]) -> None:
    e = html.escape

    def vid(p: Path | None) -> str:
        return f'<video controls preload="metadata" src="{e(p.name)}"></video>' if p else ""

    parts = [f"<h1>{e(plan.get('title') or job.name)}</h1>",
             f"<p class=meta>原始長度 {fmt_clock(analysis['duration'])}｜規劃：{'🤖 AI 剪輯師' if plan.get('planner') == 'ai' else '內建規則'}"
             f"｜完成時間 {time.strftime('%Y-%m-%d %H:%M')}</p>"]
    if plan.get("summary"):
        parts.append(f"<p>{e(plan['summary'])}</p>")
    for err in errors:
        parts.append(f"<p class=err>❌ {e(err)}</p>")
    for n in plan.get("notes") or []:
        parts.append(f"<p class=note>⚠️ {e(n)}</p>")
    if d.get("long"):
        L = d["long"]
        detail = f"（保留 {fmt_clock(L['source_kept'])} 的內容，剪了 {L['cuts']} 刀）" if L.get("cuts") else ""
        parts.append(f"<h2>長片</h2>{vid(L['video'])}<p class=meta>{fmt_clock(L['duration'])}{detail}</p>")
        if L.get("chapters"):
            parts.append("<ol>" + "".join(f"<li>{fmt_clock(c['time'])} {e(c['title'])}</li>" for c in L["chapters"]) + "</ol>")
        if plan.get("removes"):
            parts.append("<details><summary>AI 刪掉的片段</summary><ul>" + "".join(
                f"<li>{fmt_clock(r['start'])}–{fmt_clock(r['end'])}：{e(r.get('reason', ''))}</li>" for r in plan["removes"])
                + "</ul></details>")
    if d.get("shorts"):
        parts.append("<h2>短片</h2><div class=grid>")
        for k, r in enumerate(d["shorts"]):
            s = r["short"]
            tags = " ".join(f"#{t}" for t in s.get("hashtags") or [])
            parts.append(f"<div class=card>{vid(r['video'])}<h3>{k + 1}. {e(s.get('title', ''))}</h3>"
                         f"<p class=meta>來源 {fmt_clock(s['start'])}–{fmt_clock(s['end'])}｜{r['duration']:.0f} 秒</p>"
                         f"<p>{e(s.get('caption', ''))}</p><p class=tags>{e(tags)}</p>"
                         f"<p class=meta>{e(s.get('reason', ''))}</p></div>")
        parts.append("</div>")
    if d.get("highlights"):
        H = d["highlights"]
        n_clips = f"{len(H['clips'])} 個片段，" if H.get("clips") else ""
        parts.append(f"<h2>精華</h2>{vid(H['video'])}<p class=meta>{n_clips}{H['duration']:.0f} 秒</p>")
    css = ("body{font-family:-apple-system,'PingFang TC','Microsoft JhengHei',sans-serif;max-width:980px;margin:24px auto;"
           "padding:0 16px;background:#fafafa;color:#222}video{width:100%;max-height:70vh;background:#000;border-radius:8px}"
           ".grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(260px,1fr));gap:16px}.card{background:#fff;"
           "padding:12px;border-radius:10px;box-shadow:0 1px 4px #0002}.meta{color:#777;font-size:14px}.tags{color:#1565c0}"
           ".err{color:#c62828}.note{color:#9a6700}@media(prefers-color-scheme:dark){body{background:#111;color:#eee}"
           ".card{background:#1c1c1c}}")
    doc = (f"<!doctype html><html lang=zh-Hant><meta charset=utf-8><meta name=viewport content='width=device-width,"
           f"initial-scale=1'><title>{e(job.name)}</title><style>{css}</style><body>{''.join(parts)}</body></html>")
    write_text(out_dir / "報告.html", doc)


# ── orchestration ──────────────────────────────────────────────────────────

def run_job(job: Job, cfg: dict, factory: Path | None, use_ai: bool = True, until: str | None = None,
            only: set[str] | None = None, ai_file: Path | None = None, replan: bool = False) -> Path | None:
    add_log_file(job.log_path)
    status = Status(factory, job.name)
    assets = factory / FOLDERS["assets"] if factory else None
    try:
        log(f"🎬 開始處理：{job.name}")
        status.update("prepare")
        info = step_prepare(job, cfg)
        status.update("transcribe", f"影片長度 {fmt_clock(info['duration'])}")
        transcript = step_transcribe(job, cfg, info)
        status.update("analyze")
        analysis = step_analyze(job, cfg, info, transcript)
        if until == "analyze":
            cands = plan_mod.candidates_for_prompt(transcript, analysis, cfg)
            write_text(job.markdown, analyze_mod.transcript_markdown(job.name, analysis, transcript, cands))
            status.done()
            log(f"✅ 分析完成。逐字稿：{job.markdown}")
            return None
        status.update("plan")
        plan = read_json(job.plan) if (job.plan.exists() and not replan and not ai_file) else None
        if plan is None:
            plan = step_plan(job, cfg, transcript, analysis, use_ai, ai_file)
        else:
            log("④ 使用現有剪輯計畫 plan.json")
        if until == "plan":
            status.done()
            log(f"✅ 剪輯計畫完成：{job.plan}")
            return None
        status.update("render", "長片、短片、精華依序輸出中")
        results = step_render(job, cfg, plan, transcript, analysis, assets, only)
        out_dir = deliver(job, cfg, factory, plan, results, analysis)
        if not cfg["watch"].get("keep_work_files", False):
            shutil.rmtree(job.workdir, ignore_errors=True)
        status.done()
        if results["errors"] and not (results["long"] or results["shorts"] or results["highlights"]):
            raise FactoryError("；".join(results["errors"]))
        log(f"✅ 完成！成品在：{out_dir}")
        job.save_meta(output=str(out_dir), finished=time.strftime("%Y-%m-%d %H:%M"))
        return out_dir
    except Exception as e:
        msg = str(e) if isinstance(e, FactoryError) else f"{e}\n{traceback.format_exc(limit=4)}"
        status.failed(msg)
        job.save_meta(error=msg[:2000])
        raise
    finally:
        remove_log_file(job.log_path)

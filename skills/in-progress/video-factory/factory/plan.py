"""Edit planning: which ranges to keep, chapters, shorts, highlights — by rules, then refined by AI."""

from __future__ import annotations

import json
import math
import re

from .transcribe import flat_words, is_filler
from .util import FactoryError, log, parse_time, run, text_width

PACES = {
    "tight": {"max_gap": 0.30, "pad_in": 0.08, "pad_out": 0.14},
    "normal": {"max_gap": 0.55, "pad_in": 0.12, "pad_out": 0.22},
    "relaxed": {"max_gap": 0.90, "pad_in": 0.15, "pad_out": 0.32},
}

HOOK_WORDS = ["為什麼", "怎麼", "如何", "秘訣", "關鍵", "重點", "最重要", "千萬", "一定要", "不要", "別再", "其實", "沒想到",
              "居然", "竟然", "真的", "第一", "教你", "告訴你", "問題", "錯", "方法", "技巧", "祕密", "秘密", "真相", "結果",
              "原來", "差別", "必看", "大家都", "很多人", "你知道", "why", "how", "secret", "mistake", "never", "always"]
WEAK_STARTS = ("然後", "所以", "但是", "而且", "就是", "那", "因為", "還有", "接著", "and ", "so ", "but ", "because ")
SENT_END = tuple("。！？!?…")


# ── interval helpers ───────────────────────────────────────────────────────

def merge(ranges: list[list[float]], tol: float = 0.0) -> list[list[float]]:
    out: list[list[float]] = []
    for s, e in sorted(ranges):
        if out and s <= out[-1][1] + tol:
            out[-1][1] = max(out[-1][1], e)
        else:
            out.append([s, e])
    return out


def subtract(ranges: list[list[float]], cuts: list[list[float]]) -> list[list[float]]:
    out = []
    cuts = merge([list(c) for c in cuts])
    for s, e in ranges:
        pieces = [[s, e]]
        for cs, ce in cuts:
            nxt = []
            for ps, pe in pieces:
                if ce <= ps or cs >= pe:
                    nxt.append([ps, pe])
                    continue
                if cs > ps:
                    nxt.append([ps, cs])
                if ce < pe:
                    nxt.append([ce, pe])
            pieces = nxt
        out += pieces
    return out


def intersect(ranges: list[list[float]], s: float, e: float) -> list[list[float]]:
    return [[max(a, s), min(b, e)] for a, b in ranges if b > s and a < e and min(b, e) - max(a, s) > 0.05]


# ── what to keep (silence / filler cutting) ────────────────────────────────

def keep_ranges(transcript: dict, duration: float, pace: str, remove_fillers: bool,
                removes: list[dict] | None = None, keep_always: list[list[float]] | None = None) -> list[list[float]]:
    words = flat_words(transcript)
    if pace == "off" or not words or pace not in PACES:
        if words:
            ranges = [[max(0.0, words[0]["s"] - 0.6), min(duration, words[-1]["e"] + 0.9)]]
        else:
            ranges = [[0.0, duration]]
    else:
        p = PACES[pace]
        if remove_fillers:
            kept = []
            for i, w in enumerate(words):
                if is_filler(w["w"]):
                    gap_before = w["s"] - words[i - 1]["e"] if i else 9
                    gap_after = words[i + 1]["s"] - w["e"] if i + 1 < len(words) else 9
                    if gap_before >= 0.12 or gap_after >= 0.12:
                        continue
                kept.append(w)
            words = kept or words
        ranges = []
        cur_s, cur_e, prev_e = words[0]["s"] - p["pad_in"], words[0]["e"] + p["pad_out"], words[0]["e"]
        for w in words[1:]:
            if w["s"] - prev_e <= p["max_gap"]:
                cur_e = max(cur_e, w["e"] + p["pad_out"])
            else:
                ranges.append([cur_s, cur_e])
                cur_s, cur_e = w["s"] - p["pad_in"], w["e"] + p["pad_out"]
            prev_e = max(prev_e, w["e"])
        ranges.append([cur_s, cur_e])
        ranges = merge(ranges)
    if keep_always:
        ranges = merge(ranges + [list(r) for r in keep_always])
    cuts = [[float(r["start"]), float(r["end"])] for r in (removes or []) if r.get("end", 0) > r.get("start", 0)]
    ranges = subtract(ranges, cuts)
    ranges = [[round(max(0.0, s), 3), round(min(duration, e), 3)] for s, e in ranges]
    return [r for r in ranges if r[1] - r[0] >= 0.25]


# ── chapters ───────────────────────────────────────────────────────────────

def _short_title(text: str, limit: int = 12) -> str:
    t = re.split(r"[，。！？!?,；;：:]", (text or "").strip())[0].strip()
    if text_width(t) <= limit:
        return t
    out = ""
    for ch in t:
        if text_width(out + ch) > limit:
            break
        out += ch
    return out.strip()


def heuristic_chapters(ranges, transcript, analysis, cfg) -> list[dict]:
    if not ranges:
        return [{"start": 0.0, "title": "開場"}]
    lc = cfg["long"]
    min_len = float(lc.get("min_chapter_seconds") or 60)
    clip_starts = [c["start"] for c in (analysis.get("clips") or [])[1:]]
    vlog = analysis.get("speech_ratio", 1) < 0.4
    scenes = analysis.get("scenes") or []
    segs = transcript.get("segments") or []
    chapters = [{"start": ranges[0][0]}]
    acc = 0.0
    for i, (s, e) in enumerate(ranges):
        if i:
            prev_e = ranges[i - 1][1]
            clip_cut = any(prev_e - 0.05 <= c <= s + 0.05 for c in clip_starts)
            gap = s - prev_e
            scene_cut = any(prev_e - 0.2 <= t <= s + 0.2 for t in scenes) and gap >= 1.0
            need = min(min_len, 8.0) if (clip_cut and vlog) else min_len
            if (clip_cut or gap >= 2.5 or scene_cut) and acc >= need:
                chapters.append({"start": s})
                acc = 0.0
        acc += e - s
    for k, ch in enumerate(chapters):
        seg = next((sg for sg in segs if sg["end"] > ch["start"] + 0.1), None)
        ch["title"] = ("開場" if k == 0 and len(chapters) > 1 else "") or (_short_title(seg["text"]) if seg else "") \
            or f"片段 {k + 1}"
        ch["start"] = round(ch["start"], 3)
    return chapters


def assign_chapters(ranges: list[list[float]], chapters: list[dict]) -> list[list[list[float]]]:
    starts = sorted(float(c["start"]) for c in chapters) or [0.0]
    groups: list[list[list[float]]] = [[] for _ in starts]
    for r in ranges:
        k = 0
        for j, st in enumerate(starts):
            if st <= r[0] + 0.05:
                k = j
        groups[k].append(r)
    return [g for g in groups if g]


# ── scoring helpers ────────────────────────────────────────────────────────

def _median(xs: list[float]) -> float:
    xs = sorted(xs)
    if not xs:
        return -30.0
    n = len(xs)
    return xs[n // 2] if n % 2 else (xs[n // 2 - 1] + xs[n // 2]) / 2


def _energy(curve, hop, s, e) -> tuple[float, float]:
    a, b = int(s / hop), max(int(s / hop) + 1, int(e / hop))
    vals = [v for v in curve[a:b] if v > -60]
    if not vals:
        return -60.0, -60.0
    return sum(vals) / len(vals), max(vals)


def _hook_score(text: str) -> float:
    low = text.lower()
    hits = sum(1 for w in HOOK_WORDS if w in low)
    q = 0.6 if re.search(r"[？?]", text) else 0.0
    return min(2.4, hits * 0.8) + q


def _preview(text: str, n: int = 28) -> str:
    text = re.sub(r"\s+", " ", text).strip()
    return text if len(text) <= n else text[:n] + "…"


# ── shorts & highlights (rule-based) ───────────────────────────────────────

def short_candidates(transcript, analysis, cfg, count: int | None = None) -> list[dict]:
    sc = cfg["shorts"]
    mn, mx = float(sc.get("min_seconds", 20)), float(sc.get("max_seconds", 60))
    count = int(sc.get("count", 3)) if count is None else count
    duration = analysis["duration"]
    segs = transcript.get("segments") or []
    curve, hop = analysis.get("loudness") or [], analysis.get("loudness_hop", 0.5)
    med = _median([v for v in curve if v > -55])
    if count <= 0 or duration < 3:
        return []
    if duration <= mx + 2:
        s = max(0.0, segs[0]["start"] - 0.3) if segs else 0.0
        e = min(duration, segs[-1]["end"] + 0.5) if segs else duration
        text = " ".join(x["text"] for x in segs)
        return [{"start": round(s, 2), "end": round(e, 2), "score": 1.0, "preview": _preview(text), "text": text}]
    cands = []
    if segs:
        total_chars = sum(len(s["text"]) for s in segs)
        speech = sum(s["end"] - s["start"] for s in segs) or 1
        gcps = total_chars / speech
        target = mn + (mx - mn) * 0.7
        for i in range(len(segs)):
            if segs[i]["text"].strip().lower().startswith(WEAK_STARTS) and i > 0:
                weak = 0.6
            else:
                weak = 0.0
            for j in range(i, len(segs)):
                s, e = segs[i]["start"], segs[j]["end"]
                dur = e - s
                if dur > mx:
                    break
                if dur < mn:
                    continue
                window = segs[i:j + 1]
                text = "".join(x["text"] for x in window if not is_filler(x["text"]))
                mean_db, _ = _energy(curve, hop, s, e)
                pauses = sum(max(0.0, window[k + 1]["start"] - window[k]["end"] - 1.0) for k in range(len(window) - 1))
                cps = len(text) / max(1.0, sum(x["end"] - x["start"] for x in window))
                score = ((mean_db - med) / 6.0 + (cps / max(gcps, 0.1) - 1.0) * 0.8 + _hook_score(window[0]["text"])
                         + min(1.0, sum(0.2 for w in HOOK_WORDS if w in text)) - weak - pauses * 0.15
                         + (0.5 if window[-1]["text"].strip().endswith(SENT_END) else 0.0)
                         - abs(dur - target) / target * 0.5)
                cands.append({"start": round(max(0.0, s - 0.2), 2), "end": round(min(duration, e + 0.3), 2),
                              "score": round(score, 2), "preview": _preview(window[0]["text"]), "text": text})
    else:
        scenes = analysis.get("scenes") or []
        length = min(mx, max(mn, 30.0))
        t = 0.0
        while t + length <= duration:
            mean_db, _ = _energy(curve, hop, t, t + length)
            n_sc = sum(1 for x in scenes if t <= x <= t + length)
            cands.append({"start": round(t, 2), "end": round(t + length, 2),
                          "score": round((mean_db - med) / 6 + n_sc * 0.3, 2), "preview": "（無對白片段）", "text": ""})
            t += 5.0
    chosen: list[dict] = []
    for c in sorted(cands, key=lambda c: -c["score"]):
        if all(c["end"] + 3 <= o["start"] or c["start"] >= o["end"] + 3 for o in chosen):
            chosen.append(c)
        if len(chosen) >= count:
            break
    return sorted(chosen, key=lambda c: c["start"])


def highlight_candidates(transcript, analysis, cfg) -> list[dict]:
    hc = cfg["highlights"]
    target = float(hc.get("target_seconds", 60))
    cmin, cmax = float(hc.get("clip_min_seconds", 3)), float(hc.get("clip_max_seconds", 10))
    duration = analysis["duration"]
    if duration < max(target * 2.0, 45):
        return []
    curve, hop = analysis.get("loudness") or [], analysis.get("loudness_hop", 0.5)
    med = _median([v for v in curve if v > -55])
    segs = transcript.get("segments") or []
    cands = []
    if segs and analysis.get("speech_ratio", 0) >= 0.2:
        for i in range(len(segs)):
            for j in range(i, min(i + 3, len(segs))):
                s, e = segs[i]["start"], segs[j]["end"]
                if e - s > cmax:
                    break
                if e - s < cmin:
                    continue
                text = "".join(x["text"] for x in segs[i:j + 1])
                _, peak = _energy(curve, hop, s, e)
                score = (peak - med) / 6 + _hook_score(text) * 0.6 + (0.4 if re.search(r"[！!]", text) else 0)
                cands.append({"start": round(max(0, s - 0.15), 2), "end": round(min(duration, e + 0.25), 2),
                              "score": round(score, 2), "preview": _preview(text, 20), "label": _short_title(text, 10)})
    else:
        scenes = [0.0] + list(analysis.get("scenes") or []) + [duration]
        for a, b in zip(scenes, scenes[1:]):
            ln = b - a
            if ln < cmin:
                continue
            clip = min(cmax, max(cmin, ln * 0.5))
            s = a + (ln - clip) / 2
            mean_db, _ = _energy(curve, hop, s, s + clip)
            cands.append({"start": round(s, 2), "end": round(s + clip, 2), "score": round((mean_db - med) / 6, 2),
                          "preview": "（畫面片段）", "label": ""})
        if len(cands) < 4:  # few scene cuts: sample evenly
            cands = []
            n = max(4, int(target / ((cmin + cmax) / 2)))
            step = duration / n
            for k in range(n):
                s = k * step + (step - cmax) / 2
                cands.append({"start": round(max(0, s), 2), "end": round(min(duration, max(0, s) + cmax), 2),
                              "score": 0.0, "preview": "（畫面片段）", "label": ""})
    chosen: list[dict] = []
    total = 0.0
    # spread picks over the whole video: best candidate per time bucket first
    n_buckets = max(3, int(math.ceil(target / ((cmin + cmax) / 2))))
    bucket_len = duration / n_buckets
    ranked = sorted(cands, key=lambda c: -c["score"])
    for pass_no in range(2):
        used_buckets = {int(c["start"] // bucket_len) for c in chosen}
        for c in ranked:
            if total >= target:
                break
            b = int(c["start"] // bucket_len)
            if pass_no == 0 and b in used_buckets:
                continue
            length = c["end"] - c["start"]
            if total > target * 0.5 and total + length > target * 1.25:
                continue
            if all(c["end"] + 5 <= o["start"] or c["start"] >= o["end"] + 5 for o in chosen):
                chosen.append(c)
                used_buckets.add(b)
                total += length
    return sorted(chosen, key=lambda c: c["start"])


# ── plan assembly ──────────────────────────────────────────────────────────

def heuristic_plan(name: str, transcript: dict, analysis: dict, cfg: dict) -> dict:
    duration = analysis["duration"]
    lc = cfg["long"]
    from .render import silent_clip_spans
    ranges = keep_ranges(transcript, duration, lc.get("pace", "normal"), lc.get("remove_fillers", True),
                         keep_always=silent_clip_spans(analysis, transcript))
    chapters = heuristic_chapters(ranges, transcript, analysis, cfg) if lc.get("chapters", True) else \
        [{"start": ranges[0][0] if ranges else 0.0, "title": "開場"}]
    segs = transcript.get("segments") or []
    shorts = []
    if cfg["shorts"].get("enabled", True):
        for c in short_candidates(transcript, analysis, cfg):
            first = _short_title(c.get("text") or c.get("preview") or "", 12)
            shorts.append({"start": c["start"], "end": c["end"], "title": first or name, "hook": first,
                           "caption": _preview(c.get("text", ""), 60), "hashtags": [], "reason": f"規則分數 {c['score']}"})
    highlights = []
    if cfg["highlights"].get("enabled", True):
        highlights = [{"start": c["start"], "end": c["end"], "label": c.get("label", "")}
                      for c in highlight_candidates(transcript, analysis, cfg)]
    title = _short_title(segs[0]["text"], 20) if segs else name
    return {
        "version": 1,
        "planner": "rules",
        "name": name,
        "title": name if not segs else title,
        "summary": "",
        "removes": [],
        "chapters": chapters,
        "shorts": shorts,
        "highlights": {"title": "", "clips": highlights},
        "notes": [],
    }


def candidates_for_prompt(transcript, analysis, cfg) -> dict:
    return {"shorts": short_candidates(transcript, analysis, cfg, count=max(6, int(cfg["shorts"].get("count", 3)) * 2)),
            "highlights": highlight_candidates(transcript, analysis, cfg)}


AI_PROMPT = """你是專業的影片剪輯師兼社群經營者。下面是一支影片的逐字稿與分析資料，請替它規劃剪輯。
只輸出一個 JSON 物件，不要任何其他文字、不要 markdown 程式碼框、不要使用任何工具。

剪輯規格：
1. 長片（完整版）：系統會自動剪掉停頓和「嗯、呃」。你只要在 "removes" 標出應該整段刪掉的片段：
   講錯重來的 NG（保留最後一次講好的）、明顯離題、重複內容、開頭結尾的準備動作或試音。沒有就給空陣列。
   "chapters" 替長片分章節：每章至少 {min_chapter} 秒，第一章 start 是 0，標題 4–12 個字，要讓觀眾一看就知道內容。
2. 短片：挑 {count} 支，每支 {smin}–{smax} 秒。每支都要「單獨看得懂」，前 3 秒要有鉤子（問題、反差、先講結論），
   結尾要有重點或收尾，不能從句子中間開始或在句子中間結束，不要包含「剛剛說的」「等一下會講」這類依賴上下文的話。
   每支給：title（14 字內，吸睛）、hook（畫面上方大標，12 字內）、caption（貼文文案 1–3 句）、
   hashtags（3–6 個，不用加 #）、reason（為什麼選這段）。
3. 精華：挑 {hl_hint}，情緒高點、金句、笑點、反應最大的地方，依時間先後排列，每段給 label（10 字內）。
4. 所有時間都是「來源影片的秒數」（數字），請對齊逐字稿段落的開始/結束時間。
5. "title"：長片的 YouTube 標題（30 字內）；"summary"：2–3 句影片摘要；"highlights_title"：精華影片標題。
6. 標題與文案使用跟影片相同的語言；中文一律用台灣繁體中文與台灣用語。

JSON 格式：
{{"title": "", "summary": "", "highlights_title": "",
 "removes": [{{"start": 0, "end": 0, "reason": ""}}],
 "chapters": [{{"start": 0, "title": ""}}],
 "shorts": [{{"start": 0, "end": 0, "title": "", "hook": "", "caption": "", "hashtags": [""], "reason": ""}}],
 "highlights": [{{"start": 0, "end": 0, "label": ""}}]}}

{transcript}
"""


def build_ai_prompt(transcript_md: str, analysis: dict, cfg: dict) -> str:
    hc = cfg["highlights"]
    if cfg["highlights"].get("enabled", True) and analysis["duration"] >= max(float(hc.get("target_seconds", 60)) * 2, 45):
        hl_hint = (f"總長約 {hc.get('target_seconds', 60)} 秒、每段 {hc.get('clip_min_seconds', 3)}–"
                   f"{hc.get('clip_max_seconds', 10)} 秒的片段")
    else:
        hl_hint = "0 段（影片太短，highlights 給空陣列）"
    count = int(cfg["shorts"].get("count", 3)) if cfg["shorts"].get("enabled", True) else 0
    return AI_PROMPT.format(min_chapter=cfg["long"].get("min_chapter_seconds", 60), count=count,
                            smin=cfg["shorts"].get("min_seconds", 20), smax=cfg["shorts"].get("max_seconds", 60),
                            hl_hint=hl_hint, transcript=transcript_md)


def extract_json(text: str) -> dict:
    text = (text or "").strip()
    fence = re.search(r"```(?:json)?\s*(\{.*\})\s*```", text, re.S)
    if fence:
        text = fence.group(1)
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        raise ValueError("AI 回覆裡沒有 JSON")
    return json.loads(text[start:end + 1])


def ask_ai(prompt: str, cfg: dict) -> dict:
    ac = cfg.get("ai") or {}
    cmd = ac.get("command") or ["claude", "-p"]
    if isinstance(cmd, str):
        cmd = cmd.split()
    log(f"  🤖 請 AI 剪輯師規劃（{' '.join(map(str, cmd))}）…")
    proc = run(cmd, input_text=prompt, timeout=float(ac.get("timeout_seconds", 900)), check=False)
    if proc.returncode != 0:
        raise FactoryError(f"AI 指令失敗：{(proc.stderr or proc.stdout or '').strip()[-400:]}")
    return extract_json(proc.stdout)


# ── validation / merge ─────────────────────────────────────────────────────

def _snap(t: float, segs: list[dict], words: list[dict], kind: str, tol: float = 2.0) -> float:
    key = "start" if kind == "start" else "end"
    best = min(segs, key=lambda s: abs(s[key] - t), default=None)
    if best is not None and abs(best[key] - t) <= tol:
        return best[key] - 0.15 if kind == "start" else best[key] + 0.25
    if words:
        k = "s" if kind == "start" else "e"
        w = min(words, key=lambda w: abs(w[k] - t))
        if abs(w[k] - t) <= tol:
            return w[k] - 0.1 if kind == "start" else w[k] + 0.2
    return t


def apply_ai(plan: dict, ai: dict, transcript: dict, analysis: dict, cfg: dict) -> dict:
    duration = analysis["duration"]
    segs = transcript.get("segments") or []
    words = flat_words(transcript)
    out = dict(plan)
    notes = list(plan.get("notes") or [])

    def clamp(x):
        return round(min(max(0.0, x), duration), 2)

    for key in ("title", "summary"):
        if isinstance(ai.get(key), str) and ai[key].strip():
            out[key] = ai[key].strip()

    removes = []
    for r in ai.get("removes") or []:
        s, e = parse_time(r.get("start")), parse_time(r.get("end"))
        if s is None or e is None or e - s < 0.3:
            continue
        removes.append({"start": clamp(_snap(s, segs, words, "start", 1.0) + 0.15),
                        "end": clamp(_snap(e, segs, words, "end", 1.0) - 0.25), "reason": str(r.get("reason", ""))[:80]})
    out["removes"] = [r for r in removes if r["end"] > r["start"]]

    chapters = []
    for c in ai.get("chapters") or []:
        s = parse_time(c.get("start"))
        title = str(c.get("title") or "").strip()[:16]
        if s is None or not title:
            continue
        chapters.append({"start": clamp(s), "title": title})
    chapters.sort(key=lambda c: c["start"])
    min_gap = max(10.0, float(cfg["long"].get("min_chapter_seconds", 60)) * 0.5)
    dedup = []
    for c in chapters:
        if not dedup or c["start"] - dedup[-1]["start"] >= min_gap:
            dedup.append(c)
    if dedup and cfg["long"].get("chapters", True):
        dedup[0]["start"] = 0.0
        out["chapters"] = dedup

    sc = cfg["shorts"]
    mn, mx = float(sc.get("min_seconds", 20)), float(sc.get("max_seconds", 60))
    shorts = []
    for c in ai.get("shorts") or []:
        s, e = parse_time(c.get("start")), parse_time(c.get("end"))
        if s is None or e is None or e <= s:
            continue
        s, e = clamp(_snap(s, segs, words, "start")), clamp(_snap(e, segs, words, "end"))
        if e - s > mx * 1.2:
            ends = [x["end"] + 0.25 for x in segs if s < x["end"] <= s + mx]
            e = clamp(max(ends)) if ends else clamp(s + mx)
        if e - s < min(mn * 0.6, duration):
            continue
        tags = c.get("hashtags") or []
        if isinstance(tags, str):
            tags = re.split(r"[\s,，]+", tags)
        shorts.append({"start": s, "end": e, "title": str(c.get("title") or "").strip()[:20] or "短片",
                       "hook": str(c.get("hook") or c.get("title") or "").strip()[:16],
                       "caption": str(c.get("caption") or "").strip(),
                       "hashtags": [str(t).lstrip("#").strip() for t in tags if str(t).strip()][:8],
                       "reason": str(c.get("reason") or "").strip()[:120]})
    if shorts or not sc.get("enabled", True):
        out["shorts"] = sorted(shorts, key=lambda c: c["start"])[: max(0, int(sc.get("count", 3)))]
    elif ai.get("shorts") is not None:
        notes.append("AI 給的短片時間無效，改用內建規則")

    hc = cfg["highlights"]
    cmin, cmax = float(hc.get("clip_min_seconds", 3)), float(hc.get("clip_max_seconds", 10))
    clips = []
    for c in ai.get("highlights") or []:
        s, e = parse_time(c.get("start")), parse_time(c.get("end"))
        if s is None or e is None or e <= s:
            continue
        s, e = clamp(s), clamp(e)
        if e - s > cmax * 1.5:
            e = clamp(s + cmax * 1.5)
        if e - s < cmin * 0.6:
            continue
        if all(e <= o["start"] or s >= o["end"] for o in clips):
            clips.append({"start": s, "end": e, "label": str(c.get("label") or "").strip()[:12]})
    hl = dict(plan.get("highlights") or {})
    if clips:
        hl["clips"] = sorted(clips, key=lambda c: c["start"])
    if isinstance(ai.get("highlights_title"), str):
        hl["title"] = ai["highlights_title"].strip()[:30]
    out["highlights"] = hl
    out["planner"] = "ai"
    out["notes"] = notes
    return out

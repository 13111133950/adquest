#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""知识库忠实度评测（项目二 知识库路径 · 阶段 7，调真实模型，不进离线门禁）。

## 判什么

读 `build/kb_generate.json` 里**生成过答案**的题，把回答按句编号、把该回答引用的
块原文（生成时模型实际看到的父块文本）作为证据，交给两名异族裁判各判两次
（证据在前 / 回答在前）：

    faithful_rate  两名裁判、两个顺序都判「忠实」的比例
    flip_rate      同一裁判两序结论不一致的比例（分母 = 裁判 × 条目）
    kappa          两裁结论（判「忠实/不忠实」的条目上）的 Cohen's kappa
    human_kappa    人工抽检 10% 的 kappa —— 本脚本只生成模板与算分，
                   **未标注时明确返回 null，并在结果卡标「未核验」**

## 纪律

  · 裁判异族：deepseek-v4-pro 主 + glm-5.3 副，读 config/models.yaml judging 角色；
    与生成侧（qwen）同族的配置直接拒绝（`adquest.kb.judge.load_judges`）。
  · 换序双判：每个裁判对同一份材料判两次，翻转不算通过。
  · 调用缓存：按 (模型 + prompt) 的 sha256 缓存到 build/kb_judge_cache.json，
    重跑不重复花钱；缓存不含密钥。

用法：
    uv run python eval/kb_judge.py                 # 全量判（约 1–3 分钟）
    uv run python eval/kb_judge.py --limit 2 --show
    uv run python eval/kb_judge.py --score-human   # 读人工标注模板算 kappa
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from adquest.generation.llm import chat  # noqa: E402
from adquest.kb.answer import split_sentences  # noqa: E402
from adquest.kb.judge import (  # noqa: E402
    cohen_kappa, judge_answer, load_judges, parse_reply, summarize_judgments,
)

BUILD = ROOT / "build"
GEN = BUILD / "kb_generate.json"
CORPUS = BUILD / "corpus.json"
OUT = BUILD / "kb_judge.json"
CACHE = BUILD / "kb_judge_cache.json"
HUMAN = BUILD / "kb_judge_human.yaml"

_lock = threading.Lock()
_cache: dict[str, str] = {}
_cache_dirty = 0


def _load_cache() -> None:
    global _cache
    if CACHE.exists():
        try:
            _cache = json.loads(CACHE.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            _cache = {}


def _save_cache(force: bool = False) -> None:
    global _cache_dirty
    with _lock:
        if not force and _cache_dirty < 5:
            return
        tmp = CACHE.with_suffix(".tmp")
        tmp.write_text(json.dumps(_cache, ensure_ascii=False), encoding="utf-8")
        tmp.replace(CACHE)
        _cache_dirty = 0


def _call_model(judge: dict, messages: list[dict], timeout: int = 90) -> str:
    model = str(judge.get("model") or "")
    kw = {"model": model, "temperature": 0.0, "max_tokens": 900,
          "timeout": timeout, "retries": 1}
    if model.startswith("glm"):
        # glm-5.3 只接受 enable_thinking=true（传 false 直接 HTTP 400），
        # 且推理 token 计入 max_tokens。实测 1600/3000/8000/16000 都会被推理吃光，
        # content 截成 '{' 或半截 JSON（74 条里的长答案：推理最多实测 14201 tok / 129 s，
        # 给 16000 仍有 6 个「顺序级」不清）。上限抬到模型允许的 32768 并放宽超时；
        # 按实际输出计费，上限不是成本。
        kw["thinking"] = True
        kw["max_tokens"] = 32768
        kw["timeout"] = max(timeout, 420)
    return chat(messages, **kw).text


def _ask(judge: dict, messages: list[dict]) -> str:
    """带缓存的模型调用。缓存 key 含模型与完整 messages。"""
    global _cache_dirty
    raw = json.dumps({"model": judge.get("model"), "messages": messages},
                     ensure_ascii=False, sort_keys=True)
    key = hashlib.sha256(raw.encode("utf-8")).hexdigest()
    with _lock:
        if key in _cache and parse_reply(_cache[key])["faithful"] is not None:
            # 缓存只认可解析的回复：上一轮预算不够截断成 '{' 的残片必须重调
            return _cache[key]
    reply = _call_model(judge, messages)
    with _lock:
        _cache[key] = reply
        _cache_dirty += 1
    _save_cache()
    return reply


def _evidence_for(cites: list[str], by_id: dict[str, dict]) -> list[dict]:
    """把引用块映射成生成时模型看到的证据（子块命中时给父块正文 + 版本元数据，去重）。"""
    seen: set[str] = set()
    evs: list[dict] = []
    for cid in cites or []:
        c = by_id.get(cid)
        if not c:
            continue
        pid = c.get("parent_id") if c.get("level") == "child" else ""
        p = by_id.get(pid) if pid else None
        key = p["chunk_id"] if p else c["chunk_id"]
        if key in seen:
            continue
        seen.add(key)
        evs.append({
            "chunk_id": key, "title": c.get("title", ""),
            "anchor": c.get("anchor", ""),
            "source_path": c.get("source_path", ""),
            "version": c.get("version", ""),
            "effective_from": c.get("effective_from", ""),
            "effective_to": c.get("effective_to", ""),
            "authority": c.get("authority", ""),
            "supersedes": list(c.get("supersedes") or []),
            "text": (p or c).get("text", ""),
        })
    return evs


def _one(row: dict, by_id: dict[str, dict], judges: list[dict]) -> dict:
    q = str(row.get("q") or "")
    text = str(row.get("text") or "")
    cites = list(row.get("cites") or [])
    evs = _evidence_for(cites, by_id)
    sents = [s for s in split_sentences(text) if s.strip()]
    started = time.time()
    jr = judge_answer(q, text, evs, ask=_ask, judges=judges, sentences=sents)
    return {
        "q": q, "type": row.get("type"), "gold": row.get("gold") or [],
        "cites": cites, "n_evidence": len(evs), "text": text,
        "faithful": jr["faithful"], "flip": jr["flip"],
        "errors": jr["errors"], "judges": jr["judges"],
        "elapsed_s": round(time.time() - started, 2),
    }


def _write_human_template(rows: list[dict], rate: float) -> dict:
    """按比例抽样生成人工标注模板（只生成一次，不覆盖已有标注）。"""
    if HUMAN.exists():
        return yaml.safe_load(HUMAN.read_text(encoding="utf-8")) or {}
    n = max(1, int(round(len(rows) * rate)))
    step = max(1, len(rows) // n)
    picked = rows[::step][:n]
    items = []
    for r in picked:
        prim = r["judges"][0]["verdict"] if r.get("judges") else None
        sec = r["judges"][1]["verdict"] if len(r.get("judges") or []) > 1 else None
        items.append({
            "q": r["q"],
            "answer_excerpt": (r.get("text") or "")[:200],
            "ai_primary": prim,
            "ai_secondary": sec,
            "human_faithful": "",   # 填 true / false
        })
    doc = {
        "sample_rate": rate,
        "note": "人工抽检模板：对 answer_excerpt 对照原文（build/kb_judge.json 可查全文）"
                "填 human_faithful=true/false；填完运行 --score-human。",
        "items": items,
    }
    HUMAN.write_text(yaml.safe_dump(doc, allow_unicode=True, sort_keys=False), encoding="utf-8")
    return doc


def _score_human(out_path: Path = OUT, human_path: Path = HUMAN) -> dict:
    """读人工标注并计算 kappa（人工 vs AI 共识）。未标注返回 n=0。"""
    if not human_path.exists():
        return {"n_labeled": 0, "kappa": None, "note": "人工抽检模板不存在"}
    doc = yaml.safe_load(human_path.read_text(encoding="utf-8")) or {}
    judged = json.loads(out_path.read_text(encoding="utf-8")) if out_path.exists() else {}
    by_q = {r["q"]: r for r in (judged.get("rows") or [])}
    hs: list[bool] = []
    ai: list[bool] = []
    for it in doc.get("items") or []:
        val = it.get("human_faithful")
        if val is None or val == "":
            continue
        if isinstance(val, str):
            low = val.strip().lower()
            if low not in ("true", "false"):
                continue
            v = low == "true"
        else:
            v = bool(val)
        r = by_q.get(it.get("q"))
        if not r:
            continue
        hs.append(v)
        ai.append(bool(r.get("faithful")))
    return {"n_labeled": len(hs), "kappa": cohen_kappa(hs, ai) if hs else None,
            "note": "" if hs else "尚未人工标注（模板已生成，human_faithful 全为空）"}


def main() -> int:
    ap = argparse.ArgumentParser(description="知识库忠实度评测：异族裁判 × 换序双判")
    ap.add_argument("--generate", default=str(GEN))
    ap.add_argument("--corpus", default=str(CORPUS))
    ap.add_argument("--out", default=str(OUT))
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--limit", type=int, default=0, help="只判前 N 条（冒烟用）")
    ap.add_argument("--show", action="store_true", help="打印不忠实条目摘要")
    ap.add_argument("--score-human", action="store_true", help="只算人工抽检 kappa，不调模型")
    args = ap.parse_args()

    out_path = Path(args.out)
    if args.score_human:
        h = _score_human(out_path)
        print(f"人工抽检：已标注 {h['n_labeled']} 条 · kappa={h['kappa']}"
              + (f" · {h['note']}" if h["note"] else ""))
        if out_path.exists():
            doc = json.loads(out_path.read_text(encoding="utf-8"))
            doc["human"] = h
            out_path.write_text(json.dumps(doc, ensure_ascii=False, indent=1), encoding="utf-8")
        return 0

    gen_doc = json.loads(Path(args.generate).read_text(encoding="utf-8"))
    all_rows = gen_doc.get("rows") or []
    answered = [r for r in all_rows if r.get("exit") == "answer" and (r.get("text") or "").strip()]
    if not answered:
        print("没有已生成答案的题（先跑 eval/kb_generate.py）")
        return 1
    if args.limit:
        answered = answered[: args.limit]

    corpus = json.loads(Path(args.corpus).read_text(encoding="utf-8"))
    by_id = {c["chunk_id"]: c for c in corpus.get("chunks") or []}
    judges = load_judges()
    print(f"裁判：{[(j['model'], j['family']) for j in judges]}")
    print(f"待判 {len(answered)} 条（生成答案题；调模型 + 缓存）…")

    _load_cache()
    rows: list[dict] = []
    t0 = time.time()
    with ThreadPoolExecutor(max_workers=max(1, args.workers)) as ex:
        futs = {ex.submit(_one, r, by_id, judges): i for i, r in enumerate(answered)}
        done = 0
        for fut in as_completed(futs):
            i = futs[fut]
            try:
                r = fut.result()
            except Exception as e:  # noqa: BLE001
                src = answered[i]
                r = {"q": src.get("q"), "type": src.get("type"), "gold": src.get("gold") or [],
                     "cites": src.get("cites") or [], "n_evidence": 0,
                     "text": src.get("text") or "", "faithful": False, "flip": False,
                     "errors": [f"{type(e).__name__}: {e}"], "judges": [], "elapsed_s": 0}
            rows.append(r)
            done += 1
            if done % 5 == 0 or done == len(answered):
                print(f"  {done}/{len(answered)} … {time.time() - t0:.0f}s")
    rows.sort(key=lambda r: r["q"])
    _save_cache(force=True)

    summary = summarize_judgments(rows)
    summary["elapsed_s"] = round(time.time() - t0, 1)
    summary["judges"] = [{"model": j["model"], "family": j["family"]} for j in judges]
    human = _score_human(out_path)
    # 人工模板在首次生成后保留已有标注，不覆盖
    _write_human_template(rows, 0.10)

    out_path.write_text(json.dumps({"summary": summary, "human": human, "rows": rows},
                                   ensure_ascii=False, indent=1), encoding="utf-8")
    print("\n" + "=" * 62)
    print(f"已判 {summary['n']} 条 · 忠实率 {summary['faithful_rate']}")
    print(f"换序翻转率 {summary['flip_rate']}（分母 裁判×条目）· 两裁 kappa {summary['kappa']}（n={summary['kappa_n']}）")
    print(f"无定论（翻转或解析不清）{summary['unclear']} · 调用异常 {summary['errors']}")
    print(f"人工抽检 kappa：{human['kappa']}（已标注 {human['n_labeled']} 条）"
          + (" ← 未核验" if not human["n_labeled"] else ""))
    if args.show:
        bad = [r for r in rows if not r["faithful"]]
        print(f"\n不忠实条目 {len(bad)} 条（前 10）：")
        for r in bad[:10]:
            reasons = [j["orders"]["evidence_first"]["reason"] for j in r["judges"]][:1]
            print(f"  [{r['type']}] {r['q'][:32]} | {reasons}")
    print(f"\n结果落 {out_path.as_posix()}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

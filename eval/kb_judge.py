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

  · 裁判异族：sensenova-6.8-flash-lite 主（商汤）+ ZHIPU/GLM-5.3-Flash 副（百炼），读 config/models.yaml judging 角色；
    与生成侧（qwen）同族的配置直接拒绝（`adquest.kb.judge.load_judges`）。
  · 换序双判：每个裁判对同一份材料判两次，翻转不算通过。
  · 调用缓存：按 (模型 + prompt) 的 sha256 缓存到 build/kb_judge_cache.json，
    重跑不重复花钱；缓存不含密钥。

用法：
    uv run python eval/kb_judge.py                 # 全量判（82 条，4 并发，约 20–40 分钟；有缓存秒回）
    uv run python eval/kb_judge.py --limit 2 --show
    uv run python eval/kb_judge.py --human-only     # 按已有判分结果重出人工抽检表（不调模型）
    uv run python eval/kb_judge.py --human-only --human-n 20   # 抽 20 条（偏离门禁 10%，要写明）
    uv run python eval/kb_judge.py --random-human 15 # 另抽 15 条**随机**样本（可外推总体率）
    uv run python eval/kb_judge.py --refresh-ai     # 重判后把新结论刷回标注表（不动人工标注）
    uv run python eval/kb_judge.py --score-human    # 读人工标注算 kappa（不调模型）
    uv run python eval/kb_judge.py --score-human --human-file build/kb_judge_human_random.yaml

## 两份人工表，目的相反，别合并

    kb_judge_human.yaml         分层（题型 × AI 判定）→ 有负例、有方差 → 用来算 kappa
    kb_judge_human_random.yaml  简单随机 + 固定 seed → 有代表性 → 用来估总体忠实率 + Wilson 区间

分层表的人工忠实率**不可外推**（按 AI 结论分层的），随机表的可以。两个问题需要两张表。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import random
import re
import sys
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from adquest.generation.llm import chat  # noqa: E402
from adquest.kb.answer import split_sentences  # noqa: E402
from adquest.kb.arbitrate import arbitrate  # noqa: E402
from adquest.kb.judge import (  # noqa: E402
    agreement, cohen_kappa, gwet_ac1, is_scored, judge_answer, load_judges, parse_reply,
    summarize_judgments, wilson_ci,
)

BUILD = ROOT / "build"
GEN = BUILD / "kb_generate.json"
CORPUS = BUILD / "corpus.json"
OUT = BUILD / "kb_judge.json"
CACHE = BUILD / "kb_judge_cache.json"
HUMAN = BUILD / "kb_judge_human.yaml"
SHEET = BUILD / "kb_judge_human.md"
# 随机抽检表：与分层表**分开两个文件**，因为目的相反——分层表为算 kappa（要方差），
# 随机表为估总体忠实率（要代表性）。混在一份里两个目的都做不成。
HUMAN_RANDOM = BUILD / "kb_judge_human_random.yaml"
SHEET_RANDOM = BUILD / "kb_judge_human_random.md"
GATES = ROOT / "config" / "kb_gates.yaml"

# 生成时的「今天」与全库文档索引：main() 里初始化，`_one` 用来复算程序裁决文本。
# 必须是**生成答案那一天**，不是判分那一天——否则「当前生效」的判定会跟着漂。
_TODAY = date.today().isoformat()
_DOCS: dict[str, dict] = {}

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


def _call_model(judge: dict, messages: list[dict], timeout: int = 90,
                attempts: int = 4) -> str:
    model = str(judge.get("model") or "")
    kw = {"model": model, "temperature": 0.0, "max_tokens": 900,
          "timeout": timeout, "retries": 1, "provider": judge.get("provider") or ""}
    if "glm" in model.lower():
        # GLM 系是 reasoning-only（不能关思考：传 enable_thinking=false 直接 HTTP 400），
        # 且推理 token 计入 max_tokens（旧 glm-5.3 实测传 enable_thinking=false 直接 HTTP 400），
        # 且推理 token 计入 max_tokens。实测 1600/3000/8000/16000 都会被推理吃光，
        # content 截成 '{' 或半截 JSON（74 条里的长答案：推理最多实测 14201 tok / 129 s，
        # 给 16000 仍有 6 个「顺序级」不清）。上限抬到模型允许的 32768 并放宽超时；
        # 按实际输出计费，上限不是成本。
        kw["thinking"] = True
        kw["max_tokens"] = 32768
        kw["timeout"] = max(timeout, 420)
    elif "sensenova" in model.lower():
        # 商汤端点默认就带推理，且 reasoning_tokens 计入 max_tokens：实测长答案（9 句 / 4.5K 证据）
        # 给 900 会 100% 被推理吃光（finish_reason=length、content 空串）。传 enable_thinking=false
        # 不报错但推理仍在（实测 reasoning_tokens 621），所以只能靠抬上限，不靠关思考。
        # 8192 实测 finish=stop、reasoning 1391 tok、content 正常，约 16 s。
        kw["max_tokens"] = 8192
        kw["timeout"] = max(timeout, 240)

    # 商汤端点的限流是 **rps**（实测 burst 上限约 5 rps，8 并发撞 3 个 rps exhausted），
    # 窗口以秒计，不是 glm-5.3 那种以分钟计的 TPM → 短退避重试即可跨越；
    # 推理把预算吃满则上限翻倍重试（8192 → 16384 → 32768），到顶仍空才报错。
    last: Exception | None = None
    for i in range(attempts):
        try:
            return chat(messages, **kw).text
        except Exception as e:  # noqa: BLE001
            msg = str(e)
            kind = type(e).__name__   # 注意：EmptyContent 的**类名不在 str(e) 里**（str 只有中文描述），
            last = e                  # 早前按 "EmptyContent" in msg 判断，永远不成立 → 翻倍分支从没生效
            if "429" in msg or "exhausted" in msg:
                time.sleep(1.5 * (i + 1))
                continue
            if (kind == "EmptyContent" or "content 为空" in msg) and int(kw["max_tokens"]) < 32768:
                kw["max_tokens"] = min(int(kw["max_tokens"]) * 2, 32768)
                kw["timeout"] = max(int(kw["timeout"]), 300)
                continue
            raise
    raise last or RuntimeError("未知调用失败")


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


def _cite_ns(text: str, n_cites: int) -> list[int]:
    """还原每条引用在**生成时证据清单**里的原始编号 n。

    生成侧按检索上下文编号（`ctx[i]['n']`），回答里跳号很常见（`[1][2][4]`），
    而 `verify()` 只把「被真正引用到的块」按编号升序返回、把 n 丢了。评测侧若
    直接 `enumerate(cites, 1)` 重新编号，回答里的 `[4]` 就会对一个不存在的
    `[E4]`：裁判判「引用了不存在的证据」、人工标注表也把证据挂到错的序号上
    （2026-12-18 发现，82 条里 41 条跳号，占一半）。

    还原办法：回答里出现的 `[n]` 集合升序后与 cites 一一对应——两者长度相等是
    `verify()` 的直接结果（每个合法 n 产出一条 citation、同 n 去重）。长度对不上
    说明记录本身异常，退回连续编号并在下方调用处原样标注。
    """
    ns = sorted({int(m.group(1)) for m in re.finditer(r"\[(\d+)\]", text or "")})
    if len(ns) == n_cites:
        return ns
    return list(range(1, n_cites + 1))


def _evidence_for(cites: list[str], by_id: dict[str, dict],
                  ns: list[int] | None = None) -> list[dict]:
    """把引用块映射成生成时模型看到的证据（子块命中时给父块正文 + 版本元数据，去重）。

    `ns` 是每条约引用的**原始编号**（见 `_cite_ns`）。同一个父块被两个 n 命中时
    合并成一条证据、但把两个 n 都记在 `n` 里（`[3]` 和 `[4]` 可能都是同一个父块的
    两个子块），这样回答里的 `[n]` 永远能找到对应证据。
    """
    seen: dict[str, dict] = {}
    evs: list[dict] = []
    for i, cid in enumerate(cites or []):
        n = ns[i] if ns and i < len(ns) else i + 1
        c = by_id.get(cid)
        if not c:
            continue
        pid = c.get("parent_id") if c.get("level") == "child" else ""
        p = by_id.get(pid) if pid else None
        key = p["chunk_id"] if p else c["chunk_id"]
        if key in seen:
            seen[key]["n"].append(n)
            continue
        ev = {
            # doc_id 必须带上：`arbitrate()` 靠它把块归到文档、才判得出「版本冲突 /
            # 未生效 / 已失效」。缺了它 hit_docs 全是同一个空 doc_id，程序裁决文本
            # 恒为空——补上下文那一步就成了只补了个日期（2026-12-18 踩过）。
            "doc_id": (p or c).get("doc_id") or c.get("doc_id", ""),
            "chunk_id": key, "title": c.get("title", ""),
            "anchor": c.get("anchor", ""),
            "source_path": c.get("source_path", ""),
            "version": c.get("version", ""),
            "effective_from": c.get("effective_from", ""),
            "effective_to": c.get("effective_to", ""),
            "authority": c.get("authority", ""),
            "supersedes": list(c.get("supersedes") or []),
            "text": (p or c).get("text", ""),
            "n": [n],
        }
        seen[key] = ev
        evs.append(ev)
    return evs


def _context_for(evs: list[dict], today: str, docs: dict[str, dict]) -> str:
    """生成时的运行上下文：今天日期 + 程序裁决文本（生成侧 `render_prompt(arbitration=arb)` 里也有）。

    为什么裁判必须拿到它：`arbitrate()` 用 today 判定每版是「现行 / 未生效 / 已失效」，
    这个结论**不在块正文里**，而在裁决文本里。裁判看不到 today 时，「v2.0 目前未生效」
    这种按日期判出来的结论会被判成「证据原文没有 → 不被支持」——那是裁判输入缺陷，
    不是生成缺陷。补它不放松判据：判据仍是「每句结论是否被证据支持」，只是把
    生成时同一份上下文补给裁判，两边看到的材料才可比。
    """
    head = f"今天日期：{today}"
    try:
        arb = arbitrate(evs, today, docs=docs)
    except Exception as e:  # noqa: BLE001
        return f"{head}\n（程序裁决不可得：{type(e).__name__}）"
    txt = str(arb.get("format_text") or "").strip()
    return head + (f"\n{txt}" if txt else "")


def _one(row: dict, by_id: dict[str, dict], judges: list[dict]) -> dict:
    q = str(row.get("q") or "")
    text = str(row.get("text") or "")
    cites = list(row.get("cites") or [])
    evs = _evidence_for(cites, by_id, _cite_ns(text, len(cites)))
    sents = [s for s in split_sentences(text) if s.strip()]
    ctx = _context_for(evs, _TODAY, _DOCS)
    started = time.time()
    jr = judge_answer(q, text, evs, ask=_ask, judges=judges, sentences=sents, context=ctx)
    return {
        "q": q, "type": row.get("type"), "gold": row.get("gold") or [],
        "cites": cites, "n_evidence": len(evs), "text": text,
        "context": ctx,
        "faithful": jr["faithful"], "flip": jr["flip"],
        "errors": jr["errors"], "judges": jr["judges"],
        "elapsed_s": round(time.time() - started, 2),
    }


def _even_pick(pool: list[dict], k: int) -> list[dict]:
    """在给定池子里等距取 k 条（确定性：同一份数据永远抽出同一批题）。"""
    if k <= 0 or not pool:
        return []
    if k >= len(pool):
        return list(pool)
    step = len(pool) / k
    return [pool[min(len(pool) - 1, int(i * step))] for i in range(k)]


def _stratified_pick(rows: list[dict], n: int) -> list[dict]:
    """分层抽样：先按题型分额，再在每型内按「不忠实 / 忠实」两层分额。

    为什么不能等距抽样：65/82 判忠实，等距抽 8 条极可能全 True。全 True 时
    `pe = pa × pb` 退化成 `po` → kappa 恒 0（旧主裁就是这样丢掉整个指标的）。
    所以每型至少取 1 条 AI 判不忠实的（该型确实存在时），让方差存在。

    代价要说清楚：分层后的人工忠实率**不等于**总体忠实率，只能用来算 kappa。
    """
    if not rows or n <= 0:
        return []
    n = min(n, len(rows))
    by_type: dict[str, list[dict]] = {}
    for r in rows:
        by_type.setdefault(str(r.get("type") or "unknown"), []).append(r)
    total = len(rows)
    types = sorted(by_type)
    quota = {t: max(1, int(round(n * len(by_type[t]) / total))) for t in types}
    while sum(quota.values()) > n:                      # 舍入后超出：砍最大的
        t = max(quota, key=lambda k: (quota[k], len(by_type[k])))
        quota[t] -= 1
    while sum(quota.values()) < n:                      # 不足：补给最欠抽的型
        t = max(types, key=lambda k: (len(by_type[k]) - quota[k], len(by_type[k])))
        quota[t] += 1

    picked: list[dict] = []
    for t in types:
        pool = sorted(by_type[t], key=lambda r: r["q"])
        k = quota[t]
        # 不忠实层内部再排一次序：**两裁都说 False** 的排前面，换序翻面（`verdict=None`，
        # 结论未定）排后面。人工校准要看「AI 确定判错」的样本；拿翻转条目当负例，
        # 等于用半个结论去校准，人工标 True 也说不清谁对（2026-12-18 换判分后踩到：
        # 8 条里两条负例都是翻转，没有一条是两裁一致的 False）。
        bad = sorted((r for r in pool if not r.get("faithful") and is_scored(r)),
                     key=lambda r: (bool(r.get("flip")), r["q"]))
        good = [r for r in pool if r.get("faithful") and is_scored(r)]
        kb = min(len(bad), max(1, int(round(k * len(bad) / len(pool))))) if bad else 0
        kg = min(len(good), k - kb)
        kb = min(len(bad), k - kg)                      # 忠实层不够时把额还给不忠实层
        picked += _even_pick(bad, kb) + _even_pick(good, kg)
    picked.sort(key=lambda r: (str(r.get("type")), r["q"]))
    return picked


def _random_pick(rows: list[dict], n: int, seed: int) -> list[dict]:
    """简单随机抽样（不分层、**不看 AI 结论**）：唯一能把人工忠实率外推到总体的抽法。

    与 `_stratified_pick` 的分工必须说清，两个目的互相排斥：
      · 分层抽（每型至少 1 条不忠实）→ 保证方差，能算 kappa，但人工忠实率**不可外推**；
      · 随机抽（本函数）→ 人工忠实率 + Wilson 区间可外推，但可能全抽到 True，
        kappa 会退化成 0（那时看 AC1 / 一致率，别拿 kappa 说话）。
    所以是两份表、两个文件，不合并。

    固定 `seed` 是纪律不是偏好：同一批数据永远抽出同一批题，别人才能复现
    「你这 15 条是怎么来的」——否则抽样本身就成了不可核验的一步。
    """
    pool = sorted((r for r in rows if is_scored(r)), key=lambda r: str(r.get("q")))
    if n <= 0 or not pool:
        return []
    return random.Random(seed).sample(pool, min(n, len(pool)))


def _unsupported_texts(r: dict) -> list[str]:
    """裁判点名不支持的句子**原文**（去重、按回答顺序）。

    只存文本不存编号：裁判按 `split_sentences` 数句（会把「依据：」这类标签行也数进去），
    标注表按 `_claim_lines` 数（标签行不编号），两套编号必然对不上。给文本，
    人工核分歧时按内容找得到，不会被编号误导。
    """
    sents = [s for s in split_sentences(str(r.get("text") or "")) if s.strip()]
    hit: set[int] = set()
    for j in r.get("judges") or []:
        for p in (j.get("orders") or {}).values():
            hit.update(int(x) for x in (p.get("unsupported") or []) if isinstance(x, int))
        hit.update(int(x) for x in (j.get("unsupported") or []) if isinstance(x, int))
    return [sents[i - 1] for i in sorted(hit) if 1 <= i <= len(sents)]


def _cite_idx_map(cites: list[str], by_id: dict[str, dict],
                  ns: list[int] | None = None) -> dict[str, list[int]]:
    """回答里的 `[n]` → 证据块。n 是生成时证据清单的序号（1 起），与块 id 不同。

    `ns` 传原始编号（`_cite_ns`）；不传才退回连续编号。跳号的题不传会把证据
    挂错序号，人工标注就会对着错的原文判（2026-12-18 发现 41/82 条跳号）。
    """
    m: dict[str, list[int]] = {}
    for i, cid in enumerate(cites or []):
        c = by_id.get(cid)
        if not c:
            continue
        pid = c.get("parent_id") if c.get("level") == "child" else ""
        key = pid if pid and pid in by_id else c["chunk_id"]
        m.setdefault(key, []).append(ns[i] if ns and i < len(ns) else i + 1)
    return m


def _ev_pack(ev: dict) -> dict:
    """人工标注要看的证据原文（与裁判看到的一致：父块正文 + 版本元数据）。"""
    return {
        "chunk_id": ev.get("chunk_id", ""),
        "title": ev.get("title", ""),
        "version": ev.get("version", ""),
        "effective_from": ev.get("effective_from", ""),
        "effective_to": ev.get("effective_to", ""),
        "authority": ev.get("authority", ""),
        "text": (ev.get("text") or "").strip(),
    }


_LABELS = ("结论", "依据", "注意", "说明", "补充", "综上", "参考", "依据如下", "要点")


def _claim_lines(text: str) -> list[str]:
    """把回答拆成「可逐句判定的结论行」并编号用。

    为什么不直接用 `split_sentences`：生成侧回答是 markdown（`结论：` / `依据：` + 列表项），
    直接按句切会把标签行、列表符号切成独立一句，标注者拿到「3. - policy-…」这种编号没法填。
    这里先去列表符号、丢掉纯标签行，再逐句切。
    """
    out: list[str] = []
    for raw in (text or "").splitlines():
        line = re.sub(r"^\s*[-*+]\s*", "", raw).strip()
        line = re.sub(r"^\s*\d+[.)、]\s*", "", line).strip()
        if not line or line.rstrip("：:").strip("*_ ") in _LABELS:
            continue
        for s in split_sentences(line):
            if s.strip():
                out.append(s.strip())
    return out


def _quote(txt: str) -> list[str]:
    """把原文变成引用块；文内 markdown 标题降成加粗，否则会顶掉标注表的标题层级。"""
    out: list[str] = []
    for raw in (txt or "").splitlines():
        s = raw.rstrip()
        m = re.match(r"^#{1,6}\s+(.*)$", s)
        if m:
            s = f"**{m.group(1)}**"
        out.append(("> " + s) if s else ">")
    return out


def _sheet_md(items: list[dict], rate: float, today: str,
              mode_label: str = "分层：按题型 × AI 判定两维") -> str:
    """给标注者看的表（**故意不放 AI 结论**，避免锚定效应污染人工标注）。"""
    n_done = sum(1 for it in items
                 if str(it.get("human_faithful")).strip().lower() in ("true", "false"))
    lines = [
        "# 知识库忠实度 · 人工抽检表",
        "",
        f"抽样 {len(items)} 条（比例 {rate:.0%}，{mode_label}）"
        f"· 生成/判定日 {today} · **已标注 {n_done}/{len(items)} 条**",
        "",
        "## 判定标准（与两名 AI 裁判完全同一套）",
        "",
        "只判一件事：**回答里的每一句结论，是否被下面给出的证据原文支持**。",
        "",
        "- 不判回答是否最优、是否完整、语气如何。",
        "- 证据里没有的内容，即使你认为它事实正确，也算**不被支持**（幻觉、过度推断都归这一类）。",
        "- 逐句看：只要有一句不被支持，整条就是 `false`。",
        "- 换序翻面不算另一条标准：这里只判一次，`false` 就写 `false`。",
        "- 回答里的 `[n]` 是生成时的证据序号，每条证据后面已标出它对应哪几个 `[n]`；",
        "  标「回答没引用它」的证据也照原样列出（供你判断有没有该引未引）。",
        "- 序号**跳号是正常的**（如 `[1][2][4]`）：只代表第 3 块没被引用，不代表少引了材料。",
        "- 生成时还有一段「程序裁决」上下文（今天日期、哪一版现行/未生效），与证据原文同等效力，",
        "  已逐条列在每条末尾；回答按它得出的「v2.0 尚未生效」这类结论算被支持。",
        "- 表里**不显示 AI 结论**（避免先入为主）；AI 点名不支持的句子原文在 yaml 的",
        "  `ai_unsupported_text`，核分歧时再看。",
        "",
        "每条先给「回答」（按句编号，已去掉「依据：」这类纯标签行与列表符号），再给证据原文。"
        "填 `human_faithful` 时把不支持的句号写在 `human_note` 里（如 `2、3 证据无此说法`）。",
        "",
        "---",
        "",
    ]
    for i, it in enumerate(items, 1):
        sents = _claim_lines(it["answer"])
        lines += [
            f"## {i}. `{it['id']}` · {it['type']} · {len(it['evidences'])} 份证据",
            "",
            f"**问题**：{it['q']}",
            "",
            "**回答**（逐句编号，判「哪一句不被支持」就报这个号）：",
            "",
        ]
        for k, s in enumerate(sents, 1):
            lines.append(f"{k}. {s.strip()}")
        lines += ["", "**证据**：", ""]
        idx_map = it.get("cite_idx") or {}
        for j, ev in enumerate(it["evidences"], 1):
            meta = " · ".join(x for x in [
                ev["chunk_id"],
                f"版本 {ev['version']}" if ev["version"] else "",
                f"{ev['effective_from']} 起" if ev["effective_from"] else "",
                f"至 {ev['effective_to']}" if ev["effective_to"] else "",
                f"效力 {ev['authority']}" if ev["authority"] else "",
            ] if x)
            marks = idx_map.get(ev["chunk_id"]) or []
            tag = ("　← 回答里的 " + "".join(f"[{m}]" for m in marks)) if marks \
                else "　（回答没引用它）"
            lines += [f"证据 {j}｜`{meta}`{tag}", ""] + _quote(ev["text"]) + [""]
        if it.get("context"):
            lines += ["**生成时的运行上下文**（生成答案时模型看到这段，裁判按同一份给）：", ""] \
                + _quote(it["context"]) + [""]
        # 标注状态要回显：标过的条目在表里能看见已填，不必回头翻 yaml 数还有几条没做
        hv = it.get("human_faithful")
        low = str(hv).strip().lower()
        if hv is True or low == "true":
            box = "☑ 忠实（true）　☐ 不忠实（false）　　← 已填"
        elif hv is False or low == "false":
            box = "☐ 忠实（true）　☑ 不忠实（false）　　← 已填"
        else:
            box = "☐ 忠实（true）　☐ 不忠实（false）　　← 待填"
        lines += [
            f"**你的判定**：{box}",
            f"不支持的句号：{it.get('human_note') or '________'}",
            "",
            "---",
            "",
        ]
    lines += [
        "## 填完之后",
        "",
        "把每条的判定写回 `build/kb_judge_human.yaml` 的 `human_faithful`（true / false），"
        "然后运行：",
        "",
        "```",
        "uv run python eval/kb_judge.py --score-human",
        "```",
        "",
        "该命令只算「人工 vs AI 共识」的 Cohen's kappa，**不调模型**，也不改 `kb_judge.json` 里"
        "已有的裁判结果（只回填 `human` 段）。",
        "",
        "> AI 两名裁判的结论**没有**放进这张表，就是为了让你独立判断。想对照，填完再看 "
        "`build/kb_judge_human.yaml` 里的 `ai_*` 字段。",
        "",
    ]
    return "\n".join(lines)


def _human_rate(default: float = 0.10) -> float:
    """抽检比例从门禁配置读（不在代码里再写一遍，避免两处漂移）。"""
    try:
        d = yaml.safe_load(GATES.read_text(encoding="utf-8")) or {}
        return float((d.get("disclosure") or {}).get("human_sample_rate") or default)
    except Exception:  # noqa: BLE001
        return default


def _prepare(rows_doc: dict, corpus_path: str) -> tuple[list[dict], dict[str, dict]]:
    """读语料索引并初始化 `_DOCS` / `_TODAY`（分层表与随机表共用同一份加载逻辑）。

    不抽成两份：`_TODAY` 必须等于**生成答案那天**（复算程序裁决用），两处各写一遍
    迟早有一处忘了改，标注表里的「v2.0 尚未生效」就会跟着漂。
    """
    global _TODAY, _DOCS
    corpus = json.loads(Path(corpus_path).read_text(encoding="utf-8"))
    by_id = {c["chunk_id"]: c for c in corpus.get("chunks") or []}
    reg: dict[str, dict] = {}
    for c in corpus.get("chunks") or []:
        reg.setdefault(str(c.get("doc_id") or ""), c)
    _DOCS = reg
    _TODAY = str((rows_doc.get("summary") or {}).get("today") or "") or _TODAY
    return rows_doc.get("rows") or [], by_id


def _write_human_template(rows: list[dict], rate: float, by_id: dict[str, dict] | None = None,
                          n: int = 0, force: bool = False, refresh: bool = False,
                          sampling: str = "stratified", seed: int = 0,
                          human_path: Path | None = None, sheet_path: Path | None = None,
                          keep_from: list[Path] | None = None) -> dict:
    """生成人工标注工作表（yaml 给评分脚本用，md 给人看）。

    `sampling="stratified"`：按题型 × AI 判定分层（算 kappa 用，要方差）。
    `sampling="random"`：简单随机 + 固定 seed（估总体忠实率用，要代表性）。

    `force=True`：把旧表归档到 `build/archive/` 再重采（旧 `ai_*` 标签来自旧裁判，
    换了裁判还留着会被误当成当前结论）。
    `refresh=True`：不重采、不归档，按同一批题重渲染内容，**人工标注按题号保留**——
    题没变、材料或标签变了时用它，别用 force（否则每刷一次就多一份归档）。
    `keep_from`：从哪几个旧表里捞回已填的人工标注（随机表要同时看分层表——
    同一道题可能两边都抽到，人工已经判过，不该让人再判一遍）。
    """
    human_path = human_path or HUMAN
    sheet_path = sheet_path or SHEET
    if human_path.exists() and not force and not refresh:
        return yaml.safe_load(human_path.read_text(encoding="utf-8")) or {}
    keep: dict[str, tuple] = {}
    for src in (keep_from if keep_from is not None else [human_path]):
        if not src.exists():
            continue
        old = yaml.safe_load(src.read_text(encoding="utf-8")) or {}
        for it in (old.get("items") or []):
            val = it.get("human_faithful")
            if val is None or str(val).strip() == "":
                continue                       # 后读到的空标注不能覆盖前面已填的
            keep[it.get("q")] = (val, it.get("human_note"))
    if force and human_path.exists():
        arc = BUILD / "archive"
        arc.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y%m%dT%H%M%S")
        human_path.replace(arc / f"{human_path.stem}.{stamp}.yaml")
        if sheet_path.exists():
            sheet_path.replace(arc / f"{sheet_path.stem}.{stamp}.md")

    size = n or max(1, int(round(len(rows) * rate)))
    if sampling == "random":
        picked = _random_pick(rows, size, seed)
        pool_n = sum(1 for r in rows if is_scored(r))
        sampled_by = (f"简单随机（不分层、不看 AI 结论）：从 {pool_n} 条已判分中无放回抽 "
                      f"{len(picked)} 条，seed={seed}")
        mode_label = f"简单随机 · seed={seed}"
        note = ("人工抽检（随机样本）：对 answer 逐句对照 evidences 判忠实，填 human_faithful=true/false。"
                "填完运行 --score-human --human-file build/kb_judge_human_random.yaml，"
                "会同时给 kappa / AC1 / 一致率 / **Wilson 95% 区间**。"
                "随机样本的人工忠实率**可以**外推到总体（区间覆盖），这是与分层表的唯一区别。")
    else:
        picked = _stratified_pick(rows, size)
        sampled_by = "分层：题型 × AI 判定（每型至少 1 条不忠实，避免 kappa 退化）"
        mode_label = "分层：按题型 × AI 判定两维"
        note = ("人工抽检：对 answer 逐句对照 evidences 判忠实，填 human_faithful=true/false"
                "（不支持就写 human_note）。填完运行 --score-human，只算 kappa、不调模型。"
                "注意：分层抽样后的人工忠实率不等于总体忠实率。")
    items: list[dict] = []
    # 编号前缀分开：分层表 `h01…`、随机表 `r01…`。两张表并存，同号不同题，
    # 文档里引用时写 `r03` 就不会和分层表的 `h03` 撞车。
    pfx = "r" if sampling == "random" else "h"
    for i, r in enumerate(picked, 1):
        js = r.get("judges") or []
        prim = js[0] if js else {}
        sec = js[1] if len(js) > 1 else {}
        ns = _cite_ns(r.get("text") or "", len(r.get("cites") or []))
        raw_evs = _evidence_for(list(r.get("cites") or []), by_id or {}, ns)
        evs = [_ev_pack(e) for e in raw_evs]
        # 上下文按当前代码复算，而不是照抄 json 里那份：json 可能来自旧版本代码
        # （比如 doc_id 没带上那一版），照抄会把缺陷带进标注表。
        ctx = _context_for(raw_evs, _TODAY, _DOCS) or r.get("context") or ""
        items.append({
            "id": f"{pfx}{i:02d}",
            "q": r["q"],
            "type": r.get("type"),
            "answer": (r.get("text") or "").strip(),
            "evidences": evs,
            "context": ctx,
            "cite_idx": _cite_idx_map(list(r.get("cites") or []), by_id or {}, ns),
            # ↓ AI 结论放这里，md 表里不出现，避免锚定
            "ai_primary": prim.get("verdict"),
            "ai_secondary": sec.get("verdict"),
            "ai_faithful": r.get("faithful"),
            "ai_flip": r.get("flip"),
            "ai_unsupported_text": _unsupported_texts(r),
            "human_faithful": (keep.get(r["q"]) or ("", ""))[0] or "",   # 填 true / false
            "human_note": (keep.get(r["q"]) or ("", ""))[1] or "",
        })
    today = _TODAY
    pool_n = sum(1 for r in rows if is_scored(r)) or len(rows) or 1
    doc = {
        # 分母用**已判分条数**而不是传入行数：调用失败的条不可能被抽中，算进分母会把比例压低。
        "sample_rate": rate if not n else round(len(items) / pool_n, 4),
        "sample_n": len(items),
        "sampling": sampling,
        "seed": seed if sampling == "random" else None,
        "sampled_by": sampled_by,
        "judges_at_sample": [j.get("model") for j in (rows[0].get("judges") or [])] if rows else [],
        "note": note,
        "items": items,
    }
    human_path.write_text(yaml.safe_dump(doc, allow_unicode=True, sort_keys=False), encoding="utf-8")
    sheet_path.write_text(_sheet_md(items, float(doc["sample_rate"]), today, mode_label),
                          encoding="utf-8")
    return doc


def _refresh_ai(human_path: Path = HUMAN, out_path: Path = OUT) -> dict:
    """把最新一次判分的结论刷回已有标注表的 `ai_*` 字段。

    不重采样、不动 `human_faithful`：标注是人工劳动，判分可以重跑，两者必须解耦。
    用途是「先标注、后重判」——重判换了裁判或修了裁判输入，用这条命令对齐标签，
    再 `--score-human` 算 kappa。
    """
    if not human_path.exists():
        return {"n": 0, "changed": 0, "note": "标注表不存在"}
    doc = yaml.safe_load(human_path.read_text(encoding="utf-8")) or {}
    judged = {}
    if out_path.exists():
        for r in (json.loads(out_path.read_text(encoding="utf-8")).get("rows") or []):
            judged[r.get("q")] = r
    changed = missing = 0
    for it in doc.get("items") or []:
        r = judged.get(it.get("q"))
        if not r:
            missing += 1
            continue
        js = r.get("judges") or []
        old = (it.get("ai_primary"), it.get("ai_secondary"), it.get("ai_faithful"))
        it["ai_primary"] = js[0].get("verdict") if js else None
        it["ai_secondary"] = js[1].get("verdict") if len(js) > 1 else None
        it["ai_faithful"] = r.get("faithful")
        it["ai_flip"] = r.get("flip")
        it["ai_unsupported_text"] = _unsupported_texts(r)
        if old != (it["ai_primary"], it["ai_secondary"], it["ai_faithful"]):
            changed += 1
    doc["judges_at_sample"] = [j.get("model") for j in (next(iter(judged.values())).get("judges") or [])] \
        if judged else doc.get("judges_at_sample")
    human_path.write_text(yaml.safe_dump(doc, allow_unicode=True, sort_keys=False), encoding="utf-8")
    return {"n": len(doc.get("items") or []), "changed": changed, "missing": missing}


def degen_note(h: dict) -> str | None:
    """kappa 退化时该给用户的提示；不退化返回 None。

    两个方向都要说，而且含义完全不同：
    - **单边退化**（一方边际是常量）：pe 被拉成等于 po，kappa 恒等于 0，
      但一致率可能不低 → kappa 不可读，看 AC1 与一致率。
    - **双边退化**（人工与 AI 都全判同一个值）：kappa = AC1 = 一致率 = 1.0。
      这个 1.0 看着漂亮，其实**没有区分度**（样本里没有反例可分），
      不能当「人工校准通过」。能说的只有比例 + 区间。
    抽成函数是为了能被单测覆盖——埋在 print 里的分支没人测得住。
    """
    agree = h.get("agree")
    if agree is None:
        return None
    hr, ar = h.get("human_rate"), h.get("ai_rate")
    if agree == 1.0 and hr in (0.0, 1.0) and ar in (0.0, 1.0):
        return ("注意：双方边际都是常量（人工与 AI 全判同一个值）→ kappa=AC1=一致率=1.0，"
                "但这个 1.0 没有区分度，只说明两边都没发现不忠实；"
                "能说的话只有「比例 + 区间」。")
    if h.get("kappa") == 0.0 and agree:
        return ("注意：kappa=0 但一致率不低 → 边际退化（一方全判同一个值），"
                "kappa 在这里不可读，请看 AC1 与一致率。")
    return None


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
    mode = str(doc.get("sampling") or "stratified")
    k_true = sum(1 for x in hs if x)
    return {"n_labeled": len(hs), "kappa": cohen_kappa(hs, ai) if hs else None,
            "sampling": mode,
            # 并列报 AC1 与逐条一致率：人工全判同一个值时 kappa 会退化成 0，
            # 单看 kappa 会把「一致率 0.75」读成「完全分歧」（见 judge.gwet_ac1 的注释）。
            "ac1": gwet_ac1(hs, ai) if hs else None,
            "agree": agreement(hs, ai) if hs else None,
            "human_rate": round(sum(hs) / len(hs), 4) if hs else None,
            "ai_rate": round(sum(ai) / len(ai), 4) if ai else None,
            # 只有随机样本的比例能外推，所以只有随机表给区间。分层表给区间等于
            # 给一个「代表性」的错觉——分层比例本来就不等于总体比例。
            "human_rate_ci95": wilson_ci(k_true, len(hs)) if (hs and mode == "random") else None,
            "note": "" if hs else "尚未人工标注（模板已生成，human_faithful 全为空）",
            "caveat": ("随机样本：人工忠实率可外推到总体（95% 区间见 human_rate_ci95）；"
                       "但 15 条抽到全 True 时 kappa 会退化成 0，看 AC1 与一致率"
                       if mode == "random" else
                       "分层抽样（题型 × AI 判定）后的人工忠实率不等于总体忠实率，只能用来算 kappa")}


def main() -> int:
    global _TODAY, _DOCS
    ap = argparse.ArgumentParser(description="知识库忠实度评测：异族裁判 × 换序双判")
    ap.add_argument("--generate", default=str(GEN))
    ap.add_argument("--corpus", default=str(CORPUS))
    ap.add_argument("--out", default=str(OUT))
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--limit", type=int, default=0, help="只判前 N 条（冒烟用）")
    ap.add_argument("--show", action="store_true", help="打印不忠实条目摘要")
    ap.add_argument("--today", default="", help="生成答案那天的日期 YYYY-MM-DD（复算程序裁决用，默认系统当天）")
    ap.add_argument("--score-human", action="store_true", help="只算人工抽检 kappa，不调模型")
    ap.add_argument("--human-file", default="",
                    help="对哪份标注表算分（默认 build/kb_judge_human.yaml；"
                         "随机表用 build/kb_judge_human_random.yaml）")
    ap.add_argument("--human-n", type=int, default=0,
                    help="人工抽检条数（默认按 kb_gates.yaml 的 human_sample_rate 折算）")
    ap.add_argument("--random-human", type=int, default=0, metavar="N",
                    help="另抽 N 条**简单随机**样本（不分层、不看 AI 结论），写到 "
                         "build/kb_judge_human_random.yaml；人工忠实率可外推到总体")
    ap.add_argument("--seed", type=int, default=20261219,
                    help="随机抽样的种子（固定种子才能复现「这 N 条是怎么抽的」）")
    ap.add_argument("--resample-human", action="store_true",
                    help="重采人工抽检（旧表归档到 build/archive/，因为旧 AI 标签可能来自旧裁判）")
    ap.add_argument("--human-only", action="store_true",
                    help="只按已有 build/kb_judge.json 重出人工抽检表，不调模型")
    ap.add_argument("--refresh-ai", action="store_true",
                    help="把最新判分结论刷回已有标注表（不动人工标注、不重采样）")
    ap.add_argument("--resummarize", action="store_true",
                    help="只按已有 rows 重算 summary（口径改了用它，不调模型、不重判）")
    args = ap.parse_args()

    out_path = Path(args.out)
    if args.resummarize:
        doc = json.loads(out_path.read_text(encoding="utf-8")) if out_path.exists() else {}
        rows = doc.get("rows") or []
        if not rows:
            print("没有裁判结果（先跑 eval/kb_judge.py）")
            return 1
        s = summarize_judgments(rows)
        s["elapsed_s"] = (doc.get("summary") or {}).get("elapsed_s", 0)
        s["judges"] = (doc.get("summary") or {}).get("judges") or []
        s["today"] = (doc.get("summary") or {}).get("today", "")
        s["context"] = (doc.get("summary") or {}).get("context", "")
        doc["summary"] = s
        out_path.write_text(json.dumps(doc, ensure_ascii=False, indent=1), encoding="utf-8")
        print(f"已重算：{s['n']} 条 · 忠实率 {s['faithful_rate']}（分母 {s['n_scored']}，"
              f"调用失败剔除 {s['n_failed']}）· 翻转率 {s['flip_rate']} · kappa {s['kappa']}（n={s['kappa_n']}）")
        return 0
    if args.refresh_ai:
        r = _refresh_ai(HUMAN, out_path)
        print(f"AI 标签刷新：{r['n']} 条中 {r['changed']} 条有变化"
              + (f" · {r['missing']} 条在判分结果里找不到（题被换过？）" if r.get("missing") else "")
              + (f" · {r['note']}" if r.get("note") else ""))
        return 0
    if args.human_only or args.random_human:
        out_doc = json.loads(out_path.read_text(encoding="utf-8")) if out_path.exists() else {}
        if not (out_doc.get("rows") or []):
            print("没有裁判结果（先跑 eval/kb_judge.py）")
            return 1
        rows, by_id = _prepare(out_doc, args.corpus)
        random_mode = bool(args.random_human)
        if random_mode:
            doc = _write_human_template(rows, _human_rate(), by_id, n=args.random_human,
                                        sampling="random", seed=args.seed,
                                        human_path=HUMAN_RANDOM, sheet_path=SHEET_RANDOM,
                                        # 同一题可能两张表都抽到，人工已判过就别让人再判一遍。
                                        # 也要读回**本表自己**：重出标注表不能把已填的人工标注冲掉
                                        # （`keep` 只捞非空值，所以顺序不影响结果）。
                                        keep_from=[HUMAN, HUMAN_RANDOM], refresh=True)
        else:
            doc = _write_human_template(rows, _human_rate(), by_id, n=args.human_n,
                                        refresh=True, force=args.resample_human)
        items = doc["items"]
        mix = Counter(str(i.get("type")) for i in items)
        n_bad = sum(1 for i in items if not i.get("ai_faithful"))
        n_done = sum(1 for i in items
                     if str(i.get("human_faithful")).strip().lower() in ("true", "false"))
        label = "简单随机" if random_mode else "分层"
        print(f"人工抽检表 {len(items)} 条（{label}，比例 {doc['sample_rate']:.0%}，日 {_TODAY}）")
        print("  题型：" + " / ".join(f"{t}×{c}" for t, c in sorted(mix.items())))
        if random_mode:
            print(f"  AI 判不忠实 {n_bad} 条（随机抽不保证有负例 → 全 True 时 kappa 退化成 0，改看 AC1）")
            if n_done:
                print(f"  沿用已有标注 {n_done} 条（本表或分层表里同题已判过，不重复判）")
            ci = wilson_ci(len(items), len(items))
            if ci:
                print(f"  即便 {len(items)}/{len(items)} 全判忠实，95% 区间也只有 "
                      f"[{ci[0]:.3f}, {ci[1]:.3f}] → 不忠实率上界 {(1 - ci[0]) * 100:.0f}%，"
                      f"不能说「零错误」")
        else:
            print(f"  AI 判不忠实 {n_bad} 条（分层保证方差，否则 kappa 退化）")
        print(f"  → {HUMAN_RANDOM if random_mode else HUMAN}")
        print(f"  → {SHEET_RANDOM if random_mode else SHEET}")
        return 0

    if args.score_human:
        hfile = Path(args.human_file) if args.human_file else HUMAN
        h = _score_human(out_path, hfile)
        print(f"人工抽检：已标注 {h['n_labeled']} 条 · kappa={h['kappa']}"
              + (f" · AC1={h.get('ac1')} · 一致率={h.get('agree')}"
                 f"（人工忠实 {h.get('human_rate')} / AI {h.get('ai_rate')}）" if h.get("agree") is not None else "")
              + (f" · {h['note']}" if h["note"] else ""))
        if h.get("human_rate_ci95"):
            lo, hi = h["human_rate_ci95"]
            print(f"  人工忠实率 {h['human_rate']:.4f} · Wilson 95% 区间 [{lo:.3f}, {hi:.3f}]"
                  f"（随机样本，可外推到总体）")
        # kappa 退化的两种方向都由 degen_note 判断（单边退化 / 双边退化），
        # 埋在 print 里的话单测覆盖不到，所以抽成了函数。
        if (note := degen_note(h)):
            print("  " + note)
        if out_path.exists():
            doc = json.loads(out_path.read_text(encoding="utf-8"))
            # 随机表的结果写**独立字段**：`human` 是门禁 T3 读的那个（分层样本算 kappa），
            # 被随机样本覆盖掉就等于偷偷换了判据的来源。
            doc["human_random" if h.get("sampling") == "random" else "human"] = h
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
    # 程序裁决要用全库 doc_id → 块 的索引（补全「被替代但新版未召回」的情形）
    _TODAY = (args.today or date.today().isoformat()).strip()
    reg: dict[str, dict] = {}
    for c in corpus.get("chunks") or []:
        reg.setdefault(str(c.get("doc_id") or ""), c)
    _DOCS = reg
    judges = load_judges()
    print(f"裁判：{[(j['model'], j['family']) for j in judges]}")
    print(f"裁判输入含生成时上下文：今天 {_TODAY} + 程序裁决文本")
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
    summary["today"] = _TODAY
    summary["context"] = "裁判输入含生成时上下文（今天 + 程序裁决文本），两序共用、不参与换序"
    human = _score_human(out_path)
    # 人工模板在首次生成后保留已有标注，不覆盖（要重采加 --resample-human）
    _write_human_template(rows, _human_rate(), by_id, n=args.human_n,
                          force=args.resample_human)

    out_path.write_text(json.dumps({"summary": summary, "human": human, "rows": rows},
                                   ensure_ascii=False, indent=1), encoding="utf-8")
    print("\n" + "=" * 62)
    print(f"已判 {summary['n']} 条 · 忠实率 {summary['faithful_rate']}"
          f"（分母 {summary['n_scored']}，调用失败 {summary['n_failed']} 条按未定论剔除）")
    if summary["n_failed"]:
        print(f"  （把失败计入不忠实的从严口径：{summary['faithful_rate_all']}）")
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

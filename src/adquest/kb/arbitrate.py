"""口径/政策冲突裁决（项目二 知识库路径 · 阶段 4）。

## 为什么必须是确定性代码，而不是「让模型自己判断谁对」

模型看到两段冲突正文时，最自然的行为是二选一写一个结论——读起来通顺、引用编号
也合法，引用闸只核「编号在不在上下文里」，查不出「少说了一版」。所以裁决必须在
**生成之前**由程序做完，再把结论写进提示词：

    hits → 过/期判定（today vs effective_from/to）
         → 冲突组（config/kb_arbitration.yaml）识别
         → 版本替代链 / 权威度排序 / 同级张力判定
         → 结构化 arbitration + 提示词里的「必须提到哪些版本」

规则只有三条：

1. **版本先后**：同一议题出现 `supersedes` 关系的两版时，按 `today` 判现行版；
   两版都有效/都在上下文里时，两版都要摆出来，不许只写一个。
2. **同级冲突**：`authority` 同级且议题登记为 `same_level` → 必须两说并列，
   不设 preferred（设了就是静默选一个）。
3. **跨层冲突**：`authority` 不同 → 按 `authority_order` 高者优先，并注明另一层说法。

未登记的文档仍做过期/未生效判定；没有命中冲突组时返回空 groups，不凭空造冲突。
"""

from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[3]
CONFIG = ROOT / "config" / "kb_arbitration.yaml"


def _load_config(path: Path | None = None) -> dict:
    p = path or CONFIG
    if not p.exists():
        return {"authority_order": [], "topics": []}
    return yaml.safe_load(p.read_text(encoding="utf-8")) or {}


def _chunk(h: Any) -> dict:
    return h.chunk if hasattr(h, "chunk") else h


def _doc_of(c: dict) -> str:
    return str(c.get("doc_id") or "")


def _date(s: Any) -> str:
    return str(s or "").strip()


def _status(c: dict, today: str) -> str:
    """current / expired / future。空日期表示无边界。"""
    ef, et = _date(c.get("effective_from")), _date(c.get("effective_to"))
    if et and et < today:
        return "expired"
    if ef and ef > today:
        return "future"
    return "current"


STATUS_CN = {"current": "现行", "expired": "已失效", "future": "未生效"}


def _rank(authority: str, order: list[str]) -> int:
    """数值越小越权威；未登记的层级排最后。"""
    try:
        return list(order).index(authority)
    except ValueError:
        return len(order)


def _doc_info(c: dict, today: str) -> dict:
    return {
        "doc_id": _doc_of(c),
        "title": c.get("title") or "",
        "version": c.get("version") or "",
        "effective_from": _date(c.get("effective_from")),
        "effective_to": _date(c.get("effective_to")),
        "authority": c.get("authority") or "",
        "supersedes": list(c.get("supersedes") or []),
        "status": _status(c, today),
        "status_cn": STATUS_CN.get(_status(c, today), ""),
    }


def _ver_text(d: dict) -> str:
    span = f"{d['effective_from'] or '—'}~{d['effective_to'] or '长期'}"
    sup = f"，替代 {', '.join(d['supersedes'])}" if d.get("supersedes") else ""
    return (f"{d['doc_id']} {d['version']}（{d['authority'] or '未标权威度'}，"
            f"{span}，{d['status_cn']}{sup}）")


def _all_doc_map(hits: list[Any], docs: dict[str, dict] | None) -> dict[str, dict]:
    """召回块的文档信息；docs 可用于补全未召回但被替代/替代者的版本信息。"""
    m: dict[str, dict] = {}
    for d in (docs or {}).values():
        m[str(d.get("doc_id"))] = dict(d)
    for h in hits:
        c = _chunk(h)
        m.setdefault(_doc_of(c), c)
    return m


def arbitrate(
    hits: list[Any],
    today: str | None = None,
    *,
    docs: dict[str, dict] | None = None,
    config: dict | None = None,
) -> dict:
    """对召回结果做确定性裁决。

    Args:
        hits: 命中块（`Hit` 或 chunk dict）。**顺序即上下文顺序**。
        today: 结算日期 `YYYY-MM-DD`；默认系统当天。传参让评测可复现。
        docs: 可选的「doc_id → 文档元数据」全库索引，用于提示「已被替代但新版未召回」。
        config: 可注入配置（测试用）。

    返回：
        today / statuses（chunk_id → current|expired|future）/
        groups（冲突组列表）/ stale（未召回新版的过期块提醒）/ must_mention_docs /
        format_text（给提示词的确定性文本）
    """
    cfg = config or _load_config()
    today = today or date.today().isoformat()
    order = list(cfg.get("authority_order") or [])
    topics = cfg.get("topics") or []

    chunk_status: dict[str, str] = {}
    hit_chunks: list[dict] = []
    hit_docs: dict[str, dict] = {}
    for h in hits:
        c = _chunk(h)
        cid = str(c.get("chunk_id") or getattr(h, "chunk_id", ""))
        st = _status(c, today)
        chunk_status[cid] = st
        hit_chunks.append(c)
        hit_docs.setdefault(_doc_of(c), c)

    all_docs = _all_doc_map(hits, docs)

    groups: list[dict] = []
    seen_topics: set[str] = set()
    for t in topics:
        tid = str(t.get("id") or "")
        tdocs = [str(x) for x in (t.get("docs") or [])]
        present = [d for d in tdocs if d in hit_docs]
        if len(present) < 2 or tid in seen_topics:
            continue
        seen_topics.add(tid)
        infos = [_doc_info(hit_docs[d], today) for d in present]
        kind = str(t.get("kind") or "")
        # 以实际元数据校正 kind：有 supersedes 关系必为 version；权威度不同按 cross_level
        rel = any(set(i["supersedes"]) & set(present) for i in infos)
        auths = {i["authority"] for i in infos}
        if kind == "version" or rel:
            kind = "version"
        elif len(auths) > 1:
            kind = "cross_level"
        else:
            kind = "same_level"

        # 现行版：优先未过期/未生效（status=current）；多个候选时按生效日更晚者；
        # 再按权威度。若都不 current，则按生效日最新者作为「最后的版本」并标失效。
        currents = [i for i in infos if i["status"] == "current"]
        pool = currents or sorted(infos, key=lambda i: (i["effective_from"], -_rank(i["authority"], order)))
        preferred = None
        if kind == "same_level":
            preferred = None
            verdict = "present_both"
            note = ("同级来源（" + "、".join(sorted(auths)) +
                    "）对同一议题说法有张力：必须把两边的结论都写出来，说明各自适用条件，"
                    "不得静默选一个。")
        elif kind == "cross_level":
            preferred = sorted(pool, key=lambda i: (_rank(i["authority"], order),
                                                    -int((i["effective_from"] or "0000").replace("-", "") or 0)))[0]
            verdict = "prefer_higher_authority"
            others = "、".join(sorted(a for a in auths if a != preferred["authority"]))
            note = (f"跨层冲突：{preferred['doc_id']}（{preferred['authority']}）> "
                    f"{others}，以层级高者 {preferred['doc_id']} 为准；"
                    "同时说明另一层说法与差异，不得省略低层级来源。")
        else:
            # 版本：现行且生效日最晚 → 优先；若都现行，新版（supersedes 别人者）优先
            if currents:
                # 找出「替代了其他组内文档」的新版优先；否则生效日较晚者
                sup = [i for i in currents if set(i["supersedes"]) & set(present)]
                candidates = sup or currents
                preferred = sorted(candidates,
                                   key=lambda i: (i["effective_from"], -_rank(i["authority"], order)))[-1]
            else:
                preferred = sorted(infos, key=lambda i: i["effective_from"])[-1]
            verdict = "prefer_current_version"
            note = (f"版本冲突：两版都在上下文中，当前（{today}）现行版为 "
                    f"{preferred['doc_id']} {preferred['version']}（{preferred['status_cn']}）；"
                    "必须两版的生效区间与结论都写出来，再说明按当期应适用哪版。")

        groups.append({
            "topic": tid,
            "name": t.get("name") or tid,
            "kind": kind,
            "verdict": verdict,
            "preferred": preferred["doc_id"] if preferred else None,
            "must_mention_all": True,
            "docs": infos,
            "note": note,
        })

    # 过期/未生效块（不在已处理冲突组里的）单独提醒
    stale: list[dict] = []
    for d, c in hit_docs.items():
        info = _doc_info(c, today)
        if info["status"] == "current":
            continue
        # 该文档是否已被某冲突组覆盖
        covered = any(d in [x["doc_id"] for x in g["docs"]] for g in groups)
        if covered:
            continue
        newer = None
        for od, oc in all_docs.items():
            if od == d:
                continue
            if d in list(oc.get("supersedes") or []) or (
                    oc.get("title") and c.get("title") and
                    str(oc.get("title")).replace("（2027 修订版）", "") ==
                    str(c.get("title")).replace("（2027 修订版）", "") and
                    str(oc.get("effective_from") or "") > str(c.get("effective_from") or "")):
                newer = od
        stale.append({"doc_id": d, "suggest_newer": newer, **info})
        # 记录 documented note
    for s in stale:
        tail = f"，现行版参见 {s['suggest_newer']}" if s["suggest_newer"] else ""
        s["note"] = (f"{s['doc_id']}（{s['version']}）状态为「{s['status_cn']}」"
                     f"（{s['effective_from'] or '—'}~{s['effective_to'] or '长期'}）{tail}。"
                     "引用它时必须写明这一点，不能当作现行规定陈述。")

    must = []
    for g in groups:
        if g["must_mention_all"]:
            must.extend(d["doc_id"] for d in g["docs"])
        elif g.get("preferred"):
            must.append(g["preferred"])
    must.extend(s["doc_id"] for s in stale)
    must = sorted(set(must))

    out = {
        "today": today,
        "statuses": chunk_status,
        "groups": groups,
        "stale": stale,
        "must_mention_docs": must,
    }
    out["format_text"] = format_arbitration(out)
    return out


def format_arbitration(arb: dict | None) -> str:
    """把裁决结果拼成给模型的确定性段落。空 → 空串。"""
    if not arb:
        return ""
    lines: list[str] = []
    for g in arb.get("groups") or []:
        lines.append(f"【程序裁决 · {g['name']}（{g['kind']}）】")
        for d in g.get("docs") or []:
            lines.append(f"- 命中版本：{_ver_text(d)}")
        lines.append(f"- 裁决：{g['note']}")
        lines.append("- 要求：回答必须同时提到上述版本的编号/生效区间，"
                     "先把两版各自的结论写出来，再给出当前应适用哪版。")
    for s in arb.get("stale") or []:
        lines.append(f"【程序裁决 · 时效提醒】{s['note']}")
    return "\n".join(lines)

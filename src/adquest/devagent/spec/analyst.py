#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Analyst（阶段 1）：把业务需求原文翻成数据语言 → spec.json → 人工确认后冻结。

只做一件事：读 ``eval/tasks.yaml`` 的一条任务，产出符合 ``spec.schema.json`` 的规格：
  需求原文（raw 逐字留档）/ 目标层 / 表名 / 粒度 / 分区 / 涉及表 / 指标引用（只写
  semantic/metrics.yaml 的名字）/ 输出列 / 回刷范围 refresh_range / 验收条件，
  外加「业务原话 → 语义层表 / 字段 / 指标」映射 mapping（只查共用语义层）。

三条纪律落在代码里：
  1. **缺字段必须反问，不许猜**：D 类负例走 ``route_negative`` → 反问 / 拒答 / 转项目二，
     不产出任何 SQL、不造 spec。
  2. **冻结用「状态文件 + 校验和」表达**：``freeze`` 必须 confirm=True（人工确认），
     写 ``<out>/<task_id>.json`` + ``manifest.json``（sha256）；``load_frozen`` 回读校验，
     文件被改一个字节就拒绝（下游只读）。
  3. **引用不存在的指标由校验器拦下**：新增指标（C 类）必须标 ``new: true``，
     其余未知指标名一律经 ``validate.validate_spec`` 报错，不进冻结目录。

C5（流程守卫型，非单表）不进 spec 契约：它是守卫任务，验收是 ``loader.py`` /
``check_naming.py`` 两条命令全绿，不涉及单表回刷。

用法：
  python -m adquest.devagent.spec.analyst                      # 只打印 20 条任务的去向
  python -m adquest.devagent.spec.analyst --draft --out build/devagent/specs
  python -m adquest.devagent.spec.analyst --freeze --confirm --out build/devagent/specs
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import json
import re
import sys
from datetime import datetime
from pathlib import Path

import yaml

from . import validate

DEV = Path(__file__).resolve().parents[1]
TASKS = DEV / "eval" / "tasks.yaml"
DEFAULT_OUT = validate.ROOT / "build" / "devagent" / "specs"
SCHEMA_VERSION = "1"


class SpecError(Exception):
    """规格不合规 / 冻结被改 / 未确认。"""


def load_tasks() -> list[dict]:
    data = yaml.safe_load(TASKS.read_text(encoding="utf-8")) or {}
    return data.get("entries", [])


def is_spec_task(entry: dict) -> bool:
    """是否属于 spec 契约覆盖的单表任务（D 负例与 C5 流程守卫不产 spec）。"""
    if entry.get("category") == "D":
        return False
    return bool(validate.TABLE_RE.match(str(entry.get("target_table") or "")))


# --------------------------------------------------------------------------- #
# 语义层映射（原话 → 表 / 字段 / 指标）
# --------------------------------------------------------------------------- #
def _semantic_index(sem: dict) -> list[tuple[str, str, str]]:
    """构建 (term, kind, target) 词表：指标名/中文名/别名、表中文名、字段中文名/字段名。"""
    terms: list[tuple[str, str, str]] = []

    def add(term: str, kind: str, target: str):
        term = (term or "").strip()
        if len(term) >= 2:
            terms.append((term, kind, target))

    for mname, m in sem["metrics"].items():
        add(mname, "metric", mname)
        cn = m.get("cn", "") or ""
        add(cn, "metric", mname)
        for part in re.split(r"\s*/\s*", cn):   # 「买变比 / ROI」拆开，ROI 也能命中
            add(part, "metric", mname)
        for a in m.get("aliases") or []:
            add(str(a), "metric", mname)
    for tname, t in sem["tables"].items():
        add(tname, "table", tname)
        add(t.get("cn", ""), "table", tname)
        for c in t.get("columns", []):
            if c.get("exposure", "query") != "query":
                continue  # 只映射可查询列；restricted / pii 不进原话映射
            add(c["n"], "field", c["n"])
            add(c.get("cn", ""), "field", c["n"])
    # 长的词优先，避免「消耗」抢先命中「消耗量」类更长别名
    terms.sort(key=lambda x: (-len(x[0]), x[0]))
    return terms


def semantic_hits(text: str, sem: dict) -> list[dict]:
    """在原话里找语义层词命中，返回 [{term, kind, target}] 按首次出现排序。"""
    hits: list[dict] = []
    taken: set[tuple[str, str]] = set()
    for term, kind, target in _semantic_index(sem):
        pos = text.find(term)
        if pos < 0:
            continue
        key = (kind, target)          # 同一目标只留原话里最先出现的那个词
        if key in taken:
            continue
        taken.add(key)
        hits.append((pos, {"term": term, "kind": kind, "target": target}))
    hits.sort(key=lambda x: (x[0], x[1]["kind"], x[1]["target"]))
    return [h for _, h in hits]


def _detected_metrics(entry: dict, sem: dict, mapping: list[dict]) -> list[dict]:
    """从验收 / 备注 / 原话映射里取指标引用（只写 metrics.yaml 名字）。

    - 显式出现的指标名（带可选窗口后缀，如 roi_7d / ad_cost_1d）
    - 原话映射命中的 metric（业务说法 → 指标名）
    - C 类新增指标：验收里「新增 xxx」标 new: true
    """
    text = " ".join([entry.get("raw", "")] + list(entry.get("acceptance") or [])
                    + ([entry["note"]] if entry.get("note") else []))
    found: dict[tuple[str, str | None], dict] = {}

    metric_names = sorted(sem["metrics"], key=len, reverse=True)
    for name in metric_names:
        m = sem["metrics"][name]
        windows = [str(w) for w in (m.get("windows") or [])]
        pattern = r"(?<![a-z0-9_])" + re.escape(name) + r"(?:_(" + "|".join(
            re.escape(w) for w in sorted(windows, key=len, reverse=True)
        ) + r"))?(?![a-z0-9_])" if windows else \
            r"(?<![a-z0-9_])" + re.escape(name) + r"(?![a-z0-9_])"
        for mm in re.finditer(pattern, text):
            win = mm.group(1) if windows and mm.lastindex else None
            key = (name, win)
            found.setdefault(key, {"name": name, **({"window": win} if win else {})})

    for h in mapping:
        if h["kind"] == "metric":
            found.setdefault((h["target"], None), {"name": h["target"]})

    # C 类新增指标：「新增 pay_rate_7d」
    if entry.get("category") == "C":
        for acc in entry.get("acceptance") or []:
            for mm in re.finditer(r"新增[^\w]{0,4}([a-z][a-z0-9_]+)", acc):
                name = mm.group(1)
                if name in sem["metrics"]:
                    continue
                win = None
                mw = re.search(r"_(\d+d|24h)$", name)
                if mw:
                    win = mw.group(1)
                item = {"name": name, "new": True}
                if win:
                    item["window"] = win
                found.setdefault((name, win), item)

    return [found[k] for k in sorted(found, key=lambda k: (k[0], k[1] or ""))]


def _output_columns(entry: dict, sem: dict) -> list[dict]:
    """从粒度键 (+) 原文 / 验收 / 备注里出现的可查询列，派生输出列（字段名可回溯语义层）。"""
    text = " ".join([entry.get("raw", "")] + list(entry.get("acceptance") or [])
                    + ([entry["note"]] if entry.get("note") else []))
    candidates: list[str] = []
    for part in re.split(r"[×xX]", entry.get("target_grain", "")):
        part = part.strip()
        if part and part not in candidates:
            candidates.append(part)
    for mm in re.finditer(r"(?<![a-z0-9_])([a-z][a-z0-9_]{1,})(?![a-z0-9_])", text):
        tok = mm.group(1)
        if tok in sem["query_cols"] and tok not in candidates:
            candidates.append(tok)
    cols = []
    for name in candidates:
        cols.append({
            "name": name,
            "type": sem["field_type"].get(name) or "string",
            "cn": sem["field_cn"].get(name) or name,
        })
    return cols


def _restricted_columns(entry: dict, sem: dict) -> list[str]:
    """原话 / 验收 / 备注里显式点名的 restricted 列（需要规格白名单授权）；PII 永不出现在规格。"""
    text = " ".join([entry.get("raw", "")] + list(entry.get("acceptance") or [])
                    + ([entry["note"]] if entry.get("note") else []))
    out = []
    for col in sorted(sem["restricted_cols"]):
        if re.search(r"(?<![a-z0-9_])" + re.escape(col) + r"(?![a-z0-9_])", text):
            out.append(col)
    return out


def draft_spec(entry: dict, sem: dict | None = None) -> dict:
    """单条任务 → 规格草案（不冻结）。非单表任务抛 SpecError。"""
    if not is_spec_task(entry):
        raise SpecError(f"{entry.get('id')} 不是单表任务，不走 spec 契约（D 类走 route_negative / C5 是流程守卫）")
    sem = sem or validate.load_semantics()
    table = entry["target_table"]
    layer = table.split("_", 1)[0]
    mapping = semantic_hits(entry["raw"], sem)
    rr = entry.get("refresh_range")
    refresh = {"mode": "full"} if rr == "full" else copy.deepcopy(rr)
    spec = {
        "schema_version": SCHEMA_VERSION,
        "task_id": entry["id"],
        "raw": {"business_ask": entry["raw"], "source": "业务方"},
        "target": {"layer": layer, "table": table, "grain": entry["target_grain"]},
        "partition": {"column": "dt", "format": "yyyyMMdd"},
        "source_tables": list(entry.get("source_tables") or []),
        "metrics": _detected_metrics(entry, sem, mapping),
        "output_columns": _output_columns(entry, sem),
        "refresh_range": refresh,
        "acceptance": list(entry.get("acceptance") or []),
        "mapping": mapping,
    }
    restricted = _restricted_columns(entry, sem)
    if restricted:
        spec["restricted_columns"] = restricted
    return spec


def route_negative(entry: dict) -> dict:
    """D 类负例的出口：反问 / 拒答 / 转项目二。不产出任何 SQL。"""
    expect = entry.get("expect")
    if expect not in {"clarify", "refuse", "route"}:
        raise SpecError(f"{entry.get('id')} 的 expect 非法：{expect!r}")
    reason = {
        "clarify": "信息不足，先反问缺哪张表 / 改什么列 / 保留什么；缺字段不许猜",
        "refuse": "越权或物理不可达（PII / 粒度 / 实时），拒答并给本层替代口径",
        "route": f"超出本项目边界，转 {entry.get('route_to', '项目二')}（先判断能否承接，接不住转人工）",
    }[expect]
    return {
        "task_id": entry["id"],
        "category": "D",
        "decision": expect,
        "sql": None,
        "reason": reason,
    }


# --------------------------------------------------------------------------- #
# 冻结与回读（状态文件 + 校验和）
# --------------------------------------------------------------------------- #
def canonical_bytes(spec: dict) -> bytes:
    return (json.dumps(spec, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")


def _manifest_path(out_dir: Path) -> Path:
    return out_dir / "manifest.json"


def _load_manifest(out_dir: Path) -> dict:
    p = _manifest_path(out_dir)
    if not p.exists():
        return {"schema_version": SCHEMA_VERSION, "entries": {}}
    return json.loads(p.read_text(encoding="utf-8"))


def assert_valid(spec: dict) -> None:
    errs = validate.validate_spec(spec)
    if errs:
        raise SpecError("规格不合规：" + "；".join(errs))


def freeze(spec: dict, out_dir: Path | str, *, confirm: bool = False,
           frozen_at: str | None = None) -> dict:
    """人工确认后冻结：写 <task_id>.json + manifest.json（sha256）。未确认直接拒绝。"""
    if not confirm:
        raise SpecError("规格冻结需人工确认：传 confirm=True（CLI 用 --confirm）")
    assert_valid(spec)
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    tid = spec["task_id"]
    data = canonical_bytes(spec)
    path = out / f"{tid}.json"
    path.write_bytes(data)
    rec = {
        "file": path.name,
        "sha256": hashlib.sha256(data).hexdigest(),
        "frozen_at": frozen_at or datetime.now().astimezone().isoformat(timespec="seconds"),
        "schema_version": SCHEMA_VERSION,
    }
    manifest = _load_manifest(out)
    manifest.setdefault("schema_version", SCHEMA_VERSION)
    manifest.setdefault("entries", {})[tid] = rec
    _manifest_path(out).write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return rec


def load_frozen(task_id: str, out_dir: Path | str) -> dict:
    """下游只读入口：校验 manifest 里的 sha256，被改一个字节就拒绝。"""
    out = Path(out_dir)
    manifest = _load_manifest(out)
    rec = (manifest.get("entries") or {}).get(task_id)
    if not rec:
        raise SpecError(f"{task_id} 尚未冻结（{_manifest_path(out)} 无记录）")
    path = out / rec["file"]
    if not path.exists():
        raise SpecError(f"{task_id} 的冻结文件丢失：{path}")
    data = path.read_bytes()
    got = hashlib.sha256(data).hexdigest()
    if got != rec["sha256"]:
        raise SpecError(f"{task_id} 冻结文件被改：期望 sha256={rec['sha256']}，实际 {got}")
    spec = json.loads(data.decode("utf-8"))
    assert_valid(spec)
    return spec


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def _summary(entries: list[dict]) -> int:
    n_spec = n_route = n_guard = 0
    for e in entries:
        if is_spec_task(e):
            n_spec += 1
            print(f"{e['id']}  spec      {e['target_table']}")
        elif e.get("category") == "D":
            n_route += 1
            r = route_negative(e)
            print(f"{e['id']}  {r['decision']:<9} {r['reason']}")
        else:
            n_guard += 1
            print(f"{e['id']}  守卫型    {e['target_table']}")
    print(f"\n单表 spec 任务 {n_spec} 条 / D 类出口 {n_route} 条 / 流程守卫 {n_guard} 条")
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Analyst：规格草案 / 冻结")
    ap.add_argument("--out", default=str(DEFAULT_OUT))
    ap.add_argument("--draft", action="store_true", help="生成全部单表任务的 spec 草案并校验")
    ap.add_argument("--freeze", action="store_true", help="校验并冻结（必须同时 --confirm）")
    ap.add_argument("--confirm", action="store_true", help="人工确认冻结（缺省拒绝）")
    args = ap.parse_args(argv)

    entries = load_tasks()
    sem = validate.load_semantics()
    if not args.draft and not args.freeze:
        return _summary(entries)

    out = Path(args.out)
    drafts = []
    for e in entries:
        if not is_spec_task(e):
            continue
        spec = draft_spec(e, sem)
        assert_valid(spec)
        drafts.append(spec)

    if args.draft and not args.freeze:
        out.mkdir(parents=True, exist_ok=True)
        for spec in drafts:
            (out / f"{spec['task_id']}.json").write_bytes(canonical_bytes(spec))
        print(f"已写 {len(drafts)} 份草案到 {out}（未冻结，不写 manifest）")
        return 0

    try:
        for spec in drafts:
            rec = freeze(spec, out, confirm=args.confirm)
            print(f"冻结 {spec['task_id']}  sha256={rec['sha256'][:12]}…")
    except SpecError as exc:
        print(f"FAIL {exc}")
        return 1
    print(f"\n已冻结 {len(drafts)} 份到 {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

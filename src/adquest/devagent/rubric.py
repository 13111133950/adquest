#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Reviewer 的语义 rubric：只判一项「SQL 是否满足业务需求」，异族裁判 + 换序双判。

为什么其余规则不交给模型：命名 / 方言 / 写入范围 / 扫描量 / 权限 / 血缘 / 测试覆盖
都能由程序断言（见 ``reviewer.py``），模型只用来兜底「语义是否满足需求」这一件。

双判纪律（来自 config/models.yaml 的 judging 角色）：
  · **异族**：两名裁判来自不同模型族（primary glm / secondary sensenova），
    同族裁判配置直接拒绝（RubricError），不让一个模型自己同意自己；
  · **换序**：同一个裁判对同一份产物判两次——一次「规格在前、SQL 在后」，
    一次「SQL 在前、规格在后」。两次结论不一致 = 位置翻面（flipped），该裁判不算通过；
  · **双裁都判赢才算赢**：任一裁判 failed / flipped / 解析不清 → rubric passed=False，
    由 Reviewer 并在 verdict.json 的 reasons 里（rule=rubric, code=RUBRIC_REJECT）。

调用只通过注入的 ``ask(judge, messages) -> str`` 回调，离线自测用 stub 替身，
不联网、不读密钥；线上接入模型由调用方注入（默认不自动调模型）。

用法（自测）：
    res = rubric_double_judge(spec, ddl_sql, load_sql, ask=stub_ask)
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[3]
MODELS_YAML = ROOT / "config" / "models.yaml"

SYSTEM_PROMPT = (
    "你是数据研发交付物的语义评审裁判。只判一件事：候选的 DDL + 装载 SQL 是否满足业务需求规格"
    "（目标表 / 粒度 / 口径 / 回刷范围 / 验收判据）。不看命名、方言、权限等机械规则——那些已由程序断言。"
    "只输出一个 JSON 对象，不要解释：{\"verdict\":\"pass\" 或 \"fail\", \"reason\":\"不超过 80 字\"}"
)


class RubricError(Exception):
    """rubric 前置条件不满足（裁判同族 / 缺裁判 / 返回无法解析等）。"""


def load_judges(models_yaml: Path | str | None = None) -> list[dict]:
    """从 config/models.yaml 读 judging.primary / judging.secondary 两名裁判。"""
    path = Path(models_yaml) if models_yaml else MODELS_YAML
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except Exception as e:  # noqa: BLE001
        raise RubricError(f"无法读取模型配置 {path}：{e}") from e
    judging = ((data.get("roles") or {}).get("judging")) or {}
    judges: list[dict] = []
    for slot in ("primary", "secondary"):
        j = judging.get(slot)
        if isinstance(j, dict) and j.get("model"):
            judges.append({
                "slot": slot,
                "model": j.get("model"),
                "family": j.get("family") or "",
                "provider": j.get("provider") or "",
            })
    if len(judges) < 2:
        raise RubricError(f"judging 角色需要两名裁判（primary + secondary），实际 {len(judges)} 名")
    return judges


def _require_distinct_families(judges: list[dict]) -> None:
    if len(judges) < 2:
        raise RubricError("rubric 双判至少需要两名裁判")
    families = [(j.get("model"), (j.get("family") or "").lower()) for j in judges]
    for i in range(len(families)):
        for k in range(i + 1, len(families)):
            if families[i][1] == families[k][1]:
                raise RubricError(
                    f"裁判必须异族（同族不得互判）：{families[i][0]}({families[i][1]}) "
                    f"vs {families[k][0]}({families[k][1]})"
                )


def build_messages(spec: dict, ddl_sql: str, load_sql: str,
                   order: str = "spec_first") -> list[dict]:
    """组装裁判 prompt；order = spec_first / sql_first 只换材料先后，不换内容。"""
    if order not in ("spec_first", "sql_first"):
        raise RubricError(f"order 只能是 spec_first / sql_first：{order!r}")
    acceptance = "\n".join(f"- {x}" for x in (spec.get("acceptance") or []))
    req = (
        "## 需求规格\n"
        f"业务原话：{spec.get('raw', {}).get('business_ask', '')}\n"
        f"目标表：{spec.get('target', {}).get('layer')}.{spec.get('target', {}).get('table')}\n"
        f"粒度：{spec.get('target', {}).get('grain')}\n"
        f"源表：{', '.join(spec.get('source_tables') or [])}\n"
        f"回刷范围：{json.dumps(spec.get('refresh_range') or {}, ensure_ascii=False)}\n"
        f"指标：{json.dumps(spec.get('metrics') or [], ensure_ascii=False)}\n"
        f"验收判据：\n{acceptance}"
    )
    sql_block = (
        "## 候选交付 SQL\n"
        f"DDL:\n{ddl_sql.strip()}\n\n"
        f"LOAD:\n{load_sql.strip()}"
    )
    body = f"{req}\n\n{sql_block}" if order == "spec_first" else f"{sql_block}\n\n{req}"
    return [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": body},
    ]


def parse_reply(reply) -> dict:
    """把裁判回复解析成 {verdict: pass|fail|unclear, reason}。"""
    if isinstance(reply, dict):
        raw = json.dumps(reply, ensure_ascii=False)
    else:
        raw = str(reply or "")
    text = raw.strip()
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.I)
    m = re.search(r"\{.*\}", text, flags=re.S)
    if m:
        try:
            obj = json.loads(m.group(0))
            v = str(obj.get("verdict") or obj.get("result") or "").strip().lower()
            reason = str(obj.get("reason") or obj.get("理由") or "")[:200]
            if v in ("pass", "通过", "yes", "true"):
                return {"verdict": "pass", "reason": reason}
            if v in ("fail", "不通过", "no", "false", "reject"):
                return {"verdict": "fail", "reason": reason}
            return {"verdict": "unclear", "reason": reason or text[:160]}
        except Exception:  # noqa: BLE001
            pass
    low = text.lower()
    if "不通过" in text or "fail" in low or "reject" in low:
        return {"verdict": "fail", "reason": text[:160]}
    if "通过" in text or re.search(r"\bpass\b", low):
        return {"verdict": "pass", "reason": text[:160]}
    return {"verdict": "unclear", "reason": text[:160]}


def rubric_double_judge(spec: dict, ddl_sql: str, load_sql: str, *,
                        ask, judges: list[dict] | None = None) -> dict:
    """异族裁判 × 换序双判。``ask(judge_dict, messages) -> str`` 由调用方注入。"""
    if not callable(ask):
        raise RubricError("rubric_double_judge 需要注入 ask(judge, messages) 回调")
    js = judges if judges is not None else load_judges()
    _require_distinct_families(js)

    calls: list[dict] = []
    judge_results: list[dict] = []
    any_flip = False
    for j in js:
        orders: dict[str, str] = {}
        reasons: dict[str, str] = {}
        for order in ("spec_first", "sql_first"):
            messages = build_messages(spec, ddl_sql, load_sql, order=order)
            reply = ask(j, messages)
            parsed = parse_reply(reply)
            verdict = parsed["verdict"]
            orders[order] = verdict
            reasons[order] = parsed["reason"]
            calls.append({
                "model": j.get("model"),
                "family": j.get("family"),
                "order": order,
                "verdict": verdict,
                "reason": parsed["reason"],
            })
        flipped = (orders["spec_first"] != orders["sql_first"]) or "unclear" in orders.values()
        any_flip = any_flip or flipped
        passed = (orders["spec_first"] == "pass" and orders["sql_first"] == "pass")
        judge_results.append({
            "model": j.get("model"),
            "family": j.get("family"),
            "slot": j.get("slot"),
            "orders": orders,
            "reasons": reasons,
            "passed": passed,
            "flipped": flipped,
        })

    passed = all(jr["passed"] for jr in judge_results) and not any_flip
    if passed:
        reason = "异族双裁 × 换序两次均判通过"
    else:
        bad = []
        for jr in judge_results:
            if jr["flipped"]:
                bad.append(f"{jr['model']} 换序不一致（{jr['orders']['spec_first']} vs {jr['orders']['sql_first']}）")
            elif not jr["passed"]:
                bad.append(f"{jr['model']} 判不通过")
        reason = "；".join(bad) or "rubric 未通过"
    return {
        "enabled": True,
        "passed": passed,
        "flipped": any_flip,
        "reason": reason,
        "judges": judge_results,
        "calls": calls,
        "rules": ["swap_order_required", "two_judge_agree", "judges_distinct_family"],
    }

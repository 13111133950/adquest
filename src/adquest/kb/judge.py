"""知识库答案忠实度裁判（项目二 知识库路径 · 阶段 7）。

## 判什么

「回答里的每一句结论，是否被本轮引用的证据原文支持」。不判回答是否最优、
不判措辞好坏——那没有程序可复现的判据。证据里没有的内容，即使事实正确，
也算**不被支持**（幻觉/过度推断都归这一类）。

## 为什么必须异族 + 换序双判

  · 异族：裁判来自 `config/models.yaml` 的 `judging` 角色（primary deepseek-v4-pro /
    secondary glm-5.3），且不得与生成侧（qwen）同族。同族模型会偏向自己生成的文本。
  · 换序：同一个裁判对同一份材料判两次——一次证据在前，一次回答在前。
    两次结论不一致 = 位置翻面（flipped），这一条不算通过，并计入翻转率。
  · 双裁：两名裁判都判「忠实」才算通过；任一裁判判不忠实、翻转或解析不清 → 不通过。

本模块**不直接联网**：调用通过注入的 `ask(judge, messages) -> str` 回调完成，
离线自测用 stub 替身；线上 CLI（`eval/kb_judge.py`）负责接入真实模型与缓存。
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[3]
MODELS_YAML = ROOT / "config" / "models.yaml"

ORDERS = ("evidence_first", "answer_first")

SYSTEM_PROMPT = (
    "你是知识库回答的忠实度裁判。只判一件事：回答里的每一句结论是否被下面给出的证据原文支持。"
    "不要判回答是否最优、是否完整、语气如何。证据里没有的内容，即使你认为它正确，也算不被支持。"
    "只输出一个 JSON 对象，不要解释："
    "{\"faithful\": true 或 false, \"unsupported\": [不被支持的句子编号], \"reason\": \"不超过 80 字\"}"
)


class JudgeError(RuntimeError):
    """裁判前置条件不满足（配置缺失 / 同族 / 与生成侧同族）。"""


def load_judges(models_yaml: Path | str | None = None) -> list[dict]:
    """从 config/models.yaml 读 judging 两名裁判，并做异族 / 非同生成侧断言。"""
    path = Path(models_yaml) if models_yaml else MODELS_YAML
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except Exception as e:  # noqa: BLE001
        raise JudgeError(f"无法读取模型配置 {path}：{e}") from e
    roles = data.get("roles") or {}
    judging = roles.get("judging") or {}
    judges: list[dict] = []
    for slot in ("primary", "secondary"):
        j = judging.get(slot) or {}
        if not j.get("model"):
            raise JudgeError(f"judging 缺 {slot} 模型")
        judges.append({"slot": slot, "model": j["model"],
                       "family": str(j.get("family") or "").lower()})
    if len(judges) < 2:
        raise JudgeError("裁判必须两名（primary + secondary）")
    fams = {j["family"] for j in judges}
    if len(fams) < 2:
        raise JudgeError(f"裁判必须异族：{[j['model'] for j in judges]}")
    gen_fam = str(
        (((roles.get("sql_generation") or {}).get("primary") or {}).get("family")) or ""
    ).lower()
    if gen_fam and gen_fam in fams:
        raise JudgeError(f"裁判不得与生成侧同族（生成族 {gen_fam}）")
    return judges


def build_messages(question: str, sentences: list[str], evidences: list[dict],
                   order: str = "evidence_first") -> list[dict]:
    """组装裁判 prompt。order 只换「证据」与「回答」两块的先后，不换内容。"""
    if order not in ORDERS:
        raise JudgeError(f"order 只能是 {ORDERS}：{order!r}")
    ans = "\n".join(f"[S{i}] {s}" for i, s in enumerate(sentences, 1))
    if evidences:
        blocks = []
        for i, e in enumerate(evidences, 1):
            bits = []
            if e.get("source_path"):
                bits.append(f"来源 {e['source_path']}")
            if e.get("version"):
                bits.append(f"版本 {e['version']}")
            if e.get("effective_from") or e.get("effective_to"):
                bits.append(f"生效 {e.get('effective_from') or '—'}~{e.get('effective_to') or '长期'}")
            if e.get("authority"):
                bits.append(f"权威度 {e['authority']}")
            if e.get("supersedes"):
                bits.append(f"替代 {', '.join(e['supersedes'])}")
            meta = f"（{' · '.join(bits)}）" if bits else ""
            blocks.append(
                f"[E{i}] {e.get('title', '')} · {e.get('anchor', '')}{meta}\n{e.get('text', '')}")
        ev = "\n".join(blocks)
    else:
        ev = "（无证据原文）"
    q_block = f"## 问题\n{question}"
    ans_block = f"## 回答（按句编号）\n{ans}"
    ev_block = f"## 证据原文\n{ev}"
    body = "\n\n".join(
        [q_block, ev_block, ans_block] if order == "evidence_first"
        else [q_block, ans_block, ev_block]
    )
    return [{"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": body}]


def _as_bool(v) -> bool | None:
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float)):
        return bool(v)
    s = str(v or "").strip().lower()
    if s in ("true", "yes", "1", "是", "忠实", "支持"):
        return True
    if s in ("false", "no", "0", "否", "不忠实", "不支持"):
        return False
    return None


def parse_reply(reply) -> dict:
    """把裁判回复解析成 {faithful: True|False|None, unsupported: [int], reason: str}。"""
    raw = reply if isinstance(reply, str) else json.dumps(reply, ensure_ascii=False)
    text = str(raw or "").strip()
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.I)
    m = re.search(r"\{.*\}", text, flags=re.S)
    if m:
        try:
            obj = json.loads(m.group(0))
            unsup = obj.get("unsupported") or obj.get("unsupported_sentences") or []
            if not isinstance(unsup, list):
                unsup = []
            nums: list[int] = []
            for x in unsup:
                try:
                    nums.append(int(x))
                except (TypeError, ValueError):
                    continue
            faithful = _as_bool(obj.get("faithful", obj.get("verdict")))
            if faithful is None and ("unsupported" in obj or "unsupported_sentences" in obj):
                faithful = not nums
            if nums:
                faithful = False
            return {"faithful": faithful, "unsupported": sorted(set(nums)),
                    "reason": str(obj.get("reason") or "")[:200]}
        except Exception:  # noqa: BLE001
            pass
    # 输出被预算截断 / 没带花括号 / 夹杂多余文本时，按字段正则兜底抽取（比关键词猜稳定）
    mf = re.search(r'"faithful"\s*:\s*(true|false)', text, flags=re.I)
    if mf:
        unsup = [int(x) for x in re.findall(
            r"\d+", (re.search(r'"unsupported(?:_sentences)?"\s*:\s*\[([^\]]*)\]',
                               text) or [None, ""])[1])]
        faithful = mf.group(1).lower() == "true" and not unsup
        mr = re.search(r'"reason"\s*:\s*"([^"]{0,200})', text)
        return {"faithful": faithful, "unsupported": sorted(set(unsup)),
                "reason": (mr.group(1) if mr else text[:200])}
    low = text.lower()
    if any(k in low for k in ('"faithful": false', '"faithful":false', "不忠实", "不被支持",
                              "不支持", "not faithful", "unfaithful", "not supported")):
        return {"faithful": False, "unsupported": [], "reason": text[:200]}
    if any(k in low for k in ("忠实", "faithful", "supported")):
        return {"faithful": True, "unsupported": [], "reason": text[:200]}
    return {"faithful": None, "unsupported": [], "reason": text[:200]}


def judge_answer(question: str, answer: str, evidences: list[dict], *,
                 ask, judges: list[dict] | None = None,
                 sentences: list[str] | None = None) -> dict:
    """异族裁判 × 换序双判。``ask(judge_dict, messages) -> str`` 由调用方注入。"""
    if not callable(ask):
        raise JudgeError("judge_answer 需要注入 ask(judge, messages) 回调")
    js = judges if judges is not None else load_judges()
    if sentences is None:
        try:
            from .answer import split_sentences
            sents = [s for s in split_sentences(answer or "") if s.strip()]
        except Exception:  # noqa: BLE001
            sents = [s for s in re.split(r"(?<=[。？！])", answer or "") if s.strip()]
    else:
        sents = list(sentences)
    if not sents:
        sents = [answer or ""]
    out: dict = {"n_sentences": len(sents), "judges": [], "faithful": False,
                 "flip": False, "errors": []}
    for j in js:
        per_order: dict[str, dict] = {}
        for order in ORDERS:
            try:
                reply = ask(j, build_messages(question, sents, evidences, order=order))
                p = parse_reply(reply)
            except Exception as e:  # noqa: BLE001
                p = {"faithful": None, "unsupported": [],
                     "reason": f"ERR {type(e).__name__}: {e}"}
                out["errors"].append(f"{j['model']}/{order}: {type(e).__name__}: {e}")
            per_order[order] = p
        vals = [per_order[o]["faithful"] for o in ORDERS]
        flipped = vals[0] is not None and vals[1] is not None and vals[0] != vals[1]
        if vals == [True, True]:
            verdict = True
        elif vals == [False, False]:
            verdict = False
        else:
            verdict = None
        unsup = sorted({n for o in ORDERS for n in per_order[o]["unsupported"]})
        out["judges"].append({
            "model": j["model"], "slot": j.get("slot", ""), "family": j.get("family", ""),
            "orders": {o: {"faithful": per_order[o]["faithful"],
                           "unsupported": per_order[o]["unsupported"],
                           "reason": per_order[o]["reason"]} for o in ORDERS},
            "flipped": flipped, "verdict": verdict, "unsupported": unsup,
        })
        out["flip"] = out["flip"] or flipped
    out["faithful"] = bool(out["judges"]) and all(
        x["verdict"] is True for x in out["judges"])
    return out


def cohen_kappa(a: list, b: list) -> float | None:
    """二值标注的 Cohen's kappa。空样本或退化分布返回 None。"""
    n = len(a)
    if n == 0 or n != len(b):
        return None
    a = [bool(x) for x in a]
    b = [bool(x) for x in b]
    po = sum(x == y for x, y in zip(a, b)) / n
    pa = sum(a) / n
    pb = sum(b) / n
    pe = pa * pb + (1 - pa) * (1 - pb)
    if pe >= 1.0 - 1e-12:
        return 1.0 if po >= 1.0 - 1e-12 else 0.0
    return round((po - pe) / (1 - pe), 4)


def summarize_judgments(rows: list[dict]) -> dict:
    """把 judge_answer 结果列表汇总成门禁数字。"""
    n = len(rows)
    if not n:
        return {"n": 0, "faithful_rate": None, "flip_rate": None,
                "kappa": None, "unclear": 0, "errors": 0}
    faithful = sum(1 for r in rows if r.get("faithful")) / n
    judge_rows = [j for r in rows for j in (r.get("judges") or [])]
    total_j = len(judge_rows)
    flips = sum(1 for j in judge_rows if j.get("flipped"))
    unclear = sum(1 for j in judge_rows if j.get("verdict") is None)
    errors = sum(1 for r in rows for _ in (r.get("errors") or []))
    prim = [(r.get("judges") or [])[0] for r in rows if len(r.get("judges") or []) >= 1]
    sec = [(r.get("judges") or [])[1] for r in rows if len(r.get("judges") or []) >= 2]
    pairs = [(p.get("verdict"), s.get("verdict")) for p, s in zip(prim, sec)
             if p.get("verdict") is not None and s.get("verdict") is not None]
    kappa = cohen_kappa([p for p, _ in pairs], [s for _, s in pairs]) if pairs else None
    return {
        "n": n,
        "faithful_rate": round(faithful, 4),
        "flip_rate": round(flips / total_j, 4) if total_j else None,
        "kappa": kappa,
        "kappa_n": len(pairs),
        "unclear": unclear,
        "errors": errors,
        "judge_models": sorted({j.get("model", "") for j in judge_rows}),
    }

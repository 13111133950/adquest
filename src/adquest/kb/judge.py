"""知识库答案忠实度裁判（项目二 知识库路径 · 阶段 7）。

## 判什么

「回答里的每一句结论，是否被本轮引用的证据原文支持」。不判回答是否最优、
不判措辞好坏——那没有程序可复现的判据。证据里没有的内容，即使事实正确，
也算**不被支持**（幻觉/过度推断都归这一类）。

**例外只有一种，且是「同料」而非「放松」**：`context`（今天日期 + 程序裁决块）也是生成时
模型看到的材料，与证据原文**同等效力**。少了这条规则，裁判会拿到裁决块却仍以「证据原文里
没有」判不忠实——实测主裁就这样判过「S5 引用程序裁决 → 不被支持」，而裁决块就在它眼前
（2026-12-18 13:2x 踩过）。裁决块只覆盖版本与时效结论，具体规则内容仍须出自证据原文。

## 为什么必须异族 + 换序双判

  · 异族：裁判来自 `config/models.yaml` 的 `judging` 角色（primary sensenova-6.8-flash-lite
    商汤 SenseNova 云端、secondary ZHIPU/GLM-5.3-Flash 百炼），且不得与生成侧（qwen）同族。
    同族模型会偏向自己生成的文本。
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
    "你是知识库回答的忠实度裁判。只判一件事：回答里的每一句结论是否被下面给出的材料支持。"
    "可判为「支持」的材料有两种，效力相同：①「证据原文」各块；②「运行环境与程序裁决」块"
    "——它是程序按登记表算出的确定性结论（今天是哪天、哪一版现行/未生效/已失效、是否必须两说并列），"
    "回答与之相符的表述算被支持，不得以「证据原文里没有」为由判为不被支持。"
    "「程序裁决」块只提供版本与时效结论；具体规则内容（窗口几天、怎么归属、谁来审批）仍必须出自证据原文。"
    "不要判回答是否最优、是否完整、语气如何。两种材料里都没有的内容，即使你认为它正确，也算不被支持。"
    "回答句末的 [n] 是生成时的证据序号，与证据块编号 [En] 一一对应；序号跳号是正常的，"
    "不要因为某个序号没出现、或某句话没带序号就判为不被支持——只看句子内容有没有材料支撑。"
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
                       "family": str(j.get("family") or "").lower(),
                       "provider": str(j.get("provider") or "")})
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
                   order: str = "evidence_first", context: str = "") -> list[dict]:
    """组装裁判 prompt。order 只换「证据」与「回答」两块的先后，不换内容。

    `context` 是「生成时模型也看到的运行上下文」（今天日期 + 程序裁决文本），
    两个顺序里都放在问题之后、**不参与换序**：换序只测位置偏差，不该顺带改变
    裁判看到的信息量。缺了它，「v2.0 当前未生效」这类**由 today 判定出来的
    结论**会被判成「证据里没有 → 不被支持」，属于裁判输入缺陷而非生成缺陷。
    """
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
            # 证据标号必须用**生成时的原始编号**：回答里的 `[4]` 指的是生成时第 4 块，
            # 而「被引用到的块」可能只有 3 个（[3] 没被引用）。按 enumerate 重编会
            # 让 `[4]` 指向不存在的 [E4]，裁判就判「引用了不存在的证据」——那是输入
            # 缺陷，不是生成缺陷（2026-12-18 发现，82 条里 41 条跳号）。
            ns = e.get("n") or []
            tag = "E" + ",".join(str(x) for x in ns) if ns else f"E{i}"
            blocks.append(
                f"[{tag}] {e.get('title', '')} · {e.get('anchor', '')}{meta}\n{e.get('text', '')}")
        ev = "\n".join(blocks)
    else:
        ev = "（无证据原文）"
    q_block = f"## 问题\n{question}"
    ans_block = f"## 回答（按句编号）\n{ans}"
    ev_block = f"## 证据原文\n{ev}"
    parts = [q_block]
    if context.strip():
        parts.append(
            "## 运行环境与程序裁决（生成答案时模型同样看到；与证据原文同等效力，可判为支持）\n"
            + context.strip())
    parts += [ev_block, ans_block] if order == "evidence_first" else [ans_block, ev_block]
    body = "\n\n".join(parts)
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
                 sentences: list[str] | None = None, context: str = "") -> dict:
    """异族裁判 × 换序双判。``ask(judge_dict, messages) -> str`` 由调用方注入。

    ``context`` 见 `build_messages`：生成时的 today 与程序裁决文本，两序共用。
    """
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
                reply = ask(j, build_messages(question, sents, evidences,
                                             order=order, context=context))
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


def gwet_ac1(a: list, b: list) -> float | None:
    """Gwet's AC1：一方边际退化成常量时，仍能给出有意义的一致性。

    为什么必须与 kappa 并列报（2026-12-19 实测踩到）：kappa 的机会一致率 pe 由两个边际
    算出来，当人工 8 条**全判忠实**时 `pe = 1.0 × AI好评率 + 0 × …`，只要 po 恰好等于
    AI 的好评率，kappa 就恒为 0——哪怕逐条一致率有 0.75。这就是 Feinstein & Cicchetti
    (1990) 记的「高一致率、低 kappa」悖论：kappa=0 在这里说明**指标退化了**，
    不说明两方分歧。AC1 用两方好评率的均值 p̄ 构造机会一致率 `2p̄(1-p̄)`，
    不受流行度偏斜影响，所以退化时仍可读（本例 AC1=0.68）。
    """
    n = len(a)
    if n == 0 or n != len(b):
        return None
    a = [bool(x) for x in a]
    b = [bool(x) for x in b]
    po = sum(x == y for x, y in zip(a, b)) / n
    pbar = (sum(a) / n + sum(b) / n) / 2
    pe = 2 * pbar * (1 - pbar)
    if pe >= 1.0 - 1e-12:
        return 1.0 if po >= 1.0 - 1e-12 else 0.0
    return round((po - pe) / (1 - pe), 4)


def agreement(a: list, b: list) -> float | None:
    """逐条一致率 po。与 kappa 一起看：kappa 低但 po 高时，先怀疑退化、不是分歧。"""
    n = len(a)
    if n == 0 or n != len(b):
        return None
    return round(sum(bool(x) == bool(y) for x, y in zip(a, b)) / n, 4)


def wilson_ci(k: int, n: int, z: float = 1.96) -> tuple[float, float] | None:
    """比例的 Wilson 95% 区间。**随机抽样**的比例必须带区间，否则 15/15 会被读成「零错误」。

    为什么不用正态近似 `p ± 1.96√(p(1-p)/n)`：p=1.0 时标准误为 0，区间退化成
    `[1.0, 1.0]`，等于宣称「总体里不可能有不忠实」。15 条全忠实时 Wilson 给的是
    `[0.796, 1.000]`——不忠实率上界仍有 20%，这才是 15 条样本能说的话。
    """
    if n <= 0 or k < 0 or k > n:
        return None
    p = k / n
    d = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / d
    half = z * ((p * (1 - p) / n + z * z / (4 * n * n)) ** 0.5) / d
    return (round(max(0.0, centre - half), 4), round(min(1.0, centre + half), 4))


def is_scored(r: dict) -> bool:
    """这一条是否有可用的测量结论（汇总口径与抽样口径共用，避免两处漂移）。

    只排除「API 调用失败」造成的缺失，两类都不该混进来：
      · 有裁判明确判不忠实 → 这个 False 是有效结论，照算（哪怕另一裁失败）；
      · 换序翻面 / 解析不清 → `verdict=None` 但 `flipped=True` 或没有 errors，是**有效测量**
        （按规则「翻转不算通过」），必须留在分母里，否则等于把不利结论剔出去。
    一裁成功、一裁 API 失败时，失败那侧会把 `flipped` 伪造成「换序翻面」，
    既虚增翻转率又虚增不忠实——这两种都是测量假象，靠 `errors` 识别并剔除。

    2026-12-18：分层抽样原先只看 `faithful`，把一条 `TimeoutError` 的题当成
    「AI 判不忠实」抽进了人工校准样本——抽样必须用同一套口径。
    """
    vs = [j.get("verdict") for j in (r.get("judges") or [])]
    if any(v is False for v in vs):
        return True
    return not (r.get("errors") or [])


def summarize_judgments(rows: list[dict]) -> dict:
    """把 judge_answer 结果列表汇总成门禁数字。

    **调用失败不算不忠实**（2026-12-18 用户拍板）：一条结论都没拿到的条目（例如商汤
    `EmptyContent` 推理吃满上限）是**测量缺失**，不是回答缺陷，从忠实率分母里剔除并单独计数
    （`n_failed`）；同时保留 `faithful_rate_all`（把失败按不忠实计入的从严口径）供对照，
    两个数都要能复算，不靠口头解释。翻转率的分母同理只算真正判过的条目。
    """
    n = len(rows)
    if not n:
        return {"n": 0, "n_scored": 0, "n_failed": 0, "faithful_rate": None,
                "faithful_rate_all": None, "flip_rate": None,
                "kappa": None, "kappa_n": 0, "kappa_pos": 0,
                "kappa_degenerate": False, "unclear": 0, "errors": 0}

    scored = [r for r in rows if is_scored(r)]
    failed = [r for r in rows if not is_scored(r)]
    faithful = sum(1 for r in scored if r.get("faithful")) / len(scored) if scored else None
    judge_rows = [j for r in scored for j in (r.get("judges") or [])]
    total_j = len(judge_rows)
    flips = sum(1 for j in judge_rows if j.get("flipped"))
    unclear = sum(1 for j in judge_rows if j.get("verdict") is None)
    errors = sum(1 for r in rows for _ in (r.get("errors") or []))
    prim = [(r.get("judges") or [])[0] for r in scored if len(r.get("judges") or []) >= 1]
    sec = [(r.get("judges") or [])[1] for r in scored if len(r.get("judges") or []) >= 2]
    pairs = [(p.get("verdict"), s.get("verdict")) for p, s in zip(prim, sec)
             if p.get("verdict") is not None and s.get("verdict") is not None]
    kappa = cohen_kappa([p for p, _ in pairs], [s for _, s in pairs]) if pairs else None
    # kappa 只在「两裁都给了定论」的条目上算（翻面的那条 verdict=None 被排除），
    # 于是很容易出现一个全是 True/True 的子集：pe=1 → cohen_kappa 走退化分支返回 1.0。
    # 那个 1.0 不是「两裁高度一致」，是「这一批里没有反例可分」。把边际记下来，
    # 让下游（结果卡 / 门禁）能自己判断，而不是把 1.0 当结论。
    pos = sum(1 for p, s in pairs if p and s)
    kappa_degenerate = bool(pairs) and (pos == 0 or pos == len(pairs))
    return {
        "n": n,
        "n_scored": len(scored),
        "n_failed": len(failed),
        "faithful_rate": round(faithful, 4) if faithful is not None else None,
        "faithful_rate_all": round(sum(1 for r in rows if r.get("faithful")) / n, 4),
        "flip_rate": round(flips / total_j, 4) if total_j else None,
        "kappa": kappa,
        "kappa_n": len(pairs),
        "kappa_pos": pos,
        "kappa_degenerate": kappa_degenerate,
        "unclear": unclear,
        "errors": errors,
        "judge_models": sorted({j.get("model", "") for j in judge_rows}),
    }

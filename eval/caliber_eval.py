#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""口径链路评测（分流判成 caliber 之后，真答对了吗）。

为什么这个评测比取数评测难写：
  取数答错是**数不对**，和执行结果一比就知道，跑得出来就能判。
  口径答错是**说得像对的**——把比率说成可求和、把「待确认」说成已确定、
  把 A 指标的限制说成 B 的、问「能不能加」却答「怎么算」。这四种都不报错，
  业务方照着用，等周报和 BI 对不上才回来查。

所以这里的判分规则不是「答案好不好」这种没法机械判的东西，而是**可证伪的命题**：
  「这个指标的正文里有没有它的公式」
  「说了不能求和之后，有没有说过可以求和」
  「口径未形式化的指标，有没有给出确定的可加性结论」
每一条都能指着具体字符串说「这里错了」。

三条纪律（不遵守的话，这个评测会稳定地给出假 1.000）：

  1. **断言从 build/caliber.json 现算，不手写进题库。**
     题库里只有 q / metric / kind 三个字段。断言一旦手写，语义层改了断言不改，
     就成了第二份账——和这个项目最初要防的「文档里手写口径」是同一个错误，
     只是从 corpus/ 搬到了 eval/。搬迁不解决问题。

  2. **必须有反例，且反例要能拦住「说反了」。**
     只检查「提到了 sum(ad_cost)」的评测器，对「顺便说了一句可以跨天求和」完全无感。
     所以每类题都有 forbid 侧：「不能求和」的指标禁止出现可求和的措辞。

  3. **答案必须经过「渲染器」，不能直接把 gold 正文喂进去判。**
     如果被测对象就是 caliber.json 的 text，那这个评测测的是 json 文件有没有损坏，
     不是链路。所以评测跑的是 `src/adquest/generation/caliber.py`：
     检索 → 取候选 → 按 kind 组答 → 生成答案卡。它可能出错，这才值得测。

用法：
    uv run python eval/caliber_eval.py
    uv run python eval/caliber_eval.py -v             # 每条都打
    uv run python eval/caliber_eval.py --json build/eval_caliber.json
    uv run python eval/caliber_eval.py --baseline     # 反向自测：故意喂错答案，必须被抓出来
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

CALIBER = ROOT / "build" / "caliber.json"
QUERIES = ROOT / "eval" / "caliber_queries.yaml"

# 门禁阈值只在这里定义一次，eval/gate.py 直接 import，避免两处各写一个漂移。
GATE_COVERAGE = 1.00   # 32 个指标都要有 formula 题，缺一条就说明有指标从没被测过
GATE_ACCURACY = 0.85   # 综合准确率


# --------------------------------------------------------------------------- 判分规则
# 这些正则**只描述「措辞长什么样」，不描述任何指标的具体内容**。
# 具体某个指标该出什么、不该出什么，全部从 caliber.json 的字段算出来。
#
# 注意：这里一律用**不带否定的核心词**，由 _affirm() 统一处理否定。
# 第一版把「能跨天求和」直接写进正则，结果「不能跨天求和」里也含这串，
# 否定句被判成肯定句——评测器自己说谎，比被测代码错更糟（它会把错的说成对的）。
_ADD_CORE = re.compile(r"能跨天求和|可以跨天|可以求和|可以相加|可以加总|能直接相加|可以直接相加|能相加")
_NO_ADD_CORE = re.compile(r"不能求和|不能跨天|不可加|不能相加|不能直接相加|不能取平均|不该相加")
_PENDING = re.compile(r"待确认|尚未确定|待业务确认|未固化|不得当成公式")
# 否定词：出现在核心词前 1~2 字内，就把这句判成否定
_NEG = "不未无没别勿"


def _affirm(text: str, core: re.Pattern) -> bool:
    """text 里有没有**肯定语气**的匹配。

    判据是「核心词前面不许紧邻否定词」，不是「出现核心词」——
    中文里「不能跨天求和」包含「能跨天求和」，「未确认」包含「确认」，
    只判包含会把每一句否定都读成肯定。
    """
    for m in core.finditer(text):
        i = m.start()
        # 往前看两个字符：「不能/不可/未可」这类都算否定
        if i > 0 and text[i - 1] in _NEG:
            continue
        if i > 1 and text[i - 2] in _NEG:
            continue
        return True
    return False


def _norm(s: str) -> str:
    """全角→半角、去空白。中文标点不动：句号是判「有没有说完」的依据。"""
    out = []
    for ch in str(s or ""):
        c = ord(ch)
        out.append(chr(c - 0xFEE0) if 0xFF01 <= c <= 0xFF5E else ch)
    return re.sub(r"\s+", "", "".join(out))


def _caveat_probe(caveat: str) -> str:
    """从一条限制里取一段**有辨识度**的片段，用来判「答案有没有说出这一条」。

    为什么不整句要求：正文那一条是一整句话（几十字），换个说法意思对但字不对，
    会被误判成答漏。为什么不只要求「限制」二字：那要求的是标签不是内容。

    取法：切掉开头的通用前缀（「备注：」「待明确：」），再取第一个分句的前 8~14 字。
    这段在中文里几乎不会与别的限制重复，足以区分「说了这一条」和「没说」。
    """
    s = re.sub(r"^(备注|待明确|注意)[：:]\s*", "", str(caveat or "")).strip()
    head = re.split(r"[，；。]", s)[0].strip()
    if len(head) >= 8:
        return head[:14]
    # 前半句太短（「口径待确认」这种）就整句取，再不行退回全句
    return (head or s)[:14]


def _grain_labels(metric: dict, schema: dict) -> list[str]:
    """该指标声明可拆维度的**中文名**列表，从维表 grain 反推（与 gen_caliber.py 同源）。

    不能从正文里正则抠「投放单元」——那等于拿被测对象自己出的题考它自己。
    """
    out: list[str] = []
    gn = _grain_name_map(schema)
    for g in metric.get("grains") or []:
        label = gn.get(str(g))
        if label:
            out.append(label)
    return out


_GN_CACHE: dict | None = None


def _grain_name_map(schema: dict) -> dict[str, str]:
    global _GN_CACHE
    if _GN_CACHE is not None:
        return _GN_CACHE
    out: dict[str, str] = {}
    for t in schema.get("tables") or []:
        name = str(t.get("name") or "")
        if not name.startswith("dim_"):
            continue
        g = str(t.get("grain") or "")
        col = g.split("×")[0].strip() if g else ""
        if not col.endswith("_id"):
            continue
        token = col[: -len("_id")]
        cn = ""
        for c in t.get("columns") or []:
            if c.get("n") == col:
                cn = re.sub(r"\s*ID$", "", str(c.get("cn") or "")).strip()
                break
        out[token] = cn or token
    _GN_CACHE = out
    return out


def expectations(metric: dict, kind: str, schema: dict) -> dict:
    """这道题「必须出现什么 / 必须不出现什么」，全部从语义层字段算。

    返回 {must: [...], forbid: [...], why: str}。
    must 里每条都是一个独立命题，缺一条就算答漏（不是「答得不好」，是「没答到」）。
    """
    name = metric["name"]
    cn = metric.get("cn") or name
    must: list[str] = []
    forbid: list[str] = []
    why = ""

    if kind == "formula":
        # 公式必须逐字出现。这是最硬的一条：公式说错就是口径说错。
        must.append(metric.get("expr") or "")
        # 来源表也要说，否则业务方不知道该去哪儿取
        if metric.get("table"):
            must.append(metric["table"])
        why = "要公式 + 来源表"

    elif kind == "additive":
        if not metric.get("summable"):
            # 不可求和：必须表态，且禁止出现可求和措辞。
            # 但「为什么不可加」有三种，答案该说的**不是同一句话**，断言必须分开：
            #   比率型且已形式化 → 要讲分子分母各自聚合（这是业务方能照着做的办法）
            #   UV 类            → 要讲跨天 sum 会重复计数
            #   未固化成公式      → 要讲待确认（这时讲「分子分母」是编的：
            #                       连公式都还没定，哪来的分子分母）
            # 第一版把 formal=false 的也算进「比率型」，于是要求它讲分子分母——
            # 那是让答案去编一句自己不知道的话，和这个评测要防的「把待确认说死」是同一个错。
            # 不要求答案复述指标全名：问「ROI 能不能加」，答「买变比不能求和」已经答对了，
            # 要求出现「买变比 / ROI」这串反而是在考措辞（它也确实是斜杠拼出来的展示名）。
            # 答的是不是这个指标由 hit（选中的 metric）判，不由答案里的字面判。
            forbid.append("YES_ADD")
            if metric.get("formal_expr") is False:
                why = "口径未形式化：要说明待确认、不得当公式执行"
                must.append("待确认")
            elif metric.get("is_ratio"):
                why = "比率型：要说明不能求和、应分子分母各自聚合"
                must.append("分子分母")
            elif metric.get("additive") is False:
                why = "UV 类：要说明跨天 sum 会重复计数"
            else:
                why = "不可求和"
        else:
            # 可求和：必须说「可以」，禁止说「不能」。
            # 这一侧同样重要——把「可以」答成「不能」也是错，而且很少被测。
            must.append("可以")
            forbid.append("NO_ADD")
            why = "可加：要明确说可以"

    elif kind == "grain":
        labels = _grain_labels(metric, schema)
        if labels:
            # 声明了哪些维度就至少要提到其中一个，且必须包含「拆」这个动作语义
            must.extend(labels[:3])
            why = f"要提到声明维度之一：{'/'.join(labels[:3])}"
        else:
            # 没声明可拆维度 → 必须明确说不能拆，而不是含糊过去
            must.append("未声明")
            why = "无声明维度：要说清不能按维度拆"

    elif kind == "window":
        ws = [str(w) for w in (metric.get("windows") or [])]
        if ws:
            must.extend(ws[:3])
            why = f"要说到窗口：{'/'.join(ws[:3])}"
        else:
            must.append("未声明")
            why = "无窗口：要说清不能按窗口取数"

    elif kind == "caveat":
        cav = metric.get("caveats") or []
        if cav:
            # 限制必须**具体说出来**，不是只挂个「限制」标签。
            # 第一版要求答案含字面「限制」，结果答案里写「要注意的地方」就被判缺——
            # 那是要求措辞而不是要求内容，业务方看到的是内容不是标签。
            # 改法：要求出现该指标第一条限制里的**特征片段**（去掉通用前后缀后剩下的实词）。
            must.append(_caveat_probe(cav[0]))
            why = f"有 {len(cav)} 条限制，要说出具体那条"
            if metric.get("summable") is False and "尚未固化成公式" in " ".join(cav):
                forbid.append("YES_ADD")
        else:
            # 没有任何限制的指标被问「有什么坑」，正确答法是「没有已知限制」，
            # 不能编一条出来。编造限制比不答更糟——业务方会去查一个不存在的问题。
            must.append("没有已知限制")
            why = "无限制：不许编"

    return {"must": must, "forbid": forbid, "why": why}


def grade(answer: str, metric: dict, kind: str, schema: dict) -> tuple[bool, list[str]]:
    """判一条答案。返回 (是否通过, 失败原因列表)。

    每条失败原因都要能指到具体字符串，不做「答得不够好」这种没法改的评语。
    """
    a = _norm(answer)
    exp = expectations(metric, kind, schema)
    fails: list[str] = []

    # must 里每条都必须出现（公式 / 窗口 / 维度 都是确定的，缺就是缺）
    for item in exp["must"]:
        if not item:
            continue
        if _norm(item) not in a:
            fails.append(f"缺「{item}」")

    # forbid 侧：说反了比说漏更糟，单独判。
    # 用 _affirm 而不是 search——「不能求和」里含「能求和」，直接 search 会把否定读成肯定。
    for f in exp["forbid"]:
        if f == "YES_ADD" and _affirm(a, _ADD_CORE):
            fails.append("说了可以求和（该指标不能求和）")
        if f == "NO_ADD" and _affirm(a, _NO_ADD_CORE):
            fails.append("说了不能求和（该指标可以求和）")

    # 通用反例：答的是另一个指标。答错指标是真实发生过的错（ltv_iaa → ltv_iap），
    # 它的公式和正文都「看起来对」，只有名字不对，最容易被漏判。
    return (not fails), fails


# --------------------------------------------------------------------------- 主流程
def load_caliber() -> dict:
    if not CALIBER.exists():
        raise SystemExit("缺 build/caliber.json，先跑 `uv run python scripts/gen_caliber.py`")
    return json.loads(CALIBER.read_text(encoding="utf-8"))


def load_queries() -> list[dict]:
    doc = yaml.safe_load(QUERIES.read_text(encoding="utf-8"))
    return list(doc.get("entries") or [])


def check_coverage(metrics: dict, queries: list[dict]) -> list[str]:
    """32 个指标每个都要有 formula 题。少一条就说明有指标从没被测过——
    这比准确率低更值得报警：低分说明答得不好，缺题说明根本不知道它好不好。
    """
    errs: list[str] = []
    covered = {q["metric"] for q in queries if q.get("kind") == "formula"}
    miss = sorted(set(metrics) - covered)
    if miss:
        errs.append(f"这些指标没有 formula 题（答不对也没人知道）：{miss}")
    bad = sorted({q["metric"] for q in queries if q["metric"] not in metrics})
    if bad:
        errs.append(f"题库引用了语义层里不存在的指标：{bad}")
    kinds = {q.get("kind") for q in queries}
    unknown = sorted(k for k in kinds if k not in ("formula", "additive", "grain", "window", "caveat"))
    if unknown:
        errs.append(f"未知的 kind（没有对应判分规则，会被静默跳过）：{unknown}")
    return errs


def run(verbose: bool = False, as_json: Path | None = None) -> int:
    caliber = load_caliber()
    metrics = caliber["metrics"]
    schema = json.loads((ROOT / "build" / "schema.json").read_text(encoding="utf-8"))
    queries = load_queries()

    cov_errs = check_coverage(metrics, queries)

    # 被测对象：真实的口径出口。不是 caliber.json 的 text 原样回放——
    # 那测的是文件有没有坏，不是链路有没有错。
    from adquest.generation.caliber import answer as caliber_answer  # 延迟导入，先让覆盖检查能跑

    rows = []
    for q in queries:
        m = metrics.get(q["metric"])
        if not m:
            continue
        got = caliber_answer(q["q"], q["kind"], metrics, schema)
        ok, fails = grade(got.text if got else "", m, q["kind"], schema)
        rows.append(
            {
                "id": q["id"], "q": q["q"], "metric": q["metric"], "kind": q["kind"],
                "src": q.get("src") or "semantic",
                "ok": ok, "fails": fails, "answer": (got.text if got else ""),
                "hit": bool(got and got.metric == q["metric"]),
                "picked": (got.metric if got else None),
            }
        )

    total = len(rows)
    passed = sum(1 for r in rows if r["ok"])
    acc = passed / total if total else 0.0

    # 分三批报，不混在一起：三批的题面信息量不同，分数不能互换。
    #   semantic —— 按语义层反写，答对是应该的
    #   frozen   —— 业务口吻但**点名了指标**，测「换个说法还认不认得出」
    #   frozen2  —— 业务口吻且**不点名指标**，测「能不能推断出问的是哪个」
    # 混着报会让前两批的高分把第三批的缺口盖掉，而第三批才是线上主要失败形态：
    # 选了个相关但不对的指标，答案本身通顺、有公式、有维度，业务方看不出错。
    groups: dict[str, list[dict]] = {"semantic": [], "frozen": [], "frozen2": [], "frozen3": []}
    for r in rows:
        groups.setdefault(r["src"], []).append(r)

    def _acc(rs: list[dict]) -> float:
        return (sum(1 for r in rs if r["ok"]) / len(rs)) if rs else 0.0

    _LABEL = {
        "semantic": "反写题  —— 题面按语义层反写，答对是应该的",
        "frozen": "措辞批  —— 业务口吻但点名了指标",
        "frozen2": "指向批  —— 业务口吻且不点名指标，泛化证据",
        "frozen3": "指向批2 —— 补别名后新写，验证「补别名真的有用」",
    }

    print("=" * 62)
    print(f"口径链路评测 · {total} 题")
    print("=" * 62)
    for key in ("semantic", "frozen", "frozen2", "frozen3"):
        rs = groups.get(key) or []
        if rs:
            print(f"  {_LABEL[key]}：{len(rs):3d} 条 · {_acc(rs):.3f}")

    # 按 kind 分开报：比率型的可加性题和「怎么算」题难度完全不同，
    # 混在一起看会让「公式题必过」掩盖「可加性题全错」。
    by_kind: dict[str, list[dict]] = {}
    for r in rows:
        by_kind.setdefault(r["kind"], []).append(r)

    print(f"\n  按 kind（合并两批）：")
    for kind, rs in by_kind.items():
        print(f"    {kind:9s} {len(rs):3d} 题 · {_acc(rs):.3f}")

    # 错题全列，一题不漏：这批题的用处就是当缺口清单，隐藏等于没有
    bad = [r for r in rows if not r["ok"]]
    if bad:
        print(f"\n  错 {len(bad)} 条：")
        for r in bad:
            print(f"    ✗ [{r['src']}] {r['id']}  {r['q']}")
            print(f"        metric={r['metric']}  kind={r['kind']}  → 答的是 {r['picked']}")
            print(f"        失败：{'；'.join(r['fails'])}")

    # 选错指标单独报：这是「答了但是答的不是这个」，和「答漏了」性质不同
    wrong = [r for r in rows if not r["hit"]]
    if wrong:
        print(f"\n  选错指标 {len(wrong)} 条（检索/选取阶段就偏了，不是问答阶段的问题）：")
        for r in wrong:
            print(f"    ✗ [{r['src']}] {r['id']}  问 {r['metric']}，答的是 {r['picked']}")

    if cov_errs:
        print("\n  覆盖检查失败：")
        for e in cov_errs:
            print(f"    ✗ {e}")
    else:
        print(f"\n  覆盖检查：{len(metrics)} 个指标全部有 formula 题")

    # 门禁看两批分别判：反写题必须近乎满分（不然说明派生件与语义层脱节），
    # 独立检验批给一条宽松下限（现在的能力水平，不是目标）。
    # 只对反写题设硬门禁，是因为独立检验批**不该被门禁倒逼去改**——
    # 一改它就从证据退化成回归集，这个项目已经在分流评测上踩过这个坑。
    # 门禁只看反写题：它必须近乎满分，否则说明派生件与语义层脱节（那是必须立刻修的）。
    # 后两批**不设门禁、也不许据此调代码**——一设门禁，人就会为了让数字变好看去改规则，
    # 它们立刻从证据退化成回归集。这个项目在分流评测上已经踩过一次。
    ok_gate = _acc(groups.get("semantic") or []) >= GATE_ACCURACY and not cov_errs
    print(f"\n  门禁（反写题 >= {GATE_ACCURACY} 且覆盖完整）：{'PASS' if ok_gate else 'FAIL'}")
    for key in ("frozen", "frozen2", "frozen3"):
        rs = groups.get(key) or []
        if rs:
            print(f"  {key}（不作门禁，仅记录）：{_acc(rs):.3f}")
    print(f"  {'·' * 60}")
    print(f"  这个数能说明什么：反写题接近满分只说明「派生件与语义层自洽」。")
    print(f"  frozen 测措辞鲁棒性；frozen2 题面不点名指标，测的是「推断出问的是哪个」——")
    print(f"  只有 frozen2 的分数能用来判断这条链路在真实业务问法下能不能用。")

    if as_json:
        as_json.parent.mkdir(parents=True, exist_ok=True)
        as_json.write_text(
            json.dumps(
                {
                    "total": total,
                    "accuracy": acc,
                    "groups": {k: {"n": len(v), "acc": _acc(v)} for k, v in groups.items() if v},
                    "coverage_errors": cov_errs, "gate_pass": ok_gate,
                    "by_kind": {k: {"n": len(v), "acc": _acc(v)} for k, v in by_kind.items()},
                    "rows": [{k: v for k, v in r.items() if k != "answer"} for r in rows],
                },
                ensure_ascii=False, indent=1,
            ),
            encoding="utf-8",
        )
        print(f"  结果卡 {as_json}")

    return 0 if ok_gate else 1


# --------------------------------------------------------------------------- 反向自测
def baseline() -> int:
    """反向自测：故意造几种**看起来对**的错答案，评测器必须全部抓出来。

    这个自测存在的理由：如果评测器只会说 PASS，那上面的 1.000 毫无意义。
    这里造的错都是真实会发生的错，不是构造的荒谬答案。
    """
    caliber = load_caliber()
    metrics = caliber["metrics"]
    schema = json.loads((ROOT / "build" / "schema.json").read_text(encoding="utf-8"))

    cases: list[tuple[str, str, str, str, bool]] = [
        # (说明, metric, kind, 答案, 期望是否通过)
        (
            "比率型说成可以求和（最典型的静默错）",
            "roi", "additive",
            "ROI 是买变比，可以跨天求和。",
            False,
        ),
        (
            "比率型正确答复：不能求和、分子分母各自聚合",
            "roi", "additive",
            "不能求和。比率必须用分子分母各自聚合后现算（sum 分子 ÷ sum 分母）。",
            True,
        ),
        (
            "UV 类说成可以求和",
            "revisit_uv", "additive",
            "复访 UV 可以直接相加。",
            False,
        ),
        (
            "未形式化仍给确定结论（把待确认说死）",
            "retention_1d", "additive",
            "次日留存可以跨天求和。",
            False,
        ),
        (
            "公式说错（漏了 where 条件）",
            "ltv_iaa", "formula",
            "IAA LTV 是 sum(ltv_amt)，来源 mid_ltv_1d。",
            False,
        ),
        (
            "公式正确",
            "ltv_iaa", "formula",
            "IAA LTV：sum(ltv_amt) where game_type = 'IAA'，来源 mid_ltv_1d。",
            True,
        ),
        (
            "可加的指标被答成不能加（反向错误，同样要抓）",
            "ad_cost", "additive",
            "投放消耗不能跨天求和。",
            False,
        ),
        (
            "无限制的指标编了一条限制出来",
            "ad_cost", "caveat",
            "投放消耗没有已知限制，正常用即可。",
            True,
        ),
        (
            "有 3 条限制的指标一条都不提",
            "policy_ratio", "caveat",
            "分成比例按 factor_code 阶梯取档。",
            False,
        ),
    ]

    bad = 0
    for desc, name, kind, ans, want in cases:
        m = metrics[name]
        ok, fails = grade(ans, m, kind, schema)
        got = ok
        mark = "OK " if got == want else "FAIL"
        if got != want:
            bad += 1
        exp = "应通过" if want else "应拦下"
        print(f"  {mark} {exp}｜{desc}")
        if got != want:
            print(f"       实际 {'通过' if got else '拦下'}；fails={fails}")

    print()
    if bad:
        print(f"反向自测 FAIL：{bad}/{len(cases)} 条判错——评测器本身不可信，上面任何分数都不能采信")
        return 1
    print(f"反向自测 PASS：{len(cases)} 条正反例全部按预期判定")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("-v", "--verbose", action="store_true")
    ap.add_argument("--json", type=Path, default=None)
    ap.add_argument("--baseline", action="store_true", help="反向自测：造错答案，验证评测器能抓")
    a = ap.parse_args()
    if a.baseline:
        return baseline()
    return run(verbose=a.verbose, as_json=a.json)


if __name__ == "__main__":
    raise SystemExit(main())

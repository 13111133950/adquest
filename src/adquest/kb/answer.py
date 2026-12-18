"""知识库答案出口：受控生成 + 引用溯源 + 三道闸（项目二 · 阶段 3）。

## 这条链路与受控取数链路的区别（必须先分清，否则两边的闸会互相打架）

    受控取数：一句口语 → 召回语义层单元 → 生成 SQL → 静态校验 → 真执行 → 比对数字
    知识库：  一句口语 → 召回文档块 → 生成带引用的回答 → 校验引用 → 交付

取数侧的正确性由「跑出来的数」证明，知识库侧的正确性只能由**引用**证明。
所以这里的核心不是生成质量，而是**引用能不能核**：每一句结论必须挂着
一个能点回原文的 [n]，而 [n] 必须真的存在于本轮喂进去的块里。

## 三道闸，顺序不能换

    ① 权限闸（在检索侧）：越权块在排序前就被裁掉，不进上下文。
       放这里而不是生成后过滤——生成后过滤意味着模型已经读过越权内容，
       它可以「不经意地」把结论带出来，而引用里没有痕迹。
    ② 阈值闸：最高余弦 < THRESHOLD 就拒答。**拒答要先于生成**，
       不是先生成再判断「这答案靠不靠得住」——那等于让模型先编一段再说。
    ③ 引用闸：生成完成后逐句核 [n]。对不上真实 chunk 的编号一律不算引用，
       整段回答降级为「无引用」（宁可说没找到，不可给一个带假引用的答案）。

## 为什么阈值用余弦而不是排序分

RRF 分数只表达「两路排名都靠前」，不表达「真的相关」。实测拿 RRF 分定阈值会出现
「无答案题 0.0328 > 有答案题 0.0299」的必然重叠，而余弦是同一向量空间里的绝对量，
在本语料上 0.58 处有明确拐点（误拒 1/65、误答 0/10，见 docs/stage-kb-2.md）。

## 口径题为什么在这里被分流走

语料里一条公式都没有（`scripts/gen_caliber.py` 断言守着）。用户问「投放消耗怎么算」，
语料侧**永远找不到答案**，而余弦会给出一个不低的分数（实测 5 条口径题里 3 条过阈值）——
因为「投放消耗」这四个字在结算政策、日常看数 FAQ 里到处都是。
所以口径题必须由分流判据（`generation/router.py`）在检索之前就拦住，
交 `generation/caliber.py` 的 `answer()`。靠阈值拦不住，靠相似度更拦不住。
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path

from .arbitrate import arbitrate, format_arbitration
from .search import Hit, KBIndex

ROOT = Path(__file__).resolve().parents[3]

# 拒答阈值（余弦）。标定过程见 docs/stage-kb-2.md 第三节，**改前先重跑
# `uv run python eval/kb_recall.py`**，那里的表会给出改到各项的误拒/误答条数。
THRESHOLD = 0.58

# 用户不点名角色时的默认可见域。**不是「看全部」**：
# 默认给最宽的投放域，其余靠显式传 acl。
DEFAULT_ACL = frozenset({"投放"})

CITE_RE = re.compile(r"\[(\d{1,2})\]")

# 引号内最多容忍这么多字还不断句。超过就按句末断（见 split_sentences）。
# 100 字是「一句引文」的合理上界：本语料最长的一句约 90 字，
# 而模型引原文通常只抄 30–60 字。设太小会把引文切碎、引用编号散落，
# 设太大则退回「整段吞成一句」。
MAX_IN_QUOTE = 100


@dataclass
class Citation:
    n: int
    chunk_id: str
    doc_id: str
    title: str
    anchor: str
    source_path: str
    cos: float
    ok: bool                # 该编号是否真的存在于本轮上下文
    text: str = ""          # 被引用的块正文（供前端展开原文）


@dataclass
class Answer:
    exit: str                       # answer | refuse | clarify | caliber
    text: str
    citations: list[Citation] = field(default_factory=list)
    hits: list[Hit] = field(default_factory=list)
    reason: str = ""
    unsupported: list[int] = field(default_factory=list)   # 引用了不存在编号的 [n]
    uncited_sentences: list[str] = field(default_factory=list)
    # 阶段 4：确定性冲突裁决（版本/权威度/同级/过期）。空字典表示本轮无裁决事项。
    arbitration: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {
            "exit": self.exit,
            "text": self.text,
            "reason": self.reason,
            "citations": [c.__dict__ for c in self.citations],
            "unsupported": self.unsupported,
            "uncited_sentences": self.uncited_sentences,
            "arbitration": self.arbitration,
            "conflicts": list((self.arbitration or {}).get("groups") or []),
            "hits": [
                {"chunk_id": h.chunk_id, "anchor": h.chunk["anchor"],
                 "score": round(h.score, 6), "cos": round(h.cos, 4),
                 "rank": h.rank}
                for h in self.hits
            ],
        }


def _quote_balanced(para: str) -> bool:
    """这一段的引号是否成对。

    先做这个判断，再决定要不要在引号内断句。逐字符数深度的做法在
    「引号不成对」时会一路积累、整段被吞成一句——而模型输出被截断时
    未闭合引号是常态。先按段判断配对，配对才信任它。
    """
    pairs = (("「", "」"), ("『", "』"), ("（", "）"), ("“", "”"),
             ('"', '"'), ("(", ")"))
    for o, c in pairs:
        if o == c:
            if para.count(o) % 2:
                return False
        elif para.count(o) != para.count(c):
            return False
    return True


def _split_para(para: str) -> list[str]:
    """切一个段落。`。？！` 断句；引号**成对**时引号内不断，否则照断。"""
    out: list[str] = []
    buf: list[str] = []
    trust = _quote_balanced(para)
    depth = 0
    dq = False
    OPEN = "「『（(“"
    CLOSE = "」』）)”"
    n = len(para)
    i = 0
    while i < n:
        ch = para[i]
        buf.append(ch)
        i += 1
        if trust:
            if ch == '"':
                # ASCII 双引号既可能开也可能闭，按出现顺序交替。
                # **不能同时放进 OPEN 与 CLOSE**：`in OPEN` 会先命中，
                # `elif` 永远不执行，深度只增不减、整段被吸成一句。
                dq = not dq
                depth = max(0, depth + (1 if dq else -1))
            elif ch in OPEN:
                depth += 1
            elif ch in CLOSE:
                depth = max(0, depth - 1)
        if ch not in "。？！" or depth > 0:
            continue
        # 把紧跟的 [n] 吸进当前句（引用属于它前面那句话）
        while True:
            m = CITE_RE.match(para, i)
            if not m:
                break
            buf.append(m.group(0))
            i = m.end()
            k = i
            while k < n and para[k] in " \u3000":
                k += 1
            if k < n and para[k] == "[":
                i = k
                continue
            break
        s = "".join(buf).strip()
        if s:
            out.append(s)
        buf = []
    tail = "".join(buf).strip()
    if tail:
        out.append(tail)
    return out


def split_sentences(text: str) -> list[str]:
    """按句末标点切句。供引用闸逐句核 [n]。

    ## 三个必须同时成立的判据

    1. **`。？！` 一律断句**。中文里句号后接任何字符都是新句，没有歧义。
       曾经试过「句末后必须是空白/结尾才断」，结果模型输出
       「……出具[1]。原因是……[2]。」整段被切成一句，
       引用闸退化成「整段有没有引用」——逐句核的意义全没了（实测踩过）。

    2. **引用编号属于它前面那句**。所以断之前把紧跟句末的 `[n]` 序列
       吸进当前句。不吸的话 `[1]` 会单独成段，长度不足被当引导语放行，
       前一句反而变成「无引用」。

    3. **引号内的句号不断**，但只在**该段引号成对**时才信任这个判断。
       模型引原文时写「……不是 1 日。" [1]」，引文里的句号不是句末，
       在这儿断会把一句切成三段、引用只剩最后一段。
       而输出被截断时未闭合引号是常态（`他说「这不算例外。然后走了。`），
       此时若还相信深度，整段会被吞成一句。两种失效都实测踩过。

    为什么不数字数兜底：本语料单句最长约 90 字，设 100 会放过
    「三短句 + 未闭合引号」，设 60 又会把正常长引文切碎——一个字面阈值
    同时要满足两个相反的需求，必然在其中一头出错。按**结构**（配对与否）
    判才有确定答案。
    """
    out: list[str] = []
    for para in text.split("\n"):
        if para.strip():
            out.extend(_split_para(para))
    return out


class KBAnswerer:
    def __init__(self, index: KBIndex | None = None, threshold: float = THRESHOLD):
        self.index = index or KBIndex.load()
        self.threshold = threshold
        self._docs: dict[str, dict] | None = None

    def doc_registry(self) -> dict[str, dict]:
        """doc_id → 任一块（文档级元数据都在每块上重复下发）。给过期提醒查替代者用。"""
        if self._docs is None:
            reg: dict[str, dict] = {}
            for c in self.index.by_id.values():
                reg.setdefault(str(c.get("doc_id") or ""), c)
            self._docs = reg
        return self._docs

    # ------------------------------------------------------------------ 检索 + 闸 ①②
    def retrieve(self, query: str, acl: set[str] | frozenset[str] | None = None,
                 k: int = 5, mode: str = "hybrid") -> tuple[list[Hit], str]:
        """返回 (hits, 拒答原因)。原因非空就是该拒答，hits 留作诊断用。

        `acl=None` 与 `acl=set()` 不是一回事：
          None      → 用 DEFAULT_ACL（正常问答通路）
          set()     → **谁都不许看**，必拒答（给越权测试用）
        这个区别很重要：把「没传」当成「全部可见」是最常见的越权实现方式。
        """
        roles = DEFAULT_ACL if acl is None else frozenset(acl)
        if not roles:
            return [], "权限域为空：没有任何可见数据域"
        hits = self.index.search(query, k=k, mode=mode, acl=set(roles))
        if not hits:
            return [], f"在角色 {sorted(roles)} 可见范围内没有召回到任何块"

        # 校验命中的块确实带可见域。检索侧已裁剪，这里是**反向确认**：
        # 一旦以后有人改动 allowed() 的逻辑，这道检查会立刻报出来，
        # 而不会安静地把越权块交给生成。
        for h in hits:
            if not (set(h.chunk.get("acl") or []) & roles):
                return [], f"越权块 {h.chunk_id} 出现在结果里（acl={h.chunk.get('acl')}）"

        if hits[0].cos < self.threshold:
            return hits, (f"最高相似度 {hits[0].cos:.3f} < 阈值 {self.threshold}"
                          f"（{hits[0].chunk_id}），证据不足")
        return hits, ""

    # ------------------------------------------------------------------ 上下文
    def build_context(self, hits: list[Hit], max_chars: int = 6000) -> list[dict]:
        """命中的子块 + 其父块，编号从 1 起。

        编号给**子块**，不给父块：引用要能落到「哪一节」，落到整篇等于没落。
        父块正文一并给出供模型读全，但父块不占编号——否则模型会引 [2] 而
        [2] 是父块，前端一点就跳到整篇开头，等于把精度丢掉。

        **版本四件套必须随 ctx 下发**（version / effective_from / effective_to /
        supersedes）。2026-12-18 发现这里漏了：`render_prompt` 里的 `_ver_line()`
        注释写着「版本必须给，不给版本模型会把旧政策的结论当现行的写出来」，
        但它读的 `c["version"]` 在这个字典里根本不存在——版本行一直是空的，
        注释描述的正确行为从来没生效过。冲突题（`type: conflict`）会「静默选一版」
        不是模型不听话，是它压根看不到两块的生效区间不同。
        """
        ctx: list[dict] = []
        used = 0
        seen_parent: set[str] = set()
        for i, h in enumerate(hits, 1):
            p = self.index.parent_of(h.chunk_id)
            body = h.text
            if p and p["chunk_id"] not in seen_parent:
                seen_parent.add(p["chunk_id"])
                body = p["text"]
            if used + len(body) > max_chars and ctx:
                # 截断时不再塞新块，但**编号不乱**：已进上下文的块照样按序编号。
                # 这里直接 break，保证 [n] 与 ctx 下标严格一对一。
                break
            used += len(body)
            ch = h.chunk
            ctx.append({
                "n": i,
                "chunk_id": h.chunk_id,
                "parent_id": h.parent_id if hasattr(h, "parent_id") else ch.get("parent_id"),
                "doc_id": ch["doc_id"],
                "title": ch["title"],
                "anchor": ch["anchor"],
                "source_path": ch["source_path"],
                "text": body,
                "cos": h.cos,
                # 版本四件套：提示词拼「（来源 X · v2.0 自 2027-01-01）」用，
                # 也是冲突裁决的唯一依据。缺一个就会有一版看起来像长期有效。
                "version": ch.get("version") or "",
                "effective_from": ch.get("effective_from") or "",
                "effective_to": ch.get("effective_to") or "",
                "supersedes": list(ch.get("supersedes") or []),
            })
        return ctx

    # ------------------------------------------------------------------ 闸 ③
    def verify(self, text: str, ctx: list[dict]) -> tuple[list[Citation], list[int], list[str]]:
        """逐句核 [n]。

        三件事：
          1. `[n]` 的 n 必须落在 ctx 编号范围内 → 否则进 `unsupported`
          2. 每个**带结论的句子**至少要有一个合法 [n] → 否则进 `uncited`
          3. 只返回被真正引用到的块，按编号去重

        什么叫「带结论的句子」：长度 ≥ 8 字且不是在说「以下是」「见第 N 节」这类
        引导语。判据故意宽松——漏判（把该管的放过）比误判（把引导语也算成结论）
        危害小，因为引用闸的目标是抓「整段没出处」，不是逐字较真。
        """
        by_n = {c["n"]: c for c in ctx}
        used: dict[int, Citation] = {}
        unsupported: list[int] = []
        uncited: list[str] = []

        for sent in split_sentences(text):
            nums = [int(m.group(1)) for m in CITE_RE.finditer(sent)]
            valid = [n for n in nums if n in by_n]
            bad = [n for n in nums if n not in by_n]
            unsupported.extend(bad)

            for n in valid:
                if n in used:
                    continue
                c = by_n[n]
                used[n] = Citation(
                    n=n, chunk_id=c["chunk_id"], doc_id=c["doc_id"],
                    title=c["title"], anchor=c["anchor"],
                    source_path=c["source_path"], cos=c["cos"], ok=True,
                    text=c["text"][:400],
                )

            body = CITE_RE.sub("", sent).strip()
            if not valid and _needs_citation(body):
                uncited.append(sent)

        return [used[n] for n in sorted(used)], sorted(set(unsupported)), uncited

    # ------------------------------------------------------------------ 主流程
    def ask(
        self,
        question: str,
        acl: set[str] | frozenset[str] | None = None,
        k: int = 5,
        mode: str = "hybrid",
        llm=None,
        route: str | None = None,
        route_reason: str = "",
        today: str | None = None,
    ) -> Answer:
        """完整一条问答。

        `llm` 传一个 `callable(prompt) -> str`。传 None 时**不生成**，
        只返回检索与引用校验结果（`text=""`）——评测要能把「检索错」和
        「生成错」分开归因，混在一次调用里就分不清是召回没找到还是模型没答对。

        `route` 传分流结论（sql / caliber / clarify）。**非 answer 时不检索**：
        口径题去语料里找必然找不到答案（语料零公式），检索只会给它一个
        看起来合理的错块。分流判据属 `generation/router.py`，这里不重复判。
        """
        if route and route != "answer":
            return Answer(exit=route, text="", reason=route_reason or f"分流判为 {route}")

        hits, why = self.retrieve(question, acl=acl, k=k, mode=mode)
        if why:
            return Answer(exit="refuse", text=REFUSE_TEXT, reason=why, hits=hits)

        # 阶段 4：先做确定性裁决，再把结论写进提示词。**必须在生成之前**——
        # 生成后再检查只能发现「没说两版」，却改不了已经写出去的结论。
        arb = arbitrate(hits, today, docs=self.doc_registry())
        ctx = self.build_context(hits)
        if not ctx:
            return Answer(exit="refuse", text=REFUSE_TEXT,
                          reason="上下文为空（块长超过预算或无父块）", hits=hits,
                          arbitration=arb)

        if llm is None:
            # 只做检索 + 空引用校验，供评测使用
            return Answer(exit="answer", text="", hits=hits,
                          reason=f"仅检索（未生成）· {len(ctx)} 块", arbitration=arb)

        raw = (llm(render_prompt(ctx, question, arbitration=arb)) or "").strip()
        if not raw:
            return Answer(exit="refuse", text=REFUSE_TEXT,
                          reason="模型返回空（预算被推理吃光或调用失败）", hits=hits,
                          arbitration=arb)

        cites, unsupported, uncited = self.verify(raw, ctx)

        # 引用闸的处置：有假编号 → 整段降级。
        # 为什么整段降级而不是删掉那几句：一句假引用说明模型在**编**，
        # 剩下几句的可信度也就无从判断；留一半比全删更危险，
        # 因为业务方看到「大部分带引用」会以为这答案核过了。
        if unsupported:
            return Answer(
                exit="refuse",
                text="回答里出现了无法核对的引用编号，已拒绝提供。\n" + REFUSE_TEXT,
                reason=f"引用闸拦下：编号 {unsupported} 不在本轮上下文内",
                hits=hits, citations=cites, unsupported=unsupported, arbitration=arb,
            )

        return Answer(exit="answer", text=raw, hits=hits, citations=cites,
                      uncited_sentences=uncited,
                      reason="" if not uncited else f"{len(uncited)} 句无引用",
                      arbitration=arb)


def _needs_citation(sentence: str) -> bool:
    """这句是否该有引用。

    不该有的（放行）：
      · 太短（<8 字）：多半是「如下：」「注意：」这类引导语
      · 纯拒答话术：本层没有的说明不该被要求挂引用
      · 纯列点符号
    该有的（拦下）：其余一切陈述句。
    """
    s = sentence.strip(" ·-*—:：　")
    if len(s) < 8:
        return False
    if any(w in s for w in ("本层没有", "没有找到", "无法回答", "资料中没有",
                            "以下", "如下", "说明：", "注意：", "另外", "综上")):
        return False
    return True


def load_prompt(name: str = "kb_answer") -> str:
    """读提示词模板。放文件而不是拼在代码里：提示词要反复改，
    改代码文件会让 diff 里挤满文字改动，也容易被误当成逻辑变更。"""
    p = ROOT / "config" / "prompts" / f"{name}.md"
    if not p.exists():
        raise SystemExit(f"缺提示词 {p.relative_to(ROOT).as_posix()}")
    return p.read_text(encoding="utf-8")


def _ver_line(c: dict) -> str:
    """从块 metadata 拼版本行。缺字段就不写，不猜。

    `supersedes` 也要写进去：只写「v2.0 自 2027-01-01」时，模型不知道它替代了谁，
    遇到同时召回两版的情形无法判断这两块是「同一件事的两个版本」还是
    「两件不同的事」，于是各写一句、看起来像在罗列两个并列规定。
    写成「替代 policy-attribution-001」后，「这两个答案是同一件事的先后版」
    才是模型能读到的事实，而不是要它自己推断的结论。
    """
    bits = []
    for k, label in (("version", ""), ("effective_from", "自 "), ("effective_to", "至 ")):
        v = c.get(k)
        if v:
            bits.append(f"{label}{v}")
    sup = c.get("supersedes") or []
    if sup:
        bits.append(f"替代 {', '.join(sup)}")
    return (" · " + " ".join(bits)) if bits else ""


def render_prompt(ctx: list[dict], question: str, name: str = "kb_answer",
                  arbitration: dict | None = None) -> str:
    """把上下文填进模板。

    每块前面带 `[n]`、标题路径与版本/生效时间。版本必须给——业务方看到
    「v2.1 自 2026-09-01 起」才知道这条规则对他那笔业务适不适用；
    不给版本，模型会把旧政策的结论当现行的写出来，而引用看起来完全正常。
    """
    parts = []
    for c in ctx:
        sec = c["anchor"].split(" > ", 1)[-1]
        parts.append(
            f"[{c['n']}] {c['title']} · {sec}\n"
            f"（来源 {c['source_path']}{_ver_line(c)}）\n{c['text']}"
        )
    body = "\n\n---\n\n".join(parts)
    tpl = load_prompt(name)
    arb_text = format_arbitration(arbitration) or "（本轮无版本/冲突/时效裁决提示）"
    return (tpl.replace("{context}", body).replace("{question}", question)
               .replace("{arbitration}", arb_text))


REFUSE_TEXT = (
    "这个问题在本层知识库里没有找到依据。\n"
    "本层收录的是投放结算、归因、预算、素材合规、数据访问分级、大促特殊期、"
    "数据留存与外部数据引入这几类政策、流程与常见问题，不含业务数据本身。\n"
    "如果你要的是具体数字（消耗、成本、转化等），那属于取数问题；"
    "如果你要的是指标的定义或算法，那属于口径问题。"
)


def uncited_report(text: str, ctx: list[dict]) -> list[int]:
    """给调用方一个「这答案有多少句没出处」的快速判据。返回空表示全都有引用。"""
    by_n = {c["n"] for c in ctx}
    bad: list[int] = []
    for i, sent in enumerate(split_sentences(text), 1):
        nums = [int(m.group(1)) for m in CITE_RE.finditer(sent)]
        if not any(n in by_n for n in nums) and _needs_citation(CITE_RE.sub("", sent)):
            bad.append(i)
    return bad

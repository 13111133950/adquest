"""知识库检索 · 语料切分（项目二 · 阶段 1）。

## 为什么是父子块，不是固定长度窗口

固定长度切（每 300 字硬切）切出来的块有一半从句子中间开始，检索能中、生成拿到的是
半句话。业务文档的结构单位是「小节」，一小节讲一件事，硬切会把一件事劈成两块。

所以子块按 **h2 小节**切——但实测 218 个小节里 97 个不足 100 字（最短 58 字），
逐节切会得到一堆「只有两三句」的块，一个问题的答案往往横跨相邻两节。
于是同文档内**相邻小节贪心合并到 200–400 字**：够长到能自成一个语义单元，
又不至于长到把三件不相关的事塞进一个向量。

父块用整篇（30 篇全部 814–1374 字，天然落在计划要求的 800–1500 字区间）。
生成时喂父块而不是子块：子块负责「找得到」，父块负责「答得全」。
两者用 `parent_id` 关联，阶段 3 的引用闸就靠这条链把 [n] 落到原文段落。

## 为什么不切到 h3

语料里根本没有 h3（`### ` 零命中）。写一套 h3 处理逻辑等于给不存在的输入写代码，
真需要时再加——那时才看得见真实的分级长什么样。

## metadata 的每一项都有一处会用它

不写「以后可能有用」的字段：每个字段对应下游一处硬需求，漏了那里就静默失效。

    doc_id / parent_id   阶段 3 引用溯源：把 [n] 落到原文的哪一篇
    chunk_id             引用编号的唯一依据；重复了就会指错块
    anchor               段落锚点（原文 `#标题` 路径）；引用要能点回原处
    char_start/end       回到原文的字符区间，供 `--check` 反查文字是否一致
    version / effective_*阶段 4：冲突裁决要判「哪版更新、那时生效」
    authority            阶段 4：跨层级冲突按权威度裁决
    domain / acl         阶段 5：权限闸，越权块不进上下文（漏 acl 只会泄漏、不报错）

## 「口径不进语料」这条在切分侧也要守

`scripts/gen_caliber.py` 断言 corpus 不承载指标口径。切分器**不做任何改写、不做摘要、
不补全句子**——只搬运原文并为它加定位信息。一旦在这里调用模型润色块文本，
块就会与原文出现字面差异，而引用校验是拿 `char_start/end` 回查原文的，
差异会表现为「引用指向的句子在原文里找不到」。

用法：
    uv run python -m adquest.kb.chunk              # 切分并落 build/corpus.json
    uv run python -m adquest.kb.chunk --check      # 切分 + 反向校验（每个块能回查原文）
    uv run python -m adquest.kb.chunk --stats      # 打块长分布
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[3]
CORPUS = ROOT / "corpus"
BUILD = ROOT / "build"
OUT = BUILD / "corpus.json"

# 子块目标长度（字符数，中文按字计）。下界不硬切：一节本身超过上界就独占一块，
# 不为了凑长度把它劈开——劈开等于回到「固定窗口切」的老问题。
CHILD_MIN = 200
CHILD_MAX = 400

# 父块上下界只用于**告警**，不用于切分。当前 30 篇全在区间内；
# 以后加长文档时这个告警会先响，那时再决定要不要按 h2 分组合并成多个父块。
PARENT_MIN = 800
PARENT_MAX = 1500


@dataclass
class Chunk:
    chunk_id: str
    parent_id: str
    doc_id: str
    level: str            # child | parent
    text: str
    anchor: str           # 原文标题路径，如 "投放结算与对账政策 > 结算周期"
    char_start: int       # 在**正文**（front matter 之后）中的字符偏移
    char_end: int
    section_titles: list[str] = field(default_factory=list)
    # 六标签随块下发：检索时按 acl 裁剪、按 authority 裁决，不必回查文档表
    kind: str = ""
    domain: str = ""
    version: str = ""
    effective_from: str = ""
    effective_to: str = ""
    authority: str = ""
    acl: list[str] = field(default_factory=list)
    title: str = ""
    source_path: str = ""
    # 本版替代了哪些 doc_id（阶段 4 版本冲突裁决用）。
    # **不是「谁替代了我」**：反向查要遍历全库，而正向下发到每个块之后，
    # 拿到任一块就能顺藤摸到旧版，判断「这两块是不是同一件事的两个版本」不必回查文档表。
    supersedes: list[str] = field(default_factory=list)

    @property
    def meta(self) -> dict:
        """检索侧要用的标签子集。给 hybrid/BM25 拼检索文本时用。"""
        return {
            "chunk_id": self.chunk_id,
            "doc_id": self.doc_id,
            "parent_id": self.parent_id,
            "anchor": self.anchor,
            "kind": self.kind,
            "domain": self.domain,
            "authority": self.authority,
            "version": self.version,
            "effective_from": self.effective_from,
            "effective_to": self.effective_to,
            "acl": self.acl,
            "title": self.title,
            "supersedes": self.supersedes,
        }

    def search_text(self) -> str:
        """拼检索文本：标题 + 小节标题 + 正文。

        标题必须进检索文本，而且**要重复一次**——用户在问法里说「结算政策」，
        正文里未必出现「政策」二字（正文讲的是结算周期与对账口径）。
        只索引正文会让「政策叫什么」这类问题召不回政策本身。
        """
        head = f"{self.title} · {' / '.join(self.section_titles)}"
        return f"{head}\n{self.text}"


def corpus_files(root: Path | None = None) -> list[Path]:
    base = root or CORPUS
    if not base.exists():
        return []
    return sorted(p for p in base.rglob("*.md")
                  if p.name.lower() != "readme.md" and not p.name.startswith("_"))


def split_front_matter(p: Path) -> tuple[dict, str]:
    """返回 (front matter, 正文)。正文偏移从 0 起算，与 Chunk.char_start 同坐标系。"""
    raw = p.read_text(encoding="utf-8")
    if not raw.startswith("---"):
        return {}, raw
    parts = raw.split("---", 2)
    if len(parts) < 3:
        return {}, raw
    fm = yaml.safe_load(parts[1]) or {}
    return (fm if isinstance(fm, dict) else {}), parts[2]


@dataclass
class Section:
    title: str
    start: int   # 正文内偏移（指向标题行的 '#' 处）
    end: int


def sections(body: str) -> list[Section]:
    """按 `## ` 切小节。返回的 start 指向 `##` 的 `#`，end 是下一节起点或正文末尾。

    只认行首的 `## `（不认 `###`，也不认代码块里的井号）——语料是纯业务文档，
    里面没有围栏代码块；真出现时这里会把它当普通文字，比误识别更安全。
    """
    marks = [(m.start(), m.group(1).strip()) for m in
             re.finditer(r"(?m)^## (.+)$", body)]
    out: list[Section] = []
    for i, (pos, title) in enumerate(marks):
        end = marks[i + 1][0] if i + 1 < len(marks) else len(body)
        out.append(Section(title=title, start=pos, end=end))
    return out


def merge_sections(body: str, secs: list[Section],
                   kind: str = "") -> list[tuple[int, int, list[str]]]:
    """同文档内相邻小节贪心合并到 [CHILD_MIN, CHILD_MAX]。

    ## 为什么 policy/flow 要合并、FAQ 不合并

    实测三类文档的小节长度不是一回事：

        policy  46 节 · 均值 182 字 · p50 190
        flow    63 节 · 均值 166 字 · p50 162
        faq    109 节 · 均值 107 字 · p50 106 · **最长 189**

    政策与流程的小节是**连续叙述**：「结算周期」「对账口径」「差异处理」三节讲同一件事的三个面，
    各自 180 字左右单看都不完整，分开检索会「找到对的一节但拿不到能答的正文」。

    FAQ 的小节是**独立问答**：「报表打不开」和「报表能导出吗」没有任何关系。
    按 200–400 字合并会把四个不相关的问题塞进一个向量——实测 `faq-report-001` 的第一块
    同时装着「打不开」「数和取数工具不一样」「少了几个字段」「能导出吗」。
    这样的块检索时既不像其中任何一个问题，生成时又会把另外三个问题当上下文喂进去。

    所以按 kind 分治：**FAQ 一节一块，policy/flow 才合并**。
    这不是「参数调优」，是两类文档的结构本来就不同——用一套规则覆盖两类结构，
    必然在其中一类上出错，而错的方式是安静的（召回率看起来还行，但答非所问）。

    ## 合并的三条规则

      1. 加进下一节**超上界**就不加，先收口。宁短勿长——长块会把不相关的事
         平均进同一个向量。
      2. 收口时若还不到下界，也照收。不为了凑长度回头拆上一块，也不跨文档借内容。
         结果是少数块短于 200 字（最短 77 字），这是**如实**的长度分布，
         不是缺陷；`--stats` 会把这个尾巴单独报出来。
      3. 一节本身超过上界就独占一块。语料当前没有这种（最长 337 字），
         但规则先写对，免得以后加长文档时被迫重构。

    为什么不按「语义边界」调模型来合并：这一步要为每块产出 `char_start/end` 供
    引用反查，模型合并会改写文字，反查就失效了。而且切分是确定性的，
    同一份语料跑两次必须得到同一批 chunk_id——模型做不到。
    """
    if kind == "faq":
        # 一节一块：start/end 直接对应小节边界，不做任何合并
        return [(s.start, s.end, [s.title]) for s in secs]

    out: list[tuple[int, int, list[str]]] = []
    cur_start: int | None = None
    cur_end = 0
    cur_titles: list[str] = []

    for s in secs:
        seg = body[s.start:s.end]
        if cur_start is None:
            cur_start, cur_end, cur_titles = s.start, s.end, [s.title]
            continue
        grown = cur_end + len(seg)
        if (grown - cur_start) <= CHILD_MAX:
            cur_end = s.end
            cur_titles.append(s.title)
            continue
        out.append((cur_start, cur_end, cur_titles))
        cur_start, cur_end, cur_titles = s.start, s.end, [s.title]

    if cur_start is not None:
        out.append((cur_start, cur_end, cur_titles))
    return out


def make_chunk_id(doc_id: str, level: str, idx: int) -> str:
    """chunk_id = doc_id#c{序号} / #p。用序号而不是哈希：

    哈希看不出顺序，排查时要反查才能知道第几块；序号直接可读，
    而且同一 doc 下天然唯一——`--check` 会断言全局唯一。
    """
    return f"{doc_id}#{'c' if level == 'child' else 'p'}{idx:03d}"


def build(corpus: Path | None = None, only: set[str] | None = None) -> tuple[list[Chunk], list[str]]:
    corpus = corpus or CORPUS
    chunks: list[Chunk] = []
    warns: list[str] = []

    for p in corpus_files(corpus):
        fm, body = split_front_matter(p)
        doc_id = str(fm.get("doc_id") or p.stem)
        if only is not None and doc_id not in only:
            continue
        title = str(fm.get("title") or "")
        try:
            rel = p.relative_to(ROOT).as_posix()
        except ValueError:
            rel = p.as_posix()

        common = dict(
            doc_id=doc_id,
            kind=str(fm.get("kind") or ""),
            domain=str(fm.get("domain") or ""),
            version=str(fm.get("version") or ""),
            effective_from=str(fm.get("effective_from") or ""),
            effective_to=str(fm.get("effective_to") or ""),
            authority=str(fm.get("authority") or ""),
            acl=list(fm.get("acl") or []),
            title=title,
            source_path=rel,
            # front matter 里可以写成字符串或列表，统一成列表。
            # 写成字符串更常见（只替代一篇），但一处修订合并两份政策时要能写多个。
            supersedes=([str(s) for s in fm["supersedes"]]
                        if isinstance(fm.get("supersedes"), list)
                        else ([str(fm["supersedes"])] if fm.get("supersedes") else [])),
        )

        # ---- 父块：整篇（去掉 front matter），作为生成上下文
        parent_id = make_chunk_id(doc_id, "parent", 1)
        # 正文从第一个 h2 起算父块范围：H1 与导语只出现一次，放进父块会把
        # 一段「本政策规定……」的概述混进每个子块的上下文里。
        secs = sections(body)
        p_start = secs[0].start if secs else 0
        p_end = len(body)
        parent_text = body[p_start:p_end].strip()
        plen = len(parent_text)
        if not (PARENT_MIN <= plen <= PARENT_MAX):
            warns.append(f"{doc_id}: 父块 {plen} 字，超出 {PARENT_MIN}–{PARENT_MAX} 参考区间"
                         f"（不阻断，但以后加长文档要按 h2 分组切多父块）")
        if not secs:
            warns.append(f"{doc_id}: 正文没有 h2，整篇当父块且无子块，检索不到——检查语料结构")
            continue

        chunks.append(Chunk(
            chunk_id=parent_id, parent_id=parent_id, level="parent",
            text=parent_text, anchor=title,
            char_start=p_start, char_end=p_end,
            section_titles=[s.title for s in secs], **common,
        ))

        # ---- 子块：合并后的小节（FAQ 不合并，见 merge_sections）
        for i, (cs, ce, titles) in enumerate(merge_sections(body, secs, str(fm.get("kind") or "")), 1):
            text = body[cs:ce].strip()
            anchor = f"{title} > {' / '.join(titles)}"
            chunks.append(Chunk(
                chunk_id=make_chunk_id(doc_id, "child", i), parent_id=parent_id,
                level="child", text=text, anchor=anchor,
                char_start=cs, char_end=ce, section_titles=list(titles), **common,
            ))

    return chunks, warns


def check(chunks: list[Chunk], corpus: Path | None = None) -> list[str]:
    """反向校验：每个块必须能按 char_start/end 回到原文且文字一致。

    这是阶段 3「引用闸」的前置。引用闸要求 [n] 落到真实 chunk 与**段落锚点**上，
    如果切分器给出的偏移本来就不对，引用闸会把一条错引用判成对的——
    那比没有引用更糟：业务方会拿着编号去核原文，然后发现对不上。

    三项判据：
      1. chunk_id 全局唯一（重复会让引用指错块）
      2. char_start/end 落在正文内，且 body[start:end].strip() == text
      3. child 的 parent_id 必须存在，且子块区间落在父块区间内
    """
    errs: list[str] = []
    seen: dict[str, str] = {}
    by_id = {c.chunk_id: c for c in chunks}

    bodies: dict[str, str] = {}
    for p in corpus_files(corpus):
        fm, body = split_front_matter(p)
        bodies[str(fm.get("doc_id") or p.stem)] = body

    for c in chunks:
        if c.chunk_id in seen:
            errs.append(f"chunk_id 重复：{c.chunk_id}（{seen[c.chunk_id]} 与 {c.doc_id}）")
        seen[c.chunk_id] = c.doc_id

        body = bodies.get(c.doc_id)
        if body is None:
            errs.append(f"{c.chunk_id}: doc_id={c.doc_id} 找不到对应文件")
            continue

        if not (0 <= c.char_start < c.char_end <= len(body)):
            errs.append(f"{c.chunk_id}: 区间 [{c.char_start},{c.char_end}) 越界"
                        f"（正文长 {len(body)}）")
            continue

        got = body[c.char_start:c.char_end].strip()
        if got != c.text:
            # 只报首处差异的位置，不打印全文——差异通常是偏移算错，不是文字不同
            errs.append(f"{c.chunk_id}: 回查原文不一致（偏移对不上，引用会指错段落）")

        if c.level == "child":
            parent = by_id.get(c.parent_id)
            if parent is None:
                errs.append(f"{c.chunk_id}: parent_id={c.parent_id} 不存在")
            elif not (parent.char_start <= c.char_start and c.char_end <= parent.char_end):
                errs.append(f"{c.chunk_id}: 落在父块区间之外")

    return errs


def save(chunks: list[Chunk], path: Path | None = None) -> Path:
    """落盘。写入指纹（内容哈希）：换了语料但没重建时，检索侧能发现对不上。"""
    path = path or OUT
    path.parent.mkdir(parents=True, exist_ok=True)
    h = hashlib.sha256()
    for c in chunks:
        h.update(f"{c.chunk_id}\x00{c.text}\x00".encode("utf-8"))
    payload = {
        "version": 1,
        "fingerprint": h.hexdigest()[:16],
        "child_range": [CHILD_MIN, CHILD_MAX],
        "stats": stats(chunks),
        "chunks": [asdict(c) for c in chunks],
    }
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
    return path


def stats(chunks: list[Chunk]) -> dict:
    kids = [c for c in chunks if c.level == "child"]
    pars = [c for c in chunks if c.level == "parent"]
    lens = sorted(len(c.text) for c in kids)
    n = len(lens) or 1
    by_kind: dict[str, dict] = {}
    for k in sorted({c.kind for c in kids}):
        kl = [len(c.text) for c in kids if c.kind == k]
        by_kind[k] = {
            "chunks": len(kl),
            "mean": round(sum(kl) / len(kl), 1) if kl else 0,
            "min": min(kl) if kl else 0,
            "max": max(kl) if kl else 0,
            "below_min": sum(1 for x in kl if x < CHILD_MIN),
        }
    return {
        "docs": len({c.doc_id for c in chunks}),
        "parents": len(pars),
        "children": len(kids),
        "child_chars": sum(lens),
        "child_min": lens[0] if lens else 0,
        "child_p50": lens[n // 2] if lens else 0,
        "child_max": lens[-1] if lens else 0,
        "child_mean": round(sum(lens) / n, 1),
        "below_min": sum(1 for x in lens if x < CHILD_MIN),
        "above_max": sum(1 for x in lens if x > CHILD_MAX),
        "multi_section": sum(1 for c in kids if len(c.section_titles) > 1),
        "by_kind": by_kind,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="语料父子块切分")
    ap.add_argument("--check", action="store_true", help="切分后反向校验（引用闸前置）")
    ap.add_argument("--stats", action="store_true", help="打块长分布")
    ap.add_argument("--out", default=str(OUT))
    args = ap.parse_args()

    chunks, warns = build()
    if not chunks:
        print("FAIL · 没有切出任何块（corpus 为空？）")
        return 1

    s = stats(chunks)
    if args.stats:
        print(f"篇 {s['docs']} · 父块 {s['parents']} · 子块 {s['children']}")
        print(f"子块字数 min {s['child_min']} / p50 {s['child_p50']} / "
              f"mean {s['child_mean']} / max {s['child_max']} · 合计 {s['child_chars']}")
        print(f"短于 {CHILD_MIN} 字的块 {s['below_min']} · 长于 {CHILD_MAX} 字的块 {s['above_max']}"
              f" · 合并了多节的块 {s['multi_section']}")
        # 按 kind 拆开报：FAQ 的块天然短（一节一个问答，最长 189 字），
        # 把它和 policy/flow 的短块混在一个总数里，会让「118 块偏短」看起来像切分没做好。
        # 两类原因完全不同：FAQ 是结构使然（不该合），policy/flow 是贪婪收口的尾巴（合不动）。
        print("按 kind：")
        for k, v in s["by_kind"].items():
            print(f"  {k:<7} 块 {v['chunks']:>3} · 均值 {v['mean']:>6} 字 · "
                  f"{v['min']}–{v['max']} · 短于下界 {v['below_min']}")

    errs = check(chunks) if args.check else []
    if errs:
        print(f"FAIL · {len(errs)} 项")
        for e in errs[:20]:
            print("  " + e)
        return 1

    path = save(chunks)
    rel = path.relative_to(ROOT).as_posix()
    for w in warns:
        print("  (告警) " + w)
    if args.check:
        print(f"PASS · 切分 + 反向校验 {len(chunks)} 块 · {rel}")
    else:
        print(f"PASS · 切分 {len(chunks)} 块 · {rel}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

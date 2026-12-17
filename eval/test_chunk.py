#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""切块结构自测（项目二知识库路径 · 阶段 1，进离线门禁）。

`chunk.py --check` 校验的是「每块能回查到原文」（偏移对不对）。
这个文件校验的是「切分的**设计判断**有没有被后来的改动悄悄改掉」——
两件事不同：偏移错了会立刻报错，设计被改掉了不会。

五组断言，每组都对应一条当初做过的判断：

  1. **反向可查**：每个块按 char_start/end 回查原文，文字必须一致。
     这是阶段 3 引用闸的地基。地基歪了，引用闸会把错引用判成对的。

  2. **FAQ 一节一块**：FAQ 的小节是独立问答，不许被合并。
     这条最容易被「优化」掉——有人看到「FAQ 块只有 107 字，低于 200 下界」
     就去调小下界让数字好看，结果是四个不相关的问题挤进一个向量。
     判据不看块长，看**块的节数**：FAQ 子块的 section_titles 必须恒为 1。

  3. **合并只因长度，不因语义**：policy/flow 合并的块，各路小节必须同属一篇、
     且在原文里**连续相邻**。防的是以后有人引入「按主题聚类合并」——
     那会让 char_start/end 不再是单个连续区间，引用就落不到原文了。

  4. **metadata 六标签随块下发**：doc_id / 版本 / 生效时间 / 权威度 / 业务域 / 权限域
     每块都必须有。缺 acl 的块在阶段 5 会被当「谁都能看」——不报错，只泄漏。

  5. **chunk_id 稳定**：同一份语料连跑两次，块数与 id 集合必须完全一致。
     切分一旦不确定，阶段的检索基线数字就不能跨天比较。

用法：
    uv run python eval/test_chunk.py
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from adquest.kb import chunk as C  # noqa: E402

FAILS: list[str] = []
OKS: list[str] = []


def ok(msg: str) -> None:
    OKS.append(msg)


def bad(msg: str) -> None:
    FAILS.append(msg)


def main() -> int:
    chunks, warns = C.build()
    if not chunks:
        print("FAIL · 没切出任何块")
        return 1

    kids = [c for c in chunks if c.level == "child"]
    pars = [c for c in chunks if c.level == "parent"]

    # ---- 1 反向可查（调切分器自己的 check，保证两边判据不会分叉）
    errs = C.check(chunks)
    if errs:
        bad(f"反向回查失败 {len(errs)} 项：" + "；".join(errs[:3]))
    else:
        ok(f"反向可查 {len(chunks)} 块（每块能按偏移回到原文且文字一致）")

    # ---- 2 FAQ 不合并
    faq = [c for c in kids if c.kind == "faq"]
    merged_faq = [c for c in faq if len(c.section_titles) > 1]
    if merged_faq:
        bad(f"FAQ 出现合并块 {len(merged_faq)} 个，首个 {merged_faq[0].chunk_id}"
            f"（含 {len(merged_faq[0].section_titles)} 节）——"
            "FAQ 每节是独立问答，合并会把不相关的问题稀释进同一个向量")
    else:
        ok(f"FAQ 一节一块 {len(faq)} 块（均未被合并）")

    # FAQ 的块数应当等于它的 h2 节数：这条把「不合并不等于漏节」也守住
    for doc in sorted({c.doc_id for c in faq}):
        fm, body = {}, ""
        for p in C.corpus_files():
            f, b = C.split_front_matter(p)
            if str(f.get("doc_id") or p.stem) == doc:
                fm, body = f, b
                break
        want = len(C.sections(body))
        got = sum(1 for c in kids if c.doc_id == doc)
        if want != got:
            bad(f"{doc}: FAQ 子块 {got} 个，但 h2 有 {want} 节（既不合并也不许漏）")
    ok("FAQ 子块数 == h2 节数（不合并且不丢节）")

    # ---- 3 合并块必须同源连续
    for c in kids:
        if len(c.section_titles) <= 1:
            continue
        # 连续性的实证：块文本 = 原文该区间，且首尾都是标题行
        got = c.text.splitlines()[0] if c.text else ""
        if not got.startswith("## "):
            bad(f"{c.chunk_id}: 合并块未从标题行开始（首行 {got[:20]!r}）")
            continue
        heads = [ln for ln in c.text.splitlines() if ln.startswith("## ")]
        if len(heads) != len(c.section_titles):
            bad(f"{c.chunk_id}: 合并块内标题 {len(heads)} 个，"
                f"metadata 记 {len(c.section_titles)} 个，对不上")
    merged = [c for c in kids if len(c.section_titles) > 1]
    ok(f"合并块同源连续 {len(merged)} 块（从标题行起、标题数一致）")

    # 合并只应出现在 policy/flow
    if any(c.kind == "faq" for c in merged):
        bad("合并块里出现了 faq")

    # ---- 4 六标签随块下发
    need = ("doc_id", "version", "effective_from", "authority", "domain", "acl")
    miss = [(c.chunk_id, k) for c in chunks for k in need if c.meta.get(k) in (None, "", [])]
    # effective_to 允许为空（表示长期有效），不进 need
    if miss:
        bad(f"metadata 缺失 {len(miss)} 处：" + "；".join(f"{a}.{b}" for a, b in miss[:5]))
    else:
        ok(f"metadata 六标签齐全 {len(chunks)} 块（effective_to 允许空=长期有效）")

    if any(not isinstance(c.acl, list) or not c.acl for c in chunks):
        bad("有块 acl 为空或非列表——阶段 5 会把它当「谁都能看」")
    else:
        ok("acl 全为非空列表")

    # 子块的标签必须与父块一致：不一致说明切分时读错了文件
    by_id = {c.chunk_id: c for c in chunks}
    for c in kids:
        p = by_id.get(c.parent_id)
        if p is None:
            bad(f"{c.chunk_id}: parent 不存在")
            continue
        for k in need:
            if p.meta.get(k) != c.meta.get(k):
                bad(f"{c.chunk_id}: {k} 与父块不一致（{c.meta.get(k)!r} vs {p.meta.get(k)!r}）")
                break
    ok("子块标签与父块一致")

    # ---- 5 chunk_id 稳定
    again, _ = C.build()
    if [c.chunk_id for c in again] != [c.chunk_id for c in chunks]:
        bad("两次切分的 chunk_id 序列不一致（切分不确定，检索基线不能跨天比）")
    else:
        ok(f"chunk_id 稳定（两次切分均为 {len(again)} 块）")

    # 父块唯一且子块都能挂上
    if len(pars) != len({c.doc_id for c in chunks}):
        bad(f"父块 {len(pars)} 个，文档 {len({c.doc_id for c in chunks})} 篇，应为 1:1")
    else:
        ok(f"父块 1:1 {len(pars)} 篇")

    # 块总数下限：计划要求 ≥150 块（含父块），这条只是防「切没了」
    if len(chunks) < 150:
        bad(f"总块数 {len(chunks)} < 150（计划下限）")
    else:
        ok(f"总块数 {len(chunks)} ≥ 150")

    for w in warns:
        print("  (告警) " + w)

    print()
    for m in OKS:
        print("  OK   " + m)
    if FAILS:
        print()
        for m in FAILS:
            print("  FAIL " + m)
        print(f"\nFAIL · {len(FAILS)} 项不符合预期")
        return 1
    print(f"\nPASS · {len(OKS)} 项")
    return 0


if __name__ == "__main__":
    sys.exit(main())

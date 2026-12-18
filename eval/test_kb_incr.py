#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""阶段 6 增量索引 / 回滚自测（确定性，不调外部向量服务，进离线门禁）。

守四件事：
  1. 全量构建写 version/fingerprint/doc_hashes/历史快照 + changelog。
  2. 只改 1 篇语料 → `rebuilt_docs` 恰为该篇、`added/modified/removed` 准确；
     向量缓存只嵌入新增/变更块（用计数 embed_fn 证明，不靠日志自述）。
  3. 增量产物与同语料全量重建**逐块一致**（不是抽样，是完全相等）。
  4. `rollback` 能恢复上一版快照（指纹/块完全回到上一版），且 changelog 留痕。
另验向量缓存按模型/维度分文件与二次加载零嵌入。
"""

from __future__ import annotations

import json
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))

import build_kb as BK  # noqa: E402
from adquest.kb.search import KBIndex  # noqa: E402
from adquest.kb.vectors import ChunkVectorStore  # noqa: E402

OKS: list[str] = []
FAILS: list[str] = []


def ok(m: str) -> None:
    OKS.append(m)


def bad(m: str) -> None:
    FAILS.append(m)


class FakeEmbed:
    def __init__(self) -> None:
        self.calls = 0
        self.texts = 0

    def __call__(self, texts):
        self.calls += 1
        self.texts += len(texts)
        out = []
        for t in texts:
            v = sum(ord(ch) for ch in t[:80]) % 97
            out.append([float(len(t)), float(v), 1.0])
        return out


def main() -> int:
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        corpus = tmp / "corpus"
        shutil.copytree(ROOT / "corpus", corpus)
        build_dir = tmp / "build"

        # ---------------------------------------------------------- 1 全量
        fe1 = FakeEmbed()
        r1 = BK.build_incremental(corpus, build_dir, full=True, embed_fn=fe1, quiet=True)
        payload1 = json.loads((build_dir / "corpus.json").read_text(encoding="utf-8"))
        n_docs = len(payload1["doc_hashes"])
        if n_docs == 31 and r1["index_version"] == 1 and len(payload1["chunks"]) > 150:
            ok(f"全量构建：{n_docs} 篇 / {len(payload1['chunks'])} 块 / index_version=1")
        else:
            bad(f"全量构建异常：docs={n_docs} ver={r1['index_version']} chunks={len(payload1['chunks'])}")
        if set(payload1["doc_hashes"]) == {c["doc_id"] for c in payload1["chunks"] if c["level"] == "parent"}:
            ok("doc_hashes 覆盖全部 31 篇（与父块一一对应）")
        else:
            bad("doc_hashes 与文档不符")
        hist = build_dir / "kb_history" / "corpus_v1.json"
        if hist.exists() and json.loads(hist.read_text(encoding="utf-8"))["fingerprint"] == r1["fingerprint"]:
            ok("首次构建写入历史快照 corpus_v1.json")
        else:
            bad("缺 corpus_v1.json 或指纹不符")
        fp_real = json.loads((ROOT / "build" / "corpus.json").read_text(encoding="utf-8")).get("fingerprint")
        if r1["fingerprint"] == fp_real:
            ok(f"指纹与原语料产物一致（{fp_real}）")
        else:
            bad(f"指纹与仓库产物不一致：{r1['fingerprint']} vs {fp_real}")
        if fe1.texts == r1["vectors"]["embedded"] and fe1.texts > 0:
            ok(f"首次向量化 {fe1.texts} 块（与 embedded 统计一致）")
        else:
            bad(f"首次嵌入统计不符：calls={fe1.texts} stats={r1['vectors']}")
        cl = [json.loads(x) for x in (build_dir / BK.CHANGELOG).read_text(encoding="utf-8").splitlines()]
        if cl and cl[-1]["action"] == "full" and cl[-1]["fingerprint"] == r1["fingerprint"] and "ts" in cl[-1]:
            ok("changelog 写入时间/版本/指纹")
        else:
            bad(f"changelog 异常：{cl[-1] if cl else None}")

        # ---------------------------------------------------------- 2 只改 1 篇
        target = corpus / "policy" / "policy-budget-001.md"
        old = target.read_text(encoding="utf-8")
        target.write_text(old + "\n## 新增章节：阶段 6 增量测试条目\n\n这是一段只属于被修改文档的新增正文，用来验证只有这篇文档被重新切块与嵌入。\n",
                          encoding="utf-8")
        fe2 = FakeEmbed()
        r2 = BK.build_incremental(corpus, build_dir, embed_fn=fe2, quiet=True)
        payload2 = json.loads((build_dir / "corpus.json").read_text(encoding="utf-8"))
        if r2["rebuilt_docs"] == ["policy-budget-001"]:
            ok("改 1 篇 → rebuilt_docs 恰为 ['policy-budget-001']")
        else:
            bad(f"rebuilt_docs 不对：{r2['rebuilt_docs']}")
        if r2["modified"] == ["policy-budget-001"] and r2["added"] == [] and r2["removed"] == []:
            ok("diff：added=[] modified=[policy-budget-001] removed=[]")
        else:
            bad(f"diff 不对：{r2['added']} {r2['modified']} {r2['removed']}")
        total_kids = payload2["stats"]["children"]
        if r2["vectors"]["total"] == total_kids and 0 < r2["vectors"]["embedded"] <= 3 and \
                r2["vectors"]["reused"] == total_kids - r2["vectors"]["embedded"]:
            ok(f"向量只嵌入变更块：embedded={r2['vectors']['embedded']} · reused={r2['vectors']['reused']} / {total_kids}")
        else:
            bad(f"向量增量统计不对：{r2['vectors']} total_kids={total_kids}")
        if fe2.texts == r2["vectors"]["embedded"]:
            ok("嵌入调用计数与 embedded 统计一致")
        else:
            bad(f"嵌入调用 {fe2.texts} 与统计 {r2['vectors']['embedded']} 不符")
        if r2["index_version"] == 2 and (build_dir / "kb_history" / "corpus_v2.json").exists():
            ok("第二次构建 index_version=2 且写入 v2 快照")
        else:
            bad(f"版本/快照异常：v{r2['index_version']}")
        # 未变更文档的块必须原样复用（逐块相等）
        prev_by_doc: dict[str, list] = {}
        for c in payload1["chunks"]:
            prev_by_doc.setdefault(c["doc_id"], []).append(c)
        cur_by_doc: dict[str, list] = {}
        for c in payload2["chunks"]:
            cur_by_doc.setdefault(c["doc_id"], []).append(c)
        changed_other = [d for d in prev_by_doc
                         if d != "policy-budget-001" and cur_by_doc.get(d) != prev_by_doc[d]]
        if not changed_other:
            ok("未变更 30 篇块逐块原样复用（含 chunk_id/偏移/文本）")
        else:
            bad(f"未变更文档被改动：{changed_other[:4]}")
        new_texts = "\n".join(c["text"] for c in cur_by_doc.get("policy-budget-001", []))
        old_texts = "\n".join(c["text"] for c in prev_by_doc.get("policy-budget-001", []))
        if "阶段 6 增量测试条目" in new_texts and new_texts != old_texts:
            ok("被修改文档块内容更新（policy 类按贪心合并，块数不强制增加）")
        else:
            bad("被修改文档块内容未更新")

        # ---------------------------------------------------------- 3 增量 vs 全量
        v = BK.verify_incremental(corpus, build_dir)
        if v.get("same_fingerprint") and v.get("same_chunks"):
            ok("增量产物与全量重建逐块一致")
        else:
            bad(f"增量与全量不一致：{v}")

        # ---------------------------------------------------------- 4 回滚
        rb = BK.rollback(build_dir)
        back = json.loads((build_dir / "corpus.json").read_text(encoding="utf-8"))
        if back["fingerprint"] == r1["fingerprint"] and back.get("index_version") == 1:
            ok("rollback 恢复 v1 指纹与 index_version=1")
        else:
            bad(f"rollback 未恢复：fp={back.get('fingerprint')} v={back.get('index_version')}")
        if rb.get("from_version") == 2 and rb.get("to_version") == 1:
            ok("rollback changelog 记录 from v2 → to v1")
        else:
            bad(f"rollback 日志不对：{rb}")
        if back["chunks"] == payload1["chunks"]:
            ok("rollback 后块集合与 v1 逐块一致")
        else:
            bad("rollback 后块集合与 v1 不一致")
        # 回滚后的 corpus.json 仍应能被 KBIndex 加载
        idx = KBIndex(back)
        if len(idx.kids) == payload1["stats"]["children"]:
            ok("回滚产物可被 KBIndex 正常加载")
        else:
            bad("回滚产物加载块数不符")

        # ---------------------------------------------------------- 5 向量缓存模型隔离 + 二次零嵌入
        texts = ["文本甲", "文本乙", "文本甲"]
        cdir = tmp / "vec"
        fe3 = FakeEmbed()
        s1 = ChunkVectorStore(model="model-A", build_dir=cdir)
        v1, st1 = s1.ensure(texts, embed_fn=fe3)
        if st1["embedded"] == 2 and len(v1) == 3 and v1[0] == v1[2]:
            ok("向量缓存按文本去重：3 段文本（含重复）只嵌入 2 段")
        else:
            bad(f"去重嵌入不对：{st1}")
        fe4 = FakeEmbed()
        s2 = ChunkVectorStore(model="model-A", build_dir=cdir)
        _, st2 = s2.ensure(texts, embed_fn=fe4)
        if fe4.texts == 0 and st2["embedded"] == 0 and st2["reused"] == 3:
            ok("二次加载零嵌入（全部命中缓存）")
        else:
            bad(f"二次加载仍嵌入：{st2} calls={fe4.texts}")
        s3 = ChunkVectorStore(model="model-B", build_dir=cdir)
        if s3.path != s1.path and not s3.vectors:
            ok("换模型使用独立缓存文件（不混用两模型向量）")
        else:
            bad(f"模型缓存未隔离：{s1.path} vs {s3.path}")

        # KBIndex.ensure_vectors 走独立缓存并可注入计数
        idx2 = KBIndex(payload1, model="test-model")
        fe5 = FakeEmbed()
        okk = idx2.ensure_vectors(embed_fn=fe5, build_dir=cdir)
        if okk and len(idx2.vectors) == len(idx2.texts) and idx2.vector_stats["total"] == len(idx2.texts):
            ok(f"KBIndex.ensure_vectors 使用独立 KB 向量缓存（{len(idx2.texts)} 块）")
        else:
            bad(f"KBIndex.ensure_vectors 异常：ok={okk} stats={getattr(idx2, 'vector_stats', None)}")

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
    raise SystemExit(main())

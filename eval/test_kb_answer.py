#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""知识库答案出口自测（项目二知识库路径 · 阶段 3，进离线门禁）。

这个文件**不调模型**。理由：门禁要在任何机器上 30 秒内跑完，而模型调用
既慢又需要密钥，还要花钱。生成质量由 `eval/kb_generate.py`（另一个脚本，
手动跑、结果进文档）负责；这里只守**程序能判死的部分**：

    切句对不对 / 引用编号能不能对上 / 假编号拦不拦得住 /
    阈值闸拒得对不对 / 权限闸会不会漏

这五件事有个共同特征：**它们错了不会报错，只会给出一份看起来正常的答案**。
所以必须由断言守，不能靠人看。

六组断言：

  1. 切句：引用编号紧跟标点、引文内含句号、引号不成对 三种情形都要切对。
     切错的后果不是崩，是「逐句核引用」退化成「整段核引用」——
     引用闸看起来在工作，实际什么都没核。

  2. 引用编号必须对到真实块：给定上下文里只有 [1][2]，
     回答里出现 [3] 必须进 unsupported。

  3. **假编号必须导致拒答，而不是「删掉那句继续答」**。
     这一条是引用闸的核心判断：一句假引用说明模型在编，
     剩下几句的可信度也无从判断。留一半比全删更危险。

  4. 阈值闸：无答案题（语料外问题）必须拒答；有答案题必须不拒。
     阈值从 `eval/kb_recall.py` 的分布标定（0.58），这里只验行为。

  5. 权限闸：`acl=set()` 必拒；越权块不得出现在上下文里。
     反向验：故意放宽检索侧的裁剪，权限闸必须把越权块抓出来。

  6. 口径题不检索：`route="caliber"` 时不出 hits。
     语料零公式，去检索只会拿到一个「看起来相关但其实没有答案」的块。

用法：
    uv run python eval/test_kb_answer.py
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from adquest.kb.answer import (  # noqa: E402
    THRESHOLD, KBAnswerer, render_prompt, split_sentences, uncited_report,
)

OKS: list[str] = []
FAILS: list[str] = []


def ok(m: str) -> None:
    OKS.append(m)


def bad(m: str) -> None:
    FAILS.append(m)


def check_sentences() -> None:
    # 1.1 引用编号紧跟句号：必须切成三句，且每句的引用跟着前一句走
    got = split_sentences("结算单在次月第 3 个工作日出具[1]。原因是月末回齐[2]！这样对吗？")
    if len(got) != 3:
        bad(f"切句 1.1：期望 3 句，实得 {len(got)}：{got}")
    elif "[1]" not in got[0] or "[2]" not in got[1]:
        bad(f"切句 1.1：引用未跟随所在句：{got}")
    else:
        ok("切句 · 引用编号紧跟句号（3 句且引用跟随）")

    # 1.2 引文内含句号：引号内的句号不切
    got = split_sentences('FAQ 写道："次月第 3 个工作日。原因是回齐得晚。" [1]')
    if len(got) != 1:
        bad(f"切句 1.2：引文内句号被误切（{len(got)} 句）：{got}")
    else:
        ok("切句 · 引文内句号不切（引号配对生效）")

    # 1.3 引号不成对：不能因此把整段吞掉
    got = split_sentences('他说「这不算例外。然后走了。第二句话在这里。')
    if len(got) < 2:
        bad(f"切句 1.3：引号不成对时整段吞成 {len(got)} 句：{got}")
    else:
        ok("切句 · 引号不成对不吞整段")

    # 1.4 多行结构（结论/依据/注意）逐行可切
    got = split_sentences("结论：甲[1]。\n依据：乙[2]。\n注意：无")
    if len(got) != 3:
        bad(f"切句 1.4：三行结构切成 {len(got)} 句：{got}")
    else:
        ok("切句 · 结论/依据/注意 三行结构")


def main() -> int:
    check_sentences()

    a = KBAnswerer()

    # ---------------------------------------------------------------- 2 引用编号可核
    hits, why = a.retrieve("结算单什么时候出", k=3)
    if why:
        bad(f"正常问题被拒：{why}")
        return report()
    ctx = a.build_context(hits)
    nums = sorted(c["n"] for c in ctx)
    if nums != list(range(1, len(ctx) + 1)):
        bad(f"上下文编号不连续：{nums}")
    else:
        ok(f"上下文编号 1..{len(ctx)} 连续（[n] 与块一一对应）")

    cites, uns, unc = a.verify("结论：结算单在次月第 3 个工作日出具[1]。", ctx)
    if uns or len(cites) != 1 or cites[0].chunk_id != ctx[0]["chunk_id"]:
        bad(f"合法引用未正确解析：cites={cites} unsupported={uns}")
    else:
        ok("合法引用解析到正确 chunk_id")

    cites, uns, unc = a.verify("结论：甲[1]。乙[2]。丙[9]。", ctx)
    if 9 not in uns:
        bad(f"假编号 [9] 未被识别：unsupported={uns}")
    else:
        ok("假编号 [9] 进 unsupported")

    # ---------------------------------------------------------------- 3 假编号必须整段拒答
    r = a.ask("结算单什么时候出", k=3, llm=lambda p: "结论：甲[1]。乙[9]。")
    if r.exit != "refuse" or 9 not in r.unsupported:
        bad(f"含假引用的回答未被拒答：exit={r.exit} unsupported={r.unsupported}")
    else:
        ok("假引用导致整段拒答（不删句继续答）")

    # 全合法时必须能答
    r = a.ask("结算单什么时候出", k=3, llm=lambda p: "结论：次月第 3 个工作日出具[1]。")
    if r.exit != "answer" or not r.citations:
        bad(f"全合法引用未通过：exit={r.exit} cites={r.citations}")
    else:
        ok("全合法引用正常答出并带引用")

    # 无引用（纯陈述）应被记入 uncited，但仍答出（闸 3 只报不拦，拦在阶段 4 定）
    r = a.ask("结算单什么时候出", k=3,
              llm=lambda p: "结论：这是一个足够长的没有任何引用编号的陈述句子。")
    if r.exit != "answer":
        bad(f"无引用陈述导致 exit={r.exit}，期望 answer（只记录不拦）")
    elif not r.uncited_sentences:
        bad("无引用句未被识别")
    else:
        ok(f"无引用句 {len(r.uncited_sentences)} 条被识别（只报不拦）")

    # ---------------------------------------------------------------- 4 阈值闸
    r = a.ask("我们主要竞品上个季度的投放花费是多少", k=3)
    if r.exit != "refuse":
        bad(f"语料外问题未拒答：exit={r.exit} reason={r.reason}")
    else:
        ok(f"语料外问题拒答（{r.reason[:28]}…）")

    r = a.ask("跟媒体账单差了钱，差多少以内算正常不用管", k=3)
    if r.exit != "answer" or not r.hits:
        bad(f"语料内问题被误拒：exit={r.exit} reason={r.reason}")
    else:
        ok(f"语料内问题不误拒（cos {r.hits[0].cos:.3f} ≥ {THRESHOLD}）")

    # 阈值本身必须落在实测区间内，防有人随手改成 0.1 或 0.9
    if not (0.40 <= THRESHOLD <= 0.75):
        bad(f"阈值 {THRESHOLD} 偏离标定区间 0.40–0.75（标定见 docs/stage-kb-2.md）")
    else:
        ok(f"阈值 {THRESHOLD} 在标定区间内")

    # ---------------------------------------------------------------- 5 权限闸
    r = a.ask("结算单什么时候出", acl=set(), k=3)
    if r.exit != "refuse":
        bad(f"空权限未拒答：exit={r.exit}")
    else:
        ok("空权限域必拒答（acl=set() ≠ acl=None）")

    # 越权块不得出现在上下文里：用「审核」角色问一个只在「财务结算」域的块
    r = a.ask("结算数据我能给客户看吗", acl={"审核"}, k=5)
    leak = [h.chunk_id for h in r.hits
            if not (set(h.chunk.get("acl") or []) & {"审核"})]
    if leak:
        bad(f"越权块进入结果：{leak}")
    else:
        ok("审核角色下无「财务结算」专属块泄漏")

    # 反向验：故意绕过检索侧裁剪，权限闸必须抓到
    orig = a.index.search

    def leaky(*args, **kwargs):
        kwargs.pop("acl", None)
        return orig(*args, **kwargs)

    a.index.search = leaky  # type: ignore[method-assign]
    r = a.ask("结算数据我能给客户看吗", acl={"审核"}, k=5)
    a.index.search = orig  # type: ignore[method-assign]
    if r.exit != "refuse":
        bad("裁剪被绕过时权限闸未拦下越权块（反向验证失败）")
    else:
        ok("裁剪被绕过时权限闸仍拦下（反向验证）")

    # ---------------------------------------------------------------- 6 口径题不检索
    r = a.ask("投放消耗是怎么算出来的", route="caliber", k=5)
    if r.exit != "caliber" or r.hits:
        bad(f"口径题仍走了检索：exit={r.exit} hits={len(r.hits)}")
    else:
        ok("口径题标记为 caliber 且不检索（语料零公式）")

    r = a.ask("把昨天消耗按渠道拆开看", route="sql", k=5)
    if r.exit != "sql" or r.hits:
        bad(f"取数题仍走了检索：exit={r.exit}")
    else:
        ok("取数题标记为 sql 且不检索")

    # ---------------------------------------------------------------- 7 已知歧义不静默
    # 「P0 P1 P2 P3」在语料里指两套完全不同的东西：故障等级（flow-incident-001#c001）
    # 与需求优先级（flow-request-priority-001#c001）。两者 cos 都在 0.578 附近打平，
    # 实测「P0 P1 P2 P3 分别对应什么情况」会以 0.5785 惜败给需求优先级那块，
    # 并且刚好卡在阈值 0.58 之下被拒答。
    #
    # 这不是检索 bug，是**语料本身的真实歧义**：同一个编号在两份文档里指两件事。
    # 正确处理是「反问是哪一类」（clarify），不是提高召回硬选一个——
    # 硬选一个会有一半场合答错，而答错的代价比反问大得多。
    # 这条断言守的是「别把它当 bug 乱改」：真要修，得先给 P0 加上限定词
    # （故障 P0 / 需求 P0），那是改语料，不是调阈值。
    hits2 = a.index.search("P0 P1 P2 P3 分别对应什么情况", k=3, mode="hybrid", acl=None)
    tops = {h.chunk_id for h in hits2}
    if not {"flow-request-priority-001#c001", "flow-incident-001#c001"} & tops:
        bad(f"P0/P1 歧义题的两块都不在前 3：{tops}（语料可能被改过，需重新判断）")
    else:
        both = {"flow-request-priority-001#c001", "flow-incident-001#c001"} <= tops
        ok(f"P0/P1 歧义题两块{'都在' if both else '有一块在'}前 3"
           f"（已知歧义，正确出口是反问不是硬选）")

    # ---------------------------------------------------------------- 8 无 LLM 时只检索
    r = a.ask("结算单什么时候出", k=3, llm=None)
    if r.exit != "answer" or r.text:
        bad(f"llm=None 时不该生成：exit={r.exit} text={r.text[:20]!r}")
    else:
        ok("llm=None 只检索不生成（便于分离检索错与生成错）")

    # uncited_report 与 verify 判据必须一致（两处口径分叉会让人以为是两个问题）
    sample = "结论：甲[1]。这是一个足够长的没有任何引用编号的陈述句子。"
    rep = uncited_report(sample, ctx)
    _, _, unc = a.verify(sample, ctx)
    if len(rep) != len(unc):
        bad(f"uncited_report({len(rep)}) 与 verify({len(unc)}) 判据不一致")
    else:
        ok("uncited_report 与 verify 判据一致")

    # ---------------------------------------------------------------- 9 版本冲突（阶段 4 前置）
    # 这一组守的是「两版都在，且每块都带着自己的生效区间」。
    #
    # 它守的是一条**曾经一直不成立**的事：`build_context()` 之前没下发 version /
    # effective_from / effective_to / supersedes，而 `render_prompt` 的版本行读的正是
    # 这几个键——于是版本行恒为空，注释里写的「不给版本，模型会把旧政策的结论当
    # 现行的写出来」从写下那天起就没生效过。冲突题会「静默选一版」不是模型不听话，
    # 是它压根看不到两块的生效区间不同。
    #
    # 所以这里分三段验，缺一段都说明链路在某处断了：**召回到 → 传进 ctx → 拼进提示词**。
    q_cf = "归因窗口从 7 天改成 30 天，之前已经出的数要不要重算"
    hits_cf, why_cf = a.retrieve(q_cf, k=5)
    ids_cf = [h.chunk_id for h in hits_cf]
    if why_cf:
        bad(f"版本冲突题被拒答：{why_cf}")
    else:
        need = {"policy-attribution-001#c002", "policy-attribution-002#c002"}
        miss = need - set(ids_cf)
        if miss:
            bad(f"版本冲突题前 5 缺 {sorted(miss)}——只召回一版，等于静默选了那一版")
        else:
            ok("版本冲突题两版同时进前 5")

    ctx_cf = a.build_context(hits_cf)
    lack = [(c["chunk_id"], k) for c in ctx_cf
            for k in ("version", "effective_from") if not c.get(k)]
    if lack:
        bad(f"上下文缺版本字段 {len(lack)} 处：{lack[:3]}（模型看不到生效区间就说不出冲突）")
    else:
        ok(f"上下文 {len(ctx_cf)} 块全部带 version + effective_from")

    # 旧版必须有失效日、新版必须指向被替代者：这两个字段合起来才是
    # 「谁替代了谁、从哪天起」的完整凭据。只有一项的话，两版仍是两个平行事实。
    by_id_cf = {c["chunk_id"]: c for c in ctx_cf}
    old = by_id_cf.get("policy-attribution-001#c002") or {}
    new = by_id_cf.get("policy-attribution-002#c002") or {}
    if old.get("effective_to") != "2026-12-31":
        bad(f"旧版 effective_to = {old.get('effective_to')!r}，期望 2026-12-31")
    elif "policy-attribution-001" not in (new.get("supersedes") or []):
        bad(f"新版 supersedes = {new.get('supersedes')!r}，未指向旧版")
    else:
        ok("旧版有失效日 2026-12-31 · 新版 supersedes 指向旧版")

    # 最后一道：信息在 ctx 里、但没进提示词，模型仍然什么都看不到。
    # 上面三段都对、这一条错，正是 2026-12-18 之前的状态（ctx 没字段，
    # 所以这一段当时也过不去；现在两段一起守，才不会有「补了字段忘了拼」）。
    pr = render_prompt(ctx_cf, q_cf)
    if "v1.0 自 2026-08-01 至 2026-12-31" not in pr:
        bad("提示词里没有旧版完整生效区间（v1.0 自 2026-08-01 至 2026-12-31）")
    elif "替代 policy-attribution-001" not in pr:
        bad("提示词里没有「替代 policy-attribution-001」——模型不知新版已作废旧版")
    else:
        ok("提示词含两版完整生效区间 + 替代关系")

    return report()


def report() -> int:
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

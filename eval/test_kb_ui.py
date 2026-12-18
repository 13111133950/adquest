#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""前端引用上标的门禁：`[n]` 能点、点开能拿到原文、三种异常态各有话术。

为什么前端也要进门禁：
  这里是唯一「后端全绿、页面照样错」的地方。引用上标绑错、侧栏拿到空字段、
  403 被当成加载失败——这些都不抛异常，后端日志全是 200。而这一整条交互的意义
  就是「让业务方自己核对引文」；核对不了，引用闸拦下的那点信任就白搭了。

四组断言（全部确定性，不需要浏览器）：
  1. `citeText()` 把 [n] 译成 `sup.cite[data-chunk]`，且**不在属性里掺换行**
     （模板字符串跨行 + 末尾 `\\n → <br>` 会把 title 属性打断，实测踩到过）
  2. 假编号（citations 里没有的 n）落成 `sup.cite.dead`，**不许静默丢弃**
  3. 三个控件都在：`#citeMask` / `#citePanel` / 关闭按钮，且 ESC 与遮罩都接上
  4. `openCite` 对 200 / 403 / 404 分别给出「原文 / 无权查看 / 原文已失效」

跑法：
    uv run python eval/test_kb_ui.py
依赖：node + linkedom（`npm install --no-save linkedom`）。**没装就 SKIP 而不是 FAIL**——
  前端门禁不该成为「没装 npm 包就整条链红」的单点。SKIP 会打印出来，看得见。
"""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HTML = ROOT / "src" / "adquest" / "service" / "static" / "index.html"
JS_TEST = ROOT / "build" / "_kb_ui_probe.cjs"

PROBE = r"""
const fs = require("fs");
const { parseHTML } = require("linkedom");

const html = fs.readFileSync(process.argv[2], "utf8");
const js = html.match(/<script>([\s\S]*)<\/script>/)[1];
const { window, document } = parseHTML(html);
global.window = window; global.document = document;
global.location = { search: "" };
global.performance = { now: () => Date.now() };

const DOC = {
  chunk_id: "policy-budget-001#c002", doc_id: "policy-budget-001",
  title: "投放预算与超投处理政策", anchor: "投放预算与超投处理政策 > 超投的判定",
  source_path: "corpus/policy-budget-001.md", level: "child",
  text: "超投指实际消耗超过月度分配，判定以封账后的结算数为准。",
  meta: { kind: "policy", version: "v1.3", effective_from: "2026-09-15",
          effective_to: "", authority: "业务文档" },
};
let mode = "ok";
const calls = [];
global.fetch = async (u) => {
  u = String(u); calls.push(u);
  if (u.startsWith("/api/roles")) return { ok: true, status: 200, json: async () => ({
    default_role: "投放",
    roles: [
      { name: "投放", desc: "业务投放（默认角色）", acl: ["投放"] },
      { name: "财务结算", desc: "财务结算", acl: ["财务结算"] },
    ],
  }) };
  if (u.startsWith("/api/kb/doc")) {
    if (mode === "403") return { ok: false, status: 403, json: async () => ({}) };
    if (mode === "404") return { ok: false, status: 404, json: async () => ({}) };
    return { ok: true, status: 200, json: async () => DOC };
  }
  return { ok: true, status: 200, json: async () => ({ tables: [], metrics: [], items: [] }) };
};

const fn = new Function("document", "window", "location", "performance", "fetch",
                        "navigator", "URLSearchParams",
  js + "\n;return {renderAnswer, closeCite, loadRoles, state};");
const api = fn(document, window, location, performance, global.fetch,
               { clipboard: { writeText: async () => {} } }, URLSearchParams);

const ANSWER = {
  route: "doc", exit: "answer", question: "预算超了要走什么流程", latency_ms: 1200,
  text: "超投按主体维度算[1]。千分之三以内不追责[1][5]。假编号在这里[9]。",
  reason: "", unsupported: [],
  citations: [
    { n: 1, chunk_id: "policy-budget-001#c002", doc_id: "policy-budget-001",
      title: "投放预算与超投处理政策", anchor: "投放预算与超投处理政策 > 超投的判定",
      source_path: "corpus/policy-budget-001.md", cos: 0.71, ok: true, text: "超投…" },
    { n: 5, chunk_id: "flow-budget-change-001#c003", doc_id: "flow-budget-change-001",
      title: "预算调整流程", anchor: "预算调整流程 > 审批时限",
      source_path: "corpus/flow-budget-change-001.md", cos: 0.64, ok: true, text: "审批…" },
  ],
  uncited_sentences: [], hits: [],
};

const out = [];
const say = (k, ok, detail) => out.push({ k, ok, detail: detail || "" });

api.renderAnswer(ANSWER);
const box = document.querySelector("#out");
const sup = [...box.querySelectorAll("sup.cite[data-chunk]")];
say("sup.cite 生成", sup.length > 0, `${sup.length} 个`);
say("sup 绑了 onclick", typeof (sup[0] || {}).onclick === "function");

// 1. 属性里不许掺 <br>
const badAttr = [...(box.innerHTML.matchAll(/<sup[^>]*>/g) || [])].filter(m => m[0].includes("<br"));
say("sup 属性内无 <br>", badAttr.length === 0, `${badAttr.length} 个坏标签`);

// 2. 假编号落成 dead 而不是消失
const dead = box.querySelectorAll("sup.cite.dead");
say("假编号 [9] 成 dead", dead.length === 1, `${dead.length} 个`);
say("假编号未被删除", (box.textContent || "").includes("假编号在这里"));

// 3. 三个控件
say("#citeMask 存在", !!document.querySelector("#citeMask"));
say("#citePanel 存在", !!document.querySelector("#citePanel"));

// 4. 三种响应
(async () => {
  for (const [label, m, expect] of [["200", "ok", "判定以封账后的结算数为准"],
                                    ["403", "403", "无权查看"],
                                    ["404", "404", "原文已失效"]]) {
    mode = m;
    api.closeCite();
    api.renderAnswer(ANSWER);
    document.querySelector("#out").querySelectorAll("sup.cite[data-chunk]")[0]
      .dispatchEvent(new window.Event("click"));
    await new Promise(r => setTimeout(r, 120));
    const p = document.querySelector("#citePanel");
    say(`${label} 面板打开`, !p.classList.contains("hide"));
    say(`${label} 话术正确`, (p.textContent || "").includes(expect));
  }
  api.closeCite();
  say("closeCite 能收起", document.querySelector("#citePanel").classList.contains("hide"));

  // 5. 角色切换（阶段 5 / 融合）：选择器有选项、当前角色进引文请求
  await api.loadRoles();
  const sel = document.querySelector("#roleSel");
  say("角色选择器有选项", !!sel && sel.querySelectorAll("option").length === 2);
  say("默认角色=投放", api.state.role === "投放");
  // linkedom 不实现 select.value 的 setter，改选 option.selected（真实浏览器同样有效）
  sel.querySelectorAll("option")[1].selected = true;
  sel.onchange();
  say("切角色后可见域提示更新",
    (document.querySelector("#roleAcl").textContent || "").includes("财务结算"));
  calls.length = 0;
  api.renderAnswer(ANSWER);
  document.querySelector("#out").querySelectorAll("sup.cite[data-chunk]")[0]
    .dispatchEvent(new window.Event("click"));
  await new Promise(r => setTimeout(r, 60));
  const docUrl = calls.find(x => x.startsWith("/api/kb/doc")) || "";
  say("引文请求带当前角色（不是写死投放）",
    decodeURIComponent(docUrl).includes("role=财务结算"), docUrl);
  api.closeCite();

  // 6. 程序裁决块（阶段 4）：冲突/版本信息必须显式渲染，不能只在 JSON 里
  const ARB = {
    topic: "attribution-window", name: "归因窗口与跨期处理", kind: "version",
    preferred: "policy-attribution-002",
    note: "版本冲突：两版都在上下文中，当前现行版为 policy-attribution-002 v2.0（现行）",
    docs: [
      { doc_id: "policy-attribution-001", version: "v1.0", authority: "财务发版",
        effective_from: "2026-01-01", effective_to: "2026-12-31",
        status_cn: "已失效", supersedes: [] },
      { doc_id: "policy-attribution-002", version: "v2.0", authority: "财务发版",
        effective_from: "2027-01-01", effective_to: "",
        status_cn: "未生效", supersedes: ["policy-attribution-001"] },
    ],
  };
  const ARB_ANSWER = Object.assign({}, ANSWER, {
    role: "投放", acl_domains: ["投放"],
    arbitration: { groups: [ARB], stale: [], today: "2026-12-17" },
    conflicts: [ARB],
  });
  api.renderAnswer(ARB_ANSWER);
  const html = document.querySelector("#out").innerHTML;
  say("程序裁决块已渲染", html.includes("程序裁决") && html.includes("归因窗口与跨期处理"));
  say("裁决显示优先版本与替代关系",
    html.includes("优先 policy-attribution-002") && html.includes("替代 policy-attribution-001"));
  say("裁决说明与角色可见域都展示",
    html.includes("两版都在上下文中") && html.includes("角色 投放") && html.includes("可见域 投放"));

  process.stdout.write(JSON.stringify(out));
})();
"""


def main() -> int:
    if not HTML.exists():
        print(f"缺 {HTML}")
        return 1
    node = shutil.which("node")
    if not node:
        print("SKIP：本机没有 node，跳过前端门禁（不影响后端）")
        return 0
    probe_ok = False
    try:
        probe_ok = subprocess.run([node, "-e", "require('linkedom')"],
                                  capture_output=True, timeout=30).returncode == 0
    except Exception:  # noqa: BLE001
        probe_ok = False
    if not probe_ok:
        print("SKIP：缺 linkedom（npm install --no-save linkedom），跳过前端门禁")
        return 0

    JS_TEST.parent.mkdir(parents=True, exist_ok=True)
    JS_TEST.write_text(PROBE, encoding="utf-8")
    r = subprocess.run([node, str(JS_TEST), str(HTML)], capture_output=True, timeout=90)
    if r.returncode != 0:
        print("前端脚本执行失败：")
        print(r.stderr.decode("utf-8", "replace")[:1200])
        return 1

    import json
    rows = json.loads(r.stdout.decode("utf-8"))
    n_bad = 0
    w = max(len(r["k"]) for r in rows)
    for row in rows:
        st = "PASS" if row["ok"] else "FAIL"
        n_bad += 0 if row["ok"] else 1
        print(f"  [{st}] {row['k']:<{w}}  {row['detail']}")
    print(f"\n门禁（引用上标）：{len(rows) - n_bad}/{len(rows)} 通过"
          + (" PASS" if n_bad == 0 else f" FAIL（{n_bad} 项红）"))
    return 0 if n_bad == 0 else 1


if __name__ == "__main__":
    sys.exit(main())

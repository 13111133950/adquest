# 项目二 知识库路径 · 阶段 4–8 落地记录（2026-12-18）

> 阶段 0（语料）的记录在 `docs/stage-kb-0.md`，阶段 1–3（切块 / 检索 / 受控生成）在 `docs/stage-kb-1-3.md`。
> 本文件记**阶段 4 冲突裁决 → 阶段 5 角色权限与审计 → 阶段 6 增量索引 → 阶段 7 评测与忠实度裁判 →
> 阶段 8 两条路径融合**的施工、实测数字和缺口。计划见飞书《项目二 游戏广告业务问答知识库 执行计划》
> （`JQ9HdiTQKoiYdfxbyyGcwhHtn3C`）。
> **纪律**：本文件所有数字来自 `build/` 下脚本产物，可复算；没跑的写「未核验」不写 PASS。
> **一句话结论**：阶段 4–8 代码与测试全部落地、离线门禁 29 套全绿、两条路径已统一到 `/api/ask`；
> 但模型级门禁 `eval/kb_gate.py` **FAIL（3 项，全在 T3 忠实度）**：忠实率 0.7703、翻转率 0.0541、两裁 kappa 0.0，
> 另人工抽检 kappa 未核验（0 条标注）。原因与下一步见 §4.3。

## 一、阶段 4：冲突裁决（确定性，生成前）

语料里已有三处冲突（版本冲突 `policy-attribution-001` vs `002`、同级张力 `policy-budget-001` vs
`flow-budget-change-001`、跨层 `policy-attribution-001` vs `flow-backfill-001`）。裁决**不交给模型**——
写进 `config/kb_arbitration.yaml` 由 `src/adquest/kb/arbitrate.py` 按登记查：

- `authority_order`：财务发版 > 数据治理委员会 > 数据研发组 > 业务文档；跨层冲突按权威度裁决。
- `topics` 三组：`version`（同政策先后版本，`supersedes` + 生效区间）/ `same_level`（同级内容相左 → 两说并列，`preferred=None`，**不得静默选一个**）/ `cross_level`（按权威度）。
- 过期判定 `effective_to < today`（已失效）/ `effective_from > today`（未生效），不依赖 topics 登记，任何块都算。

`KBAnswerer.ask()` 在生成前调 `arbitrate(hits, today, docs=self.doc_registry())`，
`format_arbitration()` 拼成一段确定性文本，经 `{arbitration}` 占位注入 `config/prompts/kb_answer.md`
（「版本与冲突裁决（程序必须遵守）」段）；`Answer` 同时带 `arbitration`（groups/conflicts/stale）
与 `conflicts`，前端据此渲染「程序裁决」块（见 §五）。`eval/test_kb_arbitrate.py` **9/9 PASS**。

## 二、阶段 5：角色权限与统一审计

- `config/roles.yaml`：5 个角色（投放 / 财务结算 / 审核 / 算法 / 运营）→ 各自可访问的 acl 域；
  `default_role: 投放`。投放是主业务方，31 篇语料全含「投放」，其余角色按域裁剪（双向差集在 `docs/corpus_manifest.md`）。
- `src/adquest/kb/access.py`：`resolve_acl(role, acl)` 未知角色抛 `ValueError` → HTTP 400，
  **不静默退回默认角色**；`GET /api/roles` 返回角色与可见域描述。
- **权限闸在检索侧裁**：`/api/ask`（doc 分支）、`/api/kb/ask`、`/api/ask/stream` 都按角色把
  acl 传给 `_ask_doc`，不在域内的块排序前就被拿掉；`/api/kb/doc` 取原文时用 `role` 再查一遍
  （交集空 → 403；chunk 不存在 → 404；未知角色 → 400）。被拦截时**不调模型**。
- **统一审计**：`access.audit_body` 追加 JSONL（默认 `build/kb_audit.jsonl`，`ADQUEST_AUDIT_LOG` 可改），
  只落 `role / acl / question / route / exit / latency_ms / retrieved_docs / cited_docs`，**不落回答正文**。
- `eval/test_kb_acl.py` **13/13 PASS**（含未知角色 400、403/404、审计无正文、检索侧裁剪反向）。

## 三、阶段 6：增量索引与回滚

- 根因：KB 索引原来与 schema 检索共用「整体指纹」向量缓存，改一篇文档就全量重算，且两路交替跑互相覆盖。
- `src/adquest/kb/vectors.py`：`ChunkVectorStore` 按**块文本 sha256** 缓存，
  文件 `build/kb_vectors_<model>_<dim>.json`（如 `kb_vectors_BAAI-bge-m3_1024.json`），只嵌入新增/改动块，tmp + `os.replace` 原子写。
- `scripts/build_kb.py`：doc 级 sha256 diff → 只重切变更文档（未变更文档复用上版 chunks）；
  `--full` 全量重切、`--no-vectors` 只切不嵌、`--rollback [--to-version N]` 回滚、`--check` 增量 vs 全量一致性校验。
  每次构建写 `build/kb_history/corpus_v<N>.json` 快照、原子替换 `build/corpus.json`，
  `build/kb_changelog.jsonl` 记版本/变更文件/嵌入块数/指纹。
- 真实跑：**v1 快照 + 179 块向量**，指纹 `08e3079fabfe3561`。`eval/test_kb_incr.py` **22/22 PASS**。

## 四、阶段 7：扩题、忠实度裁判与门禁卡

### 4.1 题库扩到 105 条（每类 ≥15）

`eval/kb_queries.yaml`：**105** 条 = fact 53 / multihop 17 / noanswer 15 / caliber 15 / conflict 5。
修了两处数据错：conflict 题与 multihop 题面重复 → 重写；caliber 题 metric 写了不存在的 `activate_rate` → 改 `cvr`；
另补两条 caliber 题（复访率 `revisit_rate` / 次日留存 `retention_1d`，从 `build/caliber.json` 的 metrics 取）。
每条带 `source`（**105/105 = synthetic**，真实原话 0 条）与 `acl`；`eval/test_kb_queries.py` **17/17 PASS**
（字段齐全 / 题面不重复 / gold 必须指向子块且前缀一致 / caliber metric ∈ caliber.json / acl ∈ roles 并集 / 每类 ≥15）。
synthetic 占比 >40% → `config/kb_gates.yaml` 规定**不得对外宣称准确率**，`kb_gate.py` 结果卡强制披露。

### 4.2 检索与生成实测（105 / 90 题）

- `eval/kb_recall.py`（105 题）：bm25 0.8933 / 0.8301 → **hybrid 0.9533 / 0.9133（最优，PASS）**；
  分类型 hybrid：conflict 1.000/1.000、fact 1.000/0.934、multihop 0.794/0.824；
  有答 p10 余弦 0.6421 > 无答 p90 0.5322（阈值可分）。
- `eval/kb_generate.py`（90 题 = 105 去 15 条 caliber，真调模型）：答 74 / 拒 16；
  `cite_hit 0.9867`、`fake_cite_rate 0.0000`、`refuse_ok 0.9889`（noanswer 1.000 / 有答 0.9867）、
  平均引用 9.95 处、平均无引用句 0.2；分类型：conflict 5/5 1.000、fact 52/53 0.9811、multihop 17/17 1.000。

### 4.3 忠实度裁判：异族双裁 × 换序双判

`src/adquest/kb/judge.py` + `eval/kb_judge.py`（`--workers 6`）。

- **裁判异族**：从 `config/models.yaml` 的 `roles.judging` 读两裁 —— 主裁 `deepseek-v4-pro`、
  副裁 `glm-5.3`；断言两裁异族且**不得与生成侧（qwen）同族**，否则 `JudgeError`。
- **换序双判**：每条回答跑两序 `evidence_first` / `answer_first`（问题在两序都在最前，证据块与回答块互换），
  两序都过才算忠实；`position_flip` 记两序相反；双裁都判忠实才算该条忠实；
  报**换序翻转率**、**两裁 Cohen's kappa**（只算两裁 verdict 非 None 的对）与解析不清数 `unclear`。
- **证据字段必须带版本元数据**：首版冒烟两裁都判「不忠实」，副裁指「v2.1 / v1.3 及生效日期在证据里没有」——
  裁判 prompt 原来只给正文。`_evidence_for` 带上 `source_path/version/effective_from/effective_to/authority/supersedes`，
  证据行显式 `<title · anchor（来源 · 版本 · 生效 · 权威度 · 替代）>`，冒烟重跑 2 条忠实率 1.0、翻转 0。
- **GLM 思考预算坑**：glm-5.3 推理 token 计入 `max_tokens`，1600/3000 全被截成 `{"`（首轮 74 条里 31 条解析不清）；
  `_call_model` 对 `glm*` 强制 `thinking=True, max_tokens=8000`；缓存只复用 `parse_reply(...)["faithful"] is not None`
  的条目（解析不清的强制重调），结果写 `build/kb_judge.json`、缓存 `build/kb_judge_cache.json`。
- **人工抽检**：首次运行生成 `build/kb_judge_human.yaml`（10% 抽样；未标注前 `--score-human` 返回 None →
  门禁卡标「未核验」，**不得用裁判间 kappa 冒充人工 kappa**）。
- `eval/test_kb_judge.py` **32/32 PASS**（异族断言 / 两序 prompt / `parse_reply` JSON·截断兜底·关键词 /
  翻转 / 异常可数 / kappa 手算 0.6 等）。

**全量重跑实测（74 条答出）**：忠实率 **0.7703（57/74）**、换序翻转率 **0.0541（8/148；glm 6 / deepseek 2）**、
两裁一致 kappa **0.0（n=66）**、无定论（翻转或解析不清）8 条（全部来自翻转，缓存解析失败 0）、调用异常 0。
按类型忠实率：fact 44/52=0.846、multihop 12/17=0.706、conflict 1/5=0.200。
glm 预算实测：1600/3000/8000/16000 都会被推理吃光（截成 `{"` 或半截 JSON），**32768 后缓存全部可解析**（单条推理最多实测 14201 tok / 129 s）。

**三条如实结论（不调判据）**：

1. **不忠实集中在「回答自己加的推断句」**：副裁判不忠实的 9 条，问题几乎都在「依据 / 注意」段的补充句里——
   全称推广（「适用于所有查询场景」「所有涉及去重人数的指标场景」）、自行调和（「两者应结合适用」「以流程审批意见为准」）、
   出处错配（「该规则出自投放计划上线流程 v2.1」，实际出自 FAQ 与预算调整流程）、
   与证据矛盾（「大促前 7 天不调减……同样适用于调增」，原文是「大促前 7 天可以调增，不能调减」）。
   冲突类 5 条只有 1 条双裁通过：越接近「两版并列」的问题，回答越爱补一句证据里没有的调和/优先结论。
2. **kappa 0.0 不是「两家随机打架」，是主裁没有区分度**：在双裁都有结论的 66 条上，主裁 deepseek-v4-pro
   **全部判 True**（0 条 False；另有 2 条因换序翻转无定论，未入这 66 条），副裁 glm-5.3 判 False 9 条；
   逐条一致率 57/66=86.4%，但主裁方差为 0 → 期望一致率 `pe = pa×pb = pb = po` → kappa 恒等于 0。
   这条必须照写：不能用「一致率 86%」顶替 kappa，也不能因为它不好看换阈值。
3. **门禁结论**：`eval/kb_gate.py --reuse` → **FAIL（3 项）**，外加 1 项未自动核验（人工抽检 kappa，0 条标注）：
   忠实率 0.7703 < 0.90、翻转率 0.0541 > 0.05、两裁 kappa 0.0 < 0.60。
   其余全过：离线 9 套、T1 Recall@5 0.9533 / MRR 0.9133、T2 引用命中 0.9867 / 假引用 0.0 / 拒答 0.9889。
   下一步若要过 T3：改**生成提示词**压掉「注意」段的证据外推断（要重跑 generate + judge），
   并换/改主裁（deepseek 恒真）或引入人工标注集校准——两者都要用户拍板，本轮未擅自改。

### 4.4 门禁阈值与一键结果卡

`config/kb_gates.yaml`（首版阈值，未业务确认，结果卡标注）：`cite_hit_min 0.90` / `fake_cite_rate_max 0.0` /
`refuse_accuracy_min 0.90` / `faithfulness_min 0.90`；披露与抽样 `synthetic_share_max_external 0.40` /
`class_min_per_type 15` / `human_sample_rate 0.10`；检索与裁判阈值读 `models.yaml` 不重复写。
`eval/kb_gate.py`：`--offline` 只跑 9 套离线断言；默认串 `kb_recall → kb_generate → kb_judge`
（`--reuse` 复用已有 JSON）→ 写 `build/kb_gate_card.md` + `build/kb_gate_report.json`。
本轮实跑 `--reuse`（2026-12-18 00:43，6 s）：**FAIL（3 项），另有 1 项未自动核验**——
T3 忠实率 0.7703（≥0.90 ✗）/ 翻转率 0.0541（≤0.05 ✗）/ 两裁 kappa 0.0（≥0.60 ✗）；人工抽检 ⚠️ 未核验（0 条标注）；
其余全绿。结果卡顶部与披露区写了 synthetic 100%（不得对外宣称准确率）、不得拿两裁 kappa 冒充人工 kappa、真实原话 0 条。

## 五、阶段 8：两条路径彻底融合（统一入口 / 前端 / 审计）

- **一个入口**：`src/adquest/service/app.py` 的 `ask_routed(question, today, acl, k, role)` 统一
  `POST /api/ask`（四值 `sql / caliber / clarify / doc`）与 `POST /api/ask/stream`（SSE 首事件 `event: route`
  带 `route/why/role`；doc/caliber 不伪造步骤事件）；`POST /api/kb/ask` 与 `/api/kb/doc` 保留并同样按角色鉴权。
  返回体统一带 `route / route_why / role / acl_domains`；doc 带 `citations / arbitration / conflicts`，
  caliber 带 `metric`，sql/clarify 带 `text = ans.card()`；每次请求落审计。
- **前端 `src/adquest/service/static/index.html`**：角色切换条（`#roleSel` + `#roleAcl`，`/api/roles` 加载，
  默认 `default_role`，URL `?role=` 优先）；副标题与占位文案改为「一条入口，问数、问口径、问制度都可以」；
  步骤时间线新增 `route: 分流判定`；结果徽标区分 doc / caliber / clarify / refuse；
  doc 答案前渲染「程序裁决（确定性规则，生成前判定）」块（每组优先项 / 两说并列、版本、权威度、生效区间、替代关系、时效提醒）；
  引用点开的 `/api/kb/doc` 请求带当前 `role`（替换旧 `roles=` 参数）。
- **测试**：`eval/test_kb_fusion.py` **8/8 PASS**（统一入口四值形状 / 窄角色被裁剪且不调模型 / 未知角色 400 /
  caliber 出口 / SSE 首事件带 role / 审计 JSONL 无正文且 `cited_docs` 非空）；
  `eval/test_kb_ui.py` **21/21 PASS**（新增角色选择 2 选项、切换后 `#roleAcl`、`/api/kb/doc` 带 `role=财务结算`、
  程序裁决块渲染「程序裁决 / 归因窗口与跨期处理 / 优先 policy-attribution-002 / 替代 policy-attribution-001 /
  两版都在上下文中 / 角色 投放 / 可见域 投放」）；
  `eval/test_service.py` **58/58**（`/health` 可查表 20→21、`tables_total ≥ 23` 随语义层登记交付表更新）。

## 六、门禁与文档状态（2026-12-18 00:07 复跑）

- `eval/gate.py --offline`：**PASS · 68 s · 29 套全绿**（新增 6 套：冲突裁决 / 权限审计 / 增量索引 / 题集质量 /
  忠实度裁判 / 两条路径融合；结果卡 `build/gate_card.md` 写「PASS，另有 1 项未自动核验」——升级率 <20% 需人工查日志）。
- `semantic/loader.py` 全绿：23 表 / 195 字段 / 32 指标；可查 21 表、白名单 173、受限 17、PII 5；32/32 grains、
  21 条唯一键、41 join 边→允许 37 拦 4、12 个滚动列、0 条 known_gaps（另一线交付表 `mid_buy_convert_group_1d` 已登记，HANDOFF §3.5 红灯解除）。
- `eval/kb_gate.py --reuse`（模型级，2026-12-18 00:43）：**FAIL（3 项），另有 1 项未自动核验**——
  T3 忠实率 0.7703 / 翻转率 0.0541 / kappa 0.0 未过线，人工抽检未核验；T1 检索、T2 生成与 9 套离线全过。
- `README.md` / `HANDOFF.md` / `eval/README.md` / `docs/stage-log.md` 同步本轮数字与登记。

## 七、未做与缺口（如实记）

1. **真实原话 0 条**：105 条题全 `synthetic`（>40%），门禁披露「不得对外宣称准确率」。
2. **人工抽检 kappa 未核验**：`build/kb_judge_human.yaml` 模板已生成，需人工/业务方标注后用 `--score-human` 计算；
   门禁卡显式标 ⚠️，没有用裁判间 kappa 顶替。
3. **阈值是首版**：`kb_gates.yaml` 的 cite_hit / refuse / faithfulness 阈值未经业务确认。
4. **T3 忠实度门禁未过**（FAIL 3 项）：忠实率 0.7703 / 翻转率 0.0541 / 两裁 kappa 0.0；原因见 §4.3
   （回答的「注意」段写证据外推断 + 主裁 deepseek 恒判 True），未改阈值、未换裁判，等用户拍板后再迭代。
5. **作品化录屏按用户要求未做**（本轮范围外）；作品化文档（README / 阶段记录）已同步。
6. 多 Agent 侧旧缺口不属于项目二，见 HANDOFF §2/§3。

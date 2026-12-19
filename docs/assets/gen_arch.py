# -*- coding: utf-8 -*-
"""生成架构图 SVG（4 张），并可用 Edge 渲染成 2x PNG。

本册是「自助取数 + 知识库问答」两条链路的合并版：四张图都按「一套地基 + 两条链路」画，
不再只画取数一侧。

设计规范（四张图共用，改一处即全改）：
  画布 1200 宽；标题 24/40 起；正文 13；节点标题 15-19；最小字号 11
  主色 BLUE，已实现 GREEN，共用地基 AMBER，未实现统一灰
  圆角：层 12 / 节点 10 / 胶囊 13；描边 1px（强调框 2px）

用法：
  uv run python docs/assets/gen_arch.py            # 只生成 SVG
  uv run python docs/assets/gen_arch.py --png      # 生成 SVG + PNG
"""
from __future__ import annotations

import os
import subprocess
import sys

W = 1200
FONT = "'PingFang SC','Microsoft YaHei','Noto Sans SC',system-ui,sans-serif"
MONO = "'JetBrains Mono',Consolas,'Courier New',monospace"

INK, INK2, INK3 = "#16202E", "#5B6675", "#8B95A5"
LINE, ARROW = "#C7D2E0", "#A9B7C9"
BLUE, BLUE_D = "#2F6BD8", "#1B4F9C"
BLUE_BG, BLUE_ST, BLUE_TINT = "#F7FAFE", "#D6E3F4", "#EAF1FD"
GREEN, GREEN_BG, GREEN_ST = "#0E8A5F", "#E9F7F0", "#BFE3D2"
AMBER_D, AMBER_BG, AMBER_ST = "#8A5A12", "#FDFAF3", "#EADBBE"
GRAY_BG, GRAY_ST = "#F5F7FA", "#DCE3EC"
DEEP_BG, DEEP_ST = "#EDF2F9", "#B8C7DA"

DEFS = (
    '<defs><marker id="a" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="6" '
    'markerHeight="6" orient="auto-start-reverse"><path d="M1 1L9 5L1 9" fill="none" '
    'stroke="context-stroke" stroke-width="1.6" stroke-linecap="round" '
    'stroke-linejoin="round"/></marker></defs>'
)


def esc(s: str) -> str:
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def T(x, y, s, size=13, color=INK2, weight=400, anchor="start", mono=False, ls=0):
    fam = MONO if mono else FONT
    extra = f' letter-spacing="{ls}"' if ls else ""
    return (
        f'<text x="{x}" y="{y}" font-family="{fam}" font-size="{size}" fill="{color}" '
        f'font-weight="{weight}" text-anchor="{anchor}" dominant-baseline="central"{extra}>'
        f"{esc(s)}</text>"
    )


def R(x, y, w, h, fill, stroke, rx=10, sw=1, dash=""):
    d = f' stroke-dasharray="{dash}"' if dash else ""
    return (
        f'<rect x="{x}" y="{y}" width="{w}" height="{h}" rx="{rx}" fill="{fill}" '
        f'stroke="{stroke}" stroke-width="{sw}"{d}/>'
    )


def C(cx, cy, r, fill, stroke="none", sw=0):
    return f'<circle cx="{cx}" cy="{cy}" r="{r}" fill="{fill}" stroke="{stroke}" stroke-width="{sw}"/>'


def P(d, color=ARROW, sw=1.4, dash="", head=True):
    m = ' marker-end="url(#a)"' if head else ""
    dd = f' stroke-dasharray="{dash}"' if dash else ""
    return f'<path d="{d}" fill="none" stroke="{color}" stroke-width="{sw}"{dd}{m}/>'


def L(x1, y1, x2, y2, color=ARROW, sw=1.4, dash="", head=True):
    return P(f"M{x1},{y1}L{x2},{y2}", color, sw, dash, head)


def header(no, title, sub):
    return "".join(
        [
            R(40, 30, 3, 26, BLUE, "none", rx=1.5),
            T(56, 43, title, 24, INK, 600),
            T(56, 76, sub, 13, INK3),
            T(1160, 43, f"图 {no} / 4", 12, INK3, anchor="end"),
        ]
    )


def pill(x, y, w, label, kind):
    fill, stroke, color = {
        "done": (GREEN_BG, GREEN_ST, GREEN),
        "part": (BLUE_TINT, "#C9DAF5", BLUE),
        "todo": (GRAY_BG, GRAY_ST, INK3),
        "both": (AMBER_BG, AMBER_ST, AMBER_D),
    }[kind]
    return R(x, y, w, 26, fill, stroke, rx=13) + T(x + w / 2, y + 13, label, 11, color, anchor="middle")


def chip(x, y, label, w=None):
    w = w or (len(label) * 7.2 + 22)
    return R(x, y, w, 26, "#FFFFFF", LINE, rx=6) + T(
        x + 11, y + 13, label, 11, INK2, mono=True
    )


def wrap(w, h, body):
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {w} {h}" width="{w}" '
        f'height="{h}"><rect width="{w}" height="{h}" fill="#FFFFFF"/>{DEFS}{body}</svg>'
    )


def fig1():
    e = [header("01", "分层骨架：五层主栈 + 一套共用地基",
                "两条链路只在智能层分叉；右侧地基被四层共同读取，不是任何一层、任何一条链路的私产")]
    layers = [
        ("1", "交互层", "统一入口判路：sql / caliber / clarify / doc 四值 · 答案卡 · 引用块", "两路共用", "both"),
        ("2", "智能层", "全链路唯一依赖模型的地方：检索 → 提示词 → 生成（两条链路在此分叉）", "两路分叉", "part"),
        ("3", "治理层", "取数：白名单 · 方言 · 时间边界　问答：权限域 · 版本裁决 · 引用校验", "两路各自一组闸", "todo"),
        ("4", "执行层", "取数：sqlglot → DuckDB 真执行　问答：检索侧裁剪 + 阈值闸", "sql 真执行", "todo"),
    ]
    top, hgt, gap = 100, 88, 20
    for i, (no, name, desc, st, kind) in enumerate(layers):
        y = top + i * (hgt + gap)
        e.append(R(40, y, 760, hgt, BLUE_BG, BLUE_ST, rx=12))
        e.append(C(76, y + 44, 15, BLUE_D))
        e.append(T(76, y + 44, no, 15, "#FFFFFF", 600, anchor="middle"))
        e.append(T(104, y + 34, name, 19, INK, 600))
        e.append(T(104, y + 62, desc, 13, INK2))
        e.append(pill(660, y + 31, 116, st, kind))
        if i < 3:
            e.append(L(420, y + hgt, 420, y + hgt + gap + 1))

    # 存储层：基座，横贯到地基下方
    sy = top + 4 * (hgt + gap)
    e.append(R(40, sy, 1120, 120, DEEP_BG, DEEP_ST, rx=12))
    e.append(C(76, sy + 56, 15, BLUE_D))
    e.append(T(76, sy + 56, "5", 15, "#FFFFFF", 600, anchor="middle"))
    e.append(T(104, sy + 38, "存储层", 19, INK, 600))
    e.append(T(104, sy + 64, "只存数据与产物，不含任何判断逻辑", 13, INK2))
    e.append(
        T(1140, sy + 64, "全部可由脚本重建：gen_data.py → loader.py → build_index.py → build_kb.py", 12, INK3, anchor="end")
    )
    cx = 104
    for label in ("adadm.duckdb", "data/*.csv · 23 表", "corpus/ · 31 篇", "build/* · 全部派生品"):
        e.append(chip(cx, sy + 82, label))
        cx += len(label) * 7.2 + 32

    # 共用地基
    kx, ky, kw, kh = 836, 100, 324, 412
    e.append(R(kx, ky, kw, kh, AMBER_BG, AMBER_ST, rx=14))
    e.append(T(kx + 24, ky + 34, "共用地基", 18, AMBER_D, 600))
    e.append(T(kx + 24, ky + 58, "两条链路读同一份，改一处两边同时变", 12, "#9A7433"))
    kb = [
        ("语义层", "23 表 · 195 字段 · 32 指标"),
        ("检索底座", "BM25 + bge-m3 + RRF，205 单元"),
        ("模型配置", "四角色 · 升级需人工确认"),
        ("评测门禁", "gate.py 30 套 + kb_gate.py"),
    ]
    for i, (name, desc) in enumerate(kb):
        y = ky + 76 + i * 80
        e.append(R(kx + 16, y, kw - 32, 66, "#FFFFFF", AMBER_ST, rx=10))
        e.append(T(kx + 34, y + 24, name, 15, AMBER_D, 600))
        e.append(T(kx + 34, y + 46, desc, 12, INK2))

    # 虚线对准四个层的中心，表达「每层都读地基」
    for i in range(4):
        cy = top + i * (hgt + gap) + hgt / 2
        e.append(P(f"M806,{cy}L{kx},{cy}", "#DCCBAB", 1, "5 4", head=False))

    # 图例
    ly = 704
    e.append(C(48, ly, 4, AMBER_D))
    e.append(T(60, ly, "共用地基", 11, INK3))
    e.append(C(140, ly, 4, BLUE))
    e.append(T(152, ly, "两路分叉处", 11, INK3))
    e.append(C(232, ly, 4, INK3))
    e.append(T(244, ly, "单路专有", 11, INK3))
    e.append(P(f"M320,{ly}L352,{ly}", "#D9C9A8", 1, "4 4", head=False))
    e.append(T(362, ly, "地基被读取", 11, INK3))
    e.append(L(452, ly, 484, ly))
    e.append(T(494, ly, "调用 / 数据流", 11, INK3))
    return wrap(W, 740, "".join(e))


def fig2():
    e = [header("02", "构建期：六路产物，同源派生",
                "下游只认 build/ 下的产物，不直接读 yaml 与 corpus/——否则「未校验的文本」会被建进索引")]
    e.append(T(40, 116, "源", 12, INK3, 600))
    e.append(T(286, 116, "校验", 12, INK3, 600))
    e.append(T(530, 116, "唯一真相", 12, INK3, 600))
    e.append(T(790, 116, "派生（两条链路各三路）", 12, INK3, 600))

    srcs = [
        ("表与字段定义", "semantic/tables.yaml", "195 字段"),
        ("指标口径定义", "semantic/metrics.yaml", "32 指标"),
        ("建表语句", "sql/schema.sql", "DDL"),
        ("业务语料三源", "corpus/{policy,flow,faq}", "31 篇"),
    ]
    for i, (name, path, meta) in enumerate(srcs):
        y = 142 + i * 84
        e.append(R(40, y, 210, 72, "#FFFFFF", LINE, rx=10))
        e.append(T(58, y + 26, name, 15, INK, 600))
        e.append(T(232, y + 26, meta, 10.5, INK3, anchor="end"))
        e.append(T(58, y + 50, path, 11, BLUE_D, mono=True))

    # 三个语义源汇成一条总线进加载器，语料源单独进自检
    e.append(P("M250,178L268,178M250,262L268,262M250,346L268,346", head=False))
    e.append(P("M268,178L268,346", head=False))
    e.append(L(268, 210, 286, 210))
    e.append(L(250, 430, 286, 398))

    # 两个校验器
    e.append(R(286, 150, 200, 120, BLUE_BG, BLUE_ST, rx=12))
    e.append(T(386, 180, "语义层加载器", 16, INK, 600, anchor="middle"))
    e.append(T(386, 206, "强一致校验", 12, INK2, anchor="middle"))
    e.append(T(386, 228, "字段缺失 / 类型不符即报错", 11, INK3, anchor="middle"))
    e.append(T(386, 252, "semantic/loader.py", 11, BLUE_D, anchor="middle", mono=True))

    e.append(R(286, 300, 200, 108, AMBER_BG, AMBER_ST, rx=12))
    e.append(T(386, 328, "语料标签自检", 16, AMBER_D, 600, anchor="middle"))
    e.append(T(386, 352, "六标签覆盖 · 权威度四级", 12, INK2, anchor="middle"))
    e.append(T(386, 374, "写错的标签靠记忆查不出来", 11, INK3, anchor="middle"))
    e.append(T(386, 396, "scripts/check_corpus.py", 11, BLUE_D, anchor="middle", mono=True))

    # 三份唯一真相
    truths = [
        ("build/schema.json", "21 可查表 · 182 列", "派生 4 路索引与清单", 150, BLUE),
        ("build/caliber.json", "32 指标口径 · 零手写", "不派生索引 · 运行时注入", 300, AMBER_D),
        ("build/corpus.json", "210 块 · 指纹可回查", "派生块向量与快照", 450, AMBER_D),
    ]
    for path, meta, note, y, stroke in truths:
        e.append(R(530, y, 214, 112, "#FFFFFF", stroke, rx=12, sw=2))
        e.append(T(637, y + 30, path, 12, stroke, 600, anchor="middle", mono=True))
        e.append(T(637, y + 60, meta, 11, INK2, anchor="middle"))
        e.append(T(637, y + 84, note, 11, GREEN, anchor="middle"))
    e.append(L(486, 210, 530, 206))
    e.append(P("M486,240L504,240L504,356L530,356"))
    e.append(P("M486,354L514,354L514,470L530,470"))

    outs = [
        ("Hive DDL 派生器", "sql/schema_hive.sql", "22 表 · 15 分区", 140),
        ("语义检索索引", "build/retrieval_index.json", "205 单元", 216),
        ("语义向量索引", "build/vectors_*.json", "205 × 1024", 292),
        ("可查 / 禁查清单", "build/whitelist.json", "173 / 17 / 5", 368),
        ("块向量索引", "build/kb_vectors_*.json", "179 块 · 1024 维", 444),
        ("增量快照与流水", "build/kb_history/ + changelog", "可回滚", 520),
    ]
    for name, path, meta, y in outs:
        e.append(R(790, y, 370, 64, "#FFFFFF", LINE, rx=10))
        e.append(T(808, y + 24, name, 15, INK, 600))
        e.append(T(808, y + 45, path, 11, BLUE_D, mono=True))
        e.append(T(1142, y + 45, meta, 10.5, INK3, anchor="end"))
    # schema 派生四路（总线散开）；corpus 派生两路
    e.append(P("M744,206L764,206", head=False))
    e.append(P("M764,172L764,400", head=False))
    for ty in (172, 248, 324, 400):
        e.append(L(764, ty, 790, ty))
    e.append(P("M744,506L778,506L778,476L790,476"))
    e.append(P("M778,506L778,552L790,552"))

    # 回归守卫
    e.append(R(40, 600, 1120, 96, GRAY_BG, GRAY_ST, rx=12))
    e.append(T(60, 626, "回归守卫：改一处，多路对齐", 15, INK, 600))
    guards = [
        ("跨引擎一致性", "check_dialect.py", "7 / 7"),
        ("语义层强一致", "test_loader.py", "4 / 4"),
        ("四角色配置", "check_models.py", "6 / 6"),
        ("切块结构", "test_chunk.py", "断言"),
    ]
    for i, (name, path, score) in enumerate(guards):
        x = 60 + i * 274
        e.append(R(x, 646, 252, 40, "#FFFFFF", LINE, rx=8))
        e.append(T(x + 14, 658, name, 11.5, INK2))
        e.append(T(x + 14, 676, path, 10, BLUE_D, mono=True))
        e.append(T(x + 238, 666, score, 13, GREEN, 600, anchor="end"))
    return wrap(W, 716, "".join(e))


def fig3():
    e = [header("03", "运行期：一个入口，两条链路，各守自己的闸",
                "只有生成那一步依赖模型；两条链路的闸门是各自写的确定性代码，换更强的模型替代不了任何一道")]
    # 入口
    e.append(R(40, 104, 1120, 54, BLUE_BG, BLUE, rx=12, sw=2))
    e.append(T(62, 131, "统一入口", 15, BLUE_D, 600))
    e.append(T(150, 131, "POST /api/ask · /api/ask/stream", 12, INK, mono=True))
    e.append(T(1140, 131, "route 四值 sql / caliber / clarify / doc —— 代码判，不调模型", 12, INK2, anchor="end"))

    # 分叉
    e.append(P("M300,158L300,176L300,182"))
    e.append(P("M300,182C300,192 200,188 200,214"))
    e.append(P("M300,182C300,192 400,188 400,214"))

    # sql 链
    e.append(T(40, 180, "sql 链 · 自助取数", 13, BLUE_D, 600))
    steps = [
        ("1", "语义检索", ["Top-K 候选单元", "retrieval/"], "done"),
        ("2", "提示词组装", ["静态摘要在最前", "保前缀缓存"], "done"),
        ("3", "受控生成", ["Qwen4-35B-A3B", "失败不自动升级"], "done"),
        ("4", "静态校验", ["白名单 · 方言", "时间边界"], "done"),
        ("5", "自修复", ["回填错误重试", "≤ 2 轮"], "done"),
        ("6", "双引擎执行", ["sqlglot → DuckDB", "真跑不靠自述"], "done"),
        ("7", "结果自证", ["口径 + 扫描行数", "答不了就拒答"], "done"),
    ]
    y, hgt = 214, 104
    for i, (no, name, lines, kind) in enumerate(steps):
        x = 52 + i * 158
        e.append(R(x, y, 148, hgt, BLUE_BG, BLUE_ST, rx=10))
        e.append(C(x + 20, y + 22, 10, BLUE_D))
        e.append(T(x + 20, y + 22, no, 11, "#FFFFFF", 600, anchor="middle"))
        e.append(T(x + 44, y + 22, name, 13.5, INK, 600))
        for j, ln in enumerate(lines):
            e.append(T(x + 16, y + 58 + j * 20, ln, 11, INK2))
        if i < 6:
            e.append(L(x + 148, y + hgt / 2, x + 158 - 1, y + hgt / 2))
    gates = {0: "闸 1 · 找得对", 3: "闸 2 · 写得对", 5: "闸 3 · 跑得通", 6: "闸 4 · 敢不敢用"}
    for i, label in gates.items():
        e.append(T(52 + i * 158 + 74, 202, label, 10.5, BLUE, anchor="middle"))
    e.append(P(f"M600,{y + hgt}C600,{y + hgt + 42} 438,{y + hgt + 42} 438,{y + hgt + 2}", "#C08A2E", 1.3, "5 4"))
    e.append(T(519, y + hgt + 20, "不通过 → 回填错误重试", 11, "#8A5A12", anchor="middle"))

    # doc 链
    e.append(T(40, 372, "doc 链 · 知识库问答", 13, AMBER_D, 600))
    dsteps = [
        ("1", "权限裁剪", ["越权块排序前拿掉", "不进上下文、不进引用"], "闸 1 · 谁能看"),
        ("2", "混合检索", ["BM25 + 向量 + RRF", "阈值 0.58 余弦"], "闸 2 · 有没有料"),
        ("3", "受控生成", ["只喂召回块与元数据", "逐句带 [n]"], ""),
        ("4", "引用校验", ["[n] → chunk → 锚点", "假编号整段降级"], "闸 3 · 引得住"),
        ("5", "程序裁决", ["版本 / 权威度 / 生效区间", "同级两说并列"], "闸 4 · 听谁的"),
    ]
    dy = 406
    for i, (no, name, lines, gate) in enumerate(dsteps):
        x = 60 + i * 220
        e.append(R(x, dy, 200, hgt, AMBER_BG, AMBER_ST, rx=10))
        e.append(C(x + 20, dy + 22, 10, AMBER_D))
        e.append(T(x + 20, dy + 22, no, 11, "#FFFFFF", 600, anchor="middle"))
        e.append(T(x + 44, dy + 22, name, 13.5, INK, 600))
        for j, ln in enumerate(lines):
            e.append(T(x + 16, dy + 58 + j * 20, ln, 11, INK2))
        if gate:
            e.append(T(x + 100, dy - 12, gate, 10.5, AMBER_D, anchor="middle"))
        if i < 4:
            e.append(L(x + 200, dy + hgt / 2, x + 220 - 1, dy + hgt / 2))

    # 共用出口
    ay = 542
    e.append(R(40, ay, 1120, 92, GRAY_BG, GRAY_ST, rx=12))
    e.append(T(60, ay + 26, "两条链路共用的出口", 15, INK, 600))
    e.append(T(60, ay + 52, "结果卡 / 引用块 / 反问选项 / 拒答话术　·　审计 JSONL 只落 route / role / exit / latency，不落回答正文", 12, INK2))
    e.append(T(60, ay + 74, "服务层只搬运：闸门全在 ask() 与 KBAnswerer.ask() 里，不复制到 HTTP 层", 12, INK3))
    e.append(T(1140, ay + 46, "阶段 7 / 8", 11, INK3, anchor="end"))
    return wrap(W, 654, "".join(e))


def fig4():
    e = [header("04", "评测闭环：两把尺子，两套门禁，同一套纪律",
                "取数比结果集，问答比引用与忠实度；两边都不许「跑一遍看看」，没过即阻断")]

    def col(x, title, color, rows):
        e.append(T(x, 112, title, 14, color, 600))
        for i, (name, l1, l2) in enumerate(rows):
            y = 132 + i * 68
            last = i == len(rows) - 1
            e.append(R(x, y, 540, 56, "#FFFFFF", color if last else LINE, rx=10, sw=2 if last else 1))
            e.append(T(x + 16, y + 28, name, 13, INK, 600))
            e.append(T(x + 108, y + 20, l1, 11, INK2))
            e.append(T(x + 108, y + 40, l2, 10.5, INK3))
            if i < len(rows) - 1:
                e.append(L(x + 270, y + 56, x + 270, y + 68))

    col(40, "sql 链的尺子", BLUE_D, [
        ("题库", "111 合成 + 61 真实", "37 条带 gold，且全部业务确认"),
        ("跑全链路", "生成 → 校验 → 执行", "每条留 SQL 与结果集，不看模型自述"),
        ("判分", "结果集逐格比对优先", "LLM 只兜语义等价 SQL 与「该不该反问」"),
        ("门禁", "gate.py --offline 30 套", "准确 1.000 · 该拒 12/12 · 该问 11/11"),
    ])
    col(620, "doc 链的尺子", AMBER_D, [
        ("题库", "115 条，其中 real 10 条", "synthetic 91.3% 必须在结果卡上披露"),
        ("跑全链路", "检索 → 生成 → 核引用", "每条留引用编号与原文锚点"),
        ("判分", "引用命中程序断言", "忠实度走异族双裁 + 换序双判"),
        ("门禁", "kb_gate.py 结果卡", "T3 忠实度 FAIL 3 项，如实记、不调阈值"),
    ])
    e.append(P("M600,120L600,400", "#E3E9F1", 1, "4 4", head=False))

    # 共同纪律
    e.append(R(40, 416, 1120, 100, GRAY_BG, GRAY_ST, rx=12))
    e.append(T(60, 442, "同一套纪律（两边都写成了断言）", 14, INK, 600))
    rules = [
        ("合成占比", "synthetic > 40% 不得对外宣称准确率"),
        ("裁判异族", "裁判不得与生成侧同族，主副裁不同族"),
        ("换序双判", "同一对换顺序判两次，冲突记 tie"),
        ("门禁即阻断", "分数没过不许合并，不是「跑一遍看看」"),
    ]
    for i, (name, desc) in enumerate(rules):
        x = 60 + i * 274
        e.append(R(x, 460, 252, 44, "#FFFFFF", LINE, rx=8))
        e.append(T(x + 12, 476, name, 11.5, BLUE_D, 600))
        e.append(T(x + 12, 494, desc, 10, INK2))
    return wrap(W, 532, "".join(e))


FIGS = {"fig1": fig1, "fig2": fig2, "fig3": fig3, "fig4": fig4}
# PNG 只是给飞书文档用的中间产物，仓库里引用 SVG；换机器没有 Edge 时跳过 PNG 即可
EDGE = r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"
CHROME = r"C:\Program Files\Google\Chrome\Application\chrome.exe"


def find_browser():
    for p in (EDGE, CHROME):
        if os.path.exists(p):
            return p
    return None


def render(browser, svg_text, out_png, w, h, scale=2):
    html = (
        '<!doctype html><meta charset="utf-8">'
        "<style>html,body{margin:0;padding:0;background:#fff}svg{display:block}</style>"
        + svg_text
    )
    tmp = out_png.replace(".png", ".html")
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(html)
    subprocess.run(
        [
            browser, "--headless=new", "--disable-gpu", "--hide-scrollbars",
            f"--window-size={w},{h}", f"--force-device-scale-factor={scale}",
            f"--screenshot={out_png}", "file:///" + tmp.replace("\\", "/"),
        ],
        check=True, capture_output=True, timeout=120,
    )
    os.remove(tmp)


if __name__ == "__main__":
    here = os.path.dirname(os.path.abspath(__file__))
    want_png = "--png" in sys.argv
    browser = find_browser() if want_png else None
    if want_png and not browser:
        print("! 未找到 Edge/Chrome，跳过 PNG（仓库只依赖 SVG，飞书插图时才需要）")
        want_png = False
    for name, fn in FIGS.items():
        svg = fn()
        path = os.path.join(here, f"{name}.svg")
        with open(path, "w", encoding="utf-8") as f:
            f.write(svg)
        vb = svg.split('viewBox="0 0 ')[1].split('"')[0].split()
        w, h = int(vb[0]), int(vb[1])
        print(f"{name}.svg  {w}x{h}  {len(svg) // 1024} KB")
        if want_png:
            png = os.path.join(here, f"{name}.png")
            render(browser, svg, png, w, h)
            print(f"  -> {name}.png  {os.path.getsize(png) // 1024} KB")

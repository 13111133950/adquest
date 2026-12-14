# -*- coding: utf-8 -*-
"""生成架构图 SVG（4 张），并可用 Edge 渲染成 2x PNG。

设计规范（四张图共用，改一处即全改）：
  画布 1200 宽；标题 24/40 起；正文 13；节点标题 15-19；最小字号 11
  主色 BLUE，已实现 GREEN，知识库 AMBER，未实现统一灰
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
    e = [header("01", "分层骨架：五层主栈 + 一个横切知识库",
                "从上到下是一次查询穿过的地方；右侧知识库被四个层共同读取，不是任何一层的私有资产")]
    layers = [
        ("1", "交互层", "该不该答先确认 · 答案卡带口径 · 答不了就拒答", "阶段 5", "todo"),
        ("2", "智能层", "全链路唯一依赖模型的地方：检索 → 提示词 → 生成", "部分完成", "part"),
        ("3", "治理层", "白名单 · 方言禁用项 · 时间边界由代码算 · 三档暴露", "阶段 4", "todo"),
        ("4", "执行层", "sqlglot 方言重写 → DuckDB 真执行 → 结果集比对", "阶段 4", "todo"),
    ]
    top, hgt, gap = 100, 88, 20
    for i, (no, name, desc, st, kind) in enumerate(layers):
        y = top + i * (hgt + gap)
        e.append(R(40, y, 760, hgt, BLUE_BG, BLUE_ST, rx=12))
        e.append(C(76, y + 44, 15, BLUE_D))
        e.append(T(76, y + 44, no, 15, "#FFFFFF", 600, anchor="middle"))
        e.append(T(104, y + 34, name, 19, INK, 600))
        e.append(T(104, y + 62, desc, 13, INK2))
        e.append(pill(680, y + 31, 96, st, kind))
        if i < 3:
            e.append(L(420, y + hgt, 420, y + hgt + gap + 1))

    # 存储层：基座，横贯到知识库下方
    sy = top + 4 * (hgt + gap)
    e.append(R(40, sy, 1120, 120, DEEP_BG, DEEP_ST, rx=12))
    e.append(C(76, sy + 56, 15, BLUE_D))
    e.append(T(76, sy + 56, "5", 15, "#FFFFFF", 600, anchor="middle"))
    e.append(T(104, sy + 38, "存储层", 19, INK, 600))
    e.append(T(104, sy + 64, "只存数据与产物，不含任何判断逻辑", 13, INK2))
    e.append(
        T(1140, sy + 64, "全部可由脚本重建：gen_data.py → loader.py → build_index.py", 12, INK3, anchor="end")
    )
    cx = 104
    for label in ("adadm.duckdb", "data/*.csv · 22 表", "build/* · 全部派生品"):
        e.append(chip(cx, sy + 82, label))
        cx += len(label) * 7.2 + 32

    # 知识库
    kx, ky, kw, kh = 836, 100, 324, 412
    e.append(R(kx, ky, kw, kh, AMBER_BG, AMBER_ST, rx=14))
    e.append(T(kx + 24, ky + 34, "知识库", 18, AMBER_D, 600))
    e.append(T(kx + 24, ky + 58, "每层通用，不是某一层私有", 12, "#9A7433"))
    kb = [
        ("语义层", "184 字段 · 30 指标 · 三档暴露"),
        ("检索索引", "201 单元 · 1024 维向量"),
        ("评测题库", "111 条 · 基线已建"),
        ("模型配置", "四角色 · 升级需人工确认"),
    ]
    for i, (name, desc) in enumerate(kb):
        y = ky + 76 + i * 80
        e.append(R(kx + 16, y, kw - 32, 66, "#FFFFFF", AMBER_ST, rx=10))
        e.append(T(kx + 34, y + 24, name, 15, AMBER_D, 600))
        e.append(T(kx + 34, y + 46, desc, 12, INK2))

    # 虚线对准四个层的中心，表达「每层都读知识库」
    for i in range(4):
        cy = top + i * (hgt + gap) + hgt / 2
        e.append(P(f"M{806},{cy}L{kx},{cy}", "#DCCBAB", 1, "5 4", head=False))

    # 图例
    ly = 704
    e.append(C(48, ly, 4, GREEN))
    e.append(T(60, ly, "已实现", 11, INK3))
    e.append(C(140, ly, 4, BLUE))
    e.append(T(152, ly, "部分实现", 11, INK3))
    e.append(C(232, ly, 4, INK3))
    e.append(T(244, ly, "未实现", 11, INK3))
    e.append(P(f"M320,{ly}L352,{ly}", "#D9C9A8", 1, "4 4", head=False))
    e.append(T(362, ly, "知识库被读取", 11, INK3))
    e.append(L(452, ly, 484, ly))
    e.append(T(494, ly, "调用 / 数据流", 11, INK3))
    return wrap(W, 740, "".join(e))


def fig2():
    e = [header("02", "构建期：四路产物，同源派生",
                "所有下游只认 build/schema.json，不直接读 yaml——否则「未校验的文本」会被建进索引")]
    e.append(T(40, 122, "源", 12, INK3, 600))
    e.append(T(286, 122, "校验", 12, INK3, 600))
    e.append(T(530, 122, "唯一真相", 12, INK3, 600))
    e.append(T(790, 122, "派生", 12, INK3, 600))

    srcs = [
        ("表与字段定义", "semantic/tables.yaml", "184 字段"),
        ("指标口径定义", "semantic/metrics.yaml", "30 指标"),
        ("建表语句", "sql/schema.sql", "DDL"),
    ]
    for i, (name, path, meta) in enumerate(srcs):
        y = 150 + i * 90
        e.append(R(40, y, 210, 72, "#FFFFFF", LINE, rx=10))
        e.append(T(58, y + 26, name, 15, INK, 600))
        e.append(T(232, y + 26, meta, 10.5, INK3, anchor="end"))
        e.append(T(58, y + 50, path, 11, BLUE_D, mono=True))
        e.append(L(250, y + 36, 286, y + 36))

    e.append(R(286, 171, 200, 210, BLUE_BG, BLUE_ST, rx=12))
    e.append(T(386, 203, "语义层加载器", 16, INK, 600, anchor="middle"))
    e.append(T(386, 232, "强一致校验", 12, INK2, anchor="middle"))
    e.append(T(386, 252, "字段缺失 / 类型不符即报错", 11, INK3, anchor="middle"))
    e.append(T(386, 300, "semantic/loader.py", 11, BLUE_D, anchor="middle", mono=True))
    e.append(T(386, 330, "校验通过才产出", 11, GREEN, anchor="middle"))

    e.append(R(530, 201, 214, 150, "#FFFFFF", BLUE, rx=12, sw=2))
    e.append(T(637, 233, "运行时唯一真相", 16, BLUE_D, 600, anchor="middle"))
    e.append(T(637, 262, "build/schema.json", 11, INK, anchor="middle", mono=True))
    e.append(T(637, 288, "44 KB", 11, INK3, anchor="middle"))
    e.append(T(637, 312, "四处对齐的锚点", 11, INK3, anchor="middle"))
    e.append(L(486, 276, 530, 276))

    outs = [
        ("Hive DDL 派生器", "sql/schema_hive.sql", "gen_hive_ddl.py"),
        ("检索索引构建器", "build/retrieval_index.json", "201 单元 · 68 KB"),
        ("向量索引构建器", "build/vectors_*.json", "201 × 1024 · 2.6 MB"),
        ("可查 / 禁查清单", "build/whitelist.json", "163 可查 · 5 PII"),
    ]
    for i, (name, path, meta) in enumerate(outs):
        y = 140 + i * 80
        e.append(R(790, y, 370, 66, "#FFFFFF", LINE, rx=10))
        e.append(T(808, y + 24, name, 15, INK, 600))
        e.append(T(808, y + 46, path, 11, BLUE_D, mono=True))
        e.append(T(1142, y + 46, meta, 10.5, INK3, anchor="end"))
        e.append(P(f"M744,276C768,276 766,{y + 33} 790,{y + 33}"))

    # 回归守卫
    e.append(R(40, 486, 1120, 118, GRAY_BG, GRAY_ST, rx=12))
    e.append(T(60, 514, "回归守卫：改一处，四处对齐", 15, INK, 600))
    guards = [
        ("跨引擎一致性", "check_dialect.py", "7 / 7"),
        ("语义层强一致自测", "test_loader.py", "4 / 4"),
        ("四角色配置断言", "check_models.py", "6 / 6"),
    ]
    for i, (name, path, score) in enumerate(guards):
        x = 60 + i * 366
        e.append(R(x, 536, 330, 50, "#FFFFFF", LINE, rx=8))
        e.append(T(x + 16, 554, name, 12, INK2))
        e.append(T(x + 16, 572, path, 10.5, BLUE_D, mono=True))
        e.append(T(x + 314, 561, score, 15, GREEN, 600, anchor="end"))
    return wrap(W, 640, "".join(e))


def fig3():
    e = [header("03", "运行期：一条查询走完七步、四道闸",
                "七步里只有 ②③ 依赖模型，其余全是确定性代码——这就是「换更强的模型」替代不了任何一道闸的原因")]
    steps = [
        ("1", "语义检索", ["Top-K 候选单元", "retrieval/"], "done"),
        ("2", "提示词组装", ["静态摘要在最前", "保前缀缓存"], "todo"),
        ("3", "受控生成", ["Qwen4-35B-A3B", "失败不自动升级"], "todo"),
        ("4", "静态校验", ["白名单 · 方言", "时间边界"], "todo"),
        ("5", "自修复", ["回填错误重试", "≤ 2 轮"], "todo"),
        ("6", "双引擎执行", ["sqlglot → DuckDB", "真跑不靠自述"], "todo"),
        ("7", "结果自证", ["口径 + 扫描行数", "答不了就拒答"], "todo"),
    ]
    gates = {0: "闸 1 · 找得对", 3: "闸 2 · 写得对", 5: "闸 3 · 跑得通", 6: "闸 4 · 敢不敢用"}
    y, hgt = 186, 112
    for i, (no, name, lines, kind) in enumerate(steps):
        x = 39 + i * 162
        fill = BLUE_BG if kind == "done" else "#FFFFFF"
        stroke = BLUE if kind == "done" else LINE
        e.append(R(x, y, 150, hgt, fill, stroke, rx=10))
        e.append(C(x + 20, y + 22, 10, BLUE_D if kind == "done" else "#DCE3EC"))
        e.append(T(x + 20, y + 22, no, 11, "#FFFFFF" if kind == "done" else INK3, 600, anchor="middle"))
        e.append(T(x + 46, y + 22, name, 14, INK, 600))
        for j, ln in enumerate(lines):
            e.append(T(x + 16, y + 60 + j * 21, ln, 11, INK2))
        if i < 6:
            e.append(L(x + 150, y + hgt / 2, x + 162 - 1, y + hgt / 2))
        if i in gates:
            e.append(T(x + 75, 156, gates[i], 11, BLUE, anchor="middle"))
    # 回环
    e.append(P(f"M600,{y + hgt}C600,{y + hgt + 40} 438,{y + hgt + 40} 438,{y + hgt + 2}", "#C08A2E", 1.3, "5 4"))
    e.append(T(519, y + hgt + 50, "不通过 → 回填错误重试", 11, "#8A5A12", anchor="middle"))

    # 答案卡
    ay = 400
    e.append(R(40, ay, 1120, 76, AMBER_BG, AMBER_ST, rx=12))
    e.append(T(60, ay + 26, "答案卡", 15, AMBER_D, 600))
    e.append(T(60, ay + 52, "数字 · 用了哪版口径 · 扫描行数 · 哪一步是估算 · 为什么不能答", 12, INK2))
    e.append(T(1140, ay + 38, "阶段 5", 11, "#9A7433", anchor="end"))
    return wrap(W, 520, "".join(e))


def fig4():
    e = [header("04", "评测闭环：把「我觉得还行」变成门禁",
                "判分先比结果集，LLM 只兜语义等价与「该不该反问」；裁判必须与生成侧异族")]
    nodes = [
        ("题库", ["真实问法 ≥ 60%", "改写 30% · 合成 ≤ 40%", "eval/real_queries.yaml"]),
        ("跑全链路", ["生成 → 校验 → 执行", "每条留 SQL 与结果集", "不看模型自述"]),
        ("双判分", ["结果集比对优先", "LLM 兜底：异族 + 换序", "kappa ≥ 0.6"]),
        ("分数", ["执行准确率", "拒答准确率 · 幻觉率", "按题型分组报"]),
        ("门禁", ["准确率 ≥ 0.70", "执行通过率 ≥ 0.95", "未过即阻断合并"]),
    ]
    y, hgt = 160, 130
    for i, (name, lines) in enumerate(nodes):
        x = 40 + i * 186
        last = i == len(nodes) - 1
        e.append(R(x, y, 170, hgt, "#FFFFFF", BLUE if last else LINE, rx=10, sw=2 if last else 1))
        e.append(T(x + 20, y + 28, name, 16, INK, 600))
        for j, ln in enumerate(lines):
            e.append(T(x + 20, y + 60 + j * 21, ln, 11, INK2))
        if i < len(nodes) - 1:
            e.append(L(x + 170, y + hgt / 2, x + 186 - 1, y + hgt / 2))

    # 两个出口（门禁右侧）
    gx, gcy = 40 + 4 * 186, y + hgt / 2
    e.append(R(978, gcy - 56, 162, 50, GREEN_BG, GREEN_ST, rx=8))
    e.append(T(994, gcy - 41, "通过", 12, GREEN, 600))
    e.append(T(994, gcy - 23, "记录为基线，下次对比", 11, INK2))
    e.append(R(978, gcy + 6, 162, 50, "#FCEFEF", "#F3C9C9", rx=8))
    e.append(T(994, gcy + 21, "不通过", 12, "#A33A3A", 600))
    e.append(T(994, gcy + 39, "阻断合并，先修再跑", 11, INK2))
    e.append(P(f"M{gx + 170},{gcy}L{gx + 178},{gcy}L{gx + 178},{gcy - 31}L978,{gcy - 31}"))
    e.append(P(f"M{gx + 178},{gcy}L{gx + 178},{gcy + 31}L978,{gcy + 31}"))

    e.append(R(40, 366, 1120, 66, GRAY_BG, GRAY_ST, rx=10))
    e.append(T(60, 388, "回归门禁的意义", 13, INK, 600))
    e.append(T(60, 410, "不是「跑一遍看看」，而是「没过就不许合并」——把分数变成阻断条件，才叫门禁", 12, INK2))
    return wrap(W, 460, "".join(e))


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

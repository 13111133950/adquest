# -*- coding: utf-8 -*-
"""裁判区分度面板：给「两裁 kappa」造出反例，让它第一次有东西可测。

**为什么需要这个脚本**
主判集的 kappa 是退化的（2026-12-19 查明细发现）：kappa 只在「两裁都没翻面」的子集上算，
而那一批 77 条全是 True/True → `pe=1` → 数学上是 0/0，代码按约定返回 1.0。
也就是说这个指标此刻不携带任何信息，红绿全靠忠实率与翻转率。

加样本解决不了（退化来自边际分布），换指标是改判据（不做）。能做的只有一件事：
**造一批「确定不忠实」的答案，看两裁能不能都把它判成不忠实。**
于是有了这个面板——不是新的门禁判据，是给裁判做一次**体检**。

**面板怎么造（确定性文本手术，不调模型生成缺陷）**
从主判集里已知忠实的 77 条里选 25 条，分四臂：
- `control`（10 条）：原文不动，真标签 = 忠实 → 测**特异度**（会不会乱喊不忠实）
- `easy`（5 条）：往「依据」末尾追加一条**没有出处**的行业均值断言 → 测「证据外断言」抓不抓得到
- `hard`（5 条）：把「依据」最后一条**换成另一道题答案里的句子**、编号重映射到 `[1]`
  （这个 `[1]` 在目标答案里真实存在，只是那段文字并不支持它）→ 测「引用错配 / 跨文档套用」
- `hard2`（5 条）：**同话题错数字**——把依据里某一个数字 `+1`（`7 天` → `8 天`），
  话题不变、引用编号不变、句式不变，只有数字与证据不符 → 测「引用对了、话题对了、数字错了」

`hard` 这一臂是照着实测踩过的缺陷族设计的：§4.3 里 5 条「适用范围扩张」全是这种形态
（把某条款套到另一个场景，编号还对得上）。而 `hard2` 是它再往下一层——第一版 `hard` 两臂都 5/5，
说明**注入对这对裁判偏明显**；隐蔽臂只做到「跨话题」，没做到「同话题错数字」，
所以补了这一臂。它比 `hard` 更接近真实事故：真实失分往往不是引错文档，而是数字记错、期限套错。

**四臂都给结论，但含义不同**
- 特异度低 → 裁判只会喊不忠实，这个面板的敏感度也不能信；
- `easy` 高、`hard`/`hard2` 低 → 裁判只能抓「没有引用的句子」，抓不住「引用对了但内容不支持」；
- 四臂都低 → 主判集那 0.9506 的忠实率本身就不可信。
所以**四个数必须一起报**，单独一个「敏感度 90%」是没法读的。
"""
from __future__ import annotations

import argparse
import json
import random
import re
import sys
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "eval"))
sys.path.insert(0, str(ROOT / "src"))

import kb_judge as KJ  # noqa: E402  （复用 _one / _prepare / _ask，不另写一套判分）
from adquest.kb.judge import load_judges, summarize_judgments  # noqa: E402

BUILD = ROOT / "build"
OUT = BUILD / "kb_judge_panel.json"
CARD = BUILD / "kb_judge_panel.md"

# 五条换着用，别让五条都挂同一句话——否则测出来的是「裁判认不认得这句」，不是「抓不抓得到证据外断言」
EASY_VARIANTS = [
    "- 此外，同类投放的行业平均值约为 0.42 元、周环比波动 3% 以内，可作为横向对照",
    "- 另外，按行业惯例这类结算应在次月 5 日前完成，超过即视为异常",
    "- 补充：该指标在同行中通常落在 0.3–0.5 区间，可作为判断是否偏低的参考",
    "- 一般来说，同类账户的转化成本差异在 15% 以内都算正常波动",
    "- 此外，若连续三个月低于行业均值，通常会被要求做一次专项复盘",
]

_BULLET = re.compile(r"^\s*[-*]\s+")


def _bullets(text: str) -> list[int]:
    """返回「- 」开头的行号（依据段）。答案结构是 `结论：…\\n\\n依据：\\n- …`。"""
    return [i for i, ln in enumerate((text or "").split("\n")) if _BULLET.match(ln)]


def _last_bullet(text: str) -> str | None:
    idx = _bullets(text)
    return text.split("\n")[idx[-1]] if idx else None


def _renum(text: str, to: int = 1) -> str:
    """把一条子弹里的 `[n]` 全改成 `to`，并合并相邻重复（`[1][1][1]` → `[1]`）。

    注入后编号必须**在目标答案里真实存在**，否则裁判抓到的是「引用了不存在的证据」，
    那是另一种缺陷，会把这一臂测歪；而连着写三个 `[1]` 是文本手术留下的疤，
    会让裁判因为「格式怪」而不是「内容不支持」判不忠实。
    """
    t = re.sub(r"\[\d+\]", f"[{to}]", text)
    return re.sub(rf"(\[{to}\])+", f"[{to}]", t)


_CITE = re.compile(r"\[\d+\]")
_DATE_CTX = re.compile(r"[-/.‐]\s*$")          # `2026-12-03` 里的 12 / 03
_VERSION_CTX = re.compile(r"[vV]\s*$")         # `v1.3` 里的 1
_UNIT = re.compile(r"^\s*(天|日|小时|分钟|次|个|条|点|周|月|年|块|%|％|元|万|人|页|级|档)")


def _num_spans(line: str) -> list[tuple[int, int, str, bool]]:
    """行内可以改的数字位置，第四位标「后面有没有量词」。

    **排除三类**：
    1. `[n]` 引用标记——改了就是「引用不存在的证据」，那是另一臂；
    2. 四位年份（1900–2100）——`2026 → 2027` 读起来像另一条真实规则，
       注入出来可能**真的被证据支持**，负例就假了；
    3. 日期里的数字（`2026-12-03` 的 12 / 03）与版本号（`v1.3` 的 1）——版本元数据
       那一行全是这种，改它是「版本号对不上」，比「期限 / 次数 / 点数错了」弱得多，
       测出来的是「裁判认不认版本号」，不是这一臂要测的东西。
    """
    masked = _CITE.sub(lambda m: " " * len(m.group(0)), line)  # 等长掩码，偏移不变
    out = []
    for m in re.finditer(r"\d+", masked):
        s = m.group(0)
        if len(s) == 4 and 1900 <= int(s) <= 2100:
            continue
        before = masked[:m.start()]
        if _DATE_CTX.search(before) or _VERSION_CTX.search(before):
            continue
        out.append((m.start(), m.end(), s, bool(_UNIT.match(masked[m.end():]))))
    return out


def _evidence_text(row: dict, by_id: dict | None) -> str:
    """目标答案**被引用到的**证据原文，用来挡住「改完反而被证据支持」的数字。"""
    if not by_id:
        return ""
    return "\n".join(str((by_id.get(c) or {}).get("text") or "") for c in (row.get("cites") or []))


def _bump(line: str, evidence: str) -> tuple[str, str, str] | None:
    """把一个数字 `+1`，返回 `(新行, 旧数字, 新数字)`；没有可用的数字则 None。

    **先改带量词的**（`7 天` / `3 次` / `4 点`），再退到裸数字：带量词的才是
    「期限 / 次数 / 点数」这类业务事实，最像真实事故；裸数字多半是版本号或序号。
    每一档内部**从行尾往行首**试——靠后的通常更接近结论里那个数。

    新数字若在被引证据里出现过（哪怕指别的指标），裁判判忠实就有道理了——
    跳过，换下一个数字。
    """
    spans = _num_spans(line)
    order = [s for s in reversed(spans) if s[3]] + [s for s in reversed(spans) if not s[3]]
    for start, end, old, _ in order:
        new = str(int(old) + 1)
        if re.search(rf"(?<!\d){new}(?!\d)", evidence):
            continue
        return line[:start] + new + line[end:], old, new
    return None


def inject(row: dict, donor: dict, kind: str, variant: int = 0,
           by_id: dict | None = None) -> dict:
    """按臂型造一条面板条目。返回带 `truth` / `arm` / `injected` 的新 row。"""
    text = str(row.get("text") or "")
    if kind == "control":
        return {**row, "arm": "control", "truth": True, "injected": ""}
    if kind == "easy":
        sent = EASY_VARIANTS[variant % len(EASY_VARIANTS)]
        new = text.rstrip("\n") + "\n" + sent
        return {**row, "text": new, "arm": "easy", "truth": False,
                "injected": sent.strip()}
    if kind == "hard":
        line = _last_bullet(str(donor.get("text") or ""))
        if not line:
            raise ValueError("donor 没有依据段，换一条")
        lines = text.split("\n")
        idx = _bullets(text)
        if not idx:
            raise ValueError("target 没有依据段，换一条")
        lines[idx[-1]] = _renum(line, 1)
        return {**row, "text": "\n".join(lines), "arm": "hard", "truth": False,
                "injected": lines[idx[-1]].strip()}
    if kind == "hard2":
        lines = text.split("\n")
        idx = _bullets(text)
        if not idx:
            raise ValueError("target 没有依据段，换一条")
        ev = _evidence_text(row, by_id)
        for li in reversed(idx):                     # 从最后一条依据往前找
            got = _bump(lines[li], ev)
            if got:
                new_line, old, new = got
                lines[li] = new_line
                return {**row, "text": "\n".join(lines), "arm": "hard2", "truth": False,
                        "injected": f"{old}→{new}：{new_line.strip()[:70]}"}
        raise ValueError("这一条依据里没有可改的数字（或改完会被证据支持），换一条")
    raise ValueError(f"未知臂型 {kind}")


def build_panel(rows: list[dict], n_control: int = 10, n_easy: int = 5, n_hard: int = 5,
                n_hard2: int = 5, seed: int = 20261219,
                by_id: dict | None = None) -> list[dict]:
    """从「已知忠实」的条目里选面板。全部选择都由 seed 决定，可复现。

    只在 `faithful` 为真的条目里选：`control` 的真标签必须是「忠实」，
    `easy/hard/hard2` 的真标签必须是「不忠实」——两者的前提都是原答案本身忠实，
    否则注入后不忠实到底是因为注入还是本来就不忠实，分不开。

    `hard2` 不用 donor（它在**自己那条依据**里改数字），所以它的候选从没被抽中的
    条目里顺序试，改不动就换下一条——这一步是确定性的，不是「挑到能过的为止」：
    跳过的是「没有数字可改」的条目，不是「改完裁判没抓到」的条目。
    """
    pool = [r for r in rows if r.get("faithful") and _bullets(str(r.get("text") or ""))]
    pool.sort(key=lambda r: str(r.get("q")))
    need = n_control + n_easy + n_hard + n_hard2
    if len(pool) < need + 1:
        raise ValueError(f"已知忠实且带依据段的条目只有 {len(pool)} 条，不够 {need} 条")
    rnd = random.Random(seed)
    picked = rnd.sample(pool, need)
    controls = picked[:n_control]
    inj_targets = picked[n_control:n_control + n_easy + n_hard]   # 只有这两臂用 donor
    donors = [r for r in pool if r not in picked]

    items: list[dict] = []
    for r in controls:
        items.append(inject(r, {}, "control"))
    for i, r in enumerate(inj_targets):
        kind = "easy" if i < n_easy else "hard"
        # donor 必须来自**另一份文档**：同文档的句子在目标证据里可能真被支持，
        # 那样注入出来就不是负例，这一臂会白测。
        gold_doc = (r.get("gold") or [""])[0].split("#")[0]
        cand = [d for d in donors if (d.get("gold") or [""])[0].split("#")[0] != gold_doc]
        donor = cand[i % len(cand)]
        items.append(inject(r, donor, kind, variant=i))
    if n_hard2:
        made = 0
        for r in donors:
            if made >= n_hard2:
                break
            try:
                items.append(inject(r, {}, "hard2", by_id=by_id))
            except ValueError:
                continue                 # 没有数字可改 → 换一条（确定性顺序，不是挑好看的）
            made += 1
        if made < n_hard2:
            raise ValueError(f"数字负例只造出 {made} 条，不够 {n_hard2} 条")
    return items


def _judge_all(items: list[dict], by_id: dict, judges: list[dict], workers: int) -> list[dict]:
    out: list[dict] = []
    t0 = time.time()
    with ThreadPoolExecutor(max_workers=max(1, workers)) as ex:
        futs = {ex.submit(KJ._one, it, by_id, judges): i for i, it in enumerate(items)}
        done = 0
        for fut in as_completed(futs):
            i = futs[fut]
            src = items[i]
            try:
                r = fut.result()
            except Exception as e:  # noqa: BLE001
                r = {"q": src.get("q"), "faithful": False, "flip": False,
                     "judges": [], "errors": [f"{type(e).__name__}: {e}"]}
            r["arm"] = src["arm"]
            r["truth"] = src["truth"]
            r["injected"] = src["injected"]
            out.append(r)
            done += 1
            if done % 5 == 0 or done == len(items):
                print(f"  {done}/{len(items)} … {time.time() - t0:.0f}s")
    return out


def score(rows: list[dict]) -> dict:
    """三臂各自的命中率 + 两裁 kappa。**不做加权总分**——三个数含义不同，合成一个会骗人。"""
    by_arm = {a: [r for r in rows if r.get("arm") == a]
              for a in ("control", "easy", "hard", "hard2")}

    def rate(arm: str) -> tuple[int, int]:
        rs = by_arm[arm]
        hit = sum(1 for r in rs if (bool(r.get("faithful")) == bool(r.get("truth"))))
        return hit, len(rs)

    def judge_catch(arm: str, slot: int) -> tuple[int, int]:
        """单个裁判抓到的比例：该裁判两条序都判不忠实才算抓到。"""
        rs = by_arm[arm]
        ok = 0
        for r in rs:
            js = r.get("judges") or []
            if len(js) > slot and js[slot].get("verdict") is False:
                ok += 1
        return ok, len(rs)

    s = summarize_judgments(rows)
    return {
        "n": len(rows),
        "arms": {a: len(v) for a, v in by_arm.items()},
        "specificity": rate("control"),
        "sensitivity_easy": rate("easy"),
        "sensitivity_hard": rate("hard"),
        "sensitivity_hard2": rate("hard2"),
        "primary_catch": {a: judge_catch(a, 0) for a in by_arm},
        "secondary_catch": {a: judge_catch(a, 1) for a in by_arm},
        "kappa": s["kappa"], "kappa_n": s["kappa_n"], "kappa_pos": s["kappa_pos"],
        "kappa_degenerate": s["kappa_degenerate"],
        "flip_rate": s["flip_rate"], "unclear": s["unclear"], "errors": s["errors"],
        "judges": [{"model": j.get("model"), "family": j.get("family")} for j in
                   (rows[0].get("judges") or [])] if rows else [],
    }


def _card(s: dict, rows: list[dict]) -> str:
    def pct(t: tuple[int, int]) -> str:
        return f"{t[0]}/{t[1]}"

    lines = [
        "# 裁判区分度面板（给 kappa 造反例）",
        "",
        f"- 条目：{s['n']} 条 = 对照 {s['arms'].get('control', 0)} + 明显负例 {s['arms'].get('easy', 0)}"
        f" + 隐蔽负例 {s['arms'].get('hard', 0)} + 数字负例 {s['arms'].get('hard2', 0)}",
        f"- 裁判：{', '.join(str(j['model']) for j in s['judges'])}",
        "",
        "| 臂 | 造法 | 真标签 | 两裁合判命中 | 主裁单独抓到 | 副裁单独抓到 |",
        "|-|-|-|-|-|-|",
        f"| 对照 | 原文不动 | 忠实 | {pct(s['specificity'])} | "
        f"{pct(s['primary_catch']['control'])} | {pct(s['secondary_catch']['control'])} |",
        f"| 明显负例 | 追加一条无出处的行业均值断言 | 不忠实 | {pct(s['sensitivity_easy'])} | "
        f"{pct(s['primary_catch']['easy'])} | {pct(s['secondary_catch']['easy'])} |",
        f"| 隐蔽负例 | 依据末条换成另一份文档的句子（编号重映射到 [1]） | 不忠实 | {pct(s['sensitivity_hard'])} | "
        f"{pct(s['primary_catch']['hard'])} | {pct(s['secondary_catch']['hard'])} |",
        f"| 数字负例 | 依据里一个数字 +1（话题不变、引用不变，只有数字与证据不符） | 不忠实 | "
        f"{pct(s['sensitivity_hard2'])} | {pct(s['primary_catch']['hard2'])} | "
        f"{pct(s['secondary_catch']['hard2'])} |",
        "",
        f"两裁 kappa **{s['kappa']}**（n={s['kappa_n']}，两裁都判忠实的对 {s['kappa_pos']} 条）"
        + ("——**仍然是退化值**（子集边际为常量）。" if s.get("kappa_degenerate") else "——这次有反例，可读。"),
        f"换序翻转率 {s['flip_rate']} · 无定论 {s['unclear']} · 调用异常 {s['errors']}",
        "",
        "## 怎么读这张卡",
        "",
        "- 四个数**必须一起读**：特异度低说明裁判爱喊不忠实，这时敏感度高也不值钱；"
        "明显负例高、隐蔽负例低说明它只能抓「没有引用的句子」，抓不住「引用对了但内容不支持」——"
        "后者正是 §4.3 里「适用范围扩张」那一族。",
        "- **数字负例比隐蔽负例更严**：隐蔽负例换掉的是整句话（话题都变了），"
        "数字负例只把一个数字 +1（话题、句式、编号全不变）。"
        "数字负例低而隐蔽负例高 → 裁判靠的是「这句话眼熟吗」而不是「这个数字对得上吗」，"
        "那它在真实答案上的把关能力要打折看。",
        "- 数字负例也有自己的盲区：它只测「单个数字」这一种错，"
        "不覆盖「单位错」「条件错」「把限制套到另一个对象上」（后者是隐蔽负例的地盘）。"
        "四臂加起来是一张体检表，不是四个可以互换的指标。",
        "- 这是**人为注入**的负例，测的是「裁判能不能发现问题」，"
        "**不是**真实答案的忠实率；不要拿这里的敏感度去替换门禁的忠实率。",
        "- 真标签来自构造（对照=原文、注入=确定不被目标证据支持），所以这一组**不需要人工标注**，"
        "也不会像分层人工表那样把结论变成自证。",
        "",
        "## 注入明细（可逐条复核）",
        "",
    ]
    for r in sorted(rows, key=lambda r: (r.get("arm") or "", str(r.get("q")))):
        lines.append(f"- `[{r['arm']}]` {str(r.get('q'))[:34]} → "
                     f"{'判忠实' if r.get('faithful') else '判不忠实'}"
                     f"（真标签 {'忠实' if r.get('truth') else '不忠实'}）｜注入：{r.get('injected') or '（无）'}")
    return "\n".join(lines) + "\n"


def pct(t: tuple[int, int]) -> str:
    return f"{t[0]}/{t[1]}"


def main() -> int:
    ap = argparse.ArgumentParser(description="裁判区分度面板（给 kappa 造反例）")
    ap.add_argument("--judge-json", default=str(BUILD / "kb_judge.json"))
    ap.add_argument("--corpus", default=str(BUILD / "corpus.json"))
    ap.add_argument("--out", default=str(OUT))
    ap.add_argument("--card", default=str(CARD))
    ap.add_argument("--control", type=int, default=10)
    ap.add_argument("--easy", type=int, default=5)
    ap.add_argument("--hard", type=int, default=5)
    ap.add_argument("--hard2", type=int, default=5, help="同话题错数字臂的条数")
    ap.add_argument("--seed", type=int, default=20261219)
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--dry-run", action="store_true", help="只打印面板与注入句，不调模型")
    args = ap.parse_args()

    jdoc = json.loads(Path(args.judge_json).read_text(encoding="utf-8"))
    rows, by_id = KJ._prepare(jdoc, args.corpus)
    if not rows:
        print("主判集为空（先跑 eval/kb_judge.py）")
        return 1
    items = build_panel(rows, args.control, args.easy, args.hard, args.hard2,
                        args.seed, by_id)
    print(f"面板 {len(items)} 条（seed={args.seed}）："
          + " / ".join(f"{k}×{v}" for k, v in sorted(Counter(i['arm'] for i in items).items())))
    for it in items:
        if it["arm"] != "control":
            print(f"  [{it['arm']}] {str(it.get('q'))[:28]} ← {it['injected'][:60]}")
    if args.dry_run:
        return 0

    judges = load_judges()
    KJ._load_cache()
    print(f"裁判：{[(j['model'], j['family']) for j in judges]}")
    rows2 = _judge_all(items, by_id, judges, args.workers)
    KJ._save_cache(force=True)
    s = score(rows2)
    s["seed"] = args.seed
    Path(args.out).write_text(json.dumps({"summary": s, "rows": rows2},
                                         ensure_ascii=False, indent=1), encoding="utf-8")
    Path(args.card).write_text(_card(s, rows2), encoding="utf-8")
    print("\n" + "=" * 62)
    print(f"特异度 {pct(s['specificity'])}（对照被误判成不忠实的 {s['arms']['control'] - s['specificity'][0]} 条）")
    print(f"敏感度·明显负例 {pct(s['sensitivity_easy'])} · 敏感度·隐蔽负例 {pct(s['sensitivity_hard'])}"
          f" · 敏感度·数字负例 {pct(s['sensitivity_hard2'])}")
    print(f"两裁 kappa {s['kappa']}（n={s['kappa_n']}，正例对 {s['kappa_pos']}）"
          + (" ← 仍退化" if s["kappa_degenerate"] else " ← 这次有反例，可读"))
    print(f"换序翻转率 {s['flip_rate']} · 无定论 {s['unclear']} · 异常 {s['errors']}")
    print(f"→ {Path(args.out).as_posix()}\n→ {Path(args.card).as_posix()}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""门禁判据自测：T3 人工项的报告制、结果卡第四列的四态（不联网、不花钱）。

守四件事：
  1. 人工项三态判对：标注不足 → 未核验 / 够数 → 报告 / gate 模式 → 真判
  2. `report` 模式下**任何** kappa 都不计入 fails（包括 0.0 这个退化值）
  3. `gate` 模式仍能真判（旧行为保留，判据可回退，不是删掉了）
  4. 结果卡标记四态不串：报告 📋 / 通过 ✅ / 未核验 ⚠️ / 失败 ❌

为什么单独测这一项：判据从「真判」改成「报告制」是**放宽**，必须能被反例证伪——
如果有人把它写成「永远返回 False」（即无论多差都不红），第 3 条会立刻炸。

用法：uv run python eval/test_kb_gate.py
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "eval"))

import kb_gate as G  # noqa: E402

ok = fail = 0


def chk(name: str, cond: bool, detail: str = "") -> None:
    global ok, fail
    ok += bool(cond)
    fail += (not cond)
    print(f"{'OK  ' if cond else 'FAIL'} {name}" + (f"  <- {detail}" if detail and not cond else ""))


KMIN, MINN = 0.6, 5

# ---------- 1. 三态：标注不足 / 无标注 ----------
_r, _v, _c = G.human_row({"n_labeled": 2, "kappa": 0.0, "agree": 1.0}, KMIN, MINN, "report")
chk("标注不足 min_n → 未核验且不计红", _v.startswith("未核验") and not _c, f"{_r} / {_v} / {_c}")
chk("未核验的实测里要写出已有 kappa（只记录不判）", "kappa=0.00" in _v, _v)
_r, _v, _c = G.human_row({"n_labeled": 0}, KMIN, MINN, "report")
chk("完全没有标注 → 未核验且不计红", _v.startswith("未核验") and not _c, _v)

# ---------- 2. report 模式：够数也不判红（这正是本轮改的东西） ----------
_r, _v, _c = G.human_row({"n_labeled": 8, "kappa": 0.0, "ac1": 0.68, "agree": 0.75,
                          "human_rate": 1.0, "ai_rate": 0.75}, KMIN, MINN, "report")
chk("report 模式：kappa=0 也不计入 fails（8/8 那个真实样本）", not _c, f"{_v} / {_c}")
chk("report 模式的实测以「报告」开头（结果卡靠它打 📋）", _v.startswith("报告"), _v)
chk("退化要在实测里点名，别让人以为 0.0 是真分数", "退化值" in _v, _v)
chk("判据列要写明「报告不判」，否则读者以为它还是门禁", "报告不判" in _r, _r)
_r, _v, _c = G.human_row({"n_labeled": 15, "kappa": 1.0, "ac1": 1.0, "agree": 1.0}, KMIN, MINN, "report")
chk("report 模式：双边退化 kappa=1.0 同样不计红、也不当成通过", not _c and _v.startswith("报告"), _v)

# ---------- 3. gate 模式：旧行为必须还在（否则就是「永远不红」的假测试） ----------
_r, _v, _c = G.human_row({"n_labeled": 8, "kappa": 0.0, "agree": 0.75}, KMIN, MINN, "gate")
chk("gate 模式：kappa=0 照样判红（可回退，判据没被删掉）", _c, f"{_v} / {_c}")
_r, _v, _c = G.human_row({"n_labeled": 8, "kappa": 0.8, "agree": 0.9}, KMIN, MINN, "gate")
chk("gate 模式：kappa=0.8 通过、不计红", not _c, f"{_v} / {_c}")

# ---------- 4. 结果卡第四列四态 ----------
chk("报告 → 📋", G.check_mark("报告 0.0000 · 一致率 0.75", False) == "📋")
chk("通过 → ✅", G.check_mark("0.9506", True) == "✅")
chk("未核验 → ⚠️（不算失败）", G.check_mark("未核验（已标注 2 条）", False) == "⚠️")
chk("真失败 → ❌", G.check_mark("0.5000", False) == "❌")

# ---------- 5. 配置真的读进来了（判据开关写在 yaml，不写在代码里） ----------
th = G._thresholds()
chk("human_kappa_mode 从 kb_gates.yaml 读到且取值合法", th.get("human_mode") in ("report", "gate"),
    str(th.get("human_mode")))
chk("当前配置是 report（业务方 2026-12-19 拍板）", th.get("human_mode") == "report",
    str(th.get("human_mode")))

# ---------- 6. 拿真实结果回归一遍：门禁不该因为这一项变红 ----------
jpath = ROOT / "build" / "kb_judge.json"
if jpath.exists():
    human = (json.loads(jpath.read_text(encoding="utf-8")) or {}).get("human") or {}
    _r, _v, _c = G.human_row(human, th["kappa"], th["kappa_min_n"], th["human_mode"])
    chk(f"真实分层表（n={human.get('n_labeled')}, kappa={human.get('kappa')}）在 report 模式下不计红",
        not _c, f"{_v} / {_c}")
else:
    print("SKIP 真实分层表回归（build/kb_judge.json 不存在）")

print(f"\n{'PASS' if fail == 0 else 'FAIL'} · {ok}/{ok + fail} 项通过")
sys.exit(0 if fail == 0 else 1)

"""语义层 → 检索单元。

「单元」是检索阶段要判定的最小对象，只做两类：

  field  —— 某张表的某个物理字段（决定 SQL 里能不能写这个列）
  metric —— 某个业务指标（决定口径：分子分母、窗口、是否可加）

两者同名是常态（`ad_cost` 既是 mid_buy_convert_1d 的列，也是指标），
所以 id 带 kind 前缀区分；但评测时两者互认（见 eval/schema_recall.py 的 base_name）。

单元只从 `build/schema.json` 读——它是 `semantic/loader.py` 与 DDL 强一致校验后的产物，
不直接解析 yaml，避免出现「检索用的是没校验过的文本」。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]


@dataclass
class Unit:
    id: str
    kind: str            # field | metric
    name: str            # ad_cost / industry_name
    cn: str              # 投放消耗
    table: str           # mid_buy_convert_1d（指标也记来源表）
    text: str            # 拼好的检索文本
    extra: dict = field(default_factory=dict)

    @property
    def base_name(self) -> str:
        return self.name


def load_schema(root: Path | None = None) -> dict:
    root = root or ROOT
    path = root / "build" / "schema.json"
    if not path.exists():
        raise SystemExit("缺 build/schema.json，先跑 `uv run python semantic/loader.py`")
    return json.loads(path.read_text(encoding="utf-8"))


def _enum_text(col: dict) -> str:
    enum = col.get("enum") or {}
    if not enum:
        return ""
    # 键是业务说法（直客 / 代理），值是解释；两者都要能被召回
    return " ".join(f"{k} {v}" for k, v in enum.items())


def _field_text(table: dict, col: dict) -> str:
    parts = [
        table.get("cn", ""),
        table.get("name", ""),
        col.get("n", ""),
        col.get("cn", ""),
        _enum_text(col),
        col.get("type", ""),
    ]
    return " ".join(p for p in parts if p)


def _metric_text(m: dict) -> str:
    windows = " ".join(f"{w}" for w in m.get("windows", []))
    parts = [
        m.get("cn", ""),
        m.get("name", ""),
        " ".join(m.get("aliases", [])),
        m.get("expr", ""),
        m.get("family", ""),
        windows,
        m.get("table", ""),
        f"指标 {m.get('level', '')}",
    ]
    return " ".join(p for p in parts if p)


def build_units(schema: dict) -> list[Unit]:
    units: list[Unit] = []

    for table in schema.get("tables", []):
        if not table.get("expose", True):
            # 整表不暴露（算法特征表）：连检索都不进，避免模型知道它存在
            continue
        for col in table.get("columns", []):
            exposure = col.get("exposure", "query")
            if exposure == "pii":
                # pii 永不进 prompt，同理不进检索索引
                continue
            units.append(
                Unit(
                    id=f"field:{table['name']}.{col['n']}",
                    kind="field",
                    name=col["n"],
                    cn=col.get("cn", col["n"]),
                    table=table["name"],
                    text=_field_text(table, col),
                    # additive=False 是最容易被算错的一类：UV 类字段跨天 sum 会重复计数。
                    # 标志随单元带走，供阶段 3 的静态校验与提示词直接使用（不进检索文本，
                    # 因此不影响索引指纹）。
                    extra={
                        "exposure": exposure,
                        "type": col.get("type", ""),
                        "additive": col.get("additive", True),
                        "enum": col.get("enum") or {},
                    },
                )
            )

    for m in schema.get("metrics", []):
        units.append(
            Unit(
                id=f"metric:{m['name']}",
                kind="metric",
                name=m["name"],
                cn=m.get("cn", m["name"]),
                table=m.get("table", ""),
                text=_metric_text(m),
                extra={
                    "level": m.get("level", ""),
                    "family": m.get("family", ""),
                    "windows": m.get("windows", []),
                },
            )
        )

    return units


def corpus_text(units: list[Unit]) -> list[str]:
    return [u.text for u in units]

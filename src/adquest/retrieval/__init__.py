"""检索层：Schema 语义检索（阶段 2）。

模块划分：
  units.py  —— 语义层 → 检索单元（field / metric）
  bm25.py   —— 零模型基线：中文 bigram BM25
  hybrid.py —— 向量 + RRF 融合 + rerank（阶段 2 第二档，按基线结果决定是否启用）
"""

from .units import Unit, build_units, load_schema, corpus_text

__all__ = ["Unit", "build_units", "load_schema", "corpus_text"]

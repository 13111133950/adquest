#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""云端发布启动前准备：造数 → 入仓 → 语义层 → 云端向量缓存。**本地开发不要跑**。

为什么现场重建而不随包上传：
  - data/ / build/ / *.duckdb 全在 .gitignore 里，发布工具又会排除 build output；
  - 造数是秒级且确定性的（Dockerfile 已是这个顺序），重跑比搬运可靠。

顺序不能换：semantic/loader.py 用 read_only 连库校验，必须排在 load.py 之后。
向量缓存用云端 text-embedding-v4（按 10 条分批），文件名带模型名与维度，
符合 no_mixed_vectors——换模型必然换文件，不会混入本地 ollama 的旧向量。

用法（只在上云 startCmd 里）：
  ADQUEST_EMBED_BACKEND=cloud DASHSCOPE_API_KEY=<小额专用 key> python scripts/cloud_prep.py
脚本会拒绝在本地默认配置下运行，防止用本地 key 建出云端向量缓存。
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def run(label: str, *args: str) -> None:
    print(f"\n=== {label} ===", flush=True)
    cmd = [sys.executable, *args]
    proc = subprocess.run(cmd, cwd=ROOT, check=False)
    if proc.returncode:
        raise SystemExit(f"{label} 失败（exit {proc.returncode}），启动中止")


def main() -> None:
    # 防误用：本地跑会拿本地 key 建云端缓存，既花钱又把两套配置搅在一起。
    # 必须显式给云端环境变量，不读 config/.env（它的 setdefault 会带进本地 key）。
    if os.environ.get("ADQUEST_EMBED_BACKEND", "").strip().lower() != "cloud":
        raise SystemExit("cloud_prep 仅供云端：请先设 ADQUEST_EMBED_BACKEND=cloud")
    if not os.environ.get("DASHSCOPE_API_KEY"):
        raise SystemExit(
            "cloud_prep 要求环境变量注入云端专用 DASHSCOPE_API_KEY；"
            "不要用 config/.env 里的本地 key"
        )

    run("1/4 造数", "scripts/gen_data.py")
    run("2/4 入仓", "scripts/load.py")
    run("3/4 语义层", "semantic/loader.py")
    run("4/4 云端向量缓存", "-c", (
        "from adquest.retrieval import build_units, corpus_text, load_schema; "
        "from adquest.retrieval.hybrid import load_or_build_vectors; "
        "v = load_or_build_vectors(corpus_text(build_units(load_schema()))); "
        "print('vectors:', len(v), 'dim:', len(v[0]))"
    ))
    print("\n上云准备完成，可启动服务。", flush=True)


if __name__ == "__main__":
    main()

#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""发布前准备：把本地已生成的核心产物收进 deploy_data/，供沙箱秒级启动。

为什么不是现场造数：沙箱排除 build/，且云端向量要 21 次 API 超过 60s 启动超时。
所以本地先跑一次 `cloud_prep.py`（造数 + 云端向量），再跑本脚本收拢，发布时 cp 回去。

用法（本地）：
    ADQUEST_EMBED_BACKEND=cloud DASHSCOPE_API_KEY=<云端key> python scripts/cloud_prep.py
    python scripts/deploy_prep.py
"""
from __future__ import annotations

import shutil
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BUILD = ROOT / "build"
OUT = ROOT / "deploy_data"

# 运行时必需的产物：库 + 语义层三件套 + 向量缓存（沙箱排除 build/，故放这里）
FILES = [
    (ROOT / "adquest.duckdb", OUT / "adquest.duckdb"),
    (BUILD / "schema.json", OUT / "schema.json"),
    (BUILD / "whitelist.json", OUT / "whitelist.json"),
    (BUILD / "denylist.json", OUT / "denylist.json"),
    (BUILD / "vectors_text-embedding-v4_1024.json", OUT / "vectors_text-embedding-v4_1024.json"),
]


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    for src, dst in FILES:
        if not src.exists():
            raise SystemExit(f"缺产物 {src}；先跑 scripts/cloud_prep.py 生成")
        shutil.copy2(src, dst)
        print(f"  {src.relative_to(ROOT)} -> {dst.relative_to(ROOT)} ({dst.stat().st_size:,} B)")
    print(f"\ndeploy_data/ 就绪（{len(FILES)} 个文件）。duckdb 不入库，发布时随目录上传。")


if __name__ == "__main__":
    main()

#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""语料 front matter 自检（项目二知识库路径 · 阶段 0 起）。

为什么要有这个脚本，而不是靠人在写语料时自觉：

  `scripts/gen_caliber.py` 校验的是「corpus 不许承载指标口径」，它不校验
  语料本身声明得全不全。两份校验管两件事：那边管**不许写什么**，这边管**必须写什么**。

必须写的（缺一条，下游就会静默失效）：

  kind          —— 决定它是政策 / 流程 / FAQ；写错就没法按类型裁权限，也会让
                   阶段 4 的权威度裁决失去分类依据。
  doc_id        —— 引用与段落锚点的定址依据，重复了引用会指错文档。
  version       —— 阶段 4 的冲突裁决要按版本比；缺了就无法判「哪版更新」。
  effective_from—— 冲突裁决的时间维度；`authority` 只管谁更权威，管不了谁更晚。
  authority     —— 权威度分层用的键，必须落在已知四级里，拼错等于没写。
  acl           —— 阶段 5 的权限裁剪依据；缺了这条语料会被当「谁都能看」。
                   这是最危险的一种缺失：不会报错，只会泄漏。

用法：
    uv run python scripts/check_corpus.py           # 只校验
    uv run python scripts/check_corpus.py --stats   # 校验 + 打语料统计表
"""

from __future__ import annotations

import argparse
import re
import sys
from collections import Counter
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
CORPUS = ROOT / "corpus"

ALLOWED_KINDS = ("policy", "flow", "faq")
# 与 docs/corpus_manifest.md 第三节的四级一致。语料里写了别的，就是分层失效。
ALLOWED_AUTHORITY = ("财务发版", "数据治理委员会", "数据研发组", "业务文档")
# 权限域取值。新增域要同时改这里与 manifest，否则裁剪逻辑会拿到未知域。
ALLOWED_ACL = ("投放", "财务结算", "审核", "算法", "运营")

REQUIRED = ("kind", "doc_id", "title", "source_type", "domain",
            "version", "effective_from", "authority", "acl", "owner")

# 可选字段：`supersedes` 指向被本版替代的 doc_id（阶段 4 版本冲突裁决用）。
# 写成列表形式，因为一处修订可能同时替代多篇（比如合并两份重复政策）。
# **它不写进 REQUIRED**：30 篇里只有修订版才需要，强制要求会让每篇都被迫编一个「替代了谁」。
OPTIONAL = ("supersedes",)

DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
VER_RE = re.compile(r"^v\d+\.\d+$")


def corpus_files() -> list[Path]:
    if not CORPUS.exists():
        return []
    return sorted(p for p in CORPUS.rglob("*.md")
                  if p.name.lower() != "readme.md" and not p.name.startswith("_"))


def front_matter(p: Path) -> tuple[dict, str]:
    raw = p.read_text(encoding="utf-8")
    if not raw.startswith("---"):
        return {}, raw
    parts = raw.split("---", 2)
    if len(parts) < 3:
        return {}, raw
    try:
        fm = yaml.safe_load(parts[1]) or {}
    except yaml.YAMLError:
        return {}, raw
    return (fm if isinstance(fm, dict) else {}), parts[2]


def check() -> tuple[list[str], list[tuple]]:
    errs: list[str] = []
    rows: list[tuple] = []
    ids: dict[str, str] = {}
    supersedes: dict[str, list[str]] = {}

    files = corpus_files()
    if not files:
        return [f"corpus 下没有任何语料：{CORPUS}"], []

    for p in files:
        rel = p.relative_to(ROOT).as_posix()
        fm, body = front_matter(p)
        if not fm:
            errs.append(f"{rel}: 缺 front matter（文件必须以 --- 开头且含合法 YAML）")
            continue

        miss = [k for k in REQUIRED if fm.get(k) in (None, "", [])]
        if miss:
            errs.append(f"{rel}: 缺字段 {miss}")

        kind = str(fm.get("kind") or "")
        if kind and kind not in ALLOWED_KINDS:
            errs.append(f"{rel}: kind={kind!r} 非法，只许 {'/'.join(ALLOWED_KINDS)}")

        auth = str(fm.get("authority") or "")
        if auth and auth not in ALLOWED_AUTHORITY:
            errs.append(f"{rel}: authority={auth!r} 不在四级分层里"
                        f"（{'/'.join(ALLOWED_AUTHORITY)}）")

        acl = fm.get("acl") or []
        if not isinstance(acl, list):
            errs.append(f"{rel}: acl 必须是列表，现在是 {type(acl).__name__}")
            acl = []
        bad_acl = [a for a in acl if a not in ALLOWED_ACL]
        if bad_acl:
            errs.append(f"{rel}: acl 含未知域 {bad_acl}（已知 {'/'.join(ALLOWED_ACL)}）")

        ver = str(fm.get("version") or "")
        if ver and not VER_RE.match(ver):
            errs.append(f"{rel}: version={ver!r} 不符合 vX.Y")

        ef = str(fm.get("effective_from") or "")
        if ef and not DATE_RE.match(ef):
            errs.append(f"{rel}: effective_from={ef!r} 不是 YYYY-MM-DD")
        et = fm.get("effective_to")
        if et not in (None, ""):
            if not DATE_RE.match(str(et)):
                errs.append(f"{rel}: effective_to={et!r} 不是 YYYY-MM-DD")
            elif ef and DATE_RE.match(ef) and str(et) < ef:
                errs.append(f"{rel}: effective_to {et} 早于 effective_from {ef}")

        did = str(fm.get("doc_id") or "")
        if did:
            if did in ids:
                errs.append(f"{rel}: doc_id={did!r} 与 {ids[did]} 重复")
            ids[did] = rel
            # 文件名与 doc_id 不一致会让「改语料」时找错文件，也让人工抽查对不上。
            if p.stem != did:
                errs.append(f"{rel}: 文件名与 doc_id 不一致（doc_id={did}）")

        # 正文必须至少有一个二级标题：切块靠二级标题成节，没有节的文档切不出块。
        if not re.search(r"^## ", body, re.M):
            errs.append(f"{rel}: 正文无二级标题，无法按节切块")

        # `supersedes`（可选）：记录「本版替代了谁」，供阶段 4 版本冲突裁决。
        # 只做形状检查，跨文件的引用校验留到循环外——这里 `ids` 还没收集全，
        # 边遍历边查会误报「被替代的 doc_id 不存在」。
        sup = fm.get("supersedes")
        if sup not in (None, "", []):
            vals = sup if isinstance(sup, list) else [sup]
            for s in vals:
                if not isinstance(s, str) or not s.strip():
                    errs.append(f"{rel}: supersedes 含非法值 {s!r}")
                elif s.strip() == did:
                    errs.append(f"{rel}: supersedes 指向自己（{s}）")
            if did:
                supersedes[did] = [str(s).strip() for s in vals]

        rows.append((rel, kind, fm.get("domain"), ver, auth,
                     ef, ",".join(acl), len(re.findall(r"^## ", body, re.M)),
                     len(re.sub(r"\s", "", body))))

    # 跨文件：被替代的 doc_id 必须真实存在。写错一个字母就会让「哪篇是新版」
    # 这条线索静默断掉——而版本冲突题恰恰靠这条线索判断该用哪版作答。
    for did, targets in supersedes.items():
        for t in targets:
            if t not in ids:
                errs.append(f"{ids[did]}: supersedes 指向不存在的 doc_id {t!r}")

    return errs, rows


def print_stats(rows: list[tuple]) -> None:
    print(f"{'file':42} {'kind':7} {'域':5} {'ver':5} {'权威度':7} {'生效起':10} {'h2':>3} {'字数':>5}")
    for r in rows:
        print(f"{r[0]:42} {r[1]:7} {str(r[2]):5} {r[3]:5} {r[4]:7} {r[5]:10} {r[7]:>3} {r[8]:>5}")
    print()
    print(f"篇数 {len(rows)}｜二级标题 {sum(r[7] for r in rows)} 节｜"
          f"正文 {sum(r[8] for r in rows)} 字")
    print(f"按类型 {dict(Counter(r[1] for r in rows))}")
    print(f"按域   {dict(Counter(str(r[2]) for r in rows))}")
    print(f"按权威度 {dict(Counter(r[4] for r in rows))}")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="corpus front matter 自检")
    ap.add_argument("--stats", action="store_true", help="打印语料统计表")
    args = ap.parse_args(argv)

    errs, rows = check()
    if args.stats and rows:
        print_stats(rows)
        print()

    if errs:
        print(f"❌ 语料校验失败 {len(errs)} 项：")
        for e in errs:
            print(f"  - {e}")
        return 1

    print(f"✅ 语料校验 PASS：{len(rows)} 篇，六标签齐全，"
          f"kind/authority/acl 全在允许值内")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

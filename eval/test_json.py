"""JSON 提取的反向自测：证明「取第一个对象」不会把正文也让出去。

坑（docs/pitfalls.md 第 7 条）：模型偶尔在正文后补一个 `{"error": ...}`，
旧实现取第一个 `{` 到**最后**一个 `}`，两个对象被拼进同一段，判成非法 JSON。
正确做法是从第一个 `{` 起 raw_decode、解完即停。

这里同时锁住另一头：**真的坏输出必须仍然失败**，不能为了容错把「没有对象」
「首对象不是 dict」也放过——那是把格式错误洗成正常。

用法：python eval/test_json.py
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from adquest.generation.pipeline import _extract_json  # noqa: E402

GOOD = '{"decision":"sql","sql":"select 1","reason":""}'

# (名称, 原文, 期望解析出的 decision 或 None=应抛异常)
CASES = [
    ("干净对象", GOOD, "sql"),
    ("代码围栏包裹", f"```json\n{GOOD}\n```", "sql"),
    ("前面有一段解释", "好的，按你说的写：\n" + GOOD, "sql"),
    ("两个对象挨着（正文 + 末尾补的 error）", GOOD + '\n{"error":"unknown column"}', "sql"),
    ("两个对象间夹文字", GOOD + "\n注意：上一条有误\n" + '{"decision":"refuse"}', "sql"),
    ("数组包对象", "[" + GOOD + "]", None),
    ("首对象是数组而不是对象", "[1,2,3]", None),
    ("完全没有对象", "抱歉，这个问题我无法回答。", None),
    ("对象被截断（真的坏）", '{"decision":"sql","sql":"select 1"', None),
]


def main() -> int:
    ok = 0
    for name, text, want in CASES:
        try:
            obj = _extract_json(text)
            got = obj.get("decision")
        except Exception:  # noqa: BLE001
            got = None
        good = got == want
        ok += good
        print(f"{'OK ' if good else 'FAIL'} {name}：解析出 {got!r}（期望 {want!r}）")
    print(f"\n{ok} / {len(CASES)} 通过")
    return 0 if ok == len(CASES) else 1


if __name__ == "__main__":
    raise SystemExit(main())

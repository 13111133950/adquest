#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""阶段 8.13 P1 自测：真实浏览器（CDP）覆盖「新需求」入口按钮点击后的 UI 行为。

背景：页面改动此前只靠源码字符串断言 + 后端 HTTP 实测覆盖，点按钮后的 DOM 变化、
加载反馈、滚动位置都没在真实浏览器里验过。本脚本起一个临时 webapp 服务 +
无头 Edge/Chrome（CDP over websocket），真实点击并断言：

  1. 命中已有需求（C1 原文 → 推荐已有表）：
     - 主操作区只有「复制查询 SQL 直接取数」；`#btn-draft-new` 在默认折叠的
       `<details class="new-build">` 内；旧 `.nb-opt` / `#btn-use-rec` 不存在；
     - 展开折叠、滚到页面底部后点击 `#btn-draft-new` → 会话进入 `spec_draft`，
       `draft_source.from_new_request=True`（命中任务优先按模板创建，不调 LLM）；
     - 点击后视口回到「执行链路」顶部（`#bench-exec-head`，扣顶栏高度）。
  2. 全新需求（未命中 → LLM 起草，stub 延迟 0.8s 模拟耗时）：
     - `#btn-draft-new` 不在折叠内（直接露出），无推荐卡 `#btn-copy-sql-main`；
     - 点击瞬间按钮禁用并显示「⏳ LLM 起草中…」（修复「点了没反应」）；
     - 等待 → `spec_draft`、`draft_source.kind=llm_new`、审批① DDL 编辑器出现、
       页面无残留 ⏳ 按钮、视口回到执行链路顶部。
  3. 确认动作（审批① 冻结）：滚到页面底部点「确认并冻结 DDL」→ 进入 `await_developer`，
     视口同样回到执行链路顶部（不再停在页面最底）。

用法：python eval/test_devagent_ui_cdp.py
无可用浏览器（Edge/Chrome）时打印 SKIP 并退出 0，不阻塞离线回归。
不调外部模型（`draft_new_spec` 用本地 stub）；临时目录清理干净。
"""

from __future__ import annotations

import copy
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
os.environ.setdefault("ADQUEST_NO_PUBLISH", "1")
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "eval"))

import websockets  # noqa: E402
from websockets.sync.client import connect  # noqa: E402

from adquest.devagent import webapp, workflow  # noqa: E402
from adquest.devagent.spec import analyst, new_demand, validate as spec_validate  # noqa: E402

entries = {e["id"]: e for e in analyst.load_tasks()}

BROWSER_CANDIDATES = [
    os.environ.get("ADQUEST_BROWSER"),
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    "/usr/bin/google-chrome",
    "/usr/bin/chromium",
    "/usr/bin/chromium-browser",
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
]

DOC_TRAFFIC = {
    "target": {"layer": "mid", "table": "mid_traffic_channel_1d", "grain": "game_id × channel × dt"},
    "source_tables": ["mid_traffic_1d"],
    "metrics": ["new_uv"],
    "refresh_range": {"mode": "full"},
    "build": {
        "sources": [{"alias": "t", "table": "mid_traffic_1d"}],
        "day_columns": [
            {"name": "dau", "alias": "t", "col": "dau", "agg": "sum"},
            {"name": "new_uv", "alias": "t", "col": "new_uv", "agg": "sum"},
            {"name": "active_uv", "alias": "t", "col": "active_uv", "agg": "sum"},
            {"name": "pay_uv", "alias": "t", "col": "pay_uv", "agg": "sum"},
        ],
        "output_columns": ["game_id", "channel", "dt", "dau", "new_uv", "active_uv", "pay_uv"],
    },
}
NEW_TEXT = "按游戏和渠道看每天各渠道的流量表现（DAU、新增、活跃、付费用户）"


def _find_browser() -> str | None:
    for c in BROWSER_CANDIDATES:
        if c and Path(c).exists():
            return c
    return None


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def _http(base: str, path: str, *, method: str = "GET", body=None, timeout: int = 60):
    data = None
    headers = {}
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(base + path, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read().decode("utf-8")
            try:
                return r.status, json.loads(raw)
            except Exception:  # noqa: BLE001
                return r.status, raw
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8")


class CDP:
    def __init__(self, ws_url: str):
        self.ws = connect(ws_url, max_size=32 * 1024 * 1024, open_timeout=15, legacy=True)
        self.seq = 0

    def send(self, method: str, params: dict | None = None) -> dict:
        self.seq += 1
        mid = self.seq
        self.ws.send(json.dumps({"id": mid, "method": method, "params": params or {}}))
        while True:
            msg = json.loads(self.ws.recv(timeout=30))
            if msg.get("id") == mid:
                if "error" in msg:
                    raise RuntimeError(f"CDP {method} 失败：{msg['error']}")
                return msg.get("result") or {}

    def eval(self, expr: str, await_promise: bool = True):
        r = self.send("Runtime.evaluate", {
            "expression": expr,
            "returnByValue": True,
            "awaitPromise": await_promise,
        })
        if r.get("exceptionDetails"):
            raise RuntimeError("JS 异常：" + json.dumps(r["exceptionDetails"], ensure_ascii=False)[:400])
        return (r.get("result") or {}).get("value")

    def wait(self, expr: str, timeout: float = 15.0, interval: float = 0.1) -> bool:
        t0 = time.time()
        while time.time() - t0 < timeout:
            try:
                if self.eval(expr, await_promise=False):
                    return True
            except Exception:  # noqa: BLE001
                pass
            time.sleep(interval)
        return False

    def close(self) -> None:
        try:
            self.ws.close()
        except Exception:  # noqa: BLE001
            pass


SCROLL_JS = """(function(){
  var h = document.getElementById('bench-exec-head');
  if (!h) return {ok:false, err:'no bench-exec-head'};
  var tb = document.querySelector('.topbar');
  var off = (tb ? tb.getBoundingClientRect().height : 0) + 12;
  var want = Math.max(0, h.getBoundingClientRect().top + window.scrollY - off);
  var max = Math.max(0, document.documentElement.scrollHeight - window.innerHeight);
  var exp = Math.min(max, want);
  return {ok: Math.abs(window.scrollY - exp) <= 30, y: Math.round(window.scrollY),
          exp: Math.round(exp), want: Math.round(want), max: Math.round(max)};
})()"""


def main() -> int:
    browser = _find_browser()
    if not browser:
        print("SKIP 未找到可用浏览器（Edge/Chrome），跳过 CDP UI 回归；可用 ADQUEST_BROWSER 指定路径")
        return 0

    ok = total = 0

    def chk(name: str, cond: bool, note: str = "") -> None:
        nonlocal ok, total
        total += 1
        ok += bool(cond)
        print(f"{'OK  ' if cond else 'FAIL'} {name}" + (f" — {note}" if note and not cond else ""))

    tmp = Path(tempfile.mkdtemp(prefix="ui_cdp_test_"))
    cdir = tmp / "console"
    profile = tmp / "browser_profile"
    srv = None
    proc = None
    cdp: CDP | None = None
    orig_draft = workflow.new_demand.draft_new_spec
    try:
        sem = spec_validate.load_semantics()
        sp = new_demand.normalize_spec(copy.deepcopy(DOC_TRAFFIC), NEW_TEXT, "N261216_beef", sem)
        mock_res = {
            "spec": sp, "task_id": "N261216_beef", "attempts": 1,
            "model": "qwen4-35b-a3b",
            "usage": {"model": "qwen4-35b-a3b", "prompt_tokens": 6900, "completion_tokens": 320, "latency_ms": 3500},
            "log": [{"attempt": 1, "ok": True, "errors": []}],
            "errors": [],
        }

        def _slow_draft(text, **kw):
            time.sleep(0.8)  # 模拟 LLM 生成耗时，便于抓按钮加载态
            return copy.deepcopy(mock_res)

        workflow.new_demand.draft_new_spec = _slow_draft

        srv = webapp.make_server("127.0.0.1", 0, report_path=tmp / "report.json",
                                 runs_dir=tmp / "runs", specs_dir=tmp / "specs",
                                 tests_dir=tmp / "tests", single_dir=tmp / "single",
                                 console_dir=cdir)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{srv.server_address[1]}"

        # 起无头浏览器
        dbg_port = _free_port()
        cmd = [
            browser, "--headless=new", "--disable-gpu", "--no-first-run", "--no-default-browser-check",
            "--disable-extensions", "--disable-background-networking", "--mute-audio",
            "--remote-allow-origins=*", f"--remote-debugging-port={dbg_port}",
            f"--user-data-dir={profile}", "--window-size=1440,1000", base + "/",
        ]
        proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        ws_url = None
        t0 = time.time()
        while time.time() - t0 < 20 and not ws_url:
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{dbg_port}/json/list", timeout=2) as r:
                    targets = json.loads(r.read())
                for t in targets:
                    if t.get("type") == "page" and t.get("webSocketDebuggerUrl"):
                        ws_url = t["webSocketDebuggerUrl"]
                        break
            except Exception:  # noqa: BLE001
                pass
            if not ws_url:
                time.sleep(0.25)
        chk("CDP：无头浏览器已启动并取得页面调试目标", bool(ws_url), f"browser={browser}")
        if not ws_url:
            return 1 if total else 0
        cdp = CDP(ws_url)
        cdp.send("Runtime.enable")
        ready = cdp.wait("document.readyState === 'complete' && typeof B === 'object' && typeof openSession === 'function'", 15)
        chk("CDP：页面加载完成（B / openSession 就绪，含左侧会话管理列表与右上角工作区）",
            bool(ready) and cdp.eval("!!document.getElementById('side-sessions') && !!document.getElementById('ws-tabs') && !!document.getElementById('bench-exec-head')", await_promise=False) is True)
        brand_ok = cdp.eval("(function(){var b=document.querySelector('.brand-text b'); return b ? b.textContent : '';})()", await_promise=False)
        chk("CDP：左上角品牌为「数据梦工厂」、左侧无 Agent 工作流（旧 side-flow 已移除）",
            brand_ok == "数据梦工厂"
            and cdp.eval("!document.getElementById('side-flow') && !document.querySelector('.flow-canvas')", await_promise=False) is True,
            str(brand_ok))

        # ---------- 1. 命中已有需求（C1 原文 → 推荐已有表） ----------
        st, r = _http(base, "/api/console/sessions", method="POST", body={"text": entries["C1"]["raw"]})
        sid_hit = r["session"]["id"]
        st, r = _http(base, f"/api/console/sessions/{sid_hit}/router", method="POST", body={})
        rec = (r.get("session") or {}).get("recommendation") or {}
        chk("准备：C1 原文 Router 命中已上线表推荐（recm 存在）",
            st == 200 and rec.get("hit") is True and (rec.get("recommended") or {}).get("kind") == "registered_task",
            str(rec)[:160])
        cdp.eval(f"openSession({json.dumps(sid_hit)}).then(() => ({'{'}id: B.session && B.session.id, stage: B.session && B.session.stage{'}'}))")
        cdp.wait(f"B.session && B.session.id === {json.dumps(sid_hit)} && !!document.getElementById('btn-copy-sql-main')", 10)
        side_dom = cdp.eval("""(function(){
          var items = document.querySelectorAll('#side-sessions .sess-item');
          var act = document.querySelector('#side-sessions .sess-item.active');
          return {count: items.length, active: act ? act.dataset.sid : null,
                  hasArc: !!document.getElementById('btn-archive'), hasDel: !!document.getElementById('btn-delete'),
                  hasNew: !!document.getElementById('btn-new')};
        })()""", await_promise=False)
        chk("CDP：左侧会话管理列出会话条目、当前会话高亮（含新需求/归档/删除按钮）",
            side_dom and side_dom["count"] > 0 and side_dom["active"] == sid_hit
            and side_dom["hasArc"] and side_dom["hasDel"] and side_dom["hasNew"], str(side_dom))
        dom1 = cdp.eval("""(function(){
          var d = document.querySelector('details.new-build');
          var b = document.getElementById('btn-draft-new');
          return {
            copyMain: !!document.getElementById('btn-copy-sql-main'),
            hasDetails: !!d, open: d ? d.open : null,
            btnInDetails: !!(d && b && d.contains(b)),
            btnText: b ? b.textContent : null,
            nbOpt: document.querySelectorAll('.nb-opt').length,
            useRec: !!document.getElementById('btn-use-rec')
          };
        })()""")
        chk("命中已有需求页：主操作区只有复制 SQL、LLM 按钮在默认折叠的「仍要新建表」details 内、旧两张说明卡与 btn-use-rec 不存在",
            dom1 and dom1["copyMain"] and dom1["hasDetails"] and dom1["open"] is False
            and dom1["btnInDetails"] and "按新需求起草新 DDL（LLM）" in (dom1["btnText"] or "")
            and dom1["nbOpt"] == 0 and dom1["useRec"] is False, str(dom1))
        click1 = cdp.eval("""(function(){
          var d = document.querySelector('details.new-build'); if (d) d.open = true;
          window.scrollTo(0, document.documentElement.scrollHeight);
          var btn = document.getElementById('btn-draft-new');
          btn.click();
          return {disabled: btn.disabled, text: btn.textContent, y: window.scrollY};
        })()""")
        got1 = cdp.wait("B.session && B.session.stage === 'spec_draft'", 12)
        time.sleep(0.35)
        st1 = cdp.eval("""(function(){
          var s = B.session || {}; var ds = s.draft_source || {};
          return {stage: s.stage, task: s.task_id, kind: ds.kind, fromNew: ds.from_new_request === true || false,
                  hasDdl: !!document.getElementById('spec-ddl-edit'),
                  busyLeft: document.querySelectorAll('button').length && Array.prototype.some.call(document.querySelectorAll('button'), function(x){return x.textContent.indexOf('⏳')>=0;})};
        })()""")
        scroll1 = cdp.eval(SCROLL_JS, await_promise=False)
        chk("点折叠内「按新需求起草新 DDL（LLM）」：进入 spec_draft，命中任务 C1 优先按模板创建（不调 LLM）",
            bool(got1) and st1 and st1["stage"] == "spec_draft" and st1["task"] == "C1"
            and st1["kind"] == "registry" and st1["fromNew"] is True and st1["hasDdl"] is True
            and st1["busyLeft"] is False, str(st1))
        chk("点击完成交互后：视口回到「执行链路」顶部（#bench-exec-head，扣顶栏）",
            bool(scroll1) and scroll1.get("ok") is True, f"click={click1} scroll={scroll1}")

        # ---------- 2. 全新需求（未命中 → LLM 起草，stub 延迟） ----------
        st, r = _http(base, "/api/console/sessions", method="POST", body={"text": NEW_TEXT})
        sid_new = r["session"]["id"]
        st, r = _http(base, f"/api/console/sessions/{sid_new}/router", method="POST", body={})
        chk("准备：全新需求 Router 未命中（hit=False，routed_develop）",
            st == 200 and (r["session"].get("recommendation") or {}).get("hit") is False
            and r["session"]["stage"] == "routed_develop")
        cdp.eval(f"openSession({json.dumps(sid_new)}).then(() => true)")
        cdp.wait(f"B.session && B.session.id === {json.dumps(sid_new)} && !!document.getElementById('btn-draft-new')", 10)
        dom2 = cdp.eval("""(function(){
          var b = document.getElementById('btn-draft-new');
          return {noCopyMain: !document.getElementById('btn-copy-sql-main'),
                  noDetails: !document.querySelector('details.new-build'),
                  direct: !!(b && !b.closest('details')),
                  text: b ? b.textContent : null};
        })()""")
        chk("全新需求页：无推荐卡；「按新需求起草（LLM）」按钮直接露出、不在折叠内",
            dom2 and dom2["noCopyMain"] and dom2["noDetails"] and dom2["direct"]
            and "按新需求起草（LLM）" in (dom2["text"] or ""), str(dom2))
        busy = cdp.eval("""(function(){
          window.scrollTo(0, document.documentElement.scrollHeight);
          var btn = document.getElementById('btn-draft-new');
          btn.click();
          return {disabled: btn.disabled, text: btn.textContent};
        })()""")
        chk("点击瞬间有加载反馈：按钮立即禁用并显示「⏳ LLM 起草中…」（不再点了没反应）",
            busy and busy["disabled"] is True and "⏳" in (busy["text"] or "")
            and "LLM 起草中" in (busy["text"] or ""), str(busy))
        busy_ui = cdp.eval("(function(){var t=document.getElementById('toast'); return {toast: t ? t.textContent : '', shown: t ? getComputedStyle(t).display !== 'none' : false};})()",
                           await_promise=False)
        got2 = cdp.wait("B.session && B.session.stage === 'spec_draft'", 15)
        time.sleep(0.35)
        st2 = cdp.eval("""(function(){
          var s = B.session || {}; var ds = s.draft_source || {};
          return {stage: s.stage, task: s.task_id, kind: ds.kind,
                  hasDdl: !!document.getElementById('spec-ddl-edit'),
                  busyLeft: Array.prototype.some.call(document.querySelectorAll('button'), function(x){return x.textContent.indexOf('⏳')>=0;})};
        })()""")
        scroll2 = cdp.eval(SCROLL_JS, await_promise=False)
        chk("LLM 起草完成：进入 spec_draft（draft_source=llm_new），审批① DDL 编辑器出现，按钮加载态已清除",
            bool(got2) and st2 and st2["stage"] == "spec_draft" and st2["kind"] == "llm_new"
            and st2["hasDdl"] is True and st2["busyLeft"] is False
            and bool(busy_ui and busy_ui["shown"] and ("LLM 生成" in (busy_ui["toast"] or "") or "LLM 起草" in (busy_ui["toast"] or ""))),
            f"{st2} | busy_ui={busy_ui}")
        chk("LLM 起草完成后：视口回到「执行链路」顶部",
            bool(scroll2) and scroll2.get("ok") is True, str(scroll2))

        # ---------- 3. 确认动作（审批① 冻结）后同样回到执行链路顶部 ----------
        pre = cdp.eval("""(function(){
          window.scrollTo(0, document.documentElement.scrollHeight);
          var b = document.getElementById('btn-approve-spec');
          if (!b) return {btn: false};
          var y = window.scrollY; b.click();
          return {btn: true, y: Math.round(y), max: Math.round(document.documentElement.scrollHeight - window.innerHeight)};
        })()""")
        got3 = cdp.wait("B.session && B.session.stage === 'await_developer'", 20)
        time.sleep(0.35)
        scroll3 = cdp.eval(SCROLL_JS, await_promise=False)
        chk("审批① 点「确认并冻结 DDL」（从页面底部）：进入 await_developer，视口回到执行链路顶部",
            bool(pre and pre.get("btn")) and bool(got3) and bool(scroll3) and scroll3.get("ok") is True,
            f"pre={pre} scroll={scroll3}")

        return 0 if ok == total and total > 0 else 1
    finally:
        workflow.new_demand.draft_new_spec = orig_draft
        if cdp:
            cdp.close()
        if proc:
            try:
                proc.terminate()
                proc.wait(timeout=5)
            except Exception:  # noqa: BLE001
                try:
                    proc.kill()
                except Exception:  # noqa: BLE001
                    pass
        if srv:
            try:
                srv.shutdown()
                srv.server_close()
            except Exception:  # noqa: BLE001
                pass
        time.sleep(0.3)
        shutil.rmtree(tmp, ignore_errors=True)
        print(f"{ok} / {total} 通过")


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:  # noqa: BLE001
        import traceback
        traceback.print_exc()
        print("FAIL CDP UI 回归异常中断：" + str(exc)[:200])
        sys.exit(1)

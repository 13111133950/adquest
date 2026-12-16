#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""本地演示服务的单页 HTML（标准库 HTTP，无外链 CDN）。

两个 tab（左侧导航切换）：
  1. 交互工作台 —— 输入业务需求 → ① Router 分诊 → ② Analyst 起草规格 → 人工审批①
     → ③ Developer → ④ Tester → ⑤ Reviewer → 人工终审 / 打回重修（逐环点击推进）
  2. 评测看板   —— 阶段 8 跑批结果（20 条任务 ×3 + 单 Agent 对照 + 逐条详情 + 现场运行）

视觉：浅色玻璃拟态 + 柔和渐变背景；纯手写 CSS / JS，不引外部字体与脚本。
提交身份：固定为数据研发工程师（拥有全流程权限），页面不提供角色选择入口；
人工审批① 规格冻结确认面板内嵌目标表 / 源表 DDL 预览（随 JSON 编辑实时刷新）。
"""

PAGE_HTML = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>项目一 · 数据研发全链路多 Agent</title>
<style>
  :root {
    --bg: #f5f7fc;
    --bg-2: #eef2fa;
    --panel: rgba(255, 255, 255, .86);
    --panel-solid: #ffffff;
    --panel-2: rgba(255, 255, 255, .94);
    --line: rgba(30, 41, 59, .10);
    --line-strong: rgba(30, 41, 59, .18);
    --ink: #0f172a;
    --ink-2: #334155;
    --muted: #64748b;
    --dim: #94a3b8;
    --accent: #4f6ef7;
    --accent-2: #7c5cff;
    --cyan: #0891b2;
    --ok: #059669;
    --warn: #d97706;
    --bad: #e11d48;
    --grad: linear-gradient(135deg, #4f6ef7 0%, #7c5cff 48%, #0ea5b7 100%);
    --grad-soft: linear-gradient(135deg, rgba(79,110,247,.12), rgba(124,92,255,.10), rgba(14,165,183,.08));
    --shadow: 0 18px 48px -30px rgba(30, 41, 59, .30);
    --radius: 16px;
    --mono: ui-monospace, "Cascadia Code", "JetBrains Mono", Consolas, monospace;
  }
  * { box-sizing: border-box; }
  html { scroll-behavior: smooth; }
  body {
    margin: 0; min-height: 100vh; color: var(--ink);
    background:
      radial-gradient(1100px 600px at 78% -10%, rgba(79, 110, 247, .14), transparent 62%),
      radial-gradient(900px 520px at 6% 10%, rgba(124, 92, 255, .11), transparent 65%),
      radial-gradient(900px 600px at 60% 112%, rgba(14, 165, 183, .09), transparent 60%),
      linear-gradient(180deg, #f9fbff 0%, var(--bg) 48%, #eef2fa 100%);
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Hiragino Sans GB",
                 "Microsoft YaHei", "Noto Sans SC", sans-serif;
    font-size: 14px; line-height: 1.55; -webkit-font-smoothing: antialiased;
    overflow-x: hidden;
  }
  body::before {
    content: ""; position: fixed; inset: 0; z-index: 0; pointer-events: none;
    background-image:
      linear-gradient(rgba(30, 41, 59, .04) 1px, transparent 1px),
      linear-gradient(90deg, rgba(30, 41, 59, .04) 1px, transparent 1px);
    background-size: 46px 46px;
    mask-image: radial-gradient(ellipse 90% 70% at 50% 0%, #000 30%, transparent 78%);
    -webkit-mask-image: radial-gradient(ellipse 90% 70% at 50% 0%, #000 30%, transparent 78%);
  }
  #bgfx { position: fixed; inset: 0; z-index: 0; pointer-events: none; overflow: hidden; }
  .orb { position: absolute; border-radius: 50%; filter: blur(90px); opacity: .30; }
  .orb.o1 { width: 520px; height: 520px; left: -140px; top: -180px; background: #93b4ff;
            animation: drift 18s ease-in-out infinite alternate; }
  .orb.o2 { width: 430px; height: 430px; right: -120px; top: 90px; background: #c9b0ff; opacity: .24;
            animation: drift 22s ease-in-out infinite alternate-reverse; }
  .orb.o3 { width: 460px; height: 460px; left: 38%; bottom: -260px; background: #8fdce8; opacity: .20;
            animation: drift 26s ease-in-out infinite alternate; }
  @keyframes drift { from { transform: translate3d(0, 0, 0) scale(1); }
                     to { transform: translate3d(46px, 34px, 0) scale(1.08); } }
  ::selection { background: rgba(79, 110, 247, .22); color: #0f172a; }
  ::-webkit-scrollbar { width: 10px; height: 10px; }
  ::-webkit-scrollbar-thumb { background: rgba(30, 41, 59, .18); border-radius: 8px;
                              border: 2px solid transparent; background-clip: padding-box; }
  ::-webkit-scrollbar-track { background: transparent; }

  .app { position: relative; z-index: 1; display: flex; min-height: 100vh; }

  /* ---------------- sidebar ---------------- */
  .sidebar {
    width: 242px; flex: 0 0 242px; position: sticky; top: 0; height: 100vh;
    display: flex; flex-direction: column; padding: 22px 16px 16px;
    background: rgba(255, 255, 255, .80); backdrop-filter: blur(18px);
    border-right: 1px solid var(--line);
    box-shadow: 1px 0 0 rgba(255, 255, 255, .8) inset;
  }
  .brand { display: flex; align-items: center; gap: 11px; padding: 4px 6px 20px; text-decoration: none; color: inherit; }
  .brand-mark {
    width: 38px; height: 38px; border-radius: 12px; flex: 0 0 38px; display: grid; place-items: center;
    background: var(--grad); box-shadow: 0 0 0 1px rgba(255,255,255,.35) inset, 0 10px 22px -10px rgba(79,110,247,.65);
  }
  .brand-mark svg { width: 20px; height: 20px; }
  .brand-text { display: flex; flex-direction: column; line-height: 1.25; }
  .brand-text b { font-size: 15px; letter-spacing: 2.2px; font-weight: 700; color: #0f172a; }
  .brand-text small { color: var(--muted); font-size: 11px; letter-spacing: .4px; margin-top: 2px; }
  .side-label { color: var(--dim); font-size: 10.5px; letter-spacing: 2px; font-weight: 600;
                text-transform: uppercase; padding: 0 10px; margin: 10px 0 8px; }
  .nav { display: flex; flex-direction: column; gap: 4px; }
  .nav-btn {
    display: flex; align-items: center; gap: 10px; width: 100%; text-align: left;
    padding: 10px 11px; border-radius: 11px; border: 1px solid transparent;
    background: transparent; color: var(--muted); font-size: 13.5px; font-family: inherit;
    cursor: pointer; transition: background .18s, color .18s, border-color .18s, transform .18s;
  }
  .nav-btn svg { width: 17px; height: 17px; flex: 0 0 17px; }
  .nav-btn:hover { color: var(--ink); background: rgba(79, 110, 247, .06); }
  .nav-btn.active {
    color: #2743c9; font-weight: 600; border-color: rgba(79, 110, 247, .22);
    background: linear-gradient(90deg, rgba(79, 110, 247, .13), rgba(124, 92, 255, .06) 62%, transparent);
    box-shadow: 0 0 0 1px rgba(79, 110, 247, .05) inset;
  }
  .nav-badge {
    margin-left: auto; font-style: normal; font-size: 9.5px; letter-spacing: 1px; font-weight: 700;
    padding: 2px 6px; border-radius: 999px; color: #0e7490; background: rgba(14, 165, 183, .09);
    border: 1px solid rgba(14, 165, 183, .24);
  }
  .roster { list-style: none; margin: 0; padding: 0 4px; display: flex; flex-direction: column; gap: 2px; }
  .roster li { display: flex; align-items: center; gap: 10px; padding: 7px 6px; border-radius: 9px; }
  .roster li:hover { background: rgba(79, 110, 247, .05); }
  .roster .rn {
    width: 24px; height: 24px; flex: 0 0 24px; border-radius: 7px; display: grid; place-items: center;
    font-family: var(--mono); font-size: 10.5px; color: #4056d6;
    background: rgba(79, 110, 247, .08); border: 1px solid rgba(79, 110, 247, .18);
  }
  .roster .rn.human { color: #b45309; background: rgba(245, 158, 11, .10); border-color: rgba(245, 158, 11, .28); }
  .roster div { display: flex; flex-direction: column; line-height: 1.25; min-width: 0; }
  .roster b { font-size: 12.2px; font-weight: 600; color: var(--ink-2); }
  .roster small { font-size: 10.5px; color: var(--dim); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .roster .rdot { margin-left: auto; width: 6px; height: 6px; border-radius: 50%; background: rgba(16, 185, 129, .85);
                  box-shadow: 0 0 0 3px rgba(16, 185, 129, .12); flex: 0 0 6px; }
  .roster .rdot.amber { background: rgba(245, 158, 11, .9); box-shadow: 0 0 0 3px rgba(245, 158, 11, .14); }
  .side-foot { margin-top: auto; padding-top: 14px; }
  .engine {
    border: 1px solid var(--line); border-radius: 13px; padding: 12px 12px 10px;
    background: linear-gradient(180deg, rgba(255, 255, 255, .96), rgba(247, 249, 255, .92));
    box-shadow: 0 10px 26px -22px rgba(30, 41, 59, .35);
  }
  .engine-head { display: flex; align-items: center; gap: 7px; font-size: 12px; margin-bottom: 8px; }
  .engine-head b { font-weight: 600; }
  .engine-ver { margin-left: auto; font-family: var(--mono); font-size: 10px; color: var(--dim); }
  .pulse-dot { width: 7px; height: 7px; border-radius: 50%; background: var(--ok); position: relative; flex: 0 0 7px; }
  .pulse-dot::after { content: ""; position: absolute; inset: -4px; border-radius: 50%;
                      border: 1px solid rgba(5, 150, 105, .45); animation: ping 2.2s infinite; }
  @keyframes ping { 0% { transform: scale(.6); opacity: .9; } 80%, 100% { transform: scale(1.5); opacity: 0; } }
  .engine-row { display: flex; justify-content: space-between; gap: 8px; font-size: 11px; padding: 3px 0; color: var(--dim); }
  .engine-row span:last-child { color: var(--muted); }

  /* ---------------- main / topbar ---------------- */
  .main { flex: 1; min-width: 0; display: flex; flex-direction: column; }
  .topbar {
    position: sticky; top: 0; z-index: 30; display: flex; align-items: center; justify-content: space-between;
    gap: 16px; padding: 14px 32px; border-bottom: 1px solid var(--line);
    background: rgba(250, 252, 255, .82); backdrop-filter: blur(18px);
  }
  .crumbs { display: flex; align-items: center; gap: 8px; font-size: 12.5px; color: var(--ink-2); }
  .crumbs .crumb-dim { color: var(--dim); }
  .crumbs .sep { color: var(--dim); opacity: .7; }
  .top-actions { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
  .online-pill, .mode-pill {
    display: inline-flex; align-items: center; gap: 6px; font-size: 11px; letter-spacing: .3px;
    padding: 5px 10px; border-radius: 999px; border: 1px solid var(--line); color: var(--muted);
    background: rgba(255, 255, 255, .85);
  }
  .online-pill i { width: 6px; height: 6px; border-radius: 50%; background: var(--ok); box-shadow: 0 0 0 3px rgba(5, 150, 105, .14); }
  .mode-pill { color: #6d28d9; border-color: rgba(124, 92, 255, .26); background: rgba(124, 92, 255, .07); }
  #top-progress {
    height: 2px; width: 0%; opacity: 0; transition: opacity .2s;
    background: var(--grad); box-shadow: 0 0 10px rgba(79, 110, 247, .45);
  }
  #top-progress.on { opacity: 1; width: 88%; animation: loadbar 1.1s ease-out forwards; }
  @keyframes loadbar { from { width: 4%; } to { width: 88%; } }

  .content { width: 100%; max-width: 1360px; margin: 0 auto; padding: 26px 30px 72px; }

  /* ---------------- generic ---------------- */
  .card {
    position: relative; background: linear-gradient(180deg, rgba(255, 255, 255, .94), rgba(249, 251, 255, .90));
    border: 1px solid rgba(30, 41, 59, .08); border-radius: var(--radius); padding: 18px 20px;
    box-shadow: var(--shadow), 0 1px 0 #fff inset;
    backdrop-filter: blur(14px);
  }
  .card h3 { margin: 0 0 10px; font-size: 14px; font-weight: 650; letter-spacing: .1px; color: #0f172a; }
  .card-head { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; margin-bottom: 10px; }
  .card-head h3 { margin: 0; }
  .section-kicker, .kicker-pill {
    font-size: 10px; letter-spacing: 1.6px; text-transform: uppercase; color: var(--dim); font-weight: 700;
  }
  .kicker-pill { margin-left: auto; padding: 3px 8px; border-radius: 999px; border: 1px solid var(--line);
                 background: rgba(30, 41, 59, .03); font-weight: 600; color: var(--muted); }
  .section-title { margin: 26px 0 12px; font-size: 13px; font-weight: 650; letter-spacing: .2px;
                   display: flex; align-items: baseline; gap: 10px; flex-wrap: wrap; color: #1e293b; }
  .section-title small { color: var(--muted); font-weight: 400; font-size: 11.8px; letter-spacing: 0; }
  .muted { color: var(--muted); font-size: 12.2px; }
  .grad-text { background: var(--grad); -webkit-background-clip: text; background-clip: text; color: transparent; }
  code { background: rgba(79, 110, 247, .08); border: 1px solid rgba(79, 110, 247, .16);
         border-radius: 6px; padding: 1px 6px; font-size: 11.8px; font-family: var(--mono); color: #3648b8; }
  a { color: #4056d6; text-decoration: none; }
  a:hover { text-decoration: underline; }
  .kv { display: flex; flex-wrap: wrap; gap: 7px 18px; font-size: 12.4px; color: #475569; margin: 6px 0; }
  .kv b { color: var(--ink); font-weight: 600; }

  /* buttons / inputs */
  button { font-family: inherit; }
  .btn, button.btn {
    display: inline-flex; align-items: center; justify-content: center; gap: 5px;
    padding: 8px 14px; border-radius: 10px; font-size: 12.6px; font-weight: 550; cursor: pointer;
    color: var(--ink); background: rgba(255, 255, 255, .92); border: 1px solid var(--line-strong);
    box-shadow: 0 1px 2px rgba(30, 41, 59, .05);
    transition: transform .15s, box-shadow .2s, background .2s, border-color .2s, opacity .15s;
    white-space: nowrap;
  }
  .btn:hover { background: #f1f5ff; border-color: rgba(79, 110, 247, .42); }
  .btn:active { transform: translateY(1px); }
  .btn:disabled { opacity: .45; cursor: default; transform: none; }
  .btn.primary, button.primary {
    color: #fff; border-color: transparent; background: var(--grad);
    box-shadow: 0 10px 22px -10px rgba(79, 110, 247, .6), 0 1px 0 rgba(255, 255, 255, .3) inset;
  }
  .btn.primary:hover, button.primary:hover { filter: brightness(1.05); transform: translateY(-1px); }
  .btn.ok, button.ok {
    color: #fff; border-color: transparent; font-weight: 650;
    background: linear-gradient(135deg, #10b981, #059669);
    box-shadow: 0 10px 22px -12px rgba(5, 150, 105, .55);
  }
  .btn.danger, button.danger {
    color: #be123c; border-color: rgba(225, 29, 72, .26); background: rgba(225, 29, 72, .06);
  }
  .btn.danger:hover, button.danger:hover { background: rgba(225, 29, 72, .11); border-color: rgba(225, 29, 72, .45); }
  .btn.ghost { background: transparent; border-color: var(--line); color: var(--muted); box-shadow: none; }
  .btn.ghost:hover { color: var(--ink); background: rgba(79, 110, 247, .06); }
  .btn.sm { padding: 6px 11px; font-size: 12px; border-radius: 9px; }
  button:focus-visible, select:focus-visible, input:focus-visible, textarea:focus-visible {
    outline: 2px solid rgba(79, 110, 247, .65); outline-offset: 1px;
  }
  select, input[type=text] {
    color: var(--ink); background: #ffffff; border: 1px solid var(--line-strong);
    border-radius: 9px; padding: 7px 10px; font-size: 12.5px; font-family: inherit; cursor: pointer;
    box-shadow: 0 1px 2px rgba(30, 41, 59, .04);
  }
  input[type=text] { cursor: text; }
  select option { background: #ffffff; color: var(--ink); }
  textarea {
    width: 100%; color: var(--ink); background: #ffffff;
    border: 1px solid var(--line-strong); border-radius: 12px; padding: 12px 14px;
    font-size: 13px; font-family: inherit; line-height: 1.6; resize: vertical;
  }
  textarea:focus { outline: none; border-color: rgba(79, 110, 247, .62);
                   box-shadow: 0 0 0 3px rgba(79, 110, 247, .12); }
  textarea::placeholder { color: #94a3b8; }
  pre {
    background: #f8fafc; color: #1e293b; border: 1px solid var(--line);
    padding: 13px 15px; border-radius: 12px; overflow: auto; font-size: 11.8px; line-height: 1.55;
    max-height: 320px; white-space: pre; font-family: var(--mono); margin: 6px 0 12px;
  }
  details summary { cursor: pointer; margin: 8px 0; color: var(--muted); font-size: 12px; }
  details summary:hover { color: var(--ink-2); }

  /* pills / badges */
  .pill, .rule-pill, .chip, .trust-chip, .rchip {
    display: inline-flex; align-items: center; gap: 4px; padding: 3px 9px; border-radius: 999px;
    font-size: 11.2px; border: 1px solid var(--line); background: rgba(30, 41, 59, .035);
    color: var(--ink-2); white-space: nowrap;
  }
  .pill.ok, .rule-pill.ok { color: #047857; border-color: rgba(5, 150, 105, .28); background: rgba(5, 150, 105, .08); }
  .pill.bad, .rule-pill.bad { color: #be123c; border-color: rgba(225, 29, 72, .28); background: rgba(225, 29, 72, .07); }
  .pill.warn { color: #b45309; border-color: rgba(217, 119, 6, .28); background: rgba(217, 119, 6, .08); }
  .rule-pill { cursor: default; margin: 2px 5px 2px 0; }

  /* banners / toast */
  .banner {
    border-radius: 12px; padding: 10px 14px; font-size: 12.4px; margin-bottom: 14px;
    display: none; border: 1px solid rgba(79, 110, 247, .24);
    background: linear-gradient(90deg, rgba(79, 110, 247, .10), rgba(124, 92, 255, .05));
    color: #1e3a8a;
  }
  .banner.err { border-color: rgba(225, 29, 72, .3); background: rgba(225, 29, 72, .07); color: #be123c; }
  .toast {
    position: fixed; right: 22px; bottom: 22px; z-index: 999; max-width: 430px; cursor: pointer;
    padding: 11px 15px; border-radius: 12px; font-size: 12.8px; line-height: 1.5;
    border: 1px solid var(--line-strong); background: rgba(255, 255, 255, .97); color: var(--ink);
    box-shadow: 0 18px 46px -16px rgba(30, 41, 59, .28); backdrop-filter: blur(16px);
    animation: slideUp .25s ease-out;
  }
  .toast.err { border-color: rgba(225, 29, 72, .45); background: #fff5f6; color: #be123c; }
  .toast.ok { border-color: rgba(5, 150, 105, .38); background: #f0fdf7; color: #047857; }
  @keyframes slideUp { from { opacity: 0; transform: translateY(12px); } to { opacity: 1; transform: none; } }

  /* ---------------- hero / composer ---------------- */
  .hero { padding: 6px 2px 20px; }
  .hero-eyebrow {
    display: inline-flex; align-items: center; gap: 8px; font-size: 10.5px; letter-spacing: 2px;
    font-weight: 700; color: #4056d6; text-transform: uppercase;
  }
  .spark-line { width: 22px; height: 1px; background: var(--grad); display: inline-block; }
  .hero h2 { margin: 12px 0 10px; font-size: 31px; line-height: 1.24; letter-spacing: -.6px; font-weight: 700; color: #0f172a; }
  .hero p { margin: 0; color: var(--muted); font-size: 13.5px; max-width: 820px; line-height: 1.7; }
  .hero-stats { display: flex; flex-wrap: wrap; gap: 8px; margin-top: 16px; }
  .hero-stats span {
    display: inline-flex; align-items: baseline; gap: 5px; font-size: 11.5px; color: var(--muted);
    padding: 5px 10px; border-radius: 999px; border: 1px solid var(--line);
    background: rgba(255, 255, 255, .72);
  }
  .hero-stats b { font-family: var(--mono); font-size: 13px; color: #1e293b; font-weight: 600; }
  .has-session .hero { display: none; }
  .has-session .composer { display: none; }
  .has-session.show-composer .composer { display: block; margin-top: 4px; }
  .composer {
    position: relative; border-radius: 18px; padding: 17px 18px 14px;
    background: linear-gradient(180deg, rgba(255, 255, 255, .97), rgba(247, 250, 255, .93));
    border: 1px solid rgba(79, 110, 247, .24);
    box-shadow: 0 26px 70px -42px rgba(79, 110, 247, .45), 0 1px 0 #fff inset;
    backdrop-filter: blur(16px); transition: border-color .2s, box-shadow .2s;
  }
  .composer:focus-within { border-color: rgba(79, 110, 247, .62);
    box-shadow: 0 28px 80px -40px rgba(79, 110, 247, .6), 0 0 0 1px rgba(79, 110, 247, .16); }
  .composer::before {
    content: ""; position: absolute; inset: 0; border-radius: 18px; pointer-events: none;
    background: linear-gradient(120deg, rgba(79,110,247,.06), transparent 35%, transparent 70%, rgba(14,165,183,.05));
  }
  .composer-top { display: flex; align-items: center; justify-content: space-between; gap: 12px; flex-wrap: wrap;
                  margin-bottom: 12px; position: relative; }
  .composer-title { display: flex; align-items: center; gap: 8px; font-size: 13.2px; flex-wrap: wrap; }
  .composer-title b { font-weight: 600; color: #0f172a; }
  .composer-sub { color: var(--dim); font-size: 11.5px; }
  .icon-spark { width: 24px; height: 24px; border-radius: 8px; display: grid; place-items: center;
                background: rgba(79, 110, 247, .10); border: 1px solid rgba(79, 110, 247, .24); color: #4056d6; }
  .icon-spark svg { width: 14px; height: 14px; }
  .composer textarea#req-text {
    position: relative; background: #ffffff; border: 1px solid var(--line-strong);
    font-size: 14.5px; min-height: 88px; padding: 13px 15px; line-height: 1.65;
  }
  .composer-actions { display: flex; align-items: flex-start; justify-content: space-between; gap: 12px; flex-wrap: wrap;
                      margin-top: 11px; position: relative; }
  .chips { display: flex; flex-wrap: wrap; gap: 6px; align-items: center; flex: 1; min-width: 240px; }
  .chips .chip { cursor: pointer; transition: background .16s, border-color .16s, color .16s, transform .16s; }
  .chip { cursor: pointer; transition: background .16s, border-color .16s, color .16s, transform .16s; }
  .chip:hover, .rchip:hover { background: rgba(79, 110, 247, .10); border-color: rgba(79, 110, 247, .4);
                              color: #0f172a; transform: translateY(-1px); }
  .chip b { font-family: var(--mono); font-size: 10.8px; color: #4056d6; }
  .composer-btns { display: flex; align-items: center; gap: 8px; }
  .composer-note { margin-top: 9px; font-size: 11.2px; color: var(--dim); position: relative; }

  /* ---------------- session bar / empty ---------------- */
  .session-bar { display: flex; align-items: center; justify-content: space-between; gap: 12px; flex-wrap: wrap;
                 padding: 12px 16px; margin-top: 16px; }
  .session-left, .session-right { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
  #session-select { min-width: 260px; max-width: 540px; flex: 1; }
  .check-label { display: inline-flex; align-items: center; gap: 6px; font-size: 12px; color: var(--muted); cursor: pointer; }
  .check-label input { accent-color: #4f6ef7; }
  .empty-wrap { margin-top: 26px; }
  .empty-intro h3 { margin: 8px 0 6px; font-size: 19px; letter-spacing: -.2px; font-weight: 650; color: #0f172a; }
  .empty-intro p { margin: 0; color: var(--muted); font-size: 13px; }
  .roster-grid { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 12px; margin-top: 18px; }
  .roster-card {
    position: relative; overflow: hidden; padding: 16px 16px 14px; border-radius: 15px;
    border: 1px solid rgba(30, 41, 59, .08); background: linear-gradient(180deg, #ffffff, #f8faff);
    box-shadow: 0 12px 30px -26px rgba(30, 41, 59, .35);
    transition: transform .2s, border-color .2s, box-shadow .2s;
  }
  .roster-card:hover { transform: translateY(-2px); border-color: rgba(79, 110, 247, .3);
                       box-shadow: 0 18px 42px -26px rgba(79, 110, 247, .4); }
  .roster-card .num {
    position: absolute; right: 12px; top: 6px; font-family: var(--mono); font-size: 40px; font-weight: 700;
    color: rgba(30, 41, 59, .06); letter-spacing: -2px; pointer-events: none;
  }
  .roster-card .rc-k { font-size: 10.5px; letter-spacing: 1.6px; color: #4056d6; font-weight: 700; text-transform: uppercase; }
  .roster-card b { display: block; margin: 7px 0 5px; font-size: 14px; font-weight: 650; color: #0f172a; }
  .roster-card p { margin: 0; font-size: 12px; color: var(--muted); line-height: 1.6; }
  .roster-card.human { border-color: rgba(245, 158, 11, .28);
                       background: linear-gradient(180deg, #fffcf3, #ffffff); }
  .roster-card.human .rc-k { color: #b45309; }
  .trust-row { display: flex; flex-wrap: wrap; gap: 8px; margin-top: 16px; }
  .trust-chip { color: var(--muted); font-size: 11.5px; background: rgba(255, 255, 255, .7); }

  /* ---------------- session strip / flow ---------------- */
  .session-strip { display: flex; align-items: center; justify-content: space-between; gap: 16px;
                   flex-wrap: wrap; padding: 14px 18px; margin-top: 14px; }
  .strip-main { display: flex; align-items: center; gap: 18px; flex-wrap: wrap; flex: 1; min-width: 0; }
  .strip-stage { display: flex; flex-direction: column; gap: 2px; padding-right: 18px; border-right: 1px solid var(--line); }
  .strip-stage b { font-size: 15px; font-weight: 650; letter-spacing: -.1px; color: #0f172a; }
  .strip-meta { display: flex; flex-wrap: wrap; gap: 6px 16px; font-size: 12px; color: #475569; }
  .strip-meta b { color: #0f172a; font-weight: 600; }
  .strip-side .muted { font-family: var(--mono); font-size: 10.8px; text-align: right; }
  .flow { display: grid; grid-template-columns: repeat(6, minmax(0, 1fr)); gap: 10px; }
  .flow.flow-static { grid-template-columns: repeat(5, minmax(0, 1fr)); }
  .node {
    position: relative; padding: 12px 12px 11px; border-radius: 13px; min-width: 0;
    background: rgba(255, 255, 255, .86); border: 1px solid var(--line);
    box-shadow: 0 2px 8px -5px rgba(30, 41, 59, .18);
    transition: border-color .25s, box-shadow .25s, opacity .25s, transform .25s;
  }
  .node:not(:first-child)::before {
    content: ""; position: absolute; left: -11px; top: 50%; width: 11px; height: 1px;
    background: linear-gradient(90deg, transparent, rgba(30, 41, 59, .2));
  }
  .node-top { display: flex; align-items: center; justify-content: space-between; gap: 6px; margin-bottom: 9px; }
  .node-no {
    font-family: var(--mono); font-size: 10px; font-weight: 700; letter-spacing: .6px;
    color: #4056d6; padding: 2px 6px; border-radius: 6px;
    border: 1px solid rgba(79, 110, 247, .2); background: rgba(79, 110, 247, .08);
  }
  .node-state { display: inline-flex; align-items: center; gap: 4px; font-size: 10px; font-weight: 600; color: var(--dim); }
  .node-state i { width: 5px; height: 5px; border-radius: 50%; background: currentColor; }
  .node b { display: block; font-size: 12.6px; font-weight: 650; margin-bottom: 3px; color: #0f172a; }
  .node > span { display: block; color: var(--muted); font-size: 11px; line-height: 1.5; }
  .node.done { border-color: rgba(5, 150, 105, .26);
               background: linear-gradient(180deg, #f0fdf7, #ffffff); }
  .node.done .node-state { color: #059669; }
  .node.done .node-no { color: #047857; border-color: rgba(5, 150, 105, .26); background: rgba(5, 150, 105, .07); }
  .node.active {
    border-color: transparent;
    background: linear-gradient(#ffffff, #ffffff) padding-box, var(--grad) border-box;
    box-shadow: 0 0 0 1px rgba(79, 110, 247, .18), 0 16px 38px -22px rgba(79, 110, 247, .55);
    animation: activePulse 2.6s ease-in-out infinite;
  }
  .node.active .node-state { color: #4056d6; }
  .node.active .node-state i { animation: blink 1.2s infinite; }
  .node.error { border-color: rgba(225, 29, 72, .3);
                background: linear-gradient(180deg, #fff5f6, #ffffff); }
  .node.error .node-state { color: #e11d48; }
  .node.pending { opacity: .62; }
  .node.skip { opacity: .35; }
  .flow-static .node { opacity: 1; background: rgba(249, 251, 255, .92); }
  .flow-static .node .node-no { color: #6d28d9; border-color: rgba(124, 92, 255, .24);
                                 background: rgba(124, 92, 255, .08); }
  @keyframes activePulse { 0%, 100% { box-shadow: 0 0 0 1px rgba(79,110,247,.16), 0 14px 34px -24px rgba(79,110,247,.4); }
                           50% { box-shadow: 0 0 0 1px rgba(124,92,255,.32), 0 18px 44px -20px rgba(124,92,255,.55); } }
  @keyframes blink { 0%, 100% { opacity: 1; } 50% { opacity: .25; } }

  /* ---------------- panels (approval / next step) ---------------- */
  #approval-panel { margin-top: 14px; }
  .panel {
    position: relative; overflow: hidden; padding: 17px 19px; border-radius: 15px; margin-top: 14px;
    border: 1px solid rgba(79, 110, 247, .22);
    background: linear-gradient(180deg, rgba(255, 255, 255, .97), rgba(249, 251, 255, .94));
    box-shadow: var(--shadow);
  }
  .panel.approval { border-color: rgba(217, 119, 6, .28);
                    background: linear-gradient(180deg, #fffbf2, #ffffff); }
  .panel.approval::before {
    content: ""; position: absolute; left: 0; top: 0; height: 2px; width: 100%;
    background: linear-gradient(90deg, transparent, rgba(217, 119, 6, .8), rgba(124, 92, 255, .65), transparent);
    background-size: 200% 100%; animation: shimmer 3.2s linear infinite;
  }
  .panel.ok { border-color: rgba(5, 150, 105, .28);
              background: linear-gradient(180deg, #f3fdf9, #ffffff); }
  .panel.warn { border-color: rgba(217, 119, 6, .28); }
  .panel.danger { border-color: rgba(225, 29, 72, .28);
                  background: linear-gradient(180deg, #fff5f6, #ffffff); }
  .panel h3 { margin: 0 0 8px; font-size: 15px; font-weight: 650; display: flex; align-items: center; gap: 8px; flex-wrap: wrap; color: #0f172a; }
  .panel .panel-badge {
    display: inline-flex; align-items: center; gap: 5px; font-size: 10px; letter-spacing: 1.2px; font-weight: 700;
    padding: 3px 8px; border-radius: 999px; color: #b45309; border: 1px solid rgba(217, 119, 6, .28);
    background: rgba(217, 119, 6, .08); text-transform: uppercase;
  }
  .panel .panel-badge.blue { color: #4056d6; border-color: rgba(79, 110, 247, .26); background: rgba(79, 110, 247, .08); }
  .panel .panel-badge.green { color: #047857; border-color: rgba(5, 150, 105, .26); background: rgba(5, 150, 105, .08); }
  @keyframes shimmer { from { background-position: 200% 0; } to { background-position: -200% 0; } }
  .toolbar { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; margin: 8px 0 4px; }
  .rchips { display: flex; flex-wrap: wrap; gap: 6px; margin: 10px 0 4px; align-items: center; }
  .rchip { cursor: pointer; background: rgba(79, 110, 247, .05); border-color: rgba(79, 110, 247, .2);
           color: #334155; font-family: inherit; }
  .rchip.add { background: rgba(5, 150, 105, .05); border-color: rgba(5, 150, 105, .2); color: #047857; }
  .spec-tiles { display: grid; grid-template-columns: repeat(auto-fit, minmax(128px, 1fr)); gap: 8px; margin: 12px 0; }
  .spec-tile { border: 1px solid var(--line); border-radius: 11px; padding: 9px 11px; background: #f8fafc; }
  .spec-tile .k { font-size: 10px; letter-spacing: 1px; color: var(--dim); text-transform: uppercase; font-weight: 600; }
  .spec-tile .v { margin-top: 4px; font-size: 12.5px; color: #0f172a; font-weight: 600; word-break: break-word; }
  .ddl-box { margin: 12px 0 4px; border: 1px solid var(--line); border-radius: 12px; background: #fbfcff; padding: 10px 12px; }
  .ddl-head { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; margin-bottom: 6px; }
  .ddl-head b { font-size: 12.5px; color: var(--ink); }
  .ddl-box pre { margin: 4px 0 6px; max-height: 240px; background: #f1f5fb; border-color: rgba(79, 110, 247, .14); }
  .ddl-box #spec-ddl { max-height: none; }
  .ddl-box details { margin-top: 4px; }
  .ddl-err { color: #be123c; font-size: 12px; }
  #spec-editor { background: #fbfcff; color: #1e293b; border: 1px solid var(--line-strong); font-family: var(--mono);
                 font-size: 11.9px; line-height: 1.55; padding: 13px 14px; min-height: 360px; tab-size: 2; }
  #spec-instruction { flex: 1; min-width: 280px; }
  .plain { margin: 8px 0 10px; padding-left: 18px; font-size: 12.5px; line-height: 1.65; color: #475569; }
  .plain li { margin: 3px 0; }
  .cand {
    display: flex; gap: 9px; align-items: flex-start; padding: 9px 10px; margin-top: 6px; cursor: pointer;
    border: 1px solid var(--line); border-radius: 11px; background: #fbfcff;
    transition: border-color .16s, background .16s;
  }
  .cand:hover { border-color: rgba(79, 110, 247, .4); background: rgba(79, 110, 247, .05); }
  .cand input { margin-top: 3px; accent-color: #4f6ef7; }
  .cand .score { font-family: var(--mono); font-size: 10.5px; color: #4056d6; margin-left: 4px; }
  .rec-card { margin-top: 10px; border: 1px solid rgba(5, 150, 105, .30); border-radius: 12px;
              background: linear-gradient(135deg, rgba(5, 150, 105, .07), rgba(79, 110, 247, .05));
              padding: 12px 14px; }
  .rec-head { display: flex; align-items: center; flex-wrap: wrap; gap: 8px; font-size: 13px; margin-bottom: 4px; color: var(--ink); }
  .rec-head b { font-family: var(--mono); }
  .rec-card pre.rec-sql { margin: 6px 0 8px; max-height: 190px; overflow: auto; background: #f1f5fb;
                          border: 1px solid rgba(79, 110, 247, .14); border-radius: 10px; padding: 9px 11px;
                          font-family: var(--mono); font-size: 12px; line-height: 1.5; white-space: pre; color: #1e293b; }
  .rec-sample { font-family: var(--mono); font-size: 11px; color: var(--muted); margin-top: 4px; }
  .draft-src { margin: 8px 0 2px; display: flex; flex-wrap: wrap; gap: 8px; align-items: center; font-size: 12px; color: var(--muted); }
  .pill.new-req { color: #6d28d9; border-color: rgba(124, 92, 255, .30); background: rgba(124, 92, 255, .08); }

  /* ---------------- artifact cards / tables ---------------- */
  #bench-cards .card { margin-top: 14px; }
  .case-table { width: 100%; border-collapse: collapse; font-size: 11.8px; margin: 8px 0 10px; }
  .case-table th, .case-table td { padding: 7px 9px; border-bottom: 1px solid var(--line);
                                   text-align: left; vertical-align: top; color: #475569; }
  .case-table th { color: var(--dim); font-size: 10.5px; letter-spacing: .8px; text-transform: uppercase; font-weight: 600; }
  .trace-item {
    display: flex; align-items: baseline; gap: 9px; padding: 8px 4px; font-size: 12px;
    border-bottom: 1px dashed rgba(30, 41, 59, .1);
  }
  .trace-item:last-child { border-bottom: none; }
  .trace-seq { font-family: var(--mono); font-size: 10.5px; color: var(--dim); min-width: 26px; }
  .role-pill {
    font-size: 10.5px; font-weight: 650; padding: 2px 7px; border-radius: 6px; min-width: 66px; text-align: center;
    border: 1px solid rgba(79, 110, 247, .2); background: rgba(79, 110, 247, .08); color: #4056d6;
  }
  .role-pill.human { border-color: rgba(217, 119, 6, .26); background: rgba(217, 119, 6, .08); color: #b45309; }
  .trace-item b { color: #1e293b; font-weight: 600; font-family: var(--mono); font-size: 11.2px; }
  .trace-sum { flex: 1; color: #64748b; }
  .trace-time { font-family: var(--mono); font-size: 10.2px; color: var(--dim); }

  /* ---------------- board ---------------- */
  .board-head { display: flex; align-items: flex-end; justify-content: space-between; gap: 16px; flex-wrap: wrap; margin-bottom: 18px; }
  .board-title { margin: 8px 0 0; font-size: 27px; letter-spacing: -.5px; font-weight: 700; color: #0f172a; }
  .grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(188px, 1fr)); gap: 12px; }
  .metric { padding: 15px 16px; overflow: hidden; }
  .metric::after { content: ""; position: absolute; right: -30px; top: -30px; width: 90px; height: 90px;
                   border-radius: 50%; background: radial-gradient(circle, rgba(79,110,247,.12), transparent 68%); }
  .metric .k { color: var(--dim); font-size: 10.5px; letter-spacing: 1.2px; text-transform: uppercase;
               font-weight: 650; margin-bottom: 7px; }
  .metric .v { font-size: 25px; font-weight: 700; letter-spacing: -.5px; color: #0f172a; line-height: 1.15; }
  .metric .s { color: var(--muted); font-size: 11.5px; margin-top: 6px; }
  .table-wrap { border: 1px solid var(--line); border-radius: 14px; overflow: auto; background: rgba(255, 255, 255, .92);
                box-shadow: var(--shadow); }
  table#task-table { width: 100%; border-collapse: collapse; font-size: 12.4px; }
  #task-table th, #task-table td { text-align: left; padding: 11px 12px; border-bottom: 1px solid var(--line);
                                    vertical-align: top; }
  #task-table th { background: #f8fafc; color: var(--dim); font-size: 10.5px; letter-spacing: 1px;
                   text-transform: uppercase; font-weight: 650; white-space: nowrap; position: sticky; top: 0; }
  #task-table tr:last-child td { border-bottom: none; }
  tr.task-row { cursor: pointer; transition: background .15s; }
  tr.task-row:hover { background: rgba(79, 110, 247, .05); }
  tr.task-row.active { background: linear-gradient(90deg, rgba(79, 110, 247, .10), rgba(124, 92, 255, .04)); }
  .raw { color: #475569; max-width: 430px; }
  .detail { margin-top: 16px; }
  .cols { display: grid; grid-template-columns: 1.08fr .92fr; gap: 14px; }
  .board-toolbar { margin: 4px 0 12px; }

  footer { color: var(--dim); font-size: 11.5px; margin-top: 34px; line-height: 1.75;
           border-top: 1px solid var(--line); padding-top: 16px; }

  /* ---------------- responsive ---------------- */
  @media (max-width: 1180px) { .flow { grid-template-columns: repeat(3, minmax(0, 1fr)); } .flow-static { grid-template-columns: repeat(5, minmax(0, 1fr)); } }
  @media (max-width: 1020px) {
    .sidebar { display: none; }
    .content { padding: 20px 18px 60px; }
    .topbar { padding: 12px 18px; }
    .roster-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
    .cols { grid-template-columns: 1fr; }
  }
  @media (max-width: 720px) {
    .hero h2 { font-size: 25px; }
    .flow, .flow-static { grid-template-columns: repeat(2, minmax(0, 1fr)); }
    .node:not(:first-child)::before { display: none; }
    .roster-grid { grid-template-columns: 1fr; }
    .session-strip { align-items: flex-start; }
  }
  @media (prefers-reduced-motion: reduce) {
    *, *::before, *::after { animation-duration: .001s !important; animation-iteration-count: 1 !important;
                             transition-duration: .001s !important; }
  }
</style>
</head>
<body>
<div id="bgfx" aria-hidden="true"><span class="orb o1"></span><span class="orb o2"></span><span class="orb o3"></span></div>
<div class="app">
  <aside class="sidebar">
    <a class="brand" href="#" onclick="return false">
      <span class="brand-mark">
        <svg viewBox="0 0 24 24" fill="none" stroke="#fff" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">
          <path d="M12 3l1.9 4.6L18.5 9.5l-4.6 1.9L12 16l-1.9-4.6L5.5 9.5l4.6-1.9L12 3z"/>
          <path d="M18.5 15.5l.8 2 2 .8-2 .8-.8 2-.8-2-2-.8 2-.8.8-2z" opacity=".8"/>
        </svg>
      </span>
      <span class="brand-text"><b>ADQUEST</b><small>DevAgent · 研发智能体</small></span>
    </a>
    <div class="side-label">工作区</div>
    <nav class="nav">
      <button id="tab-btn-bench" class="nav-btn active">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round">
          <path d="M4 6h16M4 12h16M4 18h10"/><circle cx="19" cy="18" r="2"/>
        </svg>
        <span>交互工作台</span><i class="nav-badge">LIVE</i>
      </button>
      <button id="tab-btn-board" class="nav-btn">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round">
          <path d="M4 19V9M10 19V5M16 19v-7M22 19H2"/><path d="M4 9l6-4 6 3 5-5"/>
        </svg>
        <span>评测看板</span>
      </button>
    </nav>
    <div class="side-label" style="margin-top:24px">Agent 编队</div>
    <ul class="roster">
      <li><span class="rn">01</span><div><b>Router</b><small>六类意图 · 权限闸门</small></div><i class="rdot"></i></li>
      <li><span class="rn">02</span><div><b>Analyst</b><small>需求 → 规格草案</small></div><i class="rdot"></i></li>
      <li><span class="rn">03</span><div><b>Developer</b><small>DDL + 装载 SQL</small></div><i class="rdot"></i></li>
      <li><span class="rn">04</span><div><b>Tester</b><small>独立沙箱 · 全量用例</small></div><i class="rdot"></i></li>
      <li><span class="rn">05</span><div><b>Reviewer</b><small>七类确定性规则</small></div><i class="rdot"></i></li>
      <li><span class="rn human">H</span><div><b>Human</b><small>三处人工审批卡点</small></div><i class="rdot amber"></i></li>
    </ul>
    <div class="side-foot">
      <div class="engine">
        <div class="engine-head"><span class="pulse-dot"></span><b>引擎在线</b><span class="engine-ver">v__VERSION__</span></div>
        <div class="engine-row"><span>执行模式</span><span>确定性 · 可审计</span></div>
        <div class="engine-row"><span>外部模型</span><span>工作台不调用</span></div>
        <div class="engine-row"><span>数据</span><span>合成 · 固定种子</span></div>
      </div>
    </div>
  </aside>
  <div class="main">
    <header class="topbar">
      <div class="crumbs">
        <span class="crumb-dim">项目一</span><span class="sep">/</span><span>数据研发全链路多 Agent</span>
      </div>
      <div class="top-actions">
        <span class="online-pill"><i></i>本地服务在线</span>
        <span class="mode-pill">HUMAN-IN-THE-LOOP</span>
      </div>
    </header>
    <div id="top-progress"></div>
    <div class="content">
      <div id="flash" class="banner"></div>
      <div id="toast" class="toast" style="display:none" title="点击关闭"></div>

      <!-- ===================== 交互工作台 ===================== -->
      <section id="tab-bench">
        <div class="hero" id="bench-hero">
          <div class="hero-eyebrow"><span class="spark-line"></span>MULTI-AGENT DATA DEVELOPMENT · HUMAN IN THE LOOP</div>
          <h2>一句话需求，<span class="grad-text">推进到可交付的数仓任务</span></h2>
          <p>Router 分诊 · Analyst 起草规格 · 人工审批冻结 · Developer 生成 DDL / 装载 SQL · Tester 独立沙箱验证 · Reviewer 七规则审阅 · 终审放行。每一步可点、可停、可审计。</p>
          <div class="hero-stats">
            <span><b>6</b> 执行环节</span>
            <span><b>3</b> 人工审批卡点</span>
            <span><b>20</b> 已注册任务</span>
            <span><b>0</b> 外部模型调用</span>
          </div>
        </div>

        <div class="composer" id="composer">
          <div class="composer-top">
            <div class="composer-title">
              <span class="icon-spark">
                <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round">
                  <path d="M12 3l1.9 4.6L18.5 9.5l-4.6 1.9L12 16l-1.9-4.6L5.5 9.5l4.6-1.9L12 3z"/>
                </svg>
              </span>
              <b>描述业务需求</b>
              <span class="composer-sub">输入原文或口语描述 · Enter 提交 · Shift+Enter 换行</span>
            </div>
          </div>
          <textarea id="req-text" rows="3" placeholder="例：投放组想每天按投放单元看买量转化（消耗 / 曝光 / 点击 / 激活 / 付费笔数 / 付费金额），还要能找回委托人"></textarea>
          <div class="composer-actions">
            <div class="chips" id="sample-chips"></div>
            <div class="composer-btns">
              <button id="btn-clear" class="btn ghost sm">清空</button>
              <button id="btn-start" class="btn primary">开始会话 · ① 路由分诊</button>
            </div>
          </div>
          <div class="composer-note">默认以「数据研发工程师」身份提交，拥有全流程权限。命中已注册需求（相似度 &gt; 90%）且目标表已上线 → 优先推荐已有表并直接给出查询 SQL；未命中按「新需求起草」：生成档 LLM 起草新规格 + 校验器严格预演 + 人工审批冻结兜底。</div>
        </div>

        <div class="session-bar card">
          <div class="session-left">
            <span class="section-kicker">会话记录</span>
            <select id="session-select"></select>
            <button id="btn-open" class="btn sm">打开</button>
            <label class="check-label"><input type="checkbox" id="show-archived"> 显示已归档</label>
          </div>
          <div class="session-right">
            <button id="btn-new" class="btn ghost sm">＋ 新需求</button>
            <button id="btn-archive" class="btn ghost sm" disabled>归档</button>
            <button id="btn-delete" class="btn danger sm" disabled>删除</button>
          </div>
        </div>

        <div id="bench-empty" class="empty-wrap">
          <div class="empty-intro">
            <div class="section-kicker">HOW IT WORKS</div>
            <h3>六环推进 · 三处人工审批 · 全程可追溯</h3>
            <p>从一个会话开始：每一步只执行一环，到达审批卡点会停下等你确认，绝不自动越权交付。</p>
          </div>
          <div class="roster-grid">
            <div class="roster-card">
              <span class="num">01</span><div class="rc-k">Router</div><b>路由分诊</b>
              <p>以数据研发工程师身份（全流程权限）判定六类意图（develop / clarify / refuse / human / project2 / explore / ticket），非 develop 直接给出口结论。</p>
            </div>
            <div class="roster-card">
              <span class="num">02</span><div class="rc-k">Analyst</div><b>起草规格</b>
              <p>把需求原文转成结构化的 spec.json：目标表、粒度、回刷窗口、指标、输出列与验收判据；只出草案，不冻结。</p>
            </div>
            <div class="roster-card human">
              <span class="num">H1</span><div class="rc-k">Human Approval</div><b>人工审批① · 规格冻结</b>
              <p>可用自然语言让 Analyst 重起草，可直接编辑 JSON；确认后写 manifest（确认人 / 时间 / sha256）并生成 tests.yaml。</p>
            </div>
            <div class="roster-card">
              <span class="num">03</span><div class="rc-k">Developer</div><b>生成 DDL + 装载 SQL</b>
              <p>只读冻结规格，通过静态校验后在沙箱建表并装数；失败会留 DEVELOPER_ERROR 裁决，等人工决定是否重修。</p>
            </div>
            <div class="roster-card">
              <span class="num">04</span><div class="rc-k">Tester</div><b>独立沙箱验证</b>
              <p>在独立沙箱重放 SQL，跑 tests.yaml 全量固定判据 + 派生用例；输出逐用例报告与未过明细。</p>
            </div>
            <div class="roster-card">
              <span class="num">05</span><div class="rc-k">Reviewer</div><b>七规则审阅</b>
              <p>naming / dialect / write_scope / scan_volume / permission / lineage / test_coverage 七类确定性规则；打回可重修最多 2 次。</p>
            </div>
          </div>
          <div class="trust-row">
            <span class="trust-chip">✦ 确定性规则引擎 · 离线可跑</span>
            <span class="trust-chip">✦ 会话产物落 runs/console/&lt;sid&gt;/</span>
            <span class="trust-chip">✦ 冻结 spec 带 sha256 审批记录</span>
            <span class="trust-chip">✦ 打回重修最多 2 次，过后转人工</span>
            <span class="trust-chip">✦ 人工审批③ 终审放行才交付</span>
          </div>
        </div>

        <div id="bench-body" style="display:none">
          <div class="session-strip card">
            <div class="strip-main">
              <div class="strip-stage"><span class="section-kicker">当前阶段</span><b id="session-stage-title">—</b></div>
              <div class="strip-meta" id="session-kv"></div>
            </div>
            <div class="strip-side"><div id="session-meta" class="muted"></div></div>
          </div>
          <div class="section-title">执行链路 <small id="bench-flow-hint"></small></div>
          <div class="flow" id="bench-flow"></div>
          <div id="approval-panel"></div>
          <div id="bench-cards"></div>
          <div class="card log-card">
            <div class="card-head"><h3>过程日志</h3><span class="kicker-pill">TRACE · 全部步骤可审计</span></div>
            <div id="bench-log"></div>
          </div>
        </div>
      </section>

      <!-- ===================== 评测看板 ===================== -->
      <section id="tab-board" style="display:none">
        <div id="banner" class="banner"></div>
        <div class="board-head">
          <div>
            <div class="hero-eyebrow"><span class="spark-line"></span>EVALUATION BOARD · 20 TASKS ×3</div>
            <h2 class="board-title">评测看板 <span class="grad-text">多 Agent vs 单 Agent</span></h2>
          </div>
          <div class="board-actions"><button id="refresh" class="btn ghost sm">刷新结果</button></div>
        </div>
        <div id="metrics" class="grid metrics-grid"></div>

        <div class="section-title">参考链路 <small>Router 入口 · 读前审批 · 产物文件传递 · 检查点续跑 · trace 逐跳</small></div>
        <div class="flow flow-static">
          <div class="node"><div class="node-top"><span class="node-no">01</span></div><b>Router</b><span>六类意图 + 主体鉴权 + D 类出口，不产 SQL</span></div>
          <div class="node"><div class="node-top"><span class="node-no">02</span></div><b>Analyst</b><span>业务原话 → 冻结 spec.json（sha256 + 人工确认）</span></div>
          <div class="node"><div class="node-top"><span class="node-no">03</span></div><b>Developer</b><span>冻结 spec + 语义层片段 → DDL + 装载 SQL → 静态校验</span></div>
          <div class="node"><div class="node-top"><span class="node-no">04</span></div><b>Tester</b><span>tests.yaml（固定判据原样留档）→ 独立沙箱重放 → report</span></div>
          <div class="node"><div class="node-top"><span class="node-no">05</span></div><b>Reviewer</b><span>七类确定性规则 → verdict；限 2 次打回后转人工</span></div>
        </div>

        <div class="section-title">20 条任务集 <small>点任意一行看冻结规格 / DDL / 装载 SQL / trace / 单 Agent 对照</small></div>
        <div class="toolbar board-toolbar">
          <select id="run-select"></select>
          <button id="run-btn" class="btn primary sm">▶ 现场运行所选任务</button>
          <span id="run-status" class="muted"></span>
        </div>
        <div class="table-wrap">
          <table id="task-table">
            <thead><tr>
              <th>任务</th><th>类</th><th>需求原话</th><th>多 Agent（一次通过 / 通过）</th>
              <th>单 Agent</th><th>一致</th><th>说明</th>
            </tr></thead>
            <tbody id="task-body"><tr><td colspan="7" class="muted">加载中…</td></tr></tbody>
          </table>
        </div>
        <div id="detail" class="detail"></div>
      </section>

      <footer>
        本地演示服务（标准库 HTTP · 零外链 CDN · v__VERSION__）· 数据为合成数据，由 <code>scripts/gen_data.py</code> 固定种子生成。
        评测结果卡与报告：<code>build/devagent_gate_card.md</code> / <code>build/devagent_gate_report.json</code>；交互会话产物：<code>runs/console/&lt;会话ID&gt;/</code>。
        口径：一次通过 = 冻结规格后无打回、Tester 全过 + Reviewer 放行；人工干预只计开发链路异常介入；多 Agent 侧为确定性规格驱动实现，单 Agent 侧真调生成档模型，两者不是同模型换架构的纯对照。
      </footer>
    </div>
  </div>
</div>

<script>
const $ = (id) => document.getElementById(id);
const STAGE_LABEL = {
  new: '待路由分诊', routed_develop: '已分诊 · 待起草规格', spec_draft: '规格草案 · 待人工审批①',
  spec_rejected: '规格被驳回（终态）', await_developer: '待 Developer 生成', await_tester: '待 Tester 测试',
  await_reviewer: '待 Reviewer 审阅', await_repair_decision: 'Reviewer 打回 · 待人工决策',
  await_final_approval: 'Reviewer 放行 · 待终审', human_required: '转人工（终态）', done: '已交付（终态）',
  exit: 'Router 出口结束（终态）'
};
const STATUS_LABEL = { active: '进行中', exited: '出口结束', done: '已交付', human_required: '转人工', rejected: '已驳回' };

const state = { tab: 'bench', report: null, tasks: [], active: null };
const B = { sid: null, session: null, tasks: [], sessions: [], includeArchived: false, busy: false };

function esc(s) {
  return String(s == null ? '' : s).replace(/[&<>"']/g, c => (
    {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
}
function pct(x) { return (x == null) ? '—' : (Number(x) * 100).toFixed(1) + '%'; }
function fmtTime(s) { return s ? String(s).replace('T', ' ').slice(0, 19) : '—'; }

async function api(path, body, method) {
  const opt = { headers: {} };
  if (body !== undefined) {
    opt.method = method || 'POST';
    opt.headers['Content-Type'] = 'application/json';
    opt.body = JSON.stringify(body);
  } else if (method) opt.method = method;
  const res = await fetch(path, opt);
  let j = null;
  try { j = await res.json(); } catch (e) {}
  if (!res.ok || (j && j.ok === false)) {
    throw new Error((j && (j.error || j.message)) || ('HTTP ' + res.status));
  }
  return j;
}

let flashTimer = null;
let toastTimer = null;
function toast(msg, isErr) {
  const el = $('toast');
  el.textContent = msg;
  el.className = 'toast ' + (isErr ? 'err' : 'ok');
  el.style.display = 'block';
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { el.style.display = 'none'; }, 4500);
}
function copyText(text, okMsg) {
  const done = () => toast(okMsg || '已复制', false);
  const fallback = () => {
    try {
      const ta = document.createElement('textarea');
      ta.value = text; ta.style.position = 'fixed'; ta.style.left = '-9999px';
      document.body.appendChild(ta); ta.select();
      const ok = document.execCommand('copy');
      document.body.removeChild(ta);
      if (ok) done(); else toast('复制失败，请手动选中 SQL 复制', true);
    } catch (e) { toast('复制失败：' + e.message, true); }
  };
  if (navigator.clipboard && navigator.clipboard.writeText) {
    navigator.clipboard.writeText(text).then(done).catch(fallback);
  } else fallback();
}
function flash(msg, isErr) {
  const el = $('flash');
  el.style.display = 'block';
  el.className = 'banner' + (isErr ? ' err' : '');
  el.textContent = msg;
  if (isErr) toast(msg, true);
  clearTimeout(flashTimer);
  flashTimer = setTimeout(() => { el.style.display = 'none'; }, 6000);
}
function busyOn(msg) {
  B.busy = true;
  $('top-progress').classList.add('on');
  if (msg) flash(msg, false);
  document.body.classList.add('is-busy');
}
function busyOff() {
  B.busy = false;
  $('top-progress').classList.remove('on');
  $('top-progress').style.width = '';
  document.body.classList.remove('is-busy');
}

function setTab(tab) {
  state.tab = tab;
  $('tab-bench').style.display = tab === 'bench' ? '' : 'none';
  $('tab-board').style.display = tab === 'board' ? '' : 'none';
  $('tab-btn-bench').classList.toggle('active', tab === 'bench');
  $('tab-btn-board').classList.toggle('active', tab === 'board');
  $('flash').style.display = 'none';
  if (tab === 'board') loadBoard();
}

/* ============================ 交互工作台 ============================ */
function renderChips() {
  const ids = ['A1', 'A3', 'B2', 'C4', 'D1', 'D2', 'D5', 'C5'];
  const box = $('sample-chips');
  const NEW_TEXT = '按游戏和渠道看每天各渠道的流量表现（DAU、新增、活跃、付费用户）';
  box.innerHTML = '<span class="muted" style="font-size:11.5px">示例：</span>' + ids.map(id => {
    const t = B.tasks.find(x => x.id === id);
    if (!t) return '';
    const raw = String(t.raw || '');
    const short = raw.length > 12 ? raw.slice(0, 12) + '…' : raw;
    return '<span class="chip" data-id="' + id + '" title="' + esc(raw) + '"><b>' + id + '</b> ' + esc(short) + '</span>';
  }).join('') +
  '<span class="chip" data-text="' + esc(NEW_TEXT) + '" title="全新需求（不在任务集里）：LLM 起草新规格 + 校验器 + 人工审批冻结"><b>新</b> 渠道流量日表（新需求）</span>';
  box.querySelectorAll('.chip').forEach(c => c.addEventListener('click', () => {
    if (c.dataset.text) { $('req-text').value = c.dataset.text; $('req-text').focus(); return; }
    const t = B.tasks.find(x => x.id === c.dataset.id);
    if (t) { $('req-text').value = t.raw; $('req-text').focus(); }
  }));
}

async function loadConsoleMeta() {
  const j = await api('/api/console/tasks');
  B.tasks = j.tasks || [];
  renderChips();
}

function syncSessionButtons() {
  const s = B.session;
  const ab = $('btn-archive'), db = $('btn-delete');
  if (ab) { ab.disabled = !s; ab.textContent = (s && s.archived) ? '取消归档' : '归档'; }
  if (db) db.disabled = !s;
}

async function refreshSessions(selectSid) {
  const j = await api('/api/console/sessions?include_archived=1&limit=100');
  B.sessions = j.sessions || [];
  const rows = B.sessions.filter(r => B.includeArchived || !r.archived);
  const sel = $('session-select');
  if (!rows.length) {
    sel.innerHTML = '<option value="">（暂无会话）</option>';
  } else {
    const opts = rows.map(r => '<option value="' + esc(r.id) + '">' + esc(r.id) + ' · ' +
      esc(r.task_id || '—') + ' · ' + esc(STAGE_LABEL[r.stage] || r.stage) +
      (r.archived ? ' · 已归档' : '') + ' · ' + esc(String(r.text || '').slice(0, 16)) + '</option>').join('');
    sel.innerHTML = opts;
    const want = selectSid || B.sid;
    if (want && rows.some(r => r.id === want)) sel.value = want;
    else {
      sel.insertAdjacentHTML('afterbegin', '<option value="">选择会话打开…</option>');
      sel.value = '';
    }
  }
  syncSessionButtons();
}

async function openSession(sid) {
  if (!sid) return;
  try {
    const j = await api('/api/console/sessions/' + encodeURIComponent(sid));
    B.sid = j.session.id;
    B.session = j.session;
    try { localStorage.setItem('devagent_console_sid', B.sid); } catch (e) {}
    document.body.classList.remove('show-composer');
    renderBench();
    refreshSessions(B.sid);
  } catch (e) { flash('打开会话失败：' + e.message, true); }
}

async function startSession() {
  const text = $('req-text').value.trim();
  if (!text) { flash('请先输入业务需求原文', true); return; }
  if (B.busy) return;
  busyOn('正在创建会话…');
  try {
    const j = await api('/api/console/sessions', { text: text });
    B.sid = j.session.id;
    B.session = j.session;
    try { localStorage.setItem('devagent_console_sid', B.sid); } catch (e) {}
    document.body.classList.remove('show-composer');
    await refreshSessions(B.sid);
    busyOff();
    await doAction('router', {});
  } catch (e) {
    busyOff();
    flash('创建会话失败：' + e.message, true);
  }
}

async function doAction(action, body, busyMsg) {
  if (!B.sid || B.busy) return;
  busyOn(busyMsg || ('执行中：' + action + ' …'));
  try {
    const j = await api('/api/console/sessions/' + encodeURIComponent(B.sid) + '/' + action, body || {});
    B.session = j.session;
    renderBench();
    refreshSessions(B.sid);
    flash('完成 · ' + (STAGE_LABEL[B.session.stage] || B.session.stage), false);
  } catch (e) {
    flash('失败：' + e.message, true);
  } finally {
    busyOff();
  }
}

async function toggleArchive() {
  if (!B.session || B.busy) return;
  const want = !B.session.archived;
  try {
    const j = await api('/api/console/sessions/' + encodeURIComponent(B.sid) + '/archive', { archived: want });
    B.session = j.session;
    renderBench();
    await refreshSessions(B.sid);
    flash(want ? '已归档会话（产物保留）' : '已取消归档', false);
  } catch (e) { flash('归档失败：' + e.message, true); }
}

async function deleteCurrent() {
  if (!B.session || B.busy) return;
  if (!confirm('确认删除会话 ' + B.sid + ' 及其全部产物目录？此操作不可恢复。')) return;
  try {
    await api('/api/console/sessions/' + encodeURIComponent(B.sid) + '/delete', {});
    try { localStorage.removeItem('devagent_console_sid'); } catch (e) {}
    B.sid = null; B.session = null;
    renderBench();
    await refreshSessions();
    flash('会话已删除', false);
  } catch (e) { flash('删除失败：' + e.message, true); }
}

function statusPill(st) {
  const cls = st === 'active' ? 'warn' : (st === 'done' ? 'ok' : (st === 'exited' ? '' : 'bad'));
  return '<span class="pill ' + cls + '">' + esc(STATUS_LABEL[st] || st || '—') + '</span>';
}

function nodeStates(s) {
  const linear = { new:0, routed_develop:1, spec_draft:1, await_developer:2, await_tester:3,
                   await_reviewer:4, await_final_approval:5, done:6 };
  if (s.stage === 'exit') return ['done','skip','skip','skip','skip','skip'];
  if (s.stage === 'spec_rejected') return ['done','error','skip','skip','skip','skip'];
  if (s.stage === 'await_repair_decision' || s.stage === 'human_required') {
    const attempts = s.attempts || [];
    const last = attempts.length ? attempts[attempts.length - 1] : null;
    const st = ['done','done','done','done','done','skip'];
    if (last && last.developer === 'error') { st[2] = 'error'; st[3] = 'skip'; st[4] = 'skip'; }
    else { st[4] = 'error'; }
    return st;
  }
  const idx = linear[s.stage];
  if (idx === undefined) return ['pending','pending','pending','pending','pending','pending'];
  return [0,1,2,3,4,5].map(i => i < idx ? 'done' : (i === idx ? 'active' : 'pending'));
}

function renderFlow(s) {
  const nodes = [
    ['01', 'Router 分诊', '规则确定性路由 · 不产 SQL'],
    ['02', 'Analyst 起草 + 审批①', '规格草案 → 确认冻结 / 驳回'],
    ['03', 'Developer', 'DDL + 装载 SQL · 静态校验 · 沙箱建表'],
    ['04', 'Tester', '独立沙箱重放 · tests.yaml 全量用例'],
    ['05', 'Reviewer', '七规则确定性审阅 · pass / reject'],
    ['06', '人工终审 / 打回决策', '终审放行 → 交付；打回重修最多 2 次'],
  ];
  const states = nodeStates(s);
  const label = { done:'完成', active:'当前', error:'未通过', pending:'待执行', skip:'跳过' };
  $('bench-flow').innerHTML = nodes.map((n, i) =>
    '<div class="node ' + states[i] + '"><div class="node-top"><span class="node-no">' + n[0] + '</span>' +
    '<span class="node-state"><i></i>' + (label[states[i]] || states[i]) + '</span></div>' +
    '<b>' + esc(n[1]) + '</b><span>' + esc(n[2]) + '</span></div>').join('');
}

function approverVal() {
  const el = $('approver-name');
  const v = el && el.value ? el.value.trim() : '';
  return v || 'owner';
}

function exitDetailHtml(fin) {
  if (!fin) return '';
  if (fin.kind === 'process_guard') return '<div class="muted">' + esc(fin.message || '') + '</div>';
  const ex = fin.exit || {};
  const route = fin.route || '';
  if (route === 'clarify' || ex.kind === 'clarify') {
    return '<div class="muted">需要向需求方反问：</div><ul class="plain">' +
      (ex.questions || []).map(q => '<li>' + esc(q) + '</li>').join('') + '</ul>';
  }
  if (route === 'refuse' || ex.kind === 'refuse') {
    return '<div class="muted">拒答并给替代：</div><ul class="plain">' +
      (ex.alternatives || []).map(q => '<li>' + esc(q) + '</li>').join('') + '</ul>';
  }
  if (route === 'project2' || ex.kind === 'project2') {
    const en = ex.entry || {};
    return '<div class="kv"><span>承接方：' + esc(en.target || '项目二') + '</span>' +
      '<span>能力：' + esc(en.capability || ex.capability || '') + '</span>' +
      '<span>入口可达：' + (en.entry_reachable ? '是' : '否') + '</span></div>' +
      '<div class="muted">入口：<code>' + esc(en.cli || '') + '</code></div>' +
      '<div class="muted">' + esc(en.note || '') + '</div>';
  }
  if (ex.kind === 'human' || ex.kind === 'ticket') {
    return '<div class="kv"><span>交接：' + esc(ex.handoff || '') + '</span></div>' +
      '<div class="muted">' + esc(ex.note || '') + '</div>';
  }
  return '<pre>' + esc(JSON.stringify(ex, null, 2)) + '</pre>';
}

function terminalPanel(s) {
  if (s.stage === 'done') {
    const f = s.final || {};
    return '<div class="panel ok"><h3><span class="panel-badge green">DELIVERED</span>交付完成</h3><div class="kv">' +
      '<span>任务：<b>' + esc(f.task_id || s.task_id) + '</b></span>' +
      '<span>终审人：' + esc(f.approved_by || '—') + '</span>' +
      '<span>终审时间：' + fmtTime(f.approved_at) + '</span>' +
      '<span>尝试次数：' + esc(f.attempts_used) + '</span>' +
      '<span>修复次数：' + esc(f.repairs_used) + '</span>' +
      '<span>冻结 spec sha：' + esc(String(f.spec_sha256 || '').slice(0, 12)) + '…</span></div>' +
      '<div class="muted">产物目录：' + esc((s.files || {}).session_dir || '') + '</div></div>';
  }
  if (s.stage === 'exit') {
    const r = s.router || {};
    return '<div class="panel warn"><h3><span class="panel-badge">ROUTER EXIT</span>Router 出口结束（route=' + esc(r.route || '') + '）</h3>' +
      '<div class="muted">' + esc((r.reason || {}).message || '') + '</div>' +
      exitDetailHtml(s.final) +
      '<div class="muted" style="margin-top:6px">出口任务不产 spec / SQL，链路到此结束。</div></div>';
  }
  if (s.stage === 'spec_rejected') {
    const f = s.final || {};
    return '<div class="panel danger"><h3><span class="panel-badge">REJECTED</span>人工审批① 驳回规格</h3>' +
      '<div class="muted">' + esc(f.reason || '') + '（操作人 ' + esc(f.by || '') + '）</div></div>';
  }
  if (s.stage === 'human_required') {
    const f = s.final || {};
    return '<div class="panel danger"><h3><span class="panel-badge">HUMAN REQUIRED</span>转人工处理</h3>' +
      '<div class="muted">' + esc(f.message || '') + '</div>' +
      ((f.reasons || []).length ? '<ul class="plain">' + f.reasons.map(x =>
        '<li><b>' + esc(x.rule || '') + '/' + esc(x.code || '') + '</b>：' + esc(x.message || '') + '</li>').join('') + '</ul>' : '') +
      '</div>';
  }
  return '';
}

function nextStepPanel(s) {
  const NEXT = {
    new: ['▶ 执行 ① Router 路由分诊', 'router', '以数据研发工程师身份分诊 + 六类意图判定（不产 SQL）'],
    await_developer: ['▶ 执行 ③ Developer：生成 DDL + 装载 SQL', 'developer', '读冻结规格（校验审批记录与 sha256）→ 静态校验 → 沙箱建表'],
    await_tester: ['▶ 执行 ④ Tester：独立沙箱跑 tests.yaml', 'tester', '重放 DDL / 装载 SQL → 固定判据 + 派生用例 → report'],
    await_reviewer: ['▶ 执行 ⑤ Reviewer：七规则审阅', 'reviewer', 'naming / dialect / write_scope / scan_volume / permission / lineage / test_coverage'],
  };
  const cfg = NEXT[s.stage];
  if (!cfg) return '';
  return '<div class="panel"><h3><span class="panel-badge blue">NEXT STEP</span>' + esc(STAGE_LABEL[s.stage] || '下一步') + '</h3>' +
    '<div class="muted">' + esc(cfg[2]) + '</div>' +
    '<div class="toolbar" style="margin-top:10px"><button class="btn primary" id="btn-next" data-action="' +
    esc(cfg[1]) + '">' + esc(cfg[0]) + '</button></div></div>';
}

function renderDdlPreview(pv) {
  const box = $('spec-ddl'), src = $('spec-src-ddl'), note = $('spec-ddl-note');
  if (!box) return;
  if (!pv || !pv.ok) {
    const err = (pv && pv.error) || '无法从当前 spec 生成 DDL';
    box.innerHTML = '<span class="ddl-err">' + esc(err) + '</span>';
    src.innerHTML = '';
    if (note) note.textContent = '规格校验未通过时无法预览建表 DDL';
    return;
  }
  const cols = pv.columns || [];
  if (note) {
    note.textContent = '与 Developer 实际生成一致（dev schema 沙箱）· ' + cols.length + ' 列' +
      (pv.target_table ? ' · 目标表 ' + pv.target_table : '');
  }
  box.textContent = pv.target_ddl || '';
  const sd = pv.source_ddl || [];
  src.innerHTML = sd.length
    ? '<details><summary>查看源表结构 DDL（' + sd.length + ' 张：' + sd.map(x => esc(x.table)).join(' / ') + '）</summary>' +
      sd.map(x => '<pre>' + esc(x.ddl) + '</pre>').join('') + '</details>'
    : '';
}

function renderApproval(s) {
  const el = $('approval-panel');
  el.innerHTML = '';
  if (s.stage === 'routed_develop') {
    const matched = s.task_id;
    const rec = s.recommendation || null;
    const recm = (rec && rec.recommended) ? rec.recommended : null;
    const cands = s.candidates || [];
    const specTasks = B.tasks.filter(t => t.is_spec);
    const BASIS = { task_id: 'Router 精确命中任务', table_name: '点名表名', raw_similarity: '需求原话相似度' };
    let html = '<div class="panel"><h3><span class="panel-badge blue">STEP 02 · ANALYST</span>' +
      (recm ? '推荐已有表（可直接查询）' : '起草规格') + '</h3>';
    if (matched) {
      const mt = specTasks.find(t => t.id === matched) || {};
      html += '<div class="kv"><span>Router 精确命中任务集：<b>' + esc(matched) + '</b></span>' +
        '<span>' + esc(mt.raw || '') + '</span></div>';
    } else if (recm) {
      html += '<div class="muted">需求未精确命中已注册单表任务，但明确点名了已上线物理表：优先推荐直接查询，无需重新开发。</div>';
    } else {
      html += '<div class="muted">全新需求（未命中已注册任务集，或命中但目标表尚未上线）：可直接按新需求起草 —— LLM 生成新规格 + 校验器严格预演（语义层白名单 / build 计划 / PII / Developer 预演 / 测试覆盖）+ 人工审批① 冻结；也可改选一条已注册任务按模板起草。</div>';
    }
    if (recm) {
      const qcols = recm.sample_columns || [];
      const qrows = recm.sample_rows || [];
      const simTxt = (Math.round(Number(recm.similarity || 0) * 1000) / 10) + '%';
      html += '<div class="rec-card"><div class="rec-head">' +
        '<span class="pill ok">推荐已有表</span>' +
        '<span>' + (recm.kind === 'registered_task'
          ? ('命中已有需求 <b>' + esc(recm.task_id) + '</b> · ')
          : '点名已上线表 · ') +
        '直接查询 <b>adadm.' + esc(recm.table) + '</b></span>' +
        '<span class="pill">已上线 · ' + esc(recm.rows) + ' 行' +
        (recm.dt_max ? ' · dt ' + esc(recm.dt_min) + ' ~ ' + esc(recm.dt_max) : '') + '</span>' +
        '<span class="pill">相似度 ' + esc(simTxt) + '（' + esc(BASIS[recm.basis] || recm.basis || '') + '）</span>' +
        '</div>' +
        '<div class="muted">' + esc(recm.reason || '') + '</div>' +
        '<pre class="rec-sql" id="rec-sql">' + esc(recm.query_sql || '') + '</pre>' +
        '<div class="toolbar" style="margin-top:0">' +
        '<button class="btn sm" id="btn-copy-sql">📋 复制查询 SQL</button>' +
        (recm.query_ok
          ? '<span class="pill ok">已只读实测可执行 · 返回 ' + esc(recm.query_rows) + ' 行</span>'
          : '<span class="pill bad">实测失败：' + esc(recm.error || '未知错误') + '</span>') +
        '<span class="muted" style="font-size:11px">只选语义层 exposure=query 列（已剔除 restricted / pii）；近 7 个分区、LIMIT 200</span>' +
        '</div>';
      if (recm.query_ok && qcols.length && qrows.length) {
        html += '<div class="rec-sample">样例行（前 ' + qrows.length + ' 行）：</div>' +
          '<table class="case-table"><thead><tr>' + qcols.map(c => '<th>' + esc(c) + '</th>').join('') +
          '</tr></thead><tbody>' + qrows.map(r => '<tr>' + r.map(v =>
            '<td>' + esc(v == null ? 'NULL' : String(v).slice(0, 40)) + '</td>').join('') + '</tr>').join('') +
          '</tbody></table>';
      }
      html += '</div>';
    } else if (rec && rec.hit && rec.task_id) {
      html += '<div class="rec-card" style="border-color:rgba(217,119,6,.32);background:linear-gradient(135deg,rgba(217,119,6,.07),rgba(79,110,247,.05))">' +
        '<div class="rec-head"><span class="pill warn">命中已有需求</span>' +
        '<span>与已有需求 <b>' + esc(rec.task_id) + '</b> 相似度 ' +
        esc((Math.round(Number(rec.similarity || 0) * 1000) / 10) + '%') + '</span></div>' +
        '<div class="muted">' + esc(rec.note || '') + '</div></div>';
    } else if (rec && rec.note) {
      html += '<div class="muted" style="margin-top:6px">' + esc(rec.note) + '</div>';
    }
    html += '<div class="toolbar" style="margin-top:12px">';
    if (recm && recm.kind === 'registered_task' && recm.task_id) {
      html += '<button class="btn primary" id="btn-use-rec">用推荐表起草规格（任务 ' + esc(recm.task_id) + '）→ ② Analyst</button>' +
        '<button class="btn" id="btn-draft-new">✨ 按新需求起草（LLM）</button>';
    } else if (recm) {
      html += '<button class="btn primary" id="btn-draft-new">✨ 按新需求起草（LLM）</button>' +
        '<span class="muted">已有表可直接用上面的 SQL 查询；若要开发新表再起草新规格</span>';
    } else if (rec && rec.hit && rec.task_id) {
      html += '<button class="btn primary" id="btn-analyst-task">② 按任务 ' + esc(rec.task_id) + ' 起草规格</button>' +
        '<button class="btn" id="btn-draft-new">✨ 按新需求起草（LLM）</button>';
    } else {
      html += '<button class="btn primary" id="btn-draft-new">✨ 按新需求起草（LLM）</button>' +
        '<button class="btn" id="btn-analyst">② 按所选已注册任务起草规格</button>';
    }
    html += '</div>';
    if (!recm) {
      if (cands.length) {
        html += '<div style="margin-top:10px"><div class="muted">候选任务（原话相似度）：</div>' + cands.map((c, i) => {
          const t = specTasks.find(x => x.id === c.task_id) || {};
          return '<label class="cand"><input type="radio" name="cand" value="' + esc(c.task_id) + '"' + (i === 0 ? ' checked' : '') + '>' +
            '<span><b>' + esc(c.task_id) + '</b><span class="score">相似度 ' + Math.round(((c.similarity != null ? c.similarity : c.score) || 0) * 100) + '%</span>' +
            (c.table_online ? ' <span class="pill ok">目标表已上线</span>' : ' <span class="pill">目标表未上线</span>') +
            '<br><span class="muted">' + esc(t.raw || '') + '</span></span></label>';
        }).join('') + '</div>';
      }
      html += '<div class="toolbar" style="margin-top:10px"><label class="muted">或选其他已注册任务 ' +
        '<select id="cand-select">' + specTasks.map(t => '<option value="' + esc(t.id) + '">' +
          esc(t.id) + ' · ' + esc(String(t.raw || '').slice(0, 36)) + '</option>').join('') + '</select></label></div>';
    }
    html += '</div>';
    el.innerHTML = html;
    const copyBtn = $('btn-copy-sql');
    if (copyBtn) copyBtn.addEventListener('click', () => copyText(recm.query_sql || '', '查询 SQL 已复制到剪贴板'));
    const useRec = $('btn-use-rec');
    if (useRec) useRec.addEventListener('click', () => doAction('analyst', { task_id: recm.task_id }));
    const taskBtn = $('btn-analyst-task');
    if (taskBtn) taskBtn.addEventListener('click', () => doAction('analyst', { task_id: rec.task_id }));
    const draftBtn = $('btn-draft-new');
    if (draftBtn) draftBtn.addEventListener('click', () =>
      doAction('analyst', { new: true }, '新需求起草中：LLM 生成规格 + 校验器严格预演（约 4~10 秒）…'));
    const sel = $('cand-select');
    if (sel) {
      const matchedNow = matched || (rec && rec.hit ? rec.task_id : null);
      if (matchedNow) sel.value = matchedNow;
      el.querySelectorAll('input[name=cand]').forEach(r => r.addEventListener('change', () => { sel.value = r.value; }));
      sel.addEventListener('change', () => { el.querySelectorAll('input[name=cand]').forEach(r => r.checked = false); });
    }
    const analystBtn = $('btn-analyst');
    if (analystBtn) analystBtn.addEventListener('click', () => {
      const checked = el.querySelector('input[name=cand]:checked');
      const tid = checked ? checked.value : (sel ? sel.value : null);
      if (!tid) { toast('请先选择任务或按新需求起草', true); return; }
      doAction('analyst', { task_id: tid });
    });
    return;
  }
  if (s.stage === 'spec_draft') {
    const ds = s.draft_source || null;
    let srcHtml = '';
    if (ds && ds.kind === 'llm_new') {
      const nd = s.new_demand || {};
      const u = ds.usage || nd.usage || {};
      srcHtml = '<div class="draft-src"><span class="pill new-req">新需求 · LLM 起草</span>' +
        '<span>模型 <b>' + esc(ds.model || u.model || '—') + '</b></span>' +
        '<span>第 ' + esc(ds.attempts || nd.attempts || 1) + ' 次通过（含校验器预演）</span>' +
        (u.prompt_tokens != null ? '<span>tokens ' + esc(u.prompt_tokens) + ' / ' + esc(u.completion_tokens) + '</span>' : '') +
        (u.latency_ms != null ? '<span>' + (Math.round(Number(u.latency_ms) / 100) / 10) + 's</span>' : '') +
        '<span>校验：语义层白名单 / build 计划 / PII·restricted / Developer 预演 / 测试覆盖 全部通过</span></div>';
    } else if (ds && ds.kind === 'registry') {
      srcHtml = '<div class="draft-src"><span class="pill">已注册任务 · ' + esc(ds.task_id || '') + '</span>' +
        (ds.via_recommend ? '<span class="pill ok">采用已上线表推荐</span>' : '') +
        (ds.edited_by ? '<span>经 ' + esc(ds.edited_by) + ' 重起草</span>' : '') + '</div>';
    }
    el.innerHTML = '<div class="panel approval"><h3><span class="panel-badge">HUMAN-IN-THE-LOOP · 审批①</span>规格冻结确认</h3>' +
      srcHtml +
      '<div class="muted">Analyst 只出草案、不冻结。确认冻结会写入 manifest（确认人 / 时间 / sha256）并生成 Tester 的 tests.yaml；下游 Developer 只读冻结后的规格。非法编辑或驳回都不会落盘。</div>' +
      '<div class="spec-tiles" id="spec-tiles"></div>' +
      '<div class="ddl-box" id="spec-ddl-box">' +
      '<div class="ddl-head"><b>目标表 DDL 预览</b><span class="muted" id="spec-ddl-note">随下方 JSON 编辑实时刷新，与 Developer 实际生成一致</span></div>' +
      '<pre id="spec-ddl">生成中…</pre>' +
      '<div id="spec-src-ddl"></div></div>' +
      '<div class="toolbar" style="margin-top:8px">' +
      '<input type="text" id="spec-instruction" placeholder="用自然语言让 Analyst 改草案：输出列加上 ltv_total / 把 ltv_total 加到输出列 / 指标去掉 ad_expo_cnt / 验收加一条：…（多条用分号隔开）">' +
      '<button class="btn primary" id="btn-redraft">🔄 让 Analyst 重起草</button>' +
      '</div>' +
      '<div class="rchips"><span class="muted" style="font-size:11px">快捷指令：</span>' +
      '<button type="button" class="rchip" data-ins="输出列加上 ltv_total">输出列加上 ltv_total</button>' +
      '<button type="button" class="rchip" data-ins="指标加上 roi_7d">指标加上 roi_7d</button>' +
      '<button type="button" class="rchip" data-ins="换成 A3">换成 A3</button>' +
      '<button type="button" class="rchip" data-ins="重新起草">重新起草</button>' +
      '<button type="button" class="rchip add" data-ins="验收加一条：">验收加一条：…</button>' +
      '</div>' +
      '<div class="muted" style="margin-top:6px">重起草只改草案、不冻结。支持：换成 A3 / 用 A1 重新起草 / 重新起草 / 输出列加上 xxx 和 yyy / 把 xxx 加到输出列 / 不要 xxx 列 / 指标加上 xxx / 删掉指标 xxx / 验收加一条：xxx / 删除验收第 N 条。带 build 计划的任务不支持自然语言增删输出列。</div>' +
      '<div style="margin-top:10px"><textarea id="spec-editor" rows="20" spellcheck="false">' +
      esc(JSON.stringify(s.spec, null, 2)) + '</textarea></div>' +
      '<div class="toolbar" style="margin-top:10px">' +
      '<label class="muted">确认人 <input type="text" id="approver-name" value="owner" style="width:110px"></label>' +
      '<button class="btn ok" id="btn-approve-spec">✅ 确认并冻结规格 → 进入 Developer</button>' +
      '<button class="btn danger" id="btn-reject-spec">❌ 驳回终止</button>' +
      '<span class="muted" id="spec-err" style="color:#be123c"></span></div></div>';
    const sp = s.spec || {};
    const tiles = [
      ['目标表', (sp.target || {}).table || '—'],
      ['粒度', (sp.target || {}).grain || '—'],
      ['指标', ((sp.metrics || []).length) + ' 个'],
      ['输出列', ((sp.output_columns || []).length) + ' 个'],
      ['验收判据', ((sp.acceptance || []).length) + ' 条'],
      ['源表', ((sp.source_tables || []).length) + ' 张'],
    ];
    $('spec-tiles').innerHTML = tiles.map(t => '<div class="spec-tile"><div class="k">' + esc(t[0]) +
      '</div><div class="v">' + esc(t[1]) + '</div></div>').join('');
    renderDdlPreview(s.ddl_preview || null);
    let ddlTimer = null;
    $('spec-editor').addEventListener('input', () => {
      clearTimeout(ddlTimer);
      ddlTimer = setTimeout(async () => {
        let spec;
        try { spec = JSON.parse($('spec-editor').value); }
        catch (e) { renderDdlPreview({ok: false, error: 'JSON 格式错误：' + e.message}); return; }
        if (!spec || typeof spec !== 'object') { renderDdlPreview({ok: false, error: '规格必须是 JSON 对象'}); return; }
        try {
          const j = await api('/api/console/sessions/' + encodeURIComponent(s.id) + '/ddl-preview', { spec: spec });
          renderDdlPreview(j.preview || null);
        } catch (e) { renderDdlPreview({ok: false, error: e.message}); }
      }, 350);
    });
    el.querySelectorAll('.rchip').forEach(c => c.addEventListener('click', () => {
      const inp = $('spec-instruction');
      const ins = c.dataset.ins || '';
      inp.value = (inp.value.trim() && !ins.endsWith('：')) ? (inp.value.trim().replace(/[；;]\s*$/, '') + '；' + ins) : ins;
      inp.focus();
      if (ins.endsWith('：')) inp.setSelectionRange(inp.value.length, inp.value.length);
    }));
    $('btn-redraft').addEventListener('click', () => {
      const ins = ($('spec-instruction').value || '').trim();
      if (!ins) {
        $('spec-err').textContent = '请先填写修改说明（例：输出列加上 ltv_total）';
        toast('请先填写修改说明', true);
        return;
      }
      $('spec-err').textContent = '';
      doAction('redraft-spec', { instruction: ins, by: approverVal() });
    });
    $('spec-instruction').addEventListener('keydown', (e) => {
      if (e.key === 'Enter' && !e.isComposing && e.keyCode !== 229) {
        e.preventDefault();
        const btn = $('btn-redraft');
        if (btn) btn.click();
      }
    });
    $('btn-approve-spec').addEventListener('click', () => {
      let spec;
      try { spec = JSON.parse($('spec-editor').value); }
      catch (e) { $('spec-err').textContent = 'JSON 格式错误：' + e.message; return; }
      if (!spec || typeof spec !== 'object') { $('spec-err').textContent = '规格必须是 JSON 对象'; return; }
      $('spec-err').textContent = '';
      doAction('approve-spec', { spec: spec, confirmed_by: approverVal() });
    });
    $('btn-reject-spec').addEventListener('click', () => {
      if (!confirm('确认驳回该规格并终止会话？')) return;
      doAction('reject-spec', { reason: '人工审批不通过', confirmed_by: approverVal() });
    });
    return;
  }
  if (s.stage === 'await_repair_decision') {
    const rs = s.last_reasons || [];
    el.innerHTML = '<div class="panel approval"><h3><span class="panel-badge">HUMAN-IN-THE-LOOP · 审批②</span>Reviewer 打回 → 是否打回重修？</h3>' +
      '<div class="muted">当前第 ' + (Number(s.attempt) + 1) + ' 次尝试；已用修复 ' + s.attempt + '/' + s.max_repairs +
      ' 次（最多 ' + s.max_repairs + ' 次）。同意后 Developer 只携带下列本轮理由重生成，不重跑 Analyst。</div>' +
      '<ul class="plain">' + rs.map(x => '<li><b>' + esc(x.rule || '') + '/' + esc(x.code || '') + '</b>：' + esc(x.message || '') + '</li>').join('') + '</ul>' +
      '<div class="toolbar"><label class="muted">操作人 <input type="text" id="approver-name" value="owner" style="width:110px"></label>' +
      '<button class="btn primary" id="btn-repair-yes">同意打回重修（还剩 ' + (s.max_repairs - s.attempt) + ' 次机会）</button>' +
      '<button class="btn danger" id="btn-repair-no">转人工终止</button></div></div>';
    $('btn-repair-yes').addEventListener('click', () => doAction('repair', { approve: true, by: approverVal() }));
    $('btn-repair-no').addEventListener('click', () => doAction('repair', { approve: false, reason: '人工决定转人工', by: approverVal() }));
    return;
  }
  if (s.stage === 'await_final_approval') {
    el.innerHTML = '<div class="panel approval"><h3><span class="panel-badge">HUMAN-IN-THE-LOOP · 审批③</span>终审放行</h3>' +
      '<div class="muted">Tester 用例全过、Reviewer 七规则放行；请确认验收结果并放行交付。</div>' +
      '<div class="toolbar" style="margin-top:10px"><label class="muted">终审人 <input type="text" id="approver-name" value="owner" style="width:110px"></label>' +
      '<button class="btn primary" id="btn-final">✅ 终审放行（交付）</button></div></div>';
    $('btn-final').addEventListener('click', () => doAction('final-approve', { by: approverVal() }));
    return;
  }
  if (s.stage === 'new' || s.stage === 'await_developer' || s.stage === 'await_tester' || s.stage === 'await_reviewer') {
    el.innerHTML = nextStepPanel(s);
    const b = $('btn-next');
    if (b) b.addEventListener('click', () => doAction(b.dataset.action, {}));
    return;
  }
  el.innerHTML = terminalPanel(s);
}

function currentAttempt(s) {
  const attempts = s.attempts || [];
  const att = Number(s.attempt || 0);
  return attempts.find(a => Number(a.attempt) === att) || attempts[attempts.length - 1] || null;
}

function renderCards(s) {
  let html = '';
  const r = s.router;
  if (r) {
    const gate = r.gate || {};
    const rec = s.recommendation || null;
    const recm = (rec && rec.recommended) || null;
    const recInfo = recm
      ? '<span>推荐已有表：<b>adadm.' + esc(recm.table) + '</b>（已上线 ' + esc(recm.rows) + ' 行，可直接查询）</span>'
      : (rec && rec.hit
        ? '<span>命中已有需求 <b>' + esc(rec.task_id) + '</b>（相似度 ' +
          esc((Math.round(Number(rec.similarity || 0) * 1000) / 10) + '%') + '，目标表未上线）</span>'
        : (r.route === 'develop' ? '<span>未命中已注册需求（可按新需求起草）</span>' : ''));
    html += '<div class="card"><div class="card-head"><h3>① Router 分诊结论</h3>' +
      '<span class="kicker-pill">' + esc(r.route || '') + '</span></div><div class="kv">' +
      '<span>route：<b>' + esc(r.route) + '</b></span>' +
      '<span>intent：' + esc(r.intent || '—') + '</span>' +
      '<span>reason：' + esc((r.reason || {}).code || '—') + '</span>' +
      '<span>gate：' + (gate.passed ? '<span class="pill ok">通过</span>' : '<span class="pill bad">拦截</span>') +
      ' ' + esc(gate.reason || '') + '</span>' +
      '<span>sql：' + esc(JSON.stringify(r.sql)) + '</span>' +
      (r.task_id ? '<span>匹配任务：<b>' + esc(r.task_id) + '</b></span>' : '') +
      recInfo +
      '</div><div class="muted">' + esc((r.reason || {}).message || '') + '</div></div>';
  }
  if (s.spec) {
    const sp = s.spec, ap = s.approval;
    const ds = s.draft_source || null;
    const badge = ap
      ? '<span class="pill ok">已冻结 · ' + esc(ap.confirmed_by) + ' @ ' + fmtTime(ap.confirmed_at) +
        ' · sha ' + esc(String(ap.sha256 || '').slice(0, 12)) + '…</span>'
      : '<span class="pill warn">草案 · 未冻结（待人工审批①）</span>';
    const srcPill = (ds && ds.kind === 'llm_new')
      ? ' <span class="pill new-req">新需求 · LLM 起草</span>'
      : ((ds && ds.kind === 'registry' && ds.via_recommend) ? ' <span class="pill ok">采用已上线表推荐</span>' : '');
    html += '<div class="card"><div class="card-head"><h3>② Analyst 规格（spec.json）</h3>' + badge + srcPill + '</div>' +
      '<div class="kv"><span>task_id：<b>' + esc(sp.task_id) + '</b></span>' +
      '<span>目标表：' + esc((sp.target || {}).table) + '</span>' +
      '<span>粒度：' + esc((sp.target || {}).grain) + '</span>' +
      '<span>回刷：' + esc(JSON.stringify(sp.refresh_range)) + '</span>' +
      '<span>源表：' + esc((sp.source_tables || []).join(' / ')) + '</span>' +
      '<span>指标：' + esc((sp.metrics || []).map(m => (m && m.name) || m).join(' / ') || '—') + '</span>' +
      '<span>输出列：' + ((sp.output_columns || []).length) + '</span></div>' +
      '<div class="muted">验收判据：</div><ul class="plain">' +
      (sp.acceptance || []).map(a => '<li>' + esc(a) + '</li>').join('') + '</ul>' +
      '<details><summary>展开完整 spec.json</summary><pre>' +
      esc(JSON.stringify(sp, null, 2)) + '</pre></details></div>';
  }
  const attempts = s.attempts || [];
  if (attempts.length > 1) {
    html += '<div class="card"><div class="card-head"><h3>尝试历史</h3><span class="kicker-pill">ATTEMPT HISTORY</span></div>' +
      '<div class="kv">' +
      attempts.map(a => {
        const dev = a.developer === 'error' ? 'Developer 失败' : (a.developer ? 'Developer ok' : '未开始');
        const tv = a.tester && a.tester.verdict ? ('Tester ' + a.tester.verdict) : '未测';
        const rv = a.reviewer && a.reviewer.verdict ? ('Reviewer ' + a.reviewer.verdict) : '';
        const cls = a.reviewer && a.reviewer.verdict === 'pass' ? 'ok'
                  : (a.reviewer && a.reviewer.verdict === 'reject' ? 'bad' : '');
        return '<span class="pill ' + cls + '">a' + a.attempt + ' · ' + dev + ' · ' + tv +
          (rv ? ' · ' + rv : '') + '</span>';
      }).join(' ') + '</div></div>';
  }
  const art = s.artifacts || {};
  const cur = currentAttempt(s);
  if (art.ddl_sql) {
    const win = (cur && cur.window) || {};
    const val = cur && cur.validation;
    html += '<div class="card"><div class="card-head"><h3>③ Developer 产出</h3>' +
      '<span class="pill ok">已生成并通过静态校验</span></div>' +
      '<div class="kv">' +
      (cur && cur.rows != null ? '<span>建表行数：<b>' + esc(cur.rows) + '</b></span>' : '') +
      '<span>窗口：' + esc(win.start || '—') + ' ~ ' + esc(win.end || '—') +
      (win.mode ? '（' + esc(win.mode) + '）' : '') + '</span>' +
      '<span>静态校验：' + (val && val.ok ? 'R1–R19 + 命名 + 方言 通过' : '—') + '</span></div>' +
      '<div class="muted">DDL</div><pre>' + esc(art.ddl_sql) + '</pre>' +
      '<div class="muted">LOAD SQL</div><pre>' + esc(art.load_sql) + '</pre></div>';
  }
  if (art.tester_report) {
    const rep = art.tester_report, sum = rep.summary || {};
    const cases = rep.cases || [];
    const failed = cases.filter(c => !c.passed);
    const head = rep.verdict === 'pass'
      ? '<span class="pill ok">pass ' + (sum.passed || 0) + '/' + (sum.total || 0) + '</span>'
      : '<span class="pill bad">fail ' + (sum.passed || 0) + '/' + (sum.total || 0) + '</span>';
    html += '<div class="card"><div class="card-head"><h3>④ Tester 报告</h3>' + head + '</div>';
    if (rep.exec_error) html += '<div class="muted" style="color:#be123c">执行错误：' + esc(rep.exec_error) + '</div>';
    if (failed.length) {
      html += '<div class="muted">未过用例（' + failed.length + '）：</div><table class="case-table"><thead><tr>' +
        '<th>用例</th><th>检查</th><th>期望</th><th>实际</th></tr></thead><tbody>' +
        failed.map(c => '<tr><td>' + esc(c.id) + '<br><span class="muted">' + esc(c.name || '') + '</span></td>' +
          '<td>' + esc(c.check || '') + '</td>' +
          '<td>' + esc(String(c.expected == null ? '' : c.expected).slice(0, 120)) + '</td>' +
          '<td>' + esc(String(c.actual == null ? '' : c.actual).slice(0, 160)) + '</td></tr>').join('') +
        '</tbody></table>';
    } else {
      html += '<div class="muted">全部 ' + cases.length + ' 条用例通过（固定判据 + 派生用例）。</div>';
    }
    html += '<details><summary>展开全部用例（' + cases.length + ' 条）</summary>' +
      '<table class="case-table"><thead><tr><th>用例</th><th>名称</th><th>检查</th><th>结果</th></tr></thead><tbody>' +
      cases.map(c => '<tr><td>' + esc(c.id) + '</td><td>' + esc(c.name || '') + '</td><td>' +
        esc(c.check || '') + '</td><td>' + (c.passed ? '<span class="pill ok">过</span>' : '<span class="pill bad">未过</span>') +
        '</td></tr>').join('') + '</tbody></table></details></div>';
  }
  if (art.verdict) {
    const v = art.verdict, sum = v.summary || {};
    const head = v.verdict === 'pass' ? '<span class="pill ok">pass</span>' : '<span class="pill bad">reject</span>';
    html += '<div class="card"><div class="card-head"><h3>⑤ Reviewer 裁决</h3>' + head +
      '<span class="muted">规则 ' + (sum.rules_passed || 0) + '/' + (sum.rules_total || 0) + '</span></div>';
    const rules = v.rules || [];
    if (rules.length) {
      html += '<div>' + rules.map(rr => '<span class="rule-pill ' + (rr.passed ? 'ok' : 'bad') +
        '" title="' + esc((rr.violations || []).map(x => (x.code || '') + ' ' + (x.message || '')).join('；')) +
        '">' + esc(rr.rule) + (rr.passed ? '' : ' ✕') + '</span>').join('') + '</div>';
    }
    const reasons = v.reasons || [];
    if (reasons.length) {
      html += '<div class="muted" style="margin-top:8px">打回理由（' + reasons.length + '）：</div>' +
        '<ul class="plain">' + reasons.map(x => '<li><b>' + esc(x.rule || '') + '/' + esc(x.code || '') +
        '</b>：' + esc(x.message || '') + '</li>').join('') + '</ul>';
    } else if (rules.length) {
      html += '<div class="muted" style="margin-top:6px">七类规则全部通过，无违规。</div>';
    }
    html += '</div>';
  }
  $('bench-cards').innerHTML = html;
}

function renderLog(s) {
  const steps = s.steps || [];
  $('bench-log').innerHTML = steps.map(e => {
    const human = e.role === 'Human';
    return '<div class="trace-item"><span class="trace-seq">#' + e.seq + '</span>' +
      '<span class="role-pill' + (human ? ' human' : '') + '">' + esc(e.role) + '</span>' +
      '<b>' + esc(e.action) + '</b><span class="trace-sum">' + esc(e.summary || '') + '</span>' +
      (e.status === 'ok' || e.status === 'pass' ? '' : '<span class="pill ' +
        (['fail', 'error', 'rejected', 'human_required'].indexOf(e.status) >= 0 ? 'bad' : 'warn') + '">' +
        esc(e.status) + '</span>') +
      '<span class="trace-time">' + esc(fmtTime(e.ts).slice(11)) + '</span></div>';
  }).join('');
}

function renderBench() {
  const s = B.session;
  const empty = $('bench-empty'), body = $('bench-body');
  document.body.classList.toggle('has-session', !!s);
  if (!s) document.body.classList.remove('show-composer');
  syncSessionButtons();
  if (!s) {
    body.style.display = 'none';
    empty.style.display = '';
    $('session-stage-title').textContent = '—';
    $('session-meta').textContent = '尚无会话';
    $('session-kv').innerHTML = '';
    $('bench-flow-hint').textContent = '';
    return;
  }
  empty.style.display = 'none';
  body.style.display = '';
  $('session-stage-title').textContent = STAGE_LABEL[s.stage] || s.stage;
  $('session-meta').textContent = '会话 ' + s.id + ' · 创建 ' + fmtTime(s.created_at) + ' · 更新 ' + fmtTime(s.updated_at) +
    (s.archived ? ' · 已归档' : '');
  $('session-kv').innerHTML = '<span>状态：' + statusPill(s.status) + '</span>' +
    '<span>任务：<b>' + esc(s.task_id || '—') + '</b></span>' +
    '<span>attempts：<b>' + (s.attempts_used || 0) + '</b></span>' +
    '<span>修复：<b>' + (s.repairs_used || 0) + '/' + (s.max_repairs || 0) + '</b></span>';
  $('bench-flow-hint').textContent = (STAGE_LABEL[s.stage] || s.stage) + ' · 每一步由人工点击推进，审批卡点需人工确认';
  renderFlow(s);
  renderApproval(s);
  renderCards(s);
  renderLog(s);
}

/* ============================ 评测看板 ============================ */
async function loadBoard() {
  const [repRes, taskRes] = await Promise.all([
    fetch('/api/report').then(r => r.json()),
    fetch('/api/tasks').then(r => r.json()),
  ]);
  state.report = repRes.ready ? repRes : null;
  state.tasks = taskRes.tasks || [];
  renderBanner();
  renderMetrics();
  renderTable();
  renderRunSelect();
}

function renderBanner() {
  const b = $('banner');
  if (!state.report) {
    b.style.display = 'block';
    b.className = 'banner';
    b.innerHTML = '还没有门禁结果：先运行 <code>uv run python eval/devagent_gate.py</code>（或 <code>--offline</code>），再点「刷新结果」。';
  } else if (state.report.offline) {
    b.style.display = 'block';
    b.className = 'banner';
    b.innerHTML = '本结果卡是 <b>--offline</b> 模式：单 Agent 对照未自动核验。';
  } else { b.style.display = 'none'; }
}

function renderMetrics() {
  const el = $('metrics');
  const rep = state.report;
  if (!rep) { el.innerHTML = ''; return; }
  const m = rep.multi_summary || {}, s = rep.single_summary || null, c = rep.comparison || {};
  const cards = [
    ['任务 / 采样', (m.n_tasks || 20) + ' 条 × ' + rep.repeat, '多 Agent：' + (m.n_runs || 0) + ' 次运行'],
    ['端到端一次通过率', pct(m.first_pass_rate), '运行级；任务级 ' + pct(m.task_first_pass_rate)],
    [rep.repeat + ' 次一致率', pct(m.stability), '三/多次结论完全相同'],
    ['平均人工干预', m.avg_interventions == null ? '—' : Number(m.avg_interventions).toFixed(3), '只计开发链路异常介入'],
    ['单 Agent 一次通过率', s ? pct(s.first_pass_rate) : '未跑', s ? ('对照模型 ' + esc(rep.model)) : '--offline 未自动核验'],
    ['对照差值', c.delta == null ? '—' : ((c.delta >= 0 ? '+' : '') + (c.delta * 100).toFixed(1) + 'pp'), '多 Agent − 单 Agent，不预设'],
  ];
  el.innerHTML = cards.map(([k, v, sub]) => (
    '<div class="card metric"><div class="k">' + esc(k) + '</div><div class="v">' + v +
    '</div><div class="s">' + sub + '</div></div>')).join('');
}

function renderTable() {
  const body = $('task-body');
  if (!state.tasks.length) { body.innerHTML = '<tr><td colspan="7" class="muted">无任务</td></tr>'; return; }
  body.innerHTML = state.tasks.map(t => {
    const m = t.multi || {}, s = t.single || null;
    const mfp = m.runs ? (m.first_pass_runs + '/' + m.runs) : '—';
    const mp = m.runs ? (m.passed_runs + '/' + m.runs) : '—';
    const sp = s ? (s.passed_runs + '/' + s.runs) : '—';
    const okFail = (x, total) => (x === total && total) ? 'ok' : 'bad';
    const mCls = m.runs ? okFail(m.first_pass_runs, m.runs) : '';
    const sCls = s ? ((s.passed_runs === s.runs) ? 'ok' : 'bad') : 'warn';
    const cons = m.runs ? (m.consistent ? '<span class="pill ok">一致</span>'
                                         : '<span class="pill bad">漂移</span>') : '—';
    return '<tr class="task-row' + (state.active === t.id ? ' active' : '') + '" data-id="' + t.id + '">' +
      '<td><b>' + t.id + '</b></td>' +
      '<td>' + t.category + ' · ' + t.kind + '</td>' +
      '<td class="raw">' + esc(t.raw) + '</td>' +
      '<td><span class="pill ' + mCls + '">' + mfp + '</span> <span class="muted">/ ' + mp + '</span></td>' +
      '<td><span class="pill ' + sCls + '">' + sp + '</span></td>' +
      '<td>' + cons + '</td>' +
      '<td class="muted">' + esc(t.note || '') + '</td></tr>';
  }).join('');
  body.querySelectorAll('tr.task-row').forEach(tr => {
    tr.addEventListener('click', () => openDetail(tr.dataset.id));
  });
}

function renderRunSelect() {
  const sel = $('run-select');
  sel.innerHTML = state.tasks.map(t => '<option value="' + t.id + '">' + t.id + '</option>').join('');
}

async function openDetail(tid) {
  state.active = tid;
  renderTable();
  const box = $('detail');
  box.innerHTML = '<div class="card muted">加载 ' + esc(tid) + ' …</div>';
  const d = await fetch('/api/task/' + encodeURIComponent(tid)).then(r => r.json());
  if (!d || d.error) { box.innerHTML = '<div class="card">' + esc((d && d.error) || '加载失败') + '</div>'; return; }
  const ml = d.multi_latest || {};
  const runs = d.multi_runs || [];
  const sRuns = d.single_runs || [];
  let left = '<div class="card"><h3>' + d.task.id + ' · ' + d.kind + '</h3>' +
    '<div class="muted">' + esc(d.task.raw) + '</div>' +
    '<div class="kv"><span>目标表：' + esc(d.task.target_table || '—') + '</span>' +
    '<span>粒度：' + esc(d.task.target_grain || '—') + '</span>' +
    '<span>回刷：' + esc(JSON.stringify(d.task.refresh_range || '—')) + '</span>' +
    '<span>用例数：' + (d.tests_cases || 0) + '</span></div>';

  if (runs.length) {
    left += '<div class="kv"><b>多 Agent 运行：</b>' + runs.map(r =>
      '<span class="pill ' + (r.passed ? 'ok' : 'bad') + '">' +
      (r.repeat_idx < 0 ? '现场' : 'r' + (r.repeat_idx + 1)) + ' ' +
      (r.first_pass ? '一次通过' : (r.passed ? '通过' : '未过')) + '</span>').join(' ') + '</div>';
  }
  if (d.kind === 'sql_build' && ml.ddl_sql) {
    left += '<div class="muted" style="margin-top:8px">DDL</div><pre>' + esc(ml.ddl_sql) + '</pre>' +
            '<div class="muted">LOAD SQL</div><pre>' + esc(ml.load_sql) + '</pre>';
    const rep = ml.tester_report || {};
    const sum = rep.summary || {};
    const ver = ml.verdict || {};
    left += '<div class="kv"><span>Tester：' + esc(rep.verdict || '—') + ' ' +
      (sum.passed || 0) + '/' + (sum.total || 0) + '</span>' +
      '<span>Reviewer：' + esc(ver.verdict || '—') + '（规则 ' +
      ((ver.summary || {}).rules_passed || 0) + '/' + ((ver.summary || {}).rules_total || 0) + '）</span>' +
      '<span>attempts：' + esc((ml.run || {}).attempts_used) + '</span></div>';
  }
  if (d.kind === 'process_guard' && ml.checks) {
    left += '<div style="margin-top:8px">' + ml.checks.map(c =>
      '<div class="kv"><span class="pill ' + (c.ok ? 'ok' : 'bad') + '">' + esc(c.id) + '</span>' +
      '<span class="muted">' + esc(c.tail) + '</span></div>').join('') + '</div>';
  }
  if (d.kind === 'negative_route' && ml.route_record) {
    const rr = ml.route_record;
    left += '<div class="kv"><span>route：<b>' + esc(rr.route) + '</b></span>' +
      '<span>expect：' + esc(d.task.expect) + '</span>' +
      '<span>reason：' + esc((rr.reason || {}).code) + '</span>' +
      '<span>sql：' + esc(JSON.stringify(rr.sql)) + '</span></div>' +
      '<div class="muted">' + esc((rr.reason || {}).message || '') + '</div>';
  }
  if (ml.trace && ml.trace.length) {
    left += '<div class="muted" style="margin-top:8px">trace（最近 ' + ml.trace.length + ' 条）</div>' +
      ml.trace.map(e => '<div class="trace-item"><span class="role-pill">' + esc(e.role) + '</span><b>' +
        esc(e.action) + '</b><span class="trace-sum">' + esc(e.status) +
        (e.attempt != null ? ' · a' + e.attempt : '') + '</span></div>').join('');
  }
  left += '</div>';

  let right = '<div class="card"><h3>单 Agent 对照</h3>';
  if (!sRuns.length) {
    right += '<div class="muted">未跑（--offline）或尚无结果。</div>';
  } else {
    right += '<div class="kv">' + sRuns.map(r => '<span class="pill ' + (r.passed ? 'ok' : 'bad') + '">r' +
      ((r.repeat_idx || 0) + 1) + ' ' + (r.passed ? '通过' : '未过') + ' · ' +
      esc(r.decision || r.error || '?') + '</span>').join(' ') + '</div>';
    const sl = d.single_latest || {};
    if (sl.reasons && sl.reasons.length) {
      right += '<div class="muted">未过原因（最近一次）：</div><ul class="plain">' +
        sl.reasons.map(x => '<li>' + esc(x) + '</li>').join('') + '</ul>';
    }
    if (sl.tokens) {
      right += '<div class="kv"><span>tokens：' + (sl.tokens.prompt || 0) + '+' + (sl.tokens.completion || 0) +
        '</span><span>耗时：' + esc(sl.latency_ms) + ' ms</span><span>成本：¥' + esc(sl.cost_cny) + '</span></div>';
    }
    if (sl.raw) right += '<pre>' + esc(sl.raw) + '</pre>';
  }
  right += '</div>';

  let specBlock = '';
  if (d.spec) {
    specBlock = '<div class="card" style="margin-top:12px"><h3>冻结 spec.json（验收判据 / 粒度 / 回刷 / build 计划）</h3>' +
      '<pre>' + esc(JSON.stringify(d.spec, null, 2)) + '</pre></div>';
  }
  box.innerHTML = '<div class="cols">' + left + right + '</div>' + specBlock;
}

/* ============================ 事件绑定 / 初始化 ============================ */
$('tab-btn-bench').addEventListener('click', () => setTab('bench'));
$('tab-btn-board').addEventListener('click', () => setTab('board'));
$('btn-start').addEventListener('click', startSession);
$('btn-clear').addEventListener('click', () => { $('req-text').value = ''; $('req-text').focus(); });
$('req-text').addEventListener('keydown', (e) => {
  if (e.key !== 'Enter') return;
  if (e.isComposing || e.keyCode === 229) return;   // 中文输入法选词中的回车不提交
  if (e.shiftKey) return;                            // Shift+Enter 换行
  e.preventDefault();
  startSession();
});
$('toast').addEventListener('click', () => { $('toast').style.display = 'none'; });
$('btn-open').addEventListener('click', () => { const sid = $('session-select').value; if (sid) openSession(sid); });
$('btn-new').addEventListener('click', () => {
  document.body.classList.toggle('show-composer');
  if (document.body.classList.contains('show-composer')) $('req-text').focus();
});
$('btn-archive').addEventListener('click', toggleArchive);
$('btn-delete').addEventListener('click', deleteCurrent);
$('show-archived').addEventListener('change', (e) => {
  B.includeArchived = !!e.target.checked;
  refreshSessions(B.sid);
});
$('refresh').addEventListener('click', loadBoard);
$('run-btn').addEventListener('click', async () => {
  const tid = $('run-select').value;
  const btn = $('run-btn');
  const st = $('run-status');
  btn.disabled = true; st.textContent = '现场运行 ' + tid + ' 中（真实执行闭环）…';
  try {
    const res = await fetch('/api/run/' + encodeURIComponent(tid), {method: 'POST'}).then(r => r.json());
    if (!res.ok) { st.textContent = '失败：' + (res.error || ''); }
    else {
      const r = res.result || {};
      st.textContent = tid + '：' + (r.first_pass ? '一次通过' : (r.passed ? '通过' : '未通过')) +
        '（attempts=' + r.attempts_used + '，用 ' + r.latency_ms + ' ms）';
      await openDetail(tid);
    }
  } catch (e) { st.textContent = '请求失败：' + e; }
  btn.disabled = false;
});

(async function init() {
  try { await loadConsoleMeta(); } catch (e) { flash('加载任务目录失败：' + e.message, true); }
  try {
    await refreshSessions();
    let last = null;
    try { last = localStorage.getItem('devagent_console_sid'); } catch (e) {}
    const sel = $('session-select');
    if (last && Array.from(sel.options).some(o => o.value === last)) await openSession(last);
  } catch (e) { flash('加载会话列表失败：' + e.message, true); }
  loadBoard();
})();
</script>
</body>
</html>
"""

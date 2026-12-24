"""Web dashboard for the paper-trading bot: http://localhost:8080

    PYTHONPATH=src .venv/bin/python -m trading_bot.dashboard.app [--env-file .env] [--config ...] [--port 8080]

Start it from the same directory as the bot (it reads ``runs/<date>/state.json``
and ``bot.log`` and controls the ``KILL`` file there). It starts and works
whether or not the bot is running ("Bot offline" plus the last known state).

Read-only, except the kill switch:
* ``POST /killswitch/activate`` creates the kill file. The running bot engages
  its kill switch on its next loop (about a second): no new orders at all,
  **exits and the 15:15 square-off included**, so open positions stay open.
* ``POST /killswitch/deactivate`` deletes the file. A bot whose switch is
  already engaged **stays halted until it is restarted** (the switch latches
  by design); deleting the file only stops the next run from starting halted.
Both require typing ``CONFIRM`` and a per-session form token.

Multi-tenant (``--multi-tenant``): every tenant in config/ (see tenants.py)
signs in with their own username and password and sees only their own
data, kill switch included; the tenant comes from the signed session cookie,
never from the URL. The admin (config/_admin.env) sees ``/admin``: every
tenant's status, kill switch and P&L, read-only. Passwords are scrypt hashes
(``python -m trading_bot.dashboard.auth hash``); 5 failed sign-ins lock the
username and the client address for 15 minutes; sessions last 8 hours.

Safety: listens on 127.0.0.1 only; requests whose Host is not localhost are
refused (DNS rebinding); POSTs need the form token and a same-origin Origin
(cross-site request forgery); pages may not be framed (clickjacking).
"""

from __future__ import annotations

import argparse
import hmac
import logging
import os
import secrets
import sys
from dataclasses import dataclass, replace
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable, Optional
from urllib.parse import urlsplit

from flask import Flask, Response, abort, flash, redirect, render_template, request, session, url_for
from jinja2 import DictLoader

from ..app.cli import read_env_file
from ..brokers.adapter import DISPLAY_NAMES, broker_name_from, market_data_broker_from
from ..storage.trade_log import load_daily_trades, summarize as summarize_trades
from ..tenants import ADMIN_ENV, Tenant, list_tenants
from .auth import LoginLimiter, valid_hash, verify_password
from ..domain.validation import IST
from .data import (
    LOG_FILE,
    STATE_FILE,
    DashboardConfig,
    activate_kill,
    bot_status,
    dec,
    deactivate_kill,
    kill_file_status,
    load_state,
    parse_dt,
    session_phase,
    tail_lines,
)

log = logging.getLogger(__name__)

DEFAULT_PORT = 8080
LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}
CONFIRM_WORD = "CONFIRM"
SESSION_HOURS = 8

# --------------------------------------------------------------------- templates
BASE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
{% if refresh %}<meta http-equiv="refresh" content="{{ refresh }}">{% endif %}
<title>{{ title }} · trading bot</title>
<style>
 :root { --ok:#137333; --okbg:#e6f4ea; --bad:#b3261e; --badbg:#fce8e6; --warn:#8a5a00; --warnbg:#fef7e0;
         --mut:#5f6368; --line:#dadce0; }
 * { box-sizing:border-box; }
 body { font:15px/1.45 system-ui,-apple-system,Segoe UI,Roboto,sans-serif; margin:0; color:#202124; background:#f8f9fa; }
 header { background:#fff; border-bottom:1px solid var(--line); padding:10px 20px; display:flex; gap:18px;
          align-items:center; flex-wrap:wrap; }
 header .brand { font-weight:700; }
 nav a { margin-right:14px; color:#1a73e8; text-decoration:none; }
 nav a.on { font-weight:700; color:#202124; }
 main { max-width:1150px; margin:20px auto; padding:0 20px; }
 .badge { display:inline-block; padding:3px 10px; border-radius:999px; font-weight:700; font-size:13px; }
 .paper { background:var(--ok); color:#fff; } .live { background:var(--bad); color:#fff; }
 .pill-ok { background:var(--okbg); color:var(--ok); } .pill-bad { background:var(--badbg); color:var(--bad); }
 .pill-warn { background:var(--warnbg); color:var(--warn); }
 .grid { display:grid; grid-template-columns:repeat(auto-fit,minmax(240px,1fr)); gap:14px; }
 .card { background:#fff; border:1px solid var(--line); border-radius:10px; padding:14px 16px; }
 .card h3 { margin:0 0 6px; font-size:13px; color:var(--mut); font-weight:600; text-transform:uppercase; letter-spacing:.03em; }
 .big { font-size:22px; font-weight:700; }
 .mut { color:var(--mut); font-size:13px; }
 table { width:100%; border-collapse:collapse; background:#fff; border:1px solid var(--line); border-radius:10px; overflow:hidden; }
 th, td { padding:8px 10px; border-bottom:1px solid var(--line); text-align:left; white-space:nowrap; }
 th { background:#f1f3f4; font-size:13px; color:var(--mut); }
 td.num, th.num { text-align:right; font-variant-numeric:tabular-nums; }
 .pos { color:var(--ok); } .neg { color:var(--bad); }
 .banner { padding:10px 14px; border-radius:8px; margin-bottom:14px; }
 pre.log { background:#202124; color:#e8eaed; padding:12px; border-radius:8px; overflow:auto; font-size:12.5px;
           line-height:1.4; max-height:75vh; white-space:pre-wrap; }
 .bar { height:10px; background:#eee; border-radius:5px; overflow:hidden; } .bar > div { height:100%; }
 button.kill { background:var(--bad); color:#fff; border:0; border-radius:12px; font-size:22px; font-weight:800;
               padding:22px 40px; cursor:pointer; }
 button.reset { background:#fff; color:#202124; border:1px solid var(--line); border-radius:8px; padding:10px 18px; cursor:pointer; }
 input[type=text] { font-size:16px; padding:8px 10px; border:1px solid var(--line); border-radius:6px; width:180px; }
 footer { color:var(--mut); font-size:12px; text-align:center; margin:30px 0; }
</style></head>
<body>
<header>
 <span class="brand">NSE ORB bot</span>
 <span class="badge {{ 'paper' if paper else 'live' }}">{{ 'PAPER TRADE' if paper else 'LIVE TRADING' }}</span>
 <span class="badge {{ 'pill-ok' if online else 'pill-bad' }}">{{ 'Running' if online else 'Offline' }}</span>
 <span class="badge {{ 'pill-bad' if kill_on else 'pill-ok' }}">Kill switch {{ 'ON' if kill_on else 'OFF' }}</span>
 <span class="badge" style="background:#e8f0fe;color:#174ea6">Broker: {{ broker_display }}</span>
 <nav>
  {% for path, label in nav %}<a href="{{ path }}" class="{{ 'on' if path == active else '' }}">{{ label }}</a>{% endfor %}
 </nav>
 {% include "user.html" %}
</header>
<main>
{% with msgs = get_flashed_messages(with_categories=true) %}{% for cat, m in msgs %}
 <div class="banner {{ 'pill-bad' if cat == 'error' else 'pill-ok' }}">{{ m }}</div>
{% endfor %}{% endwith %}
{% if not online %}<div class="banner pill-warn"><b>{{ status_text }}.</b>
 {% if state %}Showing the last state written at {{ state.updated_at|clock }}.{% endif %}</div>{% endif %}
{% if problem %}<div class="banner pill-warn">{{ problem }}</div>{% endif %}
{% block body %}{% endblock %}
</main>
<footer>Updated {{ now|clock }} IST{% if refresh %} · refreshes every {{ refresh }} s{% endif %} · read-only except the kill switch</footer>
</body></html>"""

HOME = """{% extends "base.html" %}{% block body %}
<div class="grid">
 <div class="card"><h3>Bot</h3>
  <div class="big {{ 'pos' if online else 'neg' }}">{{ '● Running' if online else '● Offline' }}</div>
  <div class="mut">{{ status_text }}{% if state and state.pid %} · pid {{ state.pid }}{% endif %}</div>
  {% if state %}<div class="mut">started {{ state.started_at|clock }} · last update {{ state.updated_at|clock }}</div>{% endif %}</div>
 <div class="card"><h3>Kill switch</h3>
  <div class="big {{ 'neg' if kill_on else 'pos' }}">{{ 'ON: trading halted' if kill_on else 'OFF: trading active' }}</div>
  <div class="mut">{{ kill_text }}</div><div class="mut"><a href="/killswitch">Kill switch page</a></div></div>
 <div class="card"><h3>Mode</h3>
  <div class="big"><span class="badge {{ 'paper' if paper else 'live' }}" style="font-size:18px">{{ 'PAPER TRADE' if paper else 'LIVE' }}</span></div>
  <div class="mut">{{ ('Simulated fills on live ' ~ market_data_display ~ ' prices. No orders reach a broker.') if paper else 'Real orders!' }}</div></div>
 <div class="card"><h3>Active broker</h3>
  <div class="big">{{ broker_display }}</div>
  <div class="mut">{{ broker_note or ('from the running bot' if online else 'configured (bot not running)') }}</div>
  <div class="mut">Market data: {{ market_data_display }}</div></div>
 <div class="card"><h3>Date &amp; session</h3>
  <div class="big">{{ now.strftime('%a %d %b %Y') }}</div>
  <div>{{ now|clock }} IST</div><div class="mut">{{ phase }}</div></div>
 <div class="card"><h3>Trades today</h3>
  <div class="big">{{ entries }} / {{ max_trades }} used</div>
  <div class="mut">{{ open_count }} open position{{ '' if open_count == 1 else 's' }}</div></div>
 <div class="card"><h3>Day P&amp;L {{ '(simulated)' if paper else '' }}</h3>
  <div class="big {{ pnl|sign }}">{{ pnl|money(sign=True) }}</div>
  <div class="mut">realized {{ realized|money(sign=True) }} · unrealized {{ unrealized|money(sign=True) }}</div></div>
 <div class="card"><h3>Paper balance</h3>
  <div class="big {{ bal_net|sign }}">{{ bal_now|money }}</div>
  <div class="mut">start {{ bal_start|money }} · net {{ bal_net|money(sign=True) }} (closed trades, after charges)</div></div>
 <div class="card"><h3>Market data</h3>
  {% if state %}<div class="big {{ 'neg' if state.feed.consecutive_errors else 'pos' }}">
   {{ 'Failing (' ~ state.feed.consecutive_errors ~ ' cycles)' if state.feed.consecutive_errors else 'OK' }}</div>
  <div class="mut">{{ state.feed.source }} · last fresh tick {{ state.feed.last_fresh_tick_at|clock }}</div>
  {% else %}<div class="big">-</div>{% endif %}</div>
</div>
<div class="card" style="grid-column:1/-1;padding:16px">
 <h3 style="margin-bottom:10px">Intraday P&amp;L curve {{ '(simulated)' if paper else '' }}</h3>
 <canvas id="pnl-chart" height="120" style="width:100%;display:block"></canvas>
 <p class="mut" style="margin-top:6px;font-size:12px">Closed trades · updates every 10s</p>
</div>
<script>
(function(){
 var trades = {{ trades|tojson }};
 var closed = trades.filter(function(t){ return t.status !== 'OPEN' && t.exit_time; });
 closed.sort(function(a,b){ return (a.exit_time||'').localeCompare(b.exit_time||''); });
 var points = [{t:'09:15', v:0}];
 var cum = 0;
 closed.forEach(function(t){
   cum += parseFloat(t.net || t.pnl || 0);
   var label = (t.exit_time||'').substring(11,16);
   points.push({t:label, v:Math.round(cum*100)/100});
 });
 // Add current unrealized
 var unreal = parseFloat("{{ unrealized }}") || 0;
 if(unreal !== 0) points.push({t:'now', v:Math.round((cum+unreal)*100)/100});

 var canvas = document.getElementById('pnl-chart');
 if(!canvas) return;
 canvas.width = canvas.offsetWidth * window.devicePixelRatio || 800;
 canvas.height = 120 * window.devicePixelRatio || 240;
 var ctx2 = canvas.getContext('2d');
 ctx2.scale(window.devicePixelRatio||1, window.devicePixelRatio||1);
 var W = canvas.offsetWidth, H = 120;
 var vals = points.map(function(p){return p.v;});
 var minV = Math.min.apply(null, vals), maxV = Math.max.apply(null, vals);
 var range = maxV - minV || 1;
 var pad = {l:50,r:16,t:10,b:24};
 var iW = W-pad.l-pad.r, iH = H-pad.t-pad.b;
 function xp(i){ return pad.l + (points.length<2 ? iW/2 : i/(points.length-1)*iW); }
 function yp(v){ return pad.t + iH - ((v-minV)/range)*iH; }

 // zero line
 ctx2.strokeStyle = '#ccc'; ctx2.lineWidth=1;
 ctx2.beginPath(); var zy=yp(0);
 ctx2.moveTo(pad.l,zy); ctx2.lineTo(pad.l+iW,zy); ctx2.stroke();

 // fill
 if(points.length>1){
  ctx2.beginPath();
  ctx2.moveTo(xp(0),yp(0));
  points.forEach(function(p,i){ctx2.lineTo(xp(i),yp(p.v));});
  ctx2.lineTo(xp(points.length-1),yp(0));
  ctx2.closePath();
  var last = vals[vals.length-1];
  ctx2.fillStyle = last>=0 ? 'rgba(52,168,83,0.15)' : 'rgba(234,67,53,0.15)';
  ctx2.fill();

  // line
  ctx2.beginPath();
  points.forEach(function(p,i){i===0?ctx2.moveTo(xp(i),yp(p.v)):ctx2.lineTo(xp(i),yp(p.v));});
  ctx2.strokeStyle = last>=0 ? '#34a853' : '#ea4335';
  ctx2.lineWidth=2; ctx2.stroke();

  // dots + labels
  points.forEach(function(p,i){
   if(i===0 && points.length>2) return;
   ctx2.beginPath(); ctx2.arc(xp(i),yp(p.v),3,0,2*Math.PI);
   ctx2.fillStyle = last>=0 ? '#34a853' : '#ea4335'; ctx2.fill();
   if(i===points.length-1 || points.length<=5){
    ctx2.fillStyle='#333'; ctx2.font='11px sans-serif'; ctx2.textAlign='center';
    ctx2.fillText((p.v>=0?'+':'')+p.v.toFixed(0), xp(i), yp(p.v)-6);
   }
  });
 } else {
  ctx2.fillStyle='#aaa'; ctx2.font='13px sans-serif'; ctx2.textAlign='center';
  ctx2.fillText('No closed trades yet', W/2, H/2);
 }

 // y-axis labels
 ctx2.fillStyle='#888'; ctx2.font='11px sans-serif'; ctx2.textAlign='right';
 [minV, (minV+maxV)/2, maxV].forEach(function(v){
  ctx2.fillText((v>=0?'+':'')+Math.round(v), pad.l-4, yp(v)+4);
 });
 // x-axis labels
 ctx2.textAlign='center';
 points.forEach(function(p,i){
  if(i===0||i===points.length-1||points.length<=5)
   ctx2.fillText(p.t, xp(i), H-pad.b+14);
 });
})();
</script>
{% endblock %}"""

TRADES = """{% extends "base.html" %}{% block body %}
<form method="get" style="margin-bottom:14px;display:flex;gap:8px;align-items:center">
 <label class="mut">Date:</label>
 <input type="date" name="date" value="{{ selected_date }}" max="{{ today }}" style="padding:4px 8px;border-radius:6px;border:1px solid var(--border)">
 <button type="submit" style="padding:4px 12px;border-radius:6px;background:var(--accent);color:#fff;border:none;cursor:pointer">Go</button>
 {% if selected_date != today %}<a href="/trades" style="padding:4px 10px;border-radius:6px;background:var(--card);border:1px solid var(--border);text-decoration:none;color:var(--fg)">Today</a>{% endif %}
 {% if all_dates %}<select onchange="location.href='/trades?date='+this.value" style="padding:4px 8px;border-radius:6px;border:1px solid var(--border)">
  <option value="">— history —</option>
  {% for d in all_dates %}<option value="{{ d }}" {% if d == selected_date %}selected{% endif %}>{{ d }}</option>{% endfor %}
 </select>{% endif %}
</form>
{% if selected_date == today %}<div class="grid" style="margin-bottom:14px">
 <div class="card"><h3>Trades used</h3><div class="big">{{ entries }} / {{ max_trades }}</div>
  <div class="mut">entries submitted today, all symbols</div></div>
 <div class="card"><h3>Daily P&amp;L {{ '(simulated)' if paper else '' }}</h3>
  <div class="big {{ pnl|sign }}">{{ pnl|money(sign=True) }}</div>
  <div class="mut">closed trades net of charges + open positions marked to last price</div></div>
</div>
{% endif %}
{% if trades_problem %}<div class="banner pill-warn">{{ trades_problem }}</div>{% endif %}
<div class="grid" style="margin-bottom:14px">
 <div class="card"><h3>Closed P&amp;L (trade log)</h3><div class="big {{ day_summary.total_pnl|sign }}">{{ day_summary.total_pnl|money(sign=True) }}</div>
  <div class="mut">{{ day_summary.closed_trades }} closed · {{ day_summary.open_trades }} open</div></div>
 <div class="card"><h3>Win rate</h3><div class="big">{{ day_summary.win_rate ~ '%' if day_summary.win_rate is not none else '-' }}</div>
  <div class="mut">closed trades that hit target · profitable {{ day_summary.profitable_rate ~ '%' if day_summary.profitable_rate is not none else '-' }}</div></div>
 <div class="card"><h3>Avg R multiple</h3><div class="big">{{ day_summary.avg_rr if day_summary.avg_rr is not none else '-' }}</div>
  <div class="mut">(exit - entry) / (entry - stop) · planned {{ day_summary.avg_planned_rr or '-' }}</div></div>
 <div class="card"><h3>Paper balance</h3>
  <div class="big {{ bal_net|sign }}">{{ bal_now|money }}</div>
  <div class="mut">start {{ bal_start|money }} · net {{ bal_net|money(sign=True) }} (all closed trades)</div></div>
</div>
<table><tr><th>Symbol</th><th>Entry time</th><th class="num">Entry price</th><th class="num">Current</th><th class="num">Qty</th><th class="num">SL</th>
 <th class="num">Target</th><th class="num">Exit price</th><th>Exit time</th><th class="num">P&amp;L</th><th>Status</th></tr>
{% for t in log_trades %}<tr>
 <td><b>{{ t.symbol }}</b><div class="mut">{{ t.trade_id }}</div></td><td>{{ t.entry_time|clock }}</td>
 <td class="num">{{ t.entry_price|money }}</td>
 <td class="num">{{ t.live_price|money if t.status == 'OPEN' and t.live_price else '' }}</td>
 <td class="num">{{ t.quantity }}</td><td class="num">{{ t.stop_loss|money }}</td><td class="num">{{ t.target|money }}</td>
 <td class="num">{{ t.exit_price|money }}</td><td>{{ t.exit_time|clock }}</td>
 {% if t.status == 'OPEN' %}<td class="num {{ t.live_pnl|sign }}">{{ t.live_pnl|money(sign=True) }}</td>
 <td><span class="badge pill-warn">OPEN</span></td>
 {% else %}<td class="num {{ t.pnl|sign }}">{{ t.pnl|money(sign=True) }} <span class="mut">{{ t.pnl_pct ~ '%' if t.pnl_pct is not none else '' }}</span></td>
 <td><span class="badge {{ 'pill-bad' if t.status == 'SL_HIT' else 'pill-ok' }}">{{ t.status }}</span>
  <span class="mut">{{ t.trade_duration_minutes }} min</span></td>{% endif %}</tr>
{% else %}<tr><td colspan="11" class="mut">No trades today.</td></tr>{% endfor %}
</table>
<p class="mut">From {{ trades_file }}. Closed P&amp;L is net of estimated charges; open trades show the running bot's
 unrealized P&amp;L before charges.</p>
{% endblock %}"""

WATCH = """{% extends "base.html" %}{% block body %}
<table><tr><th>Symbol</th><th class="num">Last price</th><th>Last tick</th><th class="num">Range low</th>
 <th class="num">Range high</th><th class="num">Day low</th><th class="num">Day high</th><th>Breakout</th><th class="num">Position</th><th>Strategy</th></tr>
{% for w in watch %}<tr>
 <td><b>{{ w.symbol }}</b></td><td class="num">{{ w.last_price|money }}</td><td>{{ w.last_tick_at|clock }}</td>
 <td class="num">{{ w.range_low|money }}</td><td class="num">{{ w.range_high|money }}</td>
 <td class="num">{{ w.day_low|default(none)|money }}</td><td class="num">{{ w.day_high|default(none)|money }}</td>
 <td>{% if w.breakout %}<span class="badge pill-ok">YES</span>{% elif w.range_invalid %}<span class="badge pill-bad">no trade</span>
  {% else %}<span class="badge">no</span>{% endif %}</td>
 <td class="num">{{ w.position if w.position is not none else '-' }}</td><td class="mut">{{ w.status }}</td></tr>
{% endfor %}</table>
<p class="mut">Opening range = high/low of 09:15-09:30. Breakout = an entry signal was taken (1-minute close above the range
 high). "no trade": the range was rejected for today (e.g. wider than the configured maximum).</p>
{% endblock %}"""

RISK = """{% extends "base.html" %}{% block body %}
{% if risk %}
<div class="grid">
 <div class="card"><h3>Capital deployed today</h3><div class="big">{{ risk.deployed_today|money }}</div>
  <div class="mut">entry value of all trades taken today · open now {{ risk.open_exposure|money }}</div></div>
 <div class="card"><h3>Starting capital / equity</h3><div class="big">{{ risk.equity|money }}</div>
  <div class="mut">started with {{ risk.starting_capital|money }}</div></div>
 <div class="card"><h3>Max daily loss</h3><div class="big">{{ risk.max_daily_loss|money }}</div>
  <div class="mut">{{ risk.max_daily_loss_pct|pct }} of capital; new entries stop when reached</div></div>
 <div class="card"><h3>Current drawdown</h3><div class="big {{ 'neg' if dd_used > 0 else '' }}">{{ risk.drawdown|money }}</div>
  <div class="bar"><div style="width:{{ [dd_used,100]|min }}%;background:{{ '#b3261e' if dd_used >= 75 else '#f9ab00' if dd_used >= 40 else '#137333' }}"></div></div>
  <div class="mut">{{ '%.0f'|format(dd_used) }}% of the daily loss limit used</div></div>
 <div class="card"><h3>Per-trade risk</h3><div class="big">{{ risk.max_risk_per_trade|money }}</div>
  <div class="mut">{{ risk.max_risk_per_trade_pct|pct }} of equity per trade (configured value), entry to stop</div></div>
 <div class="card"><h3>Limits</h3><div>{{ entries }} / {{ max_trades }} trades · max {{ max_open }} open</div>
  <div class="mut">from the bot's running configuration</div></div>
</div>
{% else %}<p class="mut">No risk data yet: the bot has not written state today.</p>{% endif %}
{% endblock %}"""

LOGS = """{% extends "base.html" %}{% block body %}
<p class="mut">Last 100 lines of {{ log_path }} · refreshes every 5 s</p>
<pre class="log" id="log">{{ lines|join('\\n') }}{% if not lines %}{{ log_problem or '(empty)' }}{% endif %}</pre>
<script>
 const el = document.getElementById('log');
 function atBottom() { return el.scrollHeight - el.scrollTop - el.clientHeight < 40; }
 el.scrollTop = el.scrollHeight;
 setInterval(async () => {
   try {
     const r = await fetch('/logs.txt', {cache: 'no-store'});
     if (!r.ok) return;
     const stick = atBottom();
     el.textContent = await r.text();
     if (stick) el.scrollTop = el.scrollHeight;
   } catch (e) {}
 }, 5000);
</script>
{% endblock %}"""

KILL = """{% extends "base.html" %}{% block body %}
<div class="grid" style="margin-bottom:18px">
 <div class="card"><h3>Kill switch</h3>
  <div class="big {{ 'neg' if kill_on else 'pos' }}">{{ 'ON: trading halted' if kill_on else 'OFF: trading active' }}</div>
  <div class="mut">{{ kill_text }}</div></div>
 <div class="card"><h3>Kill file</h3><div style="word-break:break-all">{{ kill.path }}</div>
  <div class="mut">{{ ('present since ' ~ (kill.since|clock) ~ (' · ' ~ kill.note if kill.note else '')) if kill.present else 'not present' }}</div></div>
 <div class="card"><h3>Open positions</h3><div class="big">{{ open_count }}</div>
  <div class="mut">{{ 'stay open while the switch is on' if open_count else '' }}</div></div>
</div>
{% if path_mismatch %}<div class="banner pill-bad">The running bot watches <b>{{ bot_kill_file }}</b>, but this dashboard
 controls <b>{{ kill.path }}</b>. Restart the dashboard with <code>--kill-file {{ bot_kill_file }}</code>.</div>{% endif %}

{% if not kill.present %}
<div class="card" style="margin-bottom:18px">
 <h3>Activate</h3>
 <p><b>Stops all new orders, including exits and the 15:15 square-off.</b> Open positions are not closed and are
  not protected by their stop-loss while the switch is on. It stays on for the rest of this bot run, even if
  you turn it off here.</p>
 <form method="post" action="/killswitch/activate">
  <input type="hidden" name="token" value="{{ token }}">
  <p>Type <b>CONFIRM</b>: <input type="text" name="confirm" autocomplete="off" required></p>
  <button class="kill" type="submit">ACTIVATE KILL SWITCH</button>
 </form>
</div>
{% else %}
<div class="card">
 <h3>Deactivate (remove the kill file)</h3>
 <p>{% if bot_engaged and online %}<b>The running bot stays halted until it is restarted</b>: the switch latches once
  engaged. Removing the file only means the next start will not be halted.{% else %}Removes the kill file so the next
  bot start is not halted.{% endif %}</p>
 <form method="post" action="/killswitch/deactivate">
  <input type="hidden" name="token" value="{{ token }}">
  <p>Type <b>CONFIRM</b>: <input type="text" name="confirm" autocomplete="off" required></p>
  <button class="reset" type="submit">Remove kill file</button>
 </form>
</div>
{% endif %}
{% endblock %}"""

USER = """{% if user %}<span style="margin-left:auto" class="mut">{{ user.label }}
 <a href="/logout" class="reset" style="padding:3px 10px;text-decoration:none">Log out</a></span>{% endif %}"""

PLAIN = BASE.split("<body>")[0] + """<body>
<header><span class="brand">NSE ORB bot</span>{% if user %}<nav><a href="/admin" class="on">All tenants</a></nav>{% endif %}
 {% include "user.html" %}</header>
<main>
{% with msgs = get_flashed_messages(with_categories=true) %}{% for cat, m in msgs %}
 <div class="banner {{ 'pill-bad' if cat == 'error' else 'pill-ok' }}">{{ m }}</div>
{% endfor %}{% endwith %}
{% block body %}{% endblock %}
</main>
<footer>{{ now|clock }} IST{% if refresh %} · refreshes every {{ refresh }} s{% endif %}</footer>
</body></html>"""

LOGIN = """{% extends "plain.html" %}{% block body %}
<div class="card" style="max-width:380px;margin:40px auto">
 <h3>Sign in</h3>
 <form method="post" action="/login">
  <input type="hidden" name="token" value="{{ token }}">
  <p><input type="text" name="username" placeholder="username" autocomplete="username" required autofocus></p>
  <p><input type="password" name="password" placeholder="password" autocomplete="current-password" required
      style="font-size:16px;padding:8px 10px;border:1px solid #dadce0;border-radius:6px;width:180px"></p>
  <button class="reset" type="submit">Sign in</button>
 </form>
</div>
{% endblock %}"""

ADMIN = """{% extends "plain.html" %}{% block body %}
<div class="grid" style="margin-bottom:14px">
 <div class="card"><h3>Tenants</h3><div class="big">{{ rows|length }}</div>
  <div class="mut">{{ running }} running · {{ halted }} with kill switch on</div></div>
 <div class="card"><h3>Total day P&amp;L (simulated)</h3><div class="big {{ total|sign }}">{{ total|money(sign=True) }}</div>
  <div class="mut">sum over tenants with state today</div></div>
</div>
<table><tr><th>Tenant</th><th>Login</th><th>Broker</th><th>Mode</th><th>Bot</th><th>Kill switch</th><th class="num">Trades</th>
 <th class="num">Open</th><th class="num">Day P&amp;L</th><th>Last update</th><th></th></tr>
{% for r in rows %}<tr>
 <td><b>{{ r.tenant_id }}</b>{% if r.problem %}<div class="mut neg">{{ r.problem }}</div>{% endif %}</td>
 <td>{{ r.username or '-' }}{% if not r.can_login %} <span class="badge pill-warn">no password</span>{% endif %}</td>
 <td>{{ r.broker }}</td>
 <td>{% if r.mode %}<span class="badge {{ 'paper' if r.mode == 'paper' else 'live' }}">{{ r.mode|upper }}</span>{% else %}-{% endif %}</td>
 <td><span class="badge {{ 'pill-ok' if r.online else 'pill-bad' }}">{{ 'Running' if r.online else 'Offline' }}</span>
  <div class="mut">{{ r.status_text }}</div></td>
 <td><span class="badge {{ 'pill-bad' if r.kill_on else 'pill-ok' }}">{{ 'ON' if r.kill_on else 'OFF' }}</span></td>
 <td class="num">{{ r.entries }} / {{ r.max_trades }}</td><td class="num">{{ r.open_count }}</td>
 <td class="num {{ r.pnl|sign }}">{{ r.pnl|money(sign=True) if r.has_state else '-' }}</td>
 <td>{{ r.updated|clock }}</td>
 <td><form method="post" action="/admin/delete" style="margin:0" onsubmit="return confirm('Delete tenant ' + String.raw`{{ r.tenant_id }}` + '? This cannot be undone.')">
  <input type="hidden" name="token" value="{{ token }}">
  <input type="hidden" name="tenant_id" value="{{ r.tenant_id }}">
  <button type="submit" style="padding:3px 10px;background:#d93025;color:#fff;border:none;border-radius:4px;cursor:pointer;font-size:12px">Delete</button>
 </form></td></tr>
{% else %}<tr><td colspan="10" class="mut">No tenants: add config/&lt;tenant_id&gt;.env files.</td></tr>{% endfor %}
</table>
<p class="mut">Read-only overview. Each tenant controls their own kill switch after signing in.</p>

<hr style="margin:28px 0;border:none;border-top:1px solid var(--line)">
<h2 style="margin:0 0 16px;font-size:16px">Add tenant</h2>
<form method="post" action="/admin/create" style="display:grid;grid-template-columns:1fr 1fr;gap:12px;max-width:640px">
 <input type="hidden" name="token" value="{{ token }}">
 <label style="grid-column:1/-1;display:flex;flex-direction:column;gap:4px;font-size:14px">Tenant ID (a-z 0-9 _ -)
  <input name="tenant_id" required pattern="[a-z0-9][a-z0-9_-]{0,31}" placeholder="e.g. alice"
         style="padding:8px;border:1px solid var(--line);border-radius:6px;font-size:14px"></label>
 <label style="display:flex;flex-direction:column;gap:4px;font-size:14px">Login username
  <input name="username" required placeholder="e.g. alice"
         style="padding:8px;border:1px solid var(--line);border-radius:6px;font-size:14px"></label>
 <label style="display:flex;flex-direction:column;gap:4px;font-size:14px">Password (min 10 chars)
  <input name="password" type="password" required minlength="10"
         style="padding:8px;border:1px solid var(--line);border-radius:6px;font-size:14px"></label>
 <label style="display:flex;flex-direction:column;gap:4px;font-size:14px">Broker
  <select name="broker" style="padding:8px;border:1px solid var(--line);border-radius:6px;font-size:14px">
   <option value="angelone">Angel One</option>
   <option value="fivepaisa">5paisa</option>
  </select></label>
 <label style="display:flex;flex-direction:column;gap:4px;font-size:14px">Mode
  <select name="mode" style="padding:8px;border:1px solid var(--line);border-radius:6px;font-size:14px">
   <option value="paper">Paper (simulated)</option>
   <option value="live">Live (real money)</option>
  </select></label>
 <label style="grid-column:1/-1;display:flex;flex-direction:column;gap:4px;font-size:14px">Capital (₹)
  <input name="capital" type="number" value="100000" min="10000" step="1000"
         style="padding:8px;border:1px solid var(--line);border-radius:6px;font-size:14px"></label>
 <button type="submit" style="grid-column:1/-1;padding:10px;background:#1a73e8;color:#fff;border:none;border-radius:6px;font-size:14px;cursor:pointer;font-weight:600">Create tenant</button>
</form>
{% endblock %}"""


PASSWORD = BASE.replace("{% block body %}{% endblock %}", """{% block body %}
<h2 style="margin-bottom:18px">Change Password</h2>

<form method="post" style="max-width:360px">
  <input type="hidden" name="token" value="{{ token }}">
  <div style="margin-bottom:12px">
    <label style="display:block;font-size:13px;color:#555;margin-bottom:4px">Current password</label>
    <input type="password" name="old_password" required autocomplete="current-password"
      style="width:100%;padding:8px 10px;border:1px solid #ccc;border-radius:5px;font-size:14px">
  </div>
  <div style="margin-bottom:12px">
    <label style="display:block;font-size:13px;color:#555;margin-bottom:4px">New password <span class="mut">(min 10 chars)</span></label>
    <input type="password" name="new_password" required minlength="10" autocomplete="new-password"
      style="width:100%;padding:8px 10px;border:1px solid #ccc;border-radius:5px;font-size:14px">
  </div>
  <div style="margin-bottom:18px">
    <label style="display:block;font-size:13px;color:#555;margin-bottom:4px">Confirm new password</label>
    <input type="password" name="confirm_password" required minlength="10" autocomplete="new-password"
      style="width:100%;padding:8px 10px;border:1px solid #ccc;border-radius:5px;font-size:14px">
  </div>
  <button type="submit" style="padding:8px 20px;background:#1a73e8;color:#fff;border:none;border-radius:5px;cursor:pointer;font-size:14px">Update Password</button>
</form>
{% endblock %}""")

TEMPLATES = {"base.html": BASE, "home.html": HOME, "trades.html": TRADES, "watchlist.html": WATCH,
             "risk.html": RISK, "logs.html": LOGS, "killswitch.html": KILL, "user.html": USER, "plain.html": PLAIN,
             "login.html": LOGIN, "admin.html": ADMIN, "password.html": PASSWORD}
NAV = [("/", "Status"), ("/trades", "Trades"), ("/watchlist", "Watchlist"), ("/risk", "Risk"), ("/logs", "Logs"), ("/password", "Password"),
       ("/killswitch", "Kill switch")]


# ---------------------------------------------------------------------- filters
def _money(v: Any, sign: bool = False) -> str:
    d = dec(v)
    if d is None:
        return "-"
    text = f"₹{abs(d):,.2f}"
    if d < 0:
        return "-" + text
    return ("+" + text) if sign and d > 0 else text


def _clock(v: Any) -> str:
    dt = v if isinstance(v, datetime) else parse_dt(v)
    return dt.astimezone(IST).strftime("%H:%M:%S") if dt else "-"


def _pct(v: Any) -> str:
    d = dec(v)
    return "-" if d is None else f"{d * 100:.2f}".rstrip("0").rstrip(".") + "%"


def _sign(v: Any) -> str:
    d = dec(v)
    return "" if d is None or d == 0 else ("pos" if d > 0 else "neg")


# ---------------------------------------------------------------------- tenants
@dataclass(frozen=True)
class TenantEntry:
    tenant_id: str
    cfg: Optional[DashboardConfig]       # None when the tenant's config could not be loaded
    username: Optional[str]
    password_hash: Optional[str]
    problem: str = ""

    @property
    def can_login(self) -> bool:
        return self.cfg is not None and bool(self.username) and valid_hash(self.password_hash)


@dataclass(frozen=True)
class TenantDirectory:
    tenants: dict[str, TenantEntry]
    admin_username: Optional[str] = None
    admin_password_hash: Optional[str] = None

    def by_username(self, username: str) -> Optional[TenantEntry]:
        return next((t for t in self.tenants.values() if t.username == username and t.can_login), None)


def load_tenant_directory(config_dir: str | Path, data_dir: str | Path) -> TenantDirectory:
    """Every config/<id>.env. A tenant whose files are unusable is listed with the problem and cannot log in.

    Only the dashboard username, password hash and settings are kept; broker credentials are dropped.
    """
    from ..runners.main import tenant_context

    entries: dict[str, TenantEntry] = {}
    seen_users: dict[str, str] = {}
    for tid in list_tenants(config_dir):
        tenant = Tenant.at(tid, config_dir, data_dir)
        try:
            ctx = tenant_context(tenant)
            settings = replace(ctx.settings, broker=broker_name_from(ctx.env, ctx.settings))
            market_data = market_data_broker_from(ctx.env, settings.broker)
        except (SystemExit, ValueError, NotImplementedError, OSError) as exc:
            entries[tid] = TenantEntry(tid, None, None, None, f"config problem: {exc}")
            continue
        username = (ctx.env.get("DASHBOARD_USERNAME") or tid).strip()
        pw_hash = ctx.env.get("DASHBOARD_PASSWORD_HASH") or None
        problem = "" if valid_hash(pw_hash) else "no valid DASHBOARD_PASSWORD_HASH: cannot sign in"
        if username in seen_users:
            problem, username = f"username {username!r} already used by {seen_users[username]}: cannot sign in", None
        else:
            seen_users[username] = tid
        entries[tid] = TenantEntry(tid, DashboardConfig(settings=settings, kill_file=tenant.kill_file,
                                                        market_data=market_data),
                                   username, pw_hash, problem)
    admin_user = admin_hash = None
    admin_env = Path(config_dir) / ADMIN_ENV
    if admin_env.is_file():
        try:
            env = read_env_file(admin_env)
        except (SystemExit, OSError) as exc:
            log.error("admin login disabled: %s", exc)
        else:
            admin_user = (env.get("ADMIN_USERNAME") or "").strip() or None
            admin_hash = env.get("ADMIN_PASSWORD_HASH") if valid_hash(env.get("ADMIN_PASSWORD_HASH")) else None
            if admin_user in seen_users:
                log.error("admin login disabled: username %r is also a tenant login", admin_user)
                admin_user = None
    return TenantDirectory(entries, admin_user, admin_hash)


# -------------------------------------------------------------------------- app
def create_app(cfg: DashboardConfig, *, now: Callable[[], datetime] = lambda: datetime.now(IST)) -> Flask:
    """Single-tenant dashboard (no login; 127.0.0.1 only)."""
    return _build_app(now=now, single=cfg)


def create_multi_tenant_app(directory: TenantDirectory, *, config_dir: str = "config", data_dir: str = "data", now: Callable[[], datetime] = lambda: datetime.now(IST),
                            limiter: Optional[LoginLimiter] = None) -> Flask:
    """Every page needs a login. A tenant sees only their own data; the admin sees /admin only."""
    return _build_app(now=now, directory=directory, config_dir=config_dir, data_dir=data_dir, limiter=limiter or LoginLimiter())


def _build_app(*, config_dir: str = "config", data_dir: str = "data", now: Callable[[], datetime], single: Optional[DashboardConfig] = None,
               directory: Optional[TenantDirectory] = None, limiter: Optional[LoginLimiter] = None) -> Flask:
    multi = directory is not None
    dir_ref = [directory]  # mutable so /admin/create can reload
    app = Flask(__name__)
    app.secret_key = os.environ.get("DASHBOARD_SECRET_KEY", "").encode() or secrets.token_bytes(32)
    app.jinja_loader = DictLoader(TEMPLATES)
    app.jinja_env.filters.update(money=_money, clock=_clock, pct=_pct, sign=_sign)
    app.config.update(SESSION_COOKIE_SAMESITE="Lax", SESSION_COOKIE_HTTPONLY=True,
                      SESSION_COOKIE_NAME="tb_session", PERMANENT_SESSION_LIFETIME=SESSION_HOURS * 3600)
    open_paths = {"/login"}

    def csrf_token() -> str:
        if "csrf" not in session:
            session["csrf"] = secrets.token_urlsafe(32)
        return session["csrf"]

    def current_user() -> Optional[dict]:
        if not multi:
            return None
        role, tid = session.get("role"), session.get("tenant")
        if role == "admin" and dir_ref[0].admin_username and session.get("user") == dir_ref[0].admin_username:
            return {"role": "admin", "label": f"admin ({dir_ref[0].admin_username})"}
        entry = dir_ref[0].tenants.get(tid or "")
        if role == "tenant" and entry is not None and entry.can_login and session.get("user") == entry.username:
            return {"role": "tenant", "tenant": tid, "label": f"{entry.username} · tenant {tid}"}
        return None

    @app.before_request
    def _guard():
        try:
            host = (urlsplit("//" + (request.host or "")).hostname or "").lower()
        except ValueError:
            host = ""
        if host not in LOCAL_HOSTS:
            abort(403, "dashboard is only served to localhost")
        if request.method == "POST":
            origin = request.headers.get("Origin")
            if origin and origin != "null" and (urlsplit(origin).hostname or "").lower() not in LOCAL_HOSTS:
                abort(403, "cross-site request refused")
            if request.headers.get("Sec-Fetch-Site", "same-origin") not in ("same-origin", "none"):
                abort(403, "cross-site request refused")
            sent, expected = request.form.get("token", ""), session.get("csrf", "")
            if not expected or not hmac.compare_digest(sent, expected):
                abort(403, "missing or stale form token: reload the page")
        if not multi or request.path in open_paths:
            return None
        user = current_user()
        if user is None:
            session.pop("role", None)
            return redirect(url_for("login"), code=303)
        if request.path == "/logout":
            return None
        if user["role"] == "admin" and not request.path.startswith("/admin"):
            return redirect("/admin", code=303)
        if user["role"] == "tenant" and request.path == "/admin":
            abort(403, "admin only")
        return None

    @app.after_request
    def _headers(resp: Response) -> Response:
        resp.headers["X-Frame-Options"] = "DENY"
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["Referrer-Policy"] = "no-referrer"
        resp.headers["Cache-Control"] = "no-store"
        resp.headers["Content-Security-Policy"] = ("default-src 'none'; style-src 'unsafe-inline'; "
                                                   "script-src 'unsafe-inline'; connect-src 'self'; img-src 'self'; "
                                                   "form-action 'self'; frame-ancestors 'none'; base-uri 'none'")
        return resp

    def cfg_now() -> DashboardConfig:
        """The configuration of whoever is asking. In multi-tenant mode it comes only from the session."""
        if not multi:
            return single
        user = current_user()
        if user is None or user["role"] != "tenant":
            abort(403)
        return directory.tenants[user["tenant"]].cfg

    def paper_balance(cfg: DashboardConfig) -> dict:
        """Paper account: fixed start capital + net P&L of all closed trades in the daily trade logs."""
        import json as _j
        net = Decimal(0)
        try:
            for f in sorted((cfg.trades_dir / "daily").glob("*.json")):
                for r in _j.loads(f.read_text(encoding="utf-8")):
                    if r.get("status") != "OPEN":
                        net += Decimal(str(r.get("pnl") or 0))
        except Exception:
            pass
        start = Decimal("100000")
        return dict(bal_start=start, bal_net=net, bal_now=start + net)

    def summarize(cfg: DashboardConfig, t: datetime) -> dict:
        state, problem = load_state(cfg.day_dir(t.astimezone(IST).date()) / STATE_FILE)
        online, status_text = bot_status(state, t, cfg.stale_after)
        kill = kill_file_status(cfg.kill_file)
        bot_engaged = bool(state and (state.get("kill_switch") or {}).get("engaged"))
        engaged_now = bot_engaged and online
        s = state or {}
        risk = s.get("risk") or {}
        trades = s.get("trades") or []
        realized, unrealized = dec(risk.get("realized_pnl")) or Decimal(0), dec(risk.get("unrealized_pnl")) or Decimal(0)
        settings = cfg.settings
        broker = s.get("broker") or settings.broker
        market_data = s.get("market_data") or cfg.market_data
        return dict(market_data=market_data, market_data_display=DISPLAY_NAMES.get(market_data, market_data),state=state, problem=problem, online=online, status_text=status_text, kill=kill,
                    bot_engaged=bot_engaged, engaged_now=engaged_now, kill_on=kill["present"] or engaged_now,
                    risk=risk, trades=trades, realized=realized, unrealized=unrealized, pnl=realized + unrealized,
                    mode=s.get("mode") or settings.mode.value, broker=broker,
                    broker_display=DISPLAY_NAMES.get(broker, broker), entries=s.get("entries_today", 0),
                    max_trades=s.get("max_trades_per_day", settings.risk.max_trades_per_day),
                    open_count=sum(1 for x in trades if x.get("status") == "OPEN"), **paper_balance(cfg))

    def context(active: str, title: str, refresh: Optional[int] = 10) -> dict:
        cfg = cfg_now()
        t = now()
        x = summarize(cfg, t)
        state, kill, online, engaged_now = x["state"], x["kill"], x["online"], x["engaged_now"]
        if kill["present"] and engaged_now:
            kill_text = "Kill file present; the bot has engaged its kill switch."
        elif kill["present"]:
            kill_text = "Kill file present: " + ("the bot will engage within a second or two." if online
                                                 else "the next bot start will be halted.")
        elif engaged_now:
            kill_text = "Kill file removed, but the running bot stays halted until it is restarted."
        else:
            kill_text = "No kill file."
        s = state or {}
        settings = cfg.settings
        watch = s.get("watchlist") or [{"symbol": i.symbol, "status": "no data (bot not running today)"}
                                       for i in settings.instruments]
        bot_kill_file = (s.get("kill_switch") or {}).get("file")
        limit = dec(x["risk"].get("max_daily_loss"))
        dd = dec(x["risk"].get("drawdown")) or Decimal(0)
        return dict(
            x, active=active, title=title, refresh=refresh, nav=NAV, now=t, kill_text=kill_text,
            paper=(x["mode"] == "paper"), broker_note=s.get("broker_note", ""), phase=session_phase(t, settings),
            max_open=s.get("max_open_positions", settings.risk.max_open_positions), watch=watch,
            dd_used=float(dd / limit * 100) if limit else 0.0, token=csrf_token(), user=current_user(),
            bot_kill_file=bot_kill_file, path_mismatch=bool(online and bot_kill_file and bot_kill_file != kill["path"]),
        )

    # ------------------------------------------------------------- login
    @app.route("/login", methods=["GET", "POST"])
    def login():
        if not multi:
            return redirect("/", code=303)
        if request.method == "POST":
            username = request.form.get("username", "").strip()[:64]
            password = request.form.get("password", "")[:256]
            keys = (f"user:{username.lower()}", f"addr:{request.remote_addr}")
            wait = limiter.locked(*keys)
            if wait > 0:
                flash(f"Too many failed attempts. Try again in {int(wait // 60) + 1} min.", "error")
                return redirect(url_for("login"), code=303)
            role = tenant = None
            if directory.admin_username and username == directory.admin_username:
                ok = verify_password(password, directory.admin_password_hash)
                role = "admin" if ok else None
            else:
                entry = dir_ref[0].by_username(username)
                ok = verify_password(password, entry.password_hash if entry else None)
                if ok and entry is not None:
                    role, tenant = "tenant", entry.tenant_id
            if not role:
                limiter.failed(*keys)
                log.warning("dashboard login failed for %r from %s", username, request.remote_addr)
                flash("Wrong username or password.", "error")
                return redirect(url_for("login"), code=303)
            limiter.succeeded(*keys)
            session.clear()  # no session fixation: fresh session, fresh form token
            session.permanent = True
            session.update(role=role, tenant=tenant, user=username, csrf=secrets.token_urlsafe(32))
            log.info("dashboard login: %s (%s%s)", username, role, f" {tenant}" if tenant else "")
            return redirect("/admin" if role == "admin" else "/", code=303)
        return render_template("login.html", title="Sign in", now=now(), refresh=None, user=None, token=csrf_token())

    @app.get("/logout")
    def logout():
        session.clear()
        return redirect(url_for("login") if multi else "/", code=303)

    @app.get("/admin")
    def admin():
        if not multi:
            abort(404)
        t = now()
        rows = []
        for tid, entry in sorted(dir_ref[0].tenants.items()):
            if entry.cfg is None:
                rows.append(dict(tenant_id=tid, username=None, can_login=False, broker="-", mode=None, online=False,
                                 status_text="-", kill_on=False, entries="-", max_trades="-", open_count="-",
                                 pnl=None, has_state=False, updated=None, problem=entry.problem))
                continue
            x = summarize(entry.cfg, t)
            rows.append(dict(tenant_id=tid, username=entry.username, can_login=entry.can_login,
                             broker=x["broker_display"], mode=x["mode"], online=x["online"],
                             status_text=x["status_text"], kill_on=x["kill_on"], entries=x["entries"],
                             max_trades=x["max_trades"], open_count=x["open_count"], pnl=x["pnl"],
                             has_state=x["state"] is not None, updated=(x["state"] or {}).get("updated_at"),
                             problem=entry.problem))
        total = sum((r["pnl"] for r in rows if r["has_state"]), Decimal(0))
        return render_template("admin.html", title="All tenants", now=t, refresh=None, user=current_user(),
                               token=csrf_token(), rows=rows, total=total,
                               running=sum(1 for r in rows if r["online"]), halted=sum(1 for r in rows if r["kill_on"]))

    @app.post("/admin/create")
    def admin_create():
        if not multi:
            abort(404)
        from ..dashboard.auth import hash_password
        from ..tenants import validate_tenant_id, TenantError
        tenant_id = request.form.get("tenant_id", "").strip()
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        broker = request.form.get("broker", "angelone")
        mode = request.form.get("mode", "paper")
        capital = request.form.get("capital", "100000").strip()
        try:
            validate_tenant_id(tenant_id)
        except TenantError as exc:
            abort(400, str(exc))
        if not username:
            abort(400, "username is required")
        if len(password) < 10:
            abort(400, "password must be at least 10 characters")
        log.warning("CREATE tenant=%r config_dir=%r resolved=%r", tenant_id, config_dir, str(Path(config_dir).resolve()))
        _cfg_dir = Path(config_dir)
        env_path = _cfg_dir / f"{tenant_id}.env"
        if env_path.exists():
            abort(400, f"tenant {tenant_id!r} already exists")
        pw_hash = hash_password(password)
        lines = [
            f"BROKER={broker}",
            f"PAPER_TRADE={'true' if mode == 'paper' else 'false'}",
            f"CAPITAL={capital}",
            f"DASHBOARD_USERNAME={username}",
            f"DASHBOARD_PASSWORD_HASH={pw_hash}",
        ]
        env_path.write_text("\n".join(lines) + "\n")
        env_path.chmod(0o600)
        # Reload directory
        dir_ref[0] = load_tenant_directory(config_dir, data_dir)
        return redirect("/admin", code=303)


    @app.route("/password", methods=["GET", "POST"])
    def change_password():
        if not multi:
            abort(404)
        user = current_user()
        if not user or user.get("role") != "tenant":
            abort(403)
        ctx = context("/password", "Change Password", refresh=None)
        if request.method == "GET":
            return render_template("password.html", **ctx)
        from ..dashboard.auth import hash_password, verify_password as _vp
        old_pw = request.form.get("old_password", "")
        new_pw = request.form.get("new_password", "")
        confirm = request.form.get("confirm_password", "")
        entry = dir_ref[0].tenants.get(user["tenant"])
        if not entry or not _vp(old_pw, entry.password_hash):
            flash("Current password is incorrect.", "error")
            return render_template("password.html", **ctx)
        if len(new_pw) < 10:
            flash("New password must be at least 10 characters.", "error")
            return render_template("password.html", **ctx)
        if new_pw != confirm:
            flash("Passwords do not match.", "error")
            return render_template("password.html", **ctx)
        pw_hash = hash_password(new_pw)
        env_path = Path(config_dir) / f"{entry.tenant_id}.env"
        lines = env_path.read_text().splitlines()
        new_lines = []
        replaced = False
        for line in lines:
            if line.startswith("DASHBOARD_PASSWORD_HASH="):
                new_lines.append(f"DASHBOARD_PASSWORD_HASH={pw_hash}")
                replaced = True
            else:
                new_lines.append(line)
        if not replaced:
            new_lines.append(f"DASHBOARD_PASSWORD_HASH={pw_hash}")
        env_path.write_text("\n".join(new_lines) + "\n")
        dir_ref[0] = load_tenant_directory(config_dir, data_dir)
        session.clear()
        flash("Password updated. Please log in again.", "ok")
        return redirect("/login", code=303)

    # ------------------------------------------------------------- pages
    @app.post("/admin/delete")
    def admin_delete():
        import os as _os
        if not multi:
            abort(404)
        user = current_user()
        if not user or user.get("role") != "admin":
            abort(403)
        tenant_id = request.form.get("tenant_id", "").strip()
        if not tenant_id or not __import__("re").match(r"^[a-z0-9][a-z0-9_-]{0,31}$", tenant_id):
            flash("Invalid tenant ID.", "error")
            return redirect("/admin", code=303)
        env_path = Path(config_dir) / f"{tenant_id}.env"
        if not env_path.exists():
            flash(f"Tenant {tenant_id!r} not found.", "error")
            return redirect("/admin", code=303)
        try:
            _os.remove(env_path)
            dir_ref[0] = load_tenant_directory(config_dir, data_dir)
            flash(f"Tenant {tenant_id!r} deleted.", "ok")
        except OSError as exc:
            flash(f"Could not delete {tenant_id!r}: {exc}", "error")
        return redirect("/admin", code=303)

    @app.get("/")
    def home() -> str:
        return render_template("home.html", **context("/", "Live status"))

    @app.get("/trades")
    def trades() -> str:
        import json as _json
        from datetime import date as _date
        cfg = cfg_now()
        today = datetime.now(IST).date()
        date_str = request.args.get("date", "").strip()
        try:
            day = _date.fromisoformat(date_str) if date_str else today
        except ValueError:
            day = today
        ctx = context("/trades", f"Trades — {day.isoformat()}")
        rows, problem = load_daily_trades(cfg.trades_dir, day)
        live = {t.get("symbol"): t.get("pnl") for t in ctx["trades"] if t.get("status") == "OPEN"}
        last = {w.get("symbol"): w.get("last_price") for w in (ctx.get("watch") or [])}
        rows = [{**r, "live_pnl": live.get(r.get("symbol")),
                 "live_price": last.get(r.get("symbol")) if day == today else None}
                if r.get("status") == "OPEN" else r for r in rows]
        all_dates = []
        trades_json = cfg.trades_dir / "trades.json"
        try:
            all_trades = _json.loads(trades_json.read_text(encoding="utf-8")) if trades_json.exists() else []
            all_dates = sorted({t.get("date") for t in all_trades if t.get("date")}, reverse=True)
        except Exception:
            pass
        return render_template("trades.html", log_trades=rows, trades_problem=problem, day_summary=summarize_trades(rows),
                               trades_file=cfg.trades_dir / "daily" / f"{day.isoformat()}.json",
                               selected_date=day.isoformat(), today=today.isoformat(),
                               all_dates=all_dates, **ctx)

    @app.get("/watchlist")
    def watchlist() -> str:
        return render_template("watchlist.html", **context("/watchlist", "Watchlist"))

    @app.get("/risk")
    def risk() -> str:
        return render_template("risk.html", **context("/risk", "Risk monitor"))

    def _log_path() -> Path:
        return cfg_now().day_dir(now().astimezone(IST).date()) / LOG_FILE

    @app.get("/logs")
    def logs() -> str:
        lines, problem = tail_lines(_log_path())
        return render_template("logs.html", lines=lines, log_problem=problem, log_path=_log_path(),
                               **context("/logs", "Logs", refresh=None))

    @app.get("/logs.txt")
    def logs_txt() -> Response:
        lines, problem = tail_lines(_log_path())
        return Response("\n".join(lines) if lines else (problem or "(empty)"), mimetype="text/plain")

    @app.get("/killswitch")
    def killswitch() -> str:
        return render_template("killswitch.html", **context("/killswitch", "Kill switch", refresh=None))

    def _confirmed() -> bool:
        if request.form.get("confirm", "").strip() != CONFIRM_WORD:
            flash(f'Nothing changed: type {CONFIRM_WORD} exactly to confirm.', "error")
            return False
        return True

    def _who() -> str:
        u = current_user()
        return f"dashboard ({u['label']})" if u else "dashboard"

    @app.post("/killswitch/activate")
    def kill_activate():
        cfg = cfg_now()
        if _confirmed():
            try:
                activate_kill(cfg.kill_file, now(), who=_who())
            except OSError as exc:
                flash(f"Could not create {cfg.kill_file}: {exc}", "error")
            else:
                log.critical("kill switch ACTIVATED from %s (%s)", _who(), cfg.kill_file.resolve())
                flash("Kill switch activated: kill file created. A running bot stops placing orders on its next loop.",
                      "ok")
        return redirect(url_for("killswitch"), code=303)

    @app.post("/killswitch/deactivate")
    def kill_deactivate():
        cfg = cfg_now()
        if _confirmed():
            try:
                existed = deactivate_kill(cfg.kill_file)
            except OSError as exc:
                flash(f"Could not remove {cfg.kill_file}: {exc}", "error")
            else:
                log.warning("kill file removed from %s (%s)", _who(), cfg.kill_file.resolve())
                flash("Kill file removed. If the running bot had already engaged, it stays halted until restarted."
                      if existed else "There was no kill file.", "ok")
        return redirect(url_for("killswitch"), code=303)

    return app


# ------------------------------------------------------------------------- main
def _port(value: Any) -> int:
    try:
        port = int(str(value).strip())
    except ValueError:
        raise SystemExit(f"DASHBOARD_PORT must be a number, got {value!r}") from None
    if not 1024 <= port <= 65535:
        raise SystemExit(f"DASHBOARD_PORT must be within 1024..65535, got {port}")
    return port


def main(argv: Optional[list[str]] = None) -> int:
    from ..runners.main import add_run_arguments, run_context

    ap = argparse.ArgumentParser(prog="trading_bot.dashboard.app",
                                 description="Local web dashboard for the paper-trading bot (127.0.0.1 only)")
    add_run_arguments(ap)  # same flags as the bot, including --tenant-id / --config-dir / --data-dir
    ap.add_argument("--port", help=f"default: DASHBOARD_PORT or {DEFAULT_PORT}")
    ap.add_argument("--multi-tenant", action="store_true",
                    help="serve every tenant in --config-dir with logins, plus /admin")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-7s %(name)s: %(message)s")
    logging.getLogger("werkzeug").setLevel(logging.WARNING)
    if args.multi_tenant:
        if args.tenant_id or args.env_file or args.kill_file or args.config:
            raise SystemExit("--multi-tenant takes only --config-dir, --data-dir and --port")
        port = _port(args.port or os.environ.get("DASHBOARD_PORT") or DEFAULT_PORT)
        directory = load_tenant_directory(args.config_dir, args.data_dir)
        for entry in directory.tenants.values():
            if entry.problem:
                log.warning("tenant %s: %s", entry.tenant_id, entry.problem)
        if not directory.admin_username:
            log.warning("no admin login (create %s with ADMIN_USERNAME and ADMIN_PASSWORD_HASH)",
                        Path(args.config_dir) / ADMIN_ENV)
        print(f"Dashboard (multi-tenant, {len(directory.tenants)} tenants): http://localhost:{port}", flush=True)
        app = create_multi_tenant_app(directory)
    else:
        ctx = run_context(args)
        port = _port(args.port or ctx.env.get("DASHBOARD_PORT") or DEFAULT_PORT)
        try:  # same rules as the bot: BROKER env var, else config "broker"; MARKET_DATA_BROKER, else BROKER
            settings = replace(ctx.settings, broker=broker_name_from(ctx.env, ctx.settings))
            market_data = market_data_broker_from(ctx.env, settings.broker)
        except (ValueError, NotImplementedError) as exc:
            raise SystemExit(f"BROKER: {exc}") from None
        cfg = DashboardConfig(settings=settings, kill_file=Path(ctx.kill_file), market_data=market_data)
        print(f"Dashboard: http://localhost:{port}  (journal {cfg.journal_dir.resolve()}, "
              f"kill file {cfg.kill_file.resolve()})", flush=True)
        app = create_app(cfg)
    app.run(host="127.0.0.1", port=port, debug=False, use_reloader=False)
    return 0


if __name__ == "__main__":
    sys.exit(main())

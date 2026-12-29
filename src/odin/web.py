"""Odin 1.1 Command Center — Password-protected FastAPI backend + Nordic Dark Web UI."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import secrets
import time
from typing import Any

import httpx
from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, RedirectResponse
from pydantic import BaseModel

from odin import __version__
from odin.config import OdinSettings
from odin.huginn import HuginnSentinel
from odin.llm import OdinBrain
from odin.loki import LokiCleaner
from odin.mcp_hub import MCPHub
from odin.memory import MuninnMemory
from odin.telegram_bot import OdinTelegramBot

SESSION_COOKIE_NAME = "odin_session"
SESSION_TTL_SECONDS = 7 * 24 * 3600


class ChatRequest(BaseModel):
    message: str
    session_id: str = "web:admin"


class MemoryCreateRequest(BaseModel):
    content: str
    category: str = "rule"


class UserUpsertRequest(BaseModel):
    telegram_id: int
    role: str = "requester"
    display_name: str = ""
    auto_approve: bool = True


class LoginRequest(BaseModel):
    password: str


class ChangePasswordRequest(BaseModel):
    current_password: str
    new_password: str


def _hash_password(password: str, salt_hex: str | None = None) -> str:
    salt = bytes.fromhex(salt_hex) if salt_hex else secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, 200_000)
    return f"pbkdf2_sha256$200000${salt.hex()}${dk.hex()}"


def _verify_password(password: str, stored_hash: str) -> bool:
    try:
        scheme, raw_iter, salt_hex, expected_hex = stored_hash.split("$", 3)
        if scheme != "pbkdf2_sha256":
            return False
        dk = hashlib.pbkdf2_hmac(
            "sha256", password.encode("utf-8"), bytes.fromhex(salt_hex), int(raw_iter)
        )
        return hmac.compare_digest(dk.hex(), expected_hex)
    except Exception:  # noqa: BLE001
        return False


def _sign_session(secret_key: str, issued_at: int) -> str:
    payload = f"admin:{issued_at}"
    sig = hmac.new(secret_key.encode("utf-8"), payload.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{payload}:{sig}"


def _verify_session(secret_key: str, token: str) -> bool:
    try:
        user, raw_ts, sig = token.split(":", 2)
        if user != "admin":
            return False
        ts = int(raw_ts)
        if time.time() - ts > SESSION_TTL_SECONDS:
            return False
        expected = _sign_session(secret_key, ts)
        return hmac.compare_digest(token, expected)
    except Exception:  # noqa: BLE001
        return False


LOGIN_HTML = """<!DOCTYPE html>
<html lang="hu">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>ODIN — Bejelentkezés</title>
  <style>
    body { margin: 0; min-height: 100vh; display: grid; place-items: center;
           background: #0b0f17; color: #e6edf7; font-family: system-ui, sans-serif; }
    .box { background: #131a26; border: 1px solid #253249; border-radius: 16px;
           padding: 28px; width: 100%; max-width: 360px; display: flex; flex-direction: column; gap: 14px; }
    h1 { margin: 0; font-size: 1.25rem; text-align: center; }
    p { margin: 0; color: #8b9bb4; font-size: 0.85rem; text-align: center; }
    input { background: #0c121d; color: #e6edf7; border: 1px solid #253249;
            border-radius: 8px; padding: 10px 12px; font-size: 0.95rem; }
    button { background: #38bdf8; color: #06101c; border: none; border-radius: 8px;
             padding: 10px; font-weight: 700; cursor: pointer; font-size: 0.92rem; }
    .err { color: #f87171; font-size: 0.84rem; text-align: center; min-height: 1.2em; }
  </style>
</head>
<body>
  <div class="box">
    <h1>🦉 ODIN Command Center</h1>
    <p>Add meg a jelszót a belépéshez</p>
    <input id="pw" type="password" placeholder="Jelszó" autofocus onkeydown="if(event.key==='Enter')doLogin()" />
    <button onclick="doLogin()">Belépés</button>
    <div class="err" id="err"></div>
  </div>
<script>
async function doLogin() {
  const pw = document.getElementById('pw').value;
  const r = await fetch('/api/auth/login', {
    method: 'POST', headers: {'Content-Type':'application/json'},
    body: JSON.stringify({ password: pw })
  });
  if (r.ok) { location.href = '/'; }
  else { document.getElementById('err').textContent = 'Hibás jelszó!'; }
}
</script>
</body>
</html>
"""


DASHBOARD_HTML = """<!DOCTYPE html>
<html lang="hu">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>ODIN — Command Center</title>
  <style>
    :root {
      --bg: #0b0f17; --card: #131a26; --card2: #192233; --border: #253249;
      --text: #e6edf7; --muted: #8b9bb4; --accent: #38bdf8; --ok: #22c55e;
      --warn: #f59e0b; --err: #ef4444;
    }
    * { box-sizing: border-box; }
    body { margin: 0; font-family: system-ui, -apple-system, Segoe UI, Roboto, sans-serif;
           background: var(--bg); color: var(--text); line-height: 1.45; }
    header { display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap;
             gap: 12px; padding: 16px 24px; background: var(--card); border-bottom: 1px solid var(--border); }
    header h1 { margin: 0; font-size: 1.25rem; letter-spacing: 0.04em; }
    .badges { display: flex; gap: 8px; flex-wrap: wrap; align-items: center; }
    .badge { padding: 4px 10px; border-radius: 999px; font-size: 0.78rem; font-weight: 600;
             background: var(--card2); border: 1px solid var(--border); }
    .badge.ok { color: var(--ok); border-color: rgba(34,197,94,.4); }
    .badge.warn { color: var(--warn); border-color: rgba(245,158,11,.4); }
    main { max-width: 1320px; margin: 0 auto; padding: 20px; display: grid;
           grid-template-columns: repeat(auto-fit, minmax(360px, 1fr)); gap: 18px; }
    .card { background: var(--card); border: 1px solid var(--border); border-radius: 14px;
            padding: 16px 18px; display: flex; flex-direction: column; gap: 12px; }
    .card.wide { grid-column: 1 / -1; }
    h2 { margin: 0; font-size: 0.98rem; color: var(--accent); display: flex;
         justify-content: space-between; align-items: center; }
    .grid-sm { display: grid; grid-template-columns: repeat(auto-fill, minmax(145px, 1fr)); gap: 8px; }
    .pill { background: var(--card2); border: 1px solid var(--border); border-radius: 10px;
            padding: 8px 10px; font-size: 0.84rem; }
    .pill .sub { font-size: 0.75rem; color: var(--muted); }
    .dot { display: inline-block; width: 8px; height: 8px; border-radius: 50%; margin-right: 6px; }
    .dot.ok { background: var(--ok); } .dot.err { background: var(--err); }
    .bar-wrap { background: #0c121d; border-radius: 8px; height: 10px; overflow: hidden; margin-top: 6px; }
    .bar { height: 100%; background: linear-gradient(90deg, var(--accent), #6366f1); }
    .bar.high { background: linear-gradient(90deg, var(--warn), var(--err)); }
    button { background: var(--accent); color: #06101c; border: none; border-radius: 8px;
             padding: 7px 12px; font-weight: 600; cursor: pointer; font-size: 0.82rem; }
    button.sec { background: var(--card2); color: var(--text); border: 1px solid var(--border); }
    button.danger { background: rgba(239,68,68,.15); color: #fca5a5; border: 1px solid rgba(239,68,68,.4); padding: 4px 8px; }
    .row { display: flex; gap: 8px; flex-wrap: wrap; align-items: center; }
    input, select { background: #0c121d; color: var(--text); border: 1px solid var(--border);
                    border-radius: 8px; padding: 8px 10px; font-size: 0.85rem; }
    input { flex: 1; min-width: 120px; }
    .list { display: flex; flex-direction: column; gap: 8px; max-height: 280px; overflow-y: auto; }
    .item { background: var(--card2); border: 1px solid var(--border); border-radius: 10px;
            padding: 8px 10px; font-size: 0.83rem; display: flex; justify-content: space-between; gap: 8px; }
    .tbl-wrap { overflow-x: auto; max-height: 360px; overflow-y: auto; }
    table.req-tbl { width: 100%; border-collapse: collapse; font-size: 0.84rem; }
    table.req-tbl th, table.req-tbl td { text-align: left; padding: 8px 10px; border-bottom: 1px solid var(--border); }
    table.req-tbl th { color: var(--muted); font-size: 0.76rem; text-transform: uppercase; letter-spacing: .04em;
                       position: sticky; top: 0; background: var(--card); }
    table.req-tbl tr:hover td { background: rgba(56,189,248,.05); }
    .sz { font-weight: 700; color: var(--accent); white-space: nowrap; }
    .sz.zero { color: var(--muted); font-weight: 400; }
    .user-stats-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(175px, 1fr)); gap: 10px; }
    .ustat { position: relative; background: var(--card2); border: 1px solid var(--border); border-radius: 12px;
             padding: 10px 12px; cursor: default; transition: border-color .15s; }
    .ustat:hover { border-color: var(--accent); z-index: 20; }
    .ustat-name { font-weight: 700; font-size: 0.92rem; color: var(--text); }
    .ustat-meta { font-size: 0.78rem; color: var(--accent); margin-top: 3px; }
    .ustat-tip { display: none; position: absolute; left: 0; top: calc(100% + 6px); min-width: 260px; max-width: 340px;
                 background: #0c121d; border: 1px solid var(--accent); border-radius: 10px; padding: 10px 12px;
                 box-shadow: 0 10px 28px rgba(0,0,0,.55); font-size: 0.78rem; color: var(--text); z-index: 30; }
    .ustat:hover .ustat-tip { display: block; }
    .ustat-tip ul { margin: 6px 0 0; padding-left: 16px; display: flex; flex-direction: column; gap: 3px; }
    .ustat-tip li { color: #cbd5e1; }
    .upcoming-cols { display: grid; grid-template-columns: repeat(auto-fit, minmax(290px, 1fr)); gap: 14px; }
    .up-sub { font-size: 0.82rem; font-weight: 700; color: var(--muted); margin-bottom: 6px; text-transform: uppercase; letter-spacing: .04em; }
    #chatLog { background: #0c121d; border: 1px solid var(--border); border-radius: 10px;
               padding: 12px; height: 260px; overflow-y: auto; font-size: 0.86rem; white-space: pre-wrap; }
    .msg-u { color: var(--accent); margin-bottom: 8px; }
    .msg-a { color: var(--text); margin-bottom: 14px; }
    pre.brief { background: #0c121d; border: 1px solid var(--border); border-radius: 10px;
                padding: 12px; font-size: 0.82rem; white-space: pre-wrap; margin: 0; }
    dialog { background: var(--card); color: var(--text); border: 1px solid var(--border);
             border-radius: 14px; padding: 20px; max-width: 360px; width: 90%; }
    dialog::backdrop { background: rgba(0,0,0,.65); }
  </style>
</head>
<body>
<header>
  <h1>🦉 ODIN — Command Center</h1>
  <div class="badges">
    <div class="badges" id="headerBadges"><span class="badge">Betöltés...</span></div>
    <button class="sec" onclick="document.getElementById('pwModal').showModal()">🔑 Jelszó</button>
    <button class="sec" onclick="logout()">Kilépés</button>
  </div>
</header>

<dialog id="pwModal">
  <h2 style="margin-bottom:12px">🔑 Jelszó módosítása</h2>
  <div style="display:flex;flex-direction:column;gap:10px">
    <input id="curPw" type="password" placeholder="Jelenlegi jelszó" />
    <input id="newPw" type="password" placeholder="Új jelszó (min. 8 karakter)" />
    <div id="pwMsg" style="font-size:.82rem;color:var(--warn)"></div>
    <div class="row" style="justify-content:flex-end">
      <button class="sec" onclick="document.getElementById('pwModal').close()">Mégse</button>
      <button onclick="changePw()">Mentés</button>
    </div>
  </div>
</dialog>

<main>
  <section class="card wide">
    <h2>
      <span>⚡ Gyors műveletek & Tárhely</span>
      <div class="row">
        <button onclick="loadAll()">🔄 Frissítés</button>
        <button class="sec" onclick="runBrief()">📋 Esti Brief most</button>
        <button class="sec" onclick="runHuginn()">👁️ Huginn ellenőrzés</button>
        <button class="sec" onclick="runImmich()">📸 Immich release őr</button>
      </div>
    </h2>
    <div class="grid-sm" id="diskGrid"></div>
    <pre class="brief" id="actionOutput" style="display:none"></pre>
  </section>

  <section class="card">
    <h2>🎬 Média Szolgáltatások (MCP)</h2>
    <div class="grid-sm" id="servicesGrid"></div>
  </section>

  <section class="card">
    <h2>🐳 Megfigyelt Konténerek</h2>
    <div class="grid-sm" id="containersGrid"></div>
  </section>

  <section class="card wide">
    <h2>
      <span>🛡️ Heimdall Biztonsági Állapot (Read-Only)</span>
      <div class="row">
        <span id="hdModeBadge" class="badge">Betöltés...</span>
        <a id="hdLink" href="#" target="_blank" style="text-decoration:none">
          <button class="sec">🛡️ Security Center megnyitása</button>
        </a>
      </div>
    </h2>
    <div class="grid-sm" id="hdGrid"></div>
    <div class="list" id="hdAlertsList" style="max-height:150px"></div>
  </section>

  <section class="card wide">
    <h2>
      <span>📊 Plex Statisztikák (utóbbi 30 nap)</span>
      <span class="sub">Vidd az egeret egy userre a megnézett címekért</span>
    </h2>
    <div class="user-stats-grid" id="plexUserStats"></div>
    <div class="grid-sm" id="plexTopMedia"></div>
  </section>

  <section class="card wide">
    <h2>
      <span>🗓️ Hamarosan érkező & Ajánlott (Plex ízlés alapján)</span>
      <button class="sec" onclick="refreshUpcomingAi()">🔄 Új AI ajánlás</button>
    </h2>
    <div class="upcoming-cols">
      <div>
        <div class="up-sub">📅 Radarr / Sonarr Naptár</div>
        <div class="list" id="upcomingCalList" style="max-height:240px"></div>
      </div>
      <div>
        <div class="up-sub">✨ Nektek szóló (Plex szokások alapján)</div>
        <div class="list" id="upcomingAiList" style="max-height:240px"></div>
      </div>
    </div>
  </section>

  <section class="card wide">
    <h2>
      <span>🎬 Kérések (Ki mit kért)</span>
      <div class="row">
        <div class="badges" id="reqStatsBadges"></div>
        <select id="reqFilter" onchange="renderRequests()" style="min-width:130px">
          <option value="">Mindenki</option>
        </select>
      </div>
    </h2>
    <div class="tbl-wrap">
      <table class="req-tbl">
        <thead>
          <tr>
            <th>Név</th>
            <th>Cím</th>
            <th>Minőség</th>
            <th>Méret</th>
            <th>Dátum</th>
          </tr>
        </thead>
        <tbody id="reqTableBody"></tbody>
      </table>
    </div>
  </section>

  <section class="card wide">
    <h2>💬 Odin Chat (teljes MCP + Muninn)</h2>
    <div id="chatLog"></div>
    <div class="row">
      <input id="chatInput" placeholder="Kérdezz bármit Odintól..." onkeydown="if(event.key==='Enter')sendChat()" />
      <button onclick="sendChat()">Küldés</button>
    </div>
  </section>

  <section class="card">
    <h2>🧠 Muninn Memória</h2>
    <div class="row">
      <input id="memInput" placeholder="Új szabály / preferencia..." />
      <button onclick="addMemory()">Mentés</button>
    </div>
    <div class="list" id="memList"></div>
  </section>

  <section class="card">
    <h2>👥 Telegram Felhasználók (RBAC)</h2>
    <div class="row">
      <input id="uId" placeholder="Telegram ID" style="max-width:130px" />
      <input id="uName" placeholder="Név (pl. Öcsém)" />
      <select id="uRole"><option value="requester">requester</option><option value="admin">admin</option></select>
      <button onclick="addUser()">Hozzáadás</button>
    </div>
    <div class="list" id="userList"></div>
  </section>

  <section class="card wide">
    <h2>😈 Loki — Jóváhagyásra váró törlési tervek</h2>
    <div class="list" id="lokiList"></div>
  </section>

  <section class="card wide">
    <h2>📜 Huginn Incidens-napló</h2>
    <div class="list" id="incList"></div>
  </section>
</main>

<script>
async function api(path, opts = {}) {
  const r = await fetch(path, { headers: {'Content-Type':'application/json'}, ...opts });
  if (r.status === 401) { location.href = '/login'; throw new Error('Unauthorized'); }
  return await r.json();
}
function esc(s){ return String(s ?? '').replace(/[&<>"']/g, m => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[m])); }

async function loadAll() {
  const [st, ov, mems, users, incs, loki, reqs, hd, pstats, upc] = await Promise.all([
    api('/health'), api('/api/overview'), api('/api/memories'), api('/api/users'), api('/api/incidents'), api('/api/loki/plans'), api('/api/requests'), api('/api/heimdall'), api('/api/plex-stats'), api('/api/upcoming')
  ]);

  document.getElementById('headerBadges').innerHTML = `
    <span class="badge ok">MCP Tools: ${st.mcp_tools}</span>
    <span class="badge ${st.llm_enabled?'ok':'warn'}">LLM: ${st.llm_enabled ? st.llm_model : 'OFF'}</span>
    <span class="badge ${st.telegram_enabled?'ok':'warn'}">Telegram: ${st.telegram_enabled ? 'ON' : 'OFF'}</span>
    <span class="badge ${st.web_auth_enabled?'ok':'warn'}">🔒 Auth: ${st.web_auth_enabled ? 'ON' : 'OFF'}</span>
  `;

  const d = ov.disks || {};
  let dHtml = '';
  if (d.pool_total_gb) {
    const pct = ((1 - d.pool_free_gb / d.pool_total_gb) * 100).toFixed(1);
    dHtml += `<div class="pill" style="grid-column: span 2"><b>Média Pool</b><div class="sub">${d.pool_free_gb} GB szabad / ${d.pool_total_gb} GB (${pct}%)</div><div class="bar-wrap"><div class="bar ${pct>90?'high':''}" style="width:${pct}%"></div></div></div>`;
  }
  if (d.ssd_total_gb) {
    const pct = ((1 - d.ssd_free_gb / d.ssd_total_gb) * 100).toFixed(1);
    dHtml += `<div class="pill" style="grid-column: span 2"><b>Rendszer SSD</b><div class="sub">${d.ssd_free_gb} GB szabad / ${d.ssd_total_gb} GB (${pct}%)</div><div class="bar-wrap"><div class="bar ${pct>85?'high':''}" style="width:${pct}%"></div></div></div>`;
  }
  document.getElementById('diskGrid').innerHTML = dHtml || '<div class="pill">Nincs tárhely adat</div>';

  const svcs = (ov.media && ov.media.services) || {};
  document.getElementById('servicesGrid').innerHTML = Object.entries(svcs).map(([k, v]) => {
    const ok = v.reachable;
    const ver = v.summary ? (v.summary.version || v.summary.friendly_name || '') : (v.error || '');
    return `<div class="pill"><span class="dot ${ok?'ok':'err'}"></span><b>${esc(k)}</b><div class="sub">${esc(String(ver).slice(0,32))}</div></div>`;
  }).join('') || '<div class="pill">Nincs bekötött szolgáltatás</div>';

  const conts = (ov.containers && ov.containers.containers) || [];
  document.getElementById('containersGrid').innerHTML = conts.map(c => {
    const ok = c.state === 'running' && !String(c.status||'').includes('unhealthy');
    return `<div class="pill"><span class="dot ${ok?'ok':'err'}"></span><b>${esc(c.name)}</b><div class="sub">${esc(c.status)}</div></div>`;
  }).join('') || '<div class="pill">Nincs megfigyelt konténer</div>';

  document.getElementById('memList').innerHTML = (mems.memories || []).map(m =>
    `<div class="item"><span><b>#${m.id}</b> ${esc(m.content)}</span><button class="danger" onclick="delMemory(${m.id})">✕</button></div>`
  ).join('') || '<div class="item"><span class="sub">Még nincs mentett szabály.</span></div>';

  document.getElementById('userList').innerHTML = (users.users || []).map(u =>
    `<div class="item"><span><b>${esc(u.display_name||'-')}</b> (<code>${u.telegram_id}</code>) · ${esc(u.role)}</span><button class="danger" onclick="delUser(${u.telegram_id})">✕</button></div>`
  ).join('') || '<div class="item"><span class="sub">Még nincs Telegram user.</span></div>';

  document.getElementById('lokiList').innerHTML = (loki.plans || []).map(p =>
    `<div class="item"><div><b>#${esc(p.plan_id)} ${esc(p.query)}</b> (~${p.estimated_freed_gb} GB)<div class="sub">${(p.movies||[]).length} film · ${(p.series||[]).length} sorozat · ${(p.torrents||[]).length} torrent</div></div><div class="row"><button class="danger" onclick="lokiExec('${esc(p.plan_id)}')">🔥 Törölheted</button><button class="sec" onclick="lokiCancel('${esc(p.plan_id)}')">Mégse</button></div></div>`
  ).join('') || '<div class="item"><span class="sub">Loki láncra van verve — nincs függő törlési terv.</span></div>';

  if (hd && hd.url) {
    document.getElementById('hdLink').href = hd.url;
  }
  const hdBadge = document.getElementById('hdModeBadge');
  if (!hd || !hd.configured) {
    hdBadge.className = 'badge warn';
    hdBadge.textContent = 'Nincs bekötve';
    document.getElementById('hdGrid').innerHTML = '<div class="pill"><span class="sub">Állítsd be a HEIMDALL_URL és HEIMDALL_STATUS_TOKEN változókat.</span></div>';
    document.getElementById('hdAlertsList').innerHTML = '';
  } else if (!hd.reachable) {
    hdBadge.className = 'badge err';
    hdBadge.textContent = '🔴 Heimdall nem elérhető!';
    document.getElementById('hdGrid').innerHTML = `<div class="pill"><b>Hiba</b><div class="sub">${esc(hd.error||'Timeout')}</div></div>`;
    document.getElementById('hdAlertsList').innerHTML = '';
  } else {
    const dev = hd.dev_window || {};
    if (hd.lockdown) { hdBadge.className = 'badge err'; hdBadge.textContent = '🔴 BIFRÖST LOCKDOWN'; }
    else if (dev.active) { hdBadge.className = 'badge warn'; hdBadge.textContent = `⚡ DevWindow (${dev.remaining_minutes}p)`; }
    else { hdBadge.className = 'badge ok'; hdBadge.textContent = '🟢 Védelem: Normál'; }

    const authTxt = hd.auth_ok === true ? '✅ Mind védett (401)' : (hd.auth_ok === false ? '🚨 Rés észlelve!' : '⏳ Várakozik');
    const portList = (hd.open_ports || []).join(', ');
    const portWarn = (hd.high_risk_ports || []).length ? `⚠️ Veszélyes: ${hd.high_risk_ports.join(',')}` : '✅ Csak LAN';
    document.getElementById('hdGrid').innerHTML = `
      <div class="pill"><b>Auth 401 pajzs</b><div class="sub">${authTxt}</div></div>
      <div class="pill" title="Nyitott LAN portok: ${esc(portList || '-')}"><b>Nyitott portok (LAN)</b><div class="sub">${hd.open_ports_count ?? '?'} db · ${portWarn}</div></div>
      <div class="pill"><b>Tiltott IP-k (DROP)</b><div class="sub">🚫 ${hd.banned_ips_count ?? 0} tiltva · 🌍 ${hd.trusted_ips_count ?? 0} megbízható</div></div>
      <div class="pill"><b>AdGuard / CVE</b><div class="sub">🛡️ SafeBrowsing: ${hd.adguard_safebrowsing ?? 'n/a'} · CVE: ${hd.cve_new_count ?? 0}</div></div>
    `;
    document.getElementById('hdAlertsList').innerHTML = (hd.recent_alerts || []).slice(0, 4).map(a =>
      `<div class="item"><div><b>[${esc(a.severity)}] ${esc(a.title)}</b><div class="sub">${esc((a.created_at||'').slice(0,16).replace('T',' '))} · ${esc((a.details||'').slice(0,120))}</div></div></div>`
    ).join('') || '<div class="item"><span class="sub">✅ Nincs friss Heimdall riasztás.</span></div>';
  }

  renderPlexStats(pstats);
  renderUpcoming(upc);

  document.getElementById('reqStatsBadges').innerHTML = (reqs.stats || []).map(s =>
    `<span class="badge ok">${esc(s.requester_name)}: ${s.total} db · ${Number(s.total_gb || 0).toFixed(1)} GB</span>`
  ).join('');

  window._allRequests = reqs.requests || [];
  const sel = document.getElementById('reqFilter');
  const prevVal = sel.value;
  const names = [...new Set(window._allRequests.map(r => r.requester_name).filter(Boolean))];
  sel.innerHTML = '<option value="">Mindenki</option>' + names.map(n => `<option value="${esc(n)}">${esc(n)}</option>`).join('');
  if (names.includes(prevVal)) sel.value = prevVal;
  renderRequests();

  document.getElementById('incList').innerHTML = (incs.incidents || []).map(i =>
    `<div class="item"><div><b>[${esc(i.severity)}] ${esc(i.title)}</b><div class="sub">${esc(i.created_at)} · ${esc(i.action_taken||i.details)}</div></div></div>`
  ).join('') || '<div class="item"><span class="sub">Még nincs rögzített incidens — minden tiszta!</span></div>';
}

function fmtMin(m) {
  const tot = Math.round(Number(m || 0));
  const h = Math.floor(tot / 60);
  const mm = tot % 60;
  return h > 0 ? `${h} ó ${mm} p` : `${mm} perc`;
}
function renderPlexStats(ps) {
  const uGrid = document.getElementById('plexUserStats');
  const mGrid = document.getElementById('plexTopMedia');
  const users = (ps && ps.users) || [];
  if (!users.length) {
    uGrid.innerHTML = '<div class="pill"><span class="sub">Nincs Tautulli statisztika az elmúlt 30 napból.</span></div>';
  } else {
    uGrid.innerHTML = users.map(u => {
      const titles = (u.watched || []).map(t => `<li>${esc(t)}</li>`).join('') || '<li>Nincs részletes előzmény</li>';
      return `<div class="ustat">
        <div class="ustat-name">👤 ${esc(u.user)}</div>
        <div class="ustat-meta">⏱️ ${fmtMin(u.duration_min)} · ▶️ ${u.plays} lejátszás</div>
        <div class="ustat-tip"><b>Legutóbbi nézett tartalmak:</b><ul>${titles}</ul></div>
      </div>`;
    }).join('');
  }
  const top = (ps && ps.top_media) || [];
  mGrid.innerHTML = top.slice(0, 6).map(x =>
    `<div class="pill"><b>${x.kind==='tv'?'📺':'🎬'} ${esc(x.title)}</b><div class="sub">${x.plays} play · ${fmtMin(x.duration_min)}</div></div>`
  ).join('');
}
function renderUpcoming(u) {
  const calEl = document.getElementById('upcomingCalList');
  const aiEl = document.getElementById('upcomingAiList');
  const cal = (u && u.calendar) || [];
  calEl.innerHTML = cal.map(c =>
    `<div class="item"><div><b>${c.kind==='tv'?'📺':'🎬'} ${esc(c.title)}</b><div class="sub">${esc(c.date)} · ${esc(c.detail||'')}</div></div></div>`
  ).join('') || '<div class="item"><span class="sub">Nincs közelgő megjelenés a naptárban.</span></div>';
  const recs = (u && u.recommendations) || [];
  aiEl.innerHTML = recs.map(r =>
    `<div class="item"><div><b>${r.type==='tv'?'📺':'🎬'} ${esc(r.title)}</b> ${r.year?`<span class="sub">(${esc(r.year)})</span>`:''}<div class="sub">${esc(r.reason||'')}</div></div></div>`
  ).join('') || '<div class="item"><span class="sub">Nyomj az "Új AI ajánlás" gombra a javaslatokhoz!</span></div>';
}
async function refreshUpcomingAi() {
  document.getElementById('upcomingAiList').innerHTML = '<div class="item"><span class="sub">✨ AI ajánlások frissítése...</span></div>';
  const u = await api('/api/upcoming?refresh=true');
  renderUpcoming(u);
}

function renderRequests() {
  const filter = (document.getElementById('reqFilter') || {}).value || '';
  const rows = (window._allRequests || []).filter(r => !filter || r.requester_name === filter);
  const tbody = document.getElementById('reqTableBody');
  if (!rows.length) {
    tbody.innerHTML = '<tr><td colspan="5" class="sub">Még nincs rögzített kérés.</td></tr>';
    return;
  }
  tbody.innerHTML = rows.map(r => {
    const icon = r.media_type === 'movie' ? '🎬' : '📺';
    const sTxt = (r.media_type === 'tv' && r.seasons && r.seasons.length)
      ? ` <span class="sub">[${Array.isArray(r.seasons) ? 'S' + r.seasons.join(', S') : r.seasons}]</span>` : '';
    const szVal = Number(r.size_gb || 0);
    const readyTag = r.status === 'available' ? ' ✅' : (r.size_note ? ` (${esc(r.size_note)})` : '');
    const szCell = szVal > 0
      ? `<span class="sz">${szVal.toFixed(2)} GB</span><span class="sub">${readyTag}</span>`
      : `<span class="sz zero">⏳ ${esc(r.size_note || 'Folyamatban')}</span>`;
    const dt = (r.created_at || '').slice(0, 16).replace('T', ' ');
    return `<tr>
      <td><b>${esc(r.requester_name)}</b></td>
      <td>${icon} <b>${esc(r.title)}</b> (${esc(r.year)})${sTxt}</td>
      <td><span class="badge">${esc(r.profile_name || 'Alap')}</span></td>
      <td>${szCell}</td>
      <td class="sub">${esc(dt)}</td>
    </tr>`;
  }).join('');
}

async function runBrief() {
  const out = document.getElementById('actionOutput');
  out.style.display = 'block'; out.textContent = 'Brief összeállítása...';
  const r = await api('/api/actions/brief', { method: 'POST' });
  out.textContent = r.brief.replace(/<[^>]+>/g, '');
}
async function runHuginn() {
  const out = document.getElementById('actionOutput');
  out.style.display = 'block'; out.textContent = 'Huginn ellenőrzés fut...';
  const r = await api('/api/actions/huginn', { method: 'POST' });
  out.textContent = JSON.stringify(r, null, 2);
  loadAll();
}
async function runImmich() {
  const out = document.getElementById('actionOutput');
  out.style.display = 'block'; out.textContent = 'Immich GitHub ellenőrzés fut...';
  const r = await api('/api/actions/immich', { method: 'POST' });
  out.textContent = JSON.stringify(r, null, 2);
  loadAll();
}
async function sendChat() {
  const inp = document.getElementById('chatInput');
  const msg = inp.value.trim(); if (!msg) return;
  inp.value = '';
  const log = document.getElementById('chatLog');
  log.innerHTML += `<div class="msg-u"><b>Te:</b> ${esc(msg)}</div>`;
  log.scrollTop = log.scrollHeight;
  const r = await api('/api/chat', { method: 'POST', body: JSON.stringify({ message: msg }) });
  log.innerHTML += `<div class="msg-a"><b>Odin:</b> ${esc(r.reply)}</div>`;
  log.scrollTop = log.scrollHeight;
}
async function addMemory() {
  const inp = document.getElementById('memInput');
  const v = inp.value.trim(); if (!v) return;
  inp.value = '';
  await api('/api/memories', { method: 'POST', body: JSON.stringify({ content: v }) });
  loadAll();
}
async function delMemory(id) { await api('/api/memories/' + id, { method: 'DELETE' }); loadAll(); }
async function addUser() {
  const id = parseInt(document.getElementById('uId').value.trim(), 10);
  if (!id) return;
  const name = document.getElementById('uName').value.trim();
  const role = document.getElementById('uRole').value;
  await api('/api/users', { method: 'POST', body: JSON.stringify({ telegram_id: id, display_name: name, role, auto_approve: true }) });
  document.getElementById('uId').value = ''; document.getElementById('uName').value = '';
  loadAll();
}
async function delUser(id) { await api('/api/users/' + id, { method: 'DELETE' }); loadAll(); }
async function lokiExec(pid) {
  const out = document.getElementById('actionOutput');
  out.style.display = 'block'; out.textContent = 'Loki végrehajtja a törlést...';
  const r = await api('/api/loki/plans/' + pid + '/execute', { method: 'POST' });
  out.textContent = JSON.stringify(r, null, 2);
  loadAll();
}
async function lokiCancel(pid) { await api('/api/loki/plans/' + pid + '/cancel', { method: 'POST' }); loadAll(); }
async function changePw() {
  const cur = document.getElementById('curPw').value;
  const nw = document.getElementById('newPw').value;
  const r = await fetch('/api/auth/change-password', {
    method: 'POST', headers: {'Content-Type':'application/json'},
    body: JSON.stringify({ current_password: cur, new_password: nw })
  });
  const d = await r.json();
  if (r.ok) {
    document.getElementById('pwMsg').textContent = '✅ Jelszó elmentve! Átirányítás...';
    setTimeout(() => location.href = '/login', 900);
  } else {
    document.getElementById('pwMsg').textContent = '❌ ' + (d.detail || 'Hiba');
  }
}
async function logout() { await fetch('/api/auth/logout', { method: 'POST' }); location.href = '/login'; }

loadAll();
</script>
</body>
</html>
"""


def create_web_app(
    *,
    settings: OdinSettings,
    mcp_hub: MCPHub,
    memory: MuninnMemory,
    brain: OdinBrain,
    huginn: HuginnSentinel,
    telegram_bot: OdinTelegramBot,
    loki: LokiCleaner,
) -> FastAPI:
    """Create the password-protected FastAPI app serving Odin Command Center."""
    app = FastAPI(title="Odin Command Center", version=__version__)

    # Initialize persistent session secret & initial password hash in Muninn SQLite
    if not memory.get_kv("web_session_secret"):
        memory.set_kv(
            "web_session_secret",
            settings.odin_session_secret.strip() or secrets.token_hex(32),
        )
    if not memory.get_kv("web_password_hash") and settings.odin_web_password.strip():
        memory.set_kv("web_password_hash", _hash_password(settings.odin_web_password.strip()))

    def _auth_enabled() -> bool:
        return bool(memory.get_kv("web_password_hash"))

    def _is_authenticated(request: Request) -> bool:
        if not _auth_enabled():
            return True
        cookie = request.cookies.get(SESSION_COOKIE_NAME, "")
        secret_key = str(memory.get_kv("web_session_secret") or "")
        return bool(cookie and secret_key and _verify_session(secret_key, cookie))

    def require_auth(request: Request) -> None:
        if not _is_authenticated(request):
            raise HTTPException(status_code=401, detail="Authentication required.")

    @app.get("/login", response_class=HTMLResponse)
    async def login_page() -> str:
        return LOGIN_HTML

    @app.post("/api/auth/login")
    async def api_login(req: LoginRequest, response: Response) -> dict[str, bool]:
        stored = str(memory.get_kv("web_password_hash") or "")
        if not stored or not _verify_password(req.password, stored):
            raise HTTPException(status_code=401, detail="Invalid password.")
        secret_key = str(memory.get_kv("web_session_secret"))
        token = _sign_session(secret_key, int(time.time()))
        response.set_cookie(
            key=SESSION_COOKIE_NAME,
            value=token,
            httponly=True,
            samesite="lax",
            max_age=SESSION_TTL_SECONDS,
        )
        return {"ok": True}

    @app.post("/api/auth/logout")
    async def api_logout(response: Response) -> dict[str, bool]:
        response.delete_cookie(SESSION_COOKIE_NAME)
        return {"ok": True}

    @app.post("/api/auth/change-password", dependencies=[Depends(require_auth)])
    async def api_change_password(req: ChangePasswordRequest, response: Response) -> dict[str, bool]:
        if len(req.new_password) < 8:
            raise HTTPException(status_code=400, detail="Az új jelszó legalább 8 karakter legyen.")
        stored = str(memory.get_kv("web_password_hash") or "")
        if stored and not _verify_password(req.current_password, stored):
            raise HTTPException(status_code=403, detail="A jelenlegi jelszó hibás.")
        memory.set_kv("web_password_hash", _hash_password(req.new_password))
        # Rotate session secret to invalidate all older sessions
        memory.set_kv("web_session_secret", secrets.token_hex(32))
        response.delete_cookie(SESSION_COOKIE_NAME)
        return {"ok": True}

    @app.get("/", response_class=HTMLResponse)
    async def index(request: Request) -> Response:
        if not _is_authenticated(request):
            return RedirectResponse(url="/login", status_code=302)
        return HTMLResponse(DASHBOARD_HTML)

    @app.get("/health")
    async def health() -> dict[str, Any]:
        hub_info = mcp_hub.summary()
        return {
            "status": "ok",
            "version": __version__,
            "mcp_servers": hub_info["servers"],
            "mcp_tools": hub_info["total_tools"],
            "llm_enabled": settings.llm_enabled,
            "llm_provider": settings.llm_provider,
            "llm_model": settings.llm_model,
            "telegram_enabled": settings.telegram_enabled,
            "huginn_enabled": settings.huginn_enabled,
            "brief_time": settings.brief_time,
            "web_auth_enabled": _auth_enabled(),
        }

    @app.get("/api/overview", dependencies=[Depends(require_auth)])
    async def api_overview() -> dict[str, Any]:
        from odin.huginn import _extract_disk_stats

        media: dict[str, Any] = {}
        containers: dict[str, Any] = {}
        try:
            media = await mcp_hub.call_tool("media_server_overview", {})
        except Exception as exc:  # noqa: BLE001
            media = {"error": str(exc)}
        try:
            containers = await mcp_hub.call_tool("list_observed_containers", {})
        except Exception as exc:  # noqa: BLE001
            containers = {"error": str(exc)}
        return {
            "media": media,
            "containers": containers,
            "disks": _extract_disk_stats(media),
            "mcp": mcp_hub.summary(),
        }

    @app.post("/api/chat", dependencies=[Depends(require_auth)])
    async def api_chat(req: ChatRequest) -> dict[str, str]:
        reply = await brain.chat(req.session_id, req.message)
        return {"reply": reply}

    @app.get("/api/memories", dependencies=[Depends(require_auth)])
    async def api_list_memories() -> dict[str, Any]:
        return {"memories": memory.list_memories()}

    @app.post("/api/memories", dependencies=[Depends(require_auth)])
    async def api_add_memory(req: MemoryCreateRequest) -> dict[str, Any]:
        if not req.content.strip():
            raise HTTPException(status_code=400, detail="Content is required.")
        return memory.add_memory(req.content, req.category)

    @app.delete("/api/memories/{memory_id}", dependencies=[Depends(require_auth)])
    async def api_del_memory(memory_id: int) -> dict[str, bool]:
        return {"deleted": memory.delete_memory(memory_id)}

    @app.get("/api/users", dependencies=[Depends(require_auth)])
    async def api_list_users() -> dict[str, Any]:
        return {"users": memory.list_users()}

    @app.post("/api/users", dependencies=[Depends(require_auth)])
    async def api_upsert_user(req: UserUpsertRequest) -> dict[str, Any]:
        try:
            return memory.upsert_user(
                req.telegram_id, req.role, req.display_name, req.auto_approve
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.delete("/api/users/{telegram_id}", dependencies=[Depends(require_auth)])
    async def api_del_user(telegram_id: int) -> dict[str, bool]:
        return {"deleted": memory.remove_user(telegram_id)}

    @app.get("/api/incidents", dependencies=[Depends(require_auth)])
    async def api_incidents(limit: int = 30) -> dict[str, Any]:
        return {"incidents": memory.list_incidents(limit=limit)}

    @app.get("/api/plex-stats", dependencies=[Depends(require_auth)])
    async def api_plex_stats(days: int = 30) -> dict[str, Any]:
        async def _safe(tool: str, args: dict[str, Any]) -> Any:
            try:
                return await mcp_hub.call_tool(tool, args)
            except Exception:  # noqa: BLE001
                return None

        home_stats, hist_res = await asyncio.gather(
            _safe("tautulli_home_stats", {"time_range": max(1, min(days, 365)), "stats_count": 10}),
            _safe("tautulli_history", {"length": 100}),
        )

        # Build recent watched titles list per user from Tautulli history
        watched_by_user: dict[str, list[str]] = {}
        for h in ((hist_res.get("history") if isinstance(hist_res, dict) else []) or []):
            uname = str(h.get("user") or "").strip()
            title = str(h.get("title") or "").strip()
            if not uname or not title:
                continue
            bucket = watched_by_user.setdefault(uname, [])
            if title not in bucket and len(bucket) < 10:
                bucket.append(title)

        users_out: list[dict[str, Any]] = []
        top_media: list[dict[str, Any]] = []

        blocks = home_stats if isinstance(home_stats, list) else []
        for blk in blocks:
            if not isinstance(blk, dict):
                continue
            sid = str(blk.get("stat_id") or "")
            rows = blk.get("rows") or []
            if sid == "top_users":
                for r in rows:
                    uname = str(r.get("title") or "?").strip()
                    users_out.append(
                        {
                            "user": uname,
                            "plays": int(r.get("total_plays") or 0),
                            "duration_min": float(r.get("total_duration_min") or 0.0),
                            "watched": watched_by_user.get(uname, []),
                        }
                    )
            elif sid in ("top_movies", "popular_movies", "top_tv", "popular_tv") and len(top_media) < 8:
                kind = "tv" if "tv" in sid else "movie"
                for r in rows[:3]:
                    title = str(r.get("title") or "").strip()
                    if title and not any(x["title"] == title for x in top_media):
                        top_media.append(
                            {
                                "title": title,
                                "kind": kind,
                                "plays": int(r.get("total_plays") or 0),
                                "duration_min": float(r.get("total_duration_min") or 0.0),
                            }
                        )

        return {"days": days, "users": users_out, "top_media": top_media[:6]}

    @app.get("/api/upcoming", dependencies=[Depends(require_auth)])
    async def api_upcoming(refresh: bool = False) -> dict[str, Any]:
        import json as _json
        from datetime import datetime as _dt
        from zoneinfo import ZoneInfo as _ZI

        async def _safe(tool: str, args: dict[str, Any]) -> Any:
            try:
                return await mcp_hub.call_tool(tool, args)
            except Exception:  # noqa: BLE001
                return None

        rad_cal, son_cal, home_stats = await asyncio.gather(
            _safe("radarr_calendar", {"days": 90}),
            _safe("sonarr_calendar", {"days": 30}),
            _safe("tautulli_home_stats", {"time_range": 60, "stats_count": 8}),
        )

        cal_items: list[dict[str, str]] = []
        for m in (rad_cal if isinstance(rad_cal, list) else [])[:10]:
            title = str(m.get("title") or "").strip()
            dt_s = str(m.get("release_date") or m.get("in_cinemas") or m.get("digital_release") or "")[:10]
            if title:
                cal_items.append({"kind": "movie", "title": title, "date": dt_s or "hamarosan", "detail": "Film (Radarr)"})
        for ep in (son_cal if isinstance(son_cal, list) else [])[:12]:
            st = str(ep.get("series_title") or "").strip()
            snum = ep.get("season")
            enum = ep.get("episode")
            dt_s = str(ep.get("air_date_utc") or "")[:10]
            if st:
                code = f"S{int(snum):02d}E{int(enum):02d}" if snum is not None and enum is not None else "új rész"
                cal_items.append({"kind": "tv", "title": f"{st} {code}", "date": dt_s or "hamarosan", "detail": str(ep.get("episode_title") or "")[:40]})
        cal_items.sort(key=lambda x: x["date"])

        # Cached daily AI recommendations based on Plex viewing habits
        today = _dt.now(_ZI(settings.tz)).strftime("%Y-%m-%d")
        cache_key = "upcoming_ai_recs"
        cached = memory.get_kv(cache_key)
        recs: list[dict[str, str]] = []
        if not refresh and isinstance(cached, dict) and cached.get("date") == today:
            recs = cached.get("items") or []
        elif settings.llm_enabled:
            watched_titles: list[str] = []
            for blk in (home_stats if isinstance(home_stats, list) else []):
                if isinstance(blk, dict) and blk.get("stat_id") in ("top_movies", "popular_movies", "top_tv", "popular_tv"):
                    for r in (blk.get("rows") or [])[:5]:
                        t = str(r.get("title") or "").strip()
                        if t and t not in watched_titles:
                            watched_titles.append(t)
            if watched_titles:
                prompt = (
                    "Based on these popular movies/TV shows watched on a Hungarian family Plex server:\n"
                    + ", ".join(watched_titles[:12])
                    + "\nSuggest 5 upcoming or recently released movies/TV shows (2025-2026) that match their taste. "
                    "Return ONLY a JSON array of objects with keys: title, year, type ('movie' or 'tv'), reason (short Hungarian sentence, max 12 words)."
                )
                raw = await brain.summarize_text("Return ONLY valid JSON array, no markdown.", prompt)
                if raw:
                    try:
                        cleaned = raw.strip()
                        s_i = cleaned.find("[")
                        e_i = cleaned.rfind("]")
                        if s_i != -1 and e_i > s_i:
                            parsed = _json.loads(cleaned[s_i : e_i + 1])
                            if isinstance(parsed, list):
                                recs = [
                                    {
                                        "title": str(x.get("title") or ""),
                                        "year": str(x.get("year") or ""),
                                        "type": "tv" if x.get("type") == "tv" else "movie",
                                        "reason": str(x.get("reason") or ""),
                                    }
                                    for x in parsed
                                    if isinstance(x, dict) and x.get("title")
                                ][:5]
                    except Exception:  # noqa: BLE001
                        recs = []
            if recs:
                memory.set_kv(cache_key, {"date": today, "items": recs})

        return {"calendar": cal_items[:12], "recommendations": recs}

    @app.get("/api/heimdall", dependencies=[Depends(require_auth)])
    async def api_heimdall_status() -> dict[str, Any]:
        base = settings.heimdall_url.strip().rstrip("/")
        tok = settings.heimdall_status_token.strip()
        if not base or not tok:
            return {"configured": False, "url": base or ""}
        try:
            async with httpx.AsyncClient(timeout=5.0) as client:
                resp = await client.get(
                    f"{base}/api/status/summary",
                    headers={"Authorization": f"Bearer {tok}"},
                )
                resp.raise_for_status()
                data = resp.json()
                return {"configured": True, "reachable": True, "url": base, **data}
        except Exception as exc:  # noqa: BLE001
            return {"configured": True, "reachable": False, "url": base, "error": str(exc)}

    @app.get("/api/requests", dependencies=[Depends(require_auth)])
    async def api_requests(limit: int = 80) -> dict[str, Any]:
        from odin.loki import _norm, _tokens_match

        reqs = memory.list_media_requests(limit=limit)

        # Enrich with live on-disk sizes from Radarr, Sonarr, and qBittorrent (in parallel)
        async def _safe_call(tool: str, args: dict[str, Any]) -> Any:
            try:
                return await mcp_hub.call_tool(tool, args)
            except Exception:  # noqa: BLE001
                return {}

        radarr_res, sonarr_res, qbit_res = await asyncio.gather(
            _safe_call("radarr_library", {"limit": 500}),
            _safe_call("sonarr_library", {"limit": 200}),
            _safe_call("qbit_torrents", {"state_filter": "all", "limit": 500}),
        )

        movies_by_tmdb: dict[int, dict[str, Any]] = {}
        movies_by_norm: dict[str, dict[str, Any]] = {}
        for m in (radarr_res.get("movies") if isinstance(radarr_res, dict) else []) or []:
            if m.get("tmdb_id") is not None:
                movies_by_tmdb[int(m["tmdb_id"])] = m
            if m.get("title"):
                movies_by_norm[_norm(str(m["title"]))] = m

        series_list = (sonarr_res.get("series") if isinstance(sonarr_res, dict) else []) or []
        series_by_norm: dict[str, dict[str, Any]] = {
            _norm(str(s.get("title") or "")): s for s in series_list if s.get("title")
        }
        torrents = (qbit_res.get("torrents") if isinstance(qbit_res, dict) else []) or []

        user_totals: dict[str, dict[str, Any]] = {}
        for r in reqs:
            size_gb = 0.0
            size_note = ""
            if r["media_type"] == "movie":
                m = movies_by_tmdb.get(int(r["tmdb_id"])) or movies_by_norm.get(_norm(r["title"]))
                if m:
                    size_gb = float(m.get("size_on_disk_gb") or 0.0)
                    size_note = "kész" if m.get("has_file") else "keresés/letöltés"
            else:
                s = series_by_norm.get(_norm(r["title"]))
                if s:
                    size_gb = float(s.get("size_on_disk_gb") or 0.0)
                    eps = int(s.get("episodes_on_disk") or 0)
                    size_note = f"{eps} rész" if eps > 0 else "keresés/letöltés"

            # Fallback to qBittorrent size if still downloading or outside Arr
            if size_gb <= 0.0 and r.get("title"):
                q_matches = [
                    float(t.get("size_gb") or 0.0)
                    for t in torrents
                    if t.get("state") != "missingFiles" and _tokens_match(r["title"], str(t.get("name") or ""))
                ]
                if q_matches:
                    size_gb = round(sum(q_matches), 2)
                    size_note = "qBit"

            r["size_gb"] = round(size_gb, 2)
            r["size_note"] = size_note

            uname = str(r.get("requester_name") or "Ismeretlen")
            if uname not in user_totals:
                user_totals[uname] = {"requester_name": uname, "total": 0, "total_gb": 0.0}
            user_totals[uname]["total"] += 1
            user_totals[uname]["total_gb"] = round(user_totals[uname]["total_gb"] + r["size_gb"], 2)

        stats = sorted(user_totals.values(), key=lambda x: x["total"], reverse=True)
        return {
            "stats": stats,
            "requests": reqs,
        }

    @app.post("/api/actions/brief", dependencies=[Depends(require_auth)])
    async def api_run_brief(send_telegram: bool = False) -> dict[str, Any]:
        brief = await huginn.build_evening_brief(record_disk=False)
        if send_telegram:
            await telegram_bot.notify_admins(brief)
        return {"brief": brief}

    @app.post("/api/actions/huginn", dependencies=[Depends(require_auth)])
    async def api_run_huginn() -> dict[str, Any]:
        return await huginn.run_health_sweep()

    @app.post("/api/actions/immich", dependencies=[Depends(require_auth)])
    async def api_run_immich() -> dict[str, Any]:
        return await huginn.run_immich_release_check()

    @app.post("/api/actions/refresh-mcp", dependencies=[Depends(require_auth)])
    async def api_refresh_mcp() -> dict[str, Any]:
        return await mcp_hub.refresh_tools()

    @app.get("/api/loki/plans", dependencies=[Depends(require_auth)])
    async def api_loki_plans() -> dict[str, Any]:
        return {"plans": loki.list_pending_plans()}

    @app.post("/api/loki/plans/{plan_id}/execute", dependencies=[Depends(require_auth)])
    async def api_loki_execute(plan_id: str) -> dict[str, Any]:
        plan_obj = loki.get_plan(plan_id)
        res = await loki.execute_plan(plan_id, approved_by="web:admin")
        if plan_obj and res.get("deleted"):
            freed_s = (
                f"+{res['actual_freed_gb']} GB"
                if res.get("actual_freed_gb") is not None
                else "?"
            )
            await telegram_bot.notify_admins(
                f"🗑️ <b>Törlés végrehajtva (Raven · Web UI):</b> "
                f"{plan_obj.get('query', '?')} ({freed_s})"
            )
        return res

    @app.post("/api/loki/plans/{plan_id}/cancel", dependencies=[Depends(require_auth)])
    async def api_loki_cancel(plan_id: str) -> dict[str, Any]:
        return loki.cancel_plan(plan_id)

    return app

"""Odin 1.0 Command Center — FastAPI backend + clean dark Nordic Web UI."""

from __future__ import annotations

from typing import Any

from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse
from pydantic import BaseModel

from odin import __version__
from odin.config import OdinSettings
from odin.huginn import HuginnSentinel
from odin.llm import OdinBrain
from odin.mcp_hub import MCPHub
from odin.memory import MuninnMemory
from odin.telegram_bot import OdinTelegramBot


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


DASHBOARD_HTML = """<!DOCTYPE html>
<html lang="hu">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>ODIN 1.0 — RavenFlix Command Center</title>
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
    .badges { display: flex; gap: 8px; flex-wrap: wrap; }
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
    #chatLog { background: #0c121d; border: 1px solid var(--border); border-radius: 10px;
               padding: 12px; height: 260px; overflow-y: auto; font-size: 0.86rem; white-space: pre-wrap; }
    .msg-u { color: var(--accent); margin-bottom: 8px; }
    .msg-a { color: var(--text); margin-bottom: 14px; }
    pre.brief { background: #0c121d; border: 1px solid var(--border); border-radius: 10px;
                padding: 12px; font-size: 0.82rem; white-space: pre-wrap; margin: 0; }
  </style>
</head>
<body>
<header>
  <h1>🦉 ODIN 1.0 — RavenFlix Command Center</h1>
  <div class="badges" id="headerBadges">
    <span class="badge">Betöltés...</span>
  </div>
</header>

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
    <h2>💬 Odin Chat (teljes MCP + Muninn)</h2>
    <div id="chatLog"></div>
    <div class="row">
      <input id="chatInput" placeholder="Kérdezz bármit Odintól (pl. 'Mi foglalja a legtöbb helyet a filmeknél?')..." onkeydown="if(event.key==='Enter')sendChat()" />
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
    <h2>📜 Huginn Incidens-napló</h2>
    <div class="list" id="incList"></div>
  </section>
</main>

<script>
async function api(path, opts = {}) {
  const r = await fetch(path, { headers: {'Content-Type':'application/json'}, ...opts });
  return await r.json();
}
function esc(s){ return String(s ?? '').replace(/[&<>"']/g, m => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[m])); }

async function loadAll() {
  const [st, ov, mems, users, incs] = await Promise.all([
    api('/health'), api('/api/overview'), api('/api/memories'), api('/api/users'), api('/api/incidents')
  ]);

  document.getElementById('headerBadges').innerHTML = `
    <span class="badge ok">MCP Tools: ${st.mcp_tools}</span>
    <span class="badge ${st.llm_enabled?'ok':'warn'}">LLM: ${st.llm_enabled ? st.llm_model : 'OFF (csak reflexek)'}</span>
    <span class="badge ${st.telegram_enabled?'ok':'warn'}">Telegram: ${st.telegram_enabled ? 'ON' : 'Nincs token'}</span>
    <span class="badge">Brief: ${esc(st.brief_time)}</span>
  `;

  // Disks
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

  // Services
  const svcs = (ov.media && ov.media.services) || {};
  document.getElementById('servicesGrid').innerHTML = Object.entries(svcs).map(([k, v]) => {
    const ok = v.reachable;
    const ver = v.summary ? (v.summary.version || v.summary.friendly_name || '') : (v.error || '');
    return `<div class="pill"><span class="dot ${ok?'ok':'err'}"></span><b>${esc(k)}</b><div class="sub">${esc(String(ver).slice(0,32))}</div></div>`;
  }).join('') || '<div class="pill">Nincs bekötött szolgáltatás</div>';

  // Containers
  const conts = (ov.containers && ov.containers.containers) || [];
  document.getElementById('containersGrid').innerHTML = conts.map(c => {
    const ok = c.state === 'running' && !String(c.status||'').includes('unhealthy');
    return `<div class="pill"><span class="dot ${ok?'ok':'err'}"></span><b>${esc(c.name)}</b><div class="sub">${esc(c.status)}</div></div>`;
  }).join('') || '<div class="pill">Nincs megfigyelt konténer</div>';

  // Memories
  document.getElementById('memList').innerHTML = (mems.memories || []).map(m =>
    `<div class="item"><span><b>#${m.id}</b> ${esc(m.content)}</span><button class="danger" onclick="delMemory(${m.id})">✕</button></div>`
  ).join('') || '<div class="item"><span class="sub">Még nincs mentett szabály.</span></div>';

  // Users
  document.getElementById('userList').innerHTML = (users.users || []).map(u =>
    `<div class="item"><span><b>${esc(u.display_name||'-')}</b> (<code>${u.telegram_id}</code>) · ${esc(u.role)}</span><button class="danger" onclick="delUser(${u.telegram_id})">✕</button></div>`
  ).join('') || '<div class="item"><span class="sub">Még nincs Telegram user beállítva.</span></div>';

  // Incidents
  document.getElementById('incList').innerHTML = (incs.incidents || []).map(i =>
    `<div class="item"><div><b>[${esc(i.severity)}] ${esc(i.title)}</b><div class="sub">${esc(i.created_at)} · ${esc(i.action_taken||i.details)}</div></div></div>`
  ).join('') || '<div class="item"><span class="sub">Még nincs rögzített incidens — minden tiszta!</span></div>';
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
) -> FastAPI:
    """Create the FastAPI app serving Odin Command Center UI and JSON API."""
    app = FastAPI(title="Odin 1.0 Command Center", version=__version__)

    @app.get("/", response_class=HTMLResponse)
    async def index() -> str:
        return DASHBOARD_HTML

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
        }

    @app.get("/api/overview")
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

    @app.post("/api/chat")
    async def api_chat(req: ChatRequest) -> dict[str, str]:
        reply = await brain.chat(req.session_id, req.message)
        return {"reply": reply}

    @app.get("/api/memories")
    async def api_list_memories() -> dict[str, Any]:
        return {"memories": memory.list_memories()}

    @app.post("/api/memories")
    async def api_add_memory(req: MemoryCreateRequest) -> dict[str, Any]:
        if not req.content.strip():
            raise HTTPException(status_code=400, detail="Content is required.")
        return memory.add_memory(req.content, req.category)

    @app.delete("/api/memories/{memory_id}")
    async def api_del_memory(memory_id: int) -> dict[str, bool]:
        return {"deleted": memory.delete_memory(memory_id)}

    @app.get("/api/users")
    async def api_list_users() -> dict[str, Any]:
        return {"users": memory.list_users()}

    @app.post("/api/users")
    async def api_upsert_user(req: UserUpsertRequest) -> dict[str, Any]:
        try:
            return memory.upsert_user(
                req.telegram_id, req.role, req.display_name, req.auto_approve
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.delete("/api/users/{telegram_id}")
    async def api_del_user(telegram_id: int) -> dict[str, bool]:
        return {"deleted": memory.remove_user(telegram_id)}

    @app.get("/api/incidents")
    async def api_incidents(limit: int = 30) -> dict[str, Any]:
        return {"incidents": memory.list_incidents(limit=limit)}

    @app.post("/api/actions/brief")
    async def api_run_brief(send_telegram: bool = False) -> dict[str, Any]:
        brief = await huginn.build_evening_brief(record_disk=False)
        if send_telegram:
            await telegram_bot.notify_admins(brief)
        return {"brief": brief}

    @app.post("/api/actions/huginn")
    async def api_run_huginn() -> dict[str, Any]:
        return await huginn.run_health_sweep()

    @app.post("/api/actions/immich")
    async def api_run_immich() -> dict[str, Any]:
        return await huginn.run_immich_release_check()

    @app.post("/api/actions/refresh-mcp")
    async def api_refresh_mcp() -> dict[str, Any]:
        return await mcp_hub.refresh_tools()

    return app

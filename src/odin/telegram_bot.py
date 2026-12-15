"""Telegram Long-Polling Bot for Odin 1.2 with strict ADMIN / REQUESTER RBAC.

Includes interactive Seerr Request Wizard:
- Supports both title search AND direct IMDb links / tt-IDs
- Interactive TV season toggle picker (individual seasons or All)
- Quality profile selector backed by live Radarr/Sonarr profiles
- Routes 100% through Seerr so Radarr/Sonarr torrent rules are always honored
"""

from __future__ import annotations

import asyncio
import html
import logging
import re
import secrets
from typing import Any

import httpx

from odin.config import OdinSettings
from odin.huginn import HuginnSentinel
from odin.llm import OdinBrain
from odin.loki import LokiCleaner
from odin.mcp_hub import MCPHub
from odin.memory import MuninnMemory

logger = logging.getLogger("odin.telegram")

IMDB_ID_RE = re.compile(r"\b(tt\d{6,10})\b", re.IGNORECASE)


class OdinTelegramBot:
    """Async Telegram Bot API client with RBAC and multi-step Seerr wizard."""

    def __init__(
        self,
        settings: OdinSettings,
        mcp_hub: MCPHub,
        memory: MuninnMemory,
        brain: OdinBrain,
        huginn: HuginnSentinel | None = None,
        loki: LokiCleaner | None = None,
    ) -> None:
        self.settings = settings
        self.mcp = mcp_hub
        self.memory = memory
        self.brain = brain
        self.huginn = huginn
        self.loki = loki
        self._stop_event = asyncio.Event()
        self._client = httpx.AsyncClient(timeout=45.0)
        self._offset = 0
        # Active interactive request wizard sessions keyed by short token
        self._wizard: dict[str, dict[str, Any]] = {}

    def attach_huginn(self, huginn: HuginnSentinel) -> None:
        self.huginn = huginn

    async def aclose(self) -> None:
        self._stop_event.set()
        await self._client.aclose()

    @property
    def _base_url(self) -> str:
        return f"https://api.telegram.org/bot{self.settings.telegram_bot_token}"

    async def _api(self, method: str, payload: dict[str, Any]) -> dict[str, Any]:
        resp = await self._client.post(f"{self._base_url}/{method}", json=payload)
        data = resp.json()
        if not data.get("ok"):
            logger.warning("Telegram API %s error: %s", method, data.get("description"))
        return data

    async def send_message(
        self,
        chat_id: int,
        text: str,
        *,
        parse_mode: str = "HTML",
        reply_markup: dict[str, Any] | None = None,
    ) -> int | None:
        if not self.settings.telegram_enabled:
            return None
        chunks = [text[i : i + 3900] for i in range(0, len(text), 3900)] or [""]
        last_msg_id: int | None = None
        for idx, chunk in enumerate(chunks):
            payload: dict[str, Any] = {
                "chat_id": chat_id,
                "text": chunk,
                "disable_web_page_preview": True,
            }
            if parse_mode:
                payload["parse_mode"] = parse_mode
            if reply_markup and idx == len(chunks) - 1:
                payload["reply_markup"] = reply_markup
            res = await self._api("sendMessage", payload)
            if not res.get("ok") and parse_mode:
                payload.pop("parse_mode", None)
                res = await self._api("sendMessage", payload)
            if res.get("ok") and isinstance(res.get("result"), dict):
                last_msg_id = res["result"].get("message_id")
        return last_msg_id

    async def edit_message(
        self,
        chat_id: int,
        message_id: int,
        text: str,
        *,
        reply_markup: dict[str, Any] | None = None,
    ) -> None:
        payload: dict[str, Any] = {
            "chat_id": chat_id,
            "message_id": message_id,
            "text": text[:3900],
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        await self._api("editMessageText", payload)

    async def notify_admins(
        self, html_text: str, reply_markup: dict[str, Any] | None = None
    ) -> None:
        if not self.settings.telegram_enabled:
            return
        for admin_id in self.memory.get_admin_ids():
            try:
                await self.send_message(
                    admin_id, html_text, parse_mode="HTML", reply_markup=reply_markup
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning("Failed to notify admin %s: %s", admin_id, exc)

    async def run_forever(self) -> None:
        if not self.settings.telegram_enabled:
            logger.info("Telegram bot disabled (TELEGRAM_BOT_TOKEN not set).")
            return
        logger.info("Odin Telegram bot started (long-polling).")
        while not self._stop_event.is_set():
            try:
                res = await self._api(
                    "getUpdates",
                    {
                        "offset": self._offset,
                        "timeout": 25,
                        "allowed_updates": ["message", "callback_query"],
                    },
                )
                for upd in res.get("result") or []:
                    self._offset = max(self._offset, int(upd["update_id"]) + 1)
                    asyncio.create_task(self._handle_update(upd))
            except asyncio.CancelledError:
                break
            except Exception as exc:  # noqa: BLE001
                logger.warning("Telegram polling error: %s", exc)
                await asyncio.sleep(5)

    async def _handle_update(self, upd: dict[str, Any]) -> None:
        try:
            if "callback_query" in upd:
                await self._handle_callback(upd["callback_query"])
            elif "message" in upd:
                await self._handle_message(upd["message"])
        except Exception:  # noqa: BLE001
            logger.exception("Unhandled error while processing Telegram update")

    async def _handle_message(self, msg: dict[str, Any]) -> None:
        text = str(msg.get("text") or "").strip()
        if not text:
            return
        sender = msg.get("from") or {}
        uid = int(sender.get("id", 0))
        chat_id = int((msg.get("chat") or {}).get("id", uid))
        display_name = sender.get("first_name") or sender.get("username") or f"User {uid}"

        user_record = self.memory.get_user(uid)
        if user_record is None:
            await self.send_message(
                chat_id,
                f"Access Denied. Your Id is: <code>{uid}</code>",
            )
            return

        role = user_record["role"]

        # --------------------------------------------------------------
        # REQUESTER ROLE: Strictly limited to Seerr search & request!
        # --------------------------------------------------------------
        if role == "requester":
            if text.startswith("/start") or text.startswith("/help"):
                await self.send_message(
                    chat_id,
                    "🎬 <b>Szia! Én vagyok Ratatoskr (RavenFlix Kérő Bot).</b>\n\n"
                    "Dobj be egy <b>IMDb linket</b> (pl. <code>https://www.imdb.com/title/tt...</code>) "
                    "vagy írd be simán a film/sorozat címét!\n"
                    "Sorozatnál ki tudod választani az évadokat, utána pedig a minőséget is.",
                )
                return
            query = text[len("/request") :].strip() if text.lower().startswith("/request") else text
            if not query or query.startswith("/"):
                await self.send_message(
                    chat_id,
                    "Dobj be egy IMDb linket vagy film/sorozat címet (pl. <code>Fallout</code>)!",
                )
                return
            await self._start_request_flow(chat_id, uid, display_name, query)
            return

        # --------------------------------------------------------------
        # ADMIN ROLE: Full Odin Master Agent control
        # --------------------------------------------------------------
        cmd_lower = text.split()[0].lower()

        if cmd_lower in ("/start", "/help"):
            await self.send_message(
                chat_id,
                "🦉 <b>ODIN 1.3 — Admin Parancsok</b>\n\n"
                "• <code>/request &lt;cím vagy IMDb link&gt;</code> — Seerr kérés (évad + minőség választóval!)\n"
                "• <code>/loki</code> — Tárhely audit | <code>/loki &lt;cím&gt;</code> — Törlési terv | <code>/loki missing</code>\n"
                "• <code>/brief</code> vagy <code>/status</code> — Azonnali élő briefing\n"
                "• <code>/huginn</code> — Azonnali konténer health-check\n"
                "• <code>/immich</code> — Immich GitHub release-note ellenőrzés\n"
                "• <code>/remember &lt;szabály&gt;</code> — Mentés Muninn memóriába\n"
                "• <code>/memories</code> / <code>/forget &lt;id&gt;</code> — Memória kezelése\n"
                "• <code>/users</code> / <code>/grant &lt;id&gt; [név]</code> / <code>/revoke &lt;id&gt;</code>\n"
                "• <code>/clear</code> — Chat előzmény törlése\n\n"
                "💬 Bármilyen más üzenettel közvetlenül chatelhetsz Odin AI agyával!",
            )
            return

        if cmd_lower in ("/brief", "/status"):
            if self.huginn:
                await self.send_message(chat_id, await self.huginn.build_evening_brief(record_disk=False))
            return

        if cmd_lower == "/huginn":
            if self.huginn:
                res = await self.huginn.run_health_sweep()
                issues = res.get("issues") or []
                if not issues:
                    await self.send_message(
                        chat_id,
                        f"✅ Huginn ellenőrzés kész: mind a <b>{res.get('checked', 0)}</b> konténer zöld!",
                    )
                else:
                    await self.send_message(
                        chat_id,
                        f"⚠️ Huginn talált {len(issues)} gondot (javítva: {res.get('healed')}).",
                    )
            return

        if cmd_lower == "/immich":
            if self.huginn:
                res = await self.huginn.run_immich_release_check()
                await self.send_message(
                    chat_id,
                    f"📸 Immich ellenőrzés: jelenlegi <code>{res.get('current', '?')}</code> | "
                    f"legújabb GitHub: <code>{res.get('latest', '?')}</code>"
                    + (f" ({res.get('error')})" if res.get("error") else ""),
                )
            return

        if cmd_lower == "/loki":
            if not self.loki:
                return
            arg = text[len("/loki") :].strip()
            if not arg or arg.lower() == "audit":
                audit = await self.loki.storage_audit()
                d = audit.get("disks") or {}
                lines = ["😈 <b>LOKI — Tárhely Audit</b>"]
                if d.get("pool_total_gb"):
                    pct = (1.0 - d["pool_free_gb"] / d["pool_total_gb"]) * 100
                    lines.append(
                        f"💾 Pool: <b>{d['pool_free_gb']} GB</b> szabad / {d['pool_total_gb']} GB ({pct:.1f}%)"
                    )
                if audit.get("top_sonarr_series"):
                    lines.append("\n📺 <b>Legnagyobb Sonarr sorozatok:</b>")
                    for s in audit["top_sonarr_series"][:5]:
                        if s.get("size_on_disk_gb", 0) > 0:
                            lines.append(f"• {html.escape(s['title'])} — <b>{s['size_on_disk_gb']} GB</b>")
                if audit.get("top_movies"):
                    lines.append("\n🎬 <b>Legnagyobb filmek (Tautulli):</b>")
                    for m in audit["top_movies"][:5]:
                        lines.append(
                            f"• {html.escape(m['title'])} — <b>{m['file_size_gb']} GB</b> ({m['play_count']} play)"
                        )
                lines.append(
                    f"\n🧲 Broken <code>missingFiles</code> torrentek: <b>{audit.get('missing_files_torrents_count', 0)} db</b>"
                )
                lines.append("\nTörlési tervhez: <code>/loki The Vampire Diaries</code> vagy <code>/loki missing</code>")
                await self.send_message(chat_id, "\n".join(lines))
                return
            if arg.lower() == "missing":
                res = await self.loki.prepare_missing_torrents_plan(send_telegram_buttons=True)
                if not res.get("found"):
                    await self.send_message(chat_id, res.get("message", "Nincs találat."))
                return
            res = await self.loki.prepare_delete_plan(arg, send_telegram_buttons=True)
            if not res.get("found"):
                await self.send_message(chat_id, f"😈 {html.escape(res.get('message', 'Nincs találat.'))}")
            return

        if cmd_lower == "/request":
            query = text[len("/request") :].strip()
            if not query:
                await self.send_message(
                    chat_id, "Használat: <code>/request Dűne 2</code> vagy <code>/request https://www.imdb.com/title/tt...</code>"
                )
                return
            await self._start_request_flow(chat_id, uid, display_name, query)
            return

        # Direct IMDb link paste triggers the Seerr wizard automatically even for Admin!
        if IMDB_ID_RE.search(text) and ("imdb.com" in text.lower() or text.lower().startswith("tt")):
            await self._start_request_flow(chat_id, uid, display_name, text)
            return

        if cmd_lower == "/remember":
            content = text[len("/remember") :].strip()
            if not content:
                await self.send_message(chat_id, "Használat: <code>/remember Filmeknél mindig 4K profilt kérek</code>")
                return
            saved = self.memory.add_memory(content)
            await self.send_message(
                chat_id, f"🧠 Muninn elmentette (#{saved['id']}): {html.escape(saved['content'])}"
            )
            return

        if cmd_lower == "/memories":
            items = self.memory.list_memories()
            if not items:
                await self.send_message(chat_id, "🧠 Muninn memóriája jelenleg üres.")
                return
            lines = ["🧠 <b>Muninn mentett szabályai:</b>"]
            for m in items:
                lines.append(f"• <b>#{m['id']}</b> [{html.escape(m['category'])}]: {html.escape(m['content'])}")
            await self.send_message(chat_id, "\n".join(lines))
            return

        if cmd_lower == "/forget":
            parts = text.split()
            if len(parts) < 2 or not parts[1].isdigit():
                await self.send_message(chat_id, "Használat: <code>/forget 3</code>")
                return
            ok = self.memory.delete_memory(int(parts[1]))
            await self.send_message(chat_id, "🗑️ Törölve." if ok else "Nem találtam ilyen ID-jú emléket.")
            return

        if cmd_lower == "/users":
            users = self.memory.list_users()
            lines = ["👥 <b>Telegram felhasználók:</b>"]
            for u in users:
                mode = "auto-approve" if u["auto_approve"] else "jóváhagyásos"
                lines.append(
                    f"• <code>{u['telegram_id']}</code> — <b>{u['role']}</b> "
                    f"({html.escape(u['display_name'] or '-')}, {mode})"
                )
            await self.send_message(chat_id, "\n".join(lines))
            return

        if cmd_lower == "/grant":
            parts = text.split(maxsplit=2)
            if len(parts) < 2 or not parts[1].lstrip("-").isdigit():
                await self.send_message(chat_id, "Használat: <code>/grant 123456789 Öcsém</code>")
                return
            target_id = int(parts[1])
            target_name = parts[2].strip() if len(parts) >= 3 else "Requester"
            self.memory.upsert_user(
                target_id,
                role="requester",
                display_name=target_name,
                auto_approve=self.settings.requester_auto_approve,
            )
            await self.send_message(
                chat_id,
                f"✅ <b>{html.escape(target_name)}</b> (<code>{target_id}</code>) megkapta a "
                f"<b>REQUESTER</b> jogot (Seerr keresés/IMDb/évad/minőség kérés).",
            )
            return

        if cmd_lower == "/revoke":
            parts = text.split()
            if len(parts) < 2 or not parts[1].lstrip("-").isdigit():
                await self.send_message(chat_id, "Használat: <code>/revoke 123456789</code>")
                return
            target_id = int(parts[1])
            if target_id == uid:
                await self.send_message(chat_id, "Saját admin jogodat nem tudod törölni.")
                return
            ok = self.memory.remove_user(target_id)
            await self.send_message(
                chat_id, f"🔒 Jog visszavonva (<code>{target_id}</code>)." if ok else "Nem találtam ilyen felhasználót."
            )
            return

        if cmd_lower == "/clear":
            self.memory.clear_chat(f"tg:{uid}")
            await self.send_message(chat_id, "🧹 Beszélgetési előzmény törölve.")
            return

        # Natural language Admin chat via OdinBrain
        await self._api("sendChatAction", {"chat_id": chat_id, "action": "typing"})
        reply = await self.brain.chat(f"tg:{uid}", text)
        await self.send_message(chat_id, reply, parse_mode="")

    # ==========================================================================
    # MULTI-STEP SEERR REQUEST WIZARD (IMDb / Title -> Seasons -> Quality -> Seerr)
    # ==========================================================================

    def _new_wizard_token(self, state: dict[str, Any]) -> str:
        # Keep memory bounded
        if len(self._wizard) > 200:
            for k in list(self._wizard.keys())[:100]:
                self._wizard.pop(k, None)
        tok = secrets.token_hex(4)
        self._wizard[tok] = state
        return tok

    async def _resolve_imdb(self, imdb_id: str) -> dict[str, Any] | None:
        """Resolve an IMDb tt-ID into an exact Seerr movie or TV item."""
        # 1. Try Radarr (movies) — returns exact TMDB ID directly!
        try:
            movies = await self.mcp.call_tool("radarr_search_movie", {"term": f"imdb:{imdb_id}", "limit": 3})
            if isinstance(movies, list) and movies:
                m = movies[0]
                if m.get("tmdb_id"):
                    # Check Seerr library status
                    title = str(m.get("title") or "")
                    lib_status = "available" if m.get("already_in_library") else "not_in_library"
                    return {
                        "media_type": "movie",
                        "tmdb_id": int(m["tmdb_id"]),
                        "title": title,
                        "year": str(m.get("year") or ""),
                        "library_status": lib_status,
                    }
        except Exception:  # noqa: BLE001
            pass

        # 2. Try Sonarr (TV series) -> resolve exact TMDB ID via Seerr search
        try:
            shows = await self.mcp.call_tool("sonarr_search_series", {"term": f"imdb:{imdb_id}", "limit": 3})
            if isinstance(shows, list) and shows:
                s = shows[0]
                title = str(s.get("title") or "")
                year = str(s.get("year") or "")
                if title:
                    seerr_hits = await self.mcp.call_tool("seerr_search", {"query": title, "limit": 8})
                    tv_hits = [h for h in (seerr_hits or []) if h.get("media_type") == "tv"]
                    chosen = None
                    for h in tv_hits:
                        if year and str(h.get("release_date") or "").startswith(year):
                            chosen = h
                            break
                    chosen = chosen or (tv_hits[0] if tv_hits else None)
                    if chosen and chosen.get("tmdb_id"):
                        return {
                            "media_type": "tv",
                            "tmdb_id": int(chosen["tmdb_id"]),
                            "title": str(chosen.get("title") or title),
                            "year": str(chosen.get("release_date") or year)[:4],
                            "library_status": str(chosen.get("library_status") or "not_in_library"),
                        }
        except Exception:  # noqa: BLE001
            pass

        return None

    async def _start_request_flow(
        self, chat_id: int, uid: int, display_name: str, query: str
    ) -> None:
        # Check if user pasted an IMDb link or tt-ID!
        imdb_match = IMDB_ID_RE.search(query)
        if imdb_match:
            imdb_id = imdb_match.group(1).lower()
            await self.send_message(chat_id, f"🔎 IMDb azonosító felismerve (<code>{imdb_id}</code>), keresem...")
            resolved = await self._resolve_imdb(imdb_id)
            if not resolved:
                await self.send_message(
                    chat_id,
                    f"❌ Nem találtam meg az <code>{imdb_id}</code> IMDb címet. Próbáld meg a film/sorozat nevével!",
                )
                return
            state = {
                "uid": uid,
                "requester_name": display_name,
                **resolved,
                "selected_seasons": [],
                "all_seasons": [],
            }
            tok = self._new_wizard_token(state)
            if resolved["media_type"] == "tv":
                await self._show_season_picker(chat_id, None, tok)
            else:
                if resolved["library_status"] == "available":
                    await self.send_message(
                        chat_id,
                        f"✅ <b>{html.escape(resolved['title'])} ({resolved['year']})</b> már fent van a RavenFlix-en!",
                    )
                    return
                await self._show_quality_picker(chat_id, None, tok)
            return

        # Standard title search via Seerr
        try:
            results = await self.mcp.call_tool("seerr_search", {"query": query, "limit": 5})
        except Exception as exc:  # noqa: BLE001
            await self.send_message(chat_id, f"❌ Nem sikerült a Seerr keresés: {html.escape(str(exc))}")
            return

        if not results or not isinstance(results, list):
            await self.send_message(chat_id, f"🔍 Nem találtam találatot erre: <i>{html.escape(query)}</i>")
            return

        buttons = []
        for item in results[:5]:
            mtype = str(item.get("media_type") or "")
            if mtype not in ("movie", "tv"):
                continue
            tmdb_id = int(item.get("tmdb_id") or 0)
            title = str(item.get("title") or "Ismeretlen")
            year = str(item.get("release_date") or "")[:4]
            lib_status = str(item.get("library_status") or "not_in_library")
            icon = "🎬" if mtype == "movie" else "📺"
            suffix = " ✅ (fent)" if lib_status == "available" and mtype == "movie" else ""
            tok = self._new_wizard_token(
                {
                    "uid": uid,
                    "requester_name": display_name,
                    "media_type": mtype,
                    "tmdb_id": tmdb_id,
                    "title": title,
                    "year": year,
                    "library_status": lib_status,
                    "selected_seasons": [],
                    "all_seasons": [],
                }
            )
            label = f"{icon} {title} ({year}){suffix}"[:60]
            buttons.append([{"text": label, "callback_data": f"wp:{tok}"}])

        if not buttons:
            await self.send_message(chat_id, "Nem találtam kérhető filmet vagy sorozatot.")
            return

        await self.send_message(
            chat_id,
            f"🔍 Találatok erre: <b>{html.escape(query)}</b>\nVálaszd ki, melyiket szeretnéd:",
            reply_markup={"inline_keyboard": buttons},
        )

    async def _show_season_picker(
        self, chat_id: int, message_id: int | None, tok: str
    ) -> None:
        state = self._wizard.get(tok)
        if not state:
            return
        if not state["all_seasons"]:
            try:
                details = await self.mcp.call_tool("seerr_tv_details", {"tmdb_id": state["tmdb_id"]})
                state["all_seasons"] = details.get("seasons") or []
                if details.get("title"):
                    state["title"] = details["title"]
            except Exception as exc:  # noqa: BLE001
                await self.send_message(chat_id, f"❌ Nem tudtam lekérni az évadokat: {html.escape(str(exc))}")
                return

        seasons = state["all_seasons"]
        if not seasons:
            state["selected_seasons"] = "all"
            await self._show_quality_picker(chat_id, message_id, tok)
            return

        selected: set[int] = set(state["selected_seasons"]) if isinstance(state["selected_seasons"], list) else set()
        rows: list[list[dict[str, str]]] = []
        row: list[dict[str, str]] = []
        for s in seasons[:24]:
            snum = int(s["season_number"])
            eps = int(s.get("episode_count") or 0)
            st = str(s.get("library_status") or "")
            if st == "available":
                btn_text = f"✅ {snum}. évad (fent)"
            elif snum in selected:
                btn_text = f"☑️ {snum}. évad ({eps}r)"
            else:
                btn_text = f"☐ {snum}. évad ({eps}r)"
            row.append({"text": btn_text, "callback_data": f"ws:{tok}:{snum}"})
            if len(row) == 2:
                rows.append(row)
                row = []
        if row:
            rows.append(row)

        rows.append([{"text": "🌟 Összes hiányzó évad", "callback_data": f"wsa:{tok}"}])
        if selected:
            sel_str = ", ".join(str(x) for x in sorted(selected))
            rows.append([{"text": f"➡️ Tovább (Minőség) [{sel_str}]", "callback_data": f"wq:{tok}"}])

        text = (
            f"📺 <b>{html.escape(state['title'])} ({state['year']})</b>\n"
            "Bökj rá, melyik évadokat kéred, majd nyomj a <b>Tovább</b> gombra:"
        )
        if message_id:
            await self.edit_message(chat_id, message_id, text, reply_markup={"inline_keyboard": rows})
        else:
            await self.send_message(chat_id, text, reply_markup={"inline_keyboard": rows})

    async def _show_quality_picker(
        self, chat_id: int, message_id: int | None, tok: str
    ) -> None:
        state = self._wizard.get(tok)
        if not state:
            return
        mtype = state["media_type"]

        # Load real Radarr / Sonarr quality profiles + Seerr Arr server info
        profiles: list[dict[str, Any]] = []
        try:
            tool = "radarr_get_profiles_and_roots" if mtype == "movie" else "sonarr_get_profiles_and_roots"
            res = await self.mcp.call_tool(tool, {})
            profiles = res.get("quality_profiles") or []
        except Exception:  # noqa: BLE001
            profiles = []

        try:
            servers = await self.mcp.call_tool("seerr_arr_servers", {"media_type": mtype})
            state["seerr_servers"] = servers if isinstance(servers, list) else []
        except Exception:  # noqa: BLE001
            state["seerr_servers"] = []

        state["profiles"] = {int(p["id"]): str(p["name"]) for p in profiles if "id" in p}

        rows: list[list[dict[str, str]]] = []
        if profiles:
            row: list[dict[str, str]] = []
            for p in profiles:
                pid = int(p["id"])
                pname = str(p["name"])
                icon = "✨" if "ultra" in pname.lower() or "4k" in pname.lower() else "🎬"
                row.append({"text": f"{icon} {pname}", "callback_data": f"wgo:{tok}:{pid}"})
                if len(row) == 2:
                    rows.append(row)
                    row = []
            if row:
                rows.append(row)
        else:
            # Fallback if profiles could not be fetched
            rows.append([
                {"text": "🎬 HD (1080p)", "callback_data": f"wgo:{tok}:0"},
                {"text": "✨ 4K", "callback_data": f"wgo:{tok}:4k"},
            ])

        sel_info = ""
        if mtype == "tv":
            sel = state.get("selected_seasons")
            if sel == "all":
                sel_info = "\nÉvadok: <b>Összes hiányzó</b>"
            elif isinstance(sel, list) and sel:
                sel_info = f"\nÉvadok: <b>{', '.join(str(x) for x in sorted(sel))}. évad</b>"

        text = (
            f"🎞️ <b>{html.escape(state['title'])} ({state['year']})</b>{sel_info}\n\n"
            "Válassz minőségi profilt (Seerr → Radarr/Sonarr):"
        )
        if message_id:
            await self.edit_message(chat_id, message_id, text, reply_markup={"inline_keyboard": rows})
        else:
            await self.send_message(chat_id, text, reply_markup={"inline_keyboard": rows})

    async def _handle_callback(self, cb: dict[str, Any]) -> None:
        cb_id = cb["id"]
        data = str(cb.get("data") or "")
        sender = cb.get("from") or {}
        uid = int(sender.get("id", 0))
        msg_obj = cb.get("message") or {}
        chat_id = int((msg_obj.get("chat") or {}).get("id", uid))
        msg_id = msg_obj.get("message_id")
        user_record = self.memory.get_user(uid)

        await self._api("answerCallbackQuery", {"callback_query_id": cb_id})
        if user_record is None:
            return

        # Step 1: Picked a title from search results (`wp:<tok>`)
        if data.startswith("wp:"):
            tok = data.split(":", 1)[1]
            state = self._wizard.get(tok)
            if not state:
                await self.send_message(chat_id, "⏳ Ez a keresés lejárt, kérlek keress rá újra!")
                return
            if state["media_type"] == "movie" and state["library_status"] == "available":
                await self.edit_message(
                    chat_id, msg_id,
                    f"✅ <b>{html.escape(state['title'])} ({state['year']})</b> már fent van a RavenFlix-en!",
                )
                return
            if state["media_type"] == "tv":
                await self._show_season_picker(chat_id, msg_id, tok)
            else:
                await self._show_quality_picker(chat_id, msg_id, tok)
            return

        # Step 2a: Toggle a TV season (`ws:<tok>:<season_num>`)
        if data.startswith("ws:"):
            _, tok, raw_s = data.split(":", 2)
            state = self._wizard.get(tok)
            if not state or not raw_s.isdigit():
                return
            snum = int(raw_s)
            sel = set(state["selected_seasons"]) if isinstance(state["selected_seasons"], list) else set()
            if snum in sel:
                sel.remove(snum)
            else:
                sel.add(snum)
            state["selected_seasons"] = sorted(sel)
            await self._show_season_picker(chat_id, msg_id, tok)
            return

        # Step 2b: Select ALL missing seasons (`wsa:<tok>`)
        if data.startswith("wsa:"):
            tok = data.split(":", 1)[1]
            state = self._wizard.get(tok)
            if not state:
                return
            missing = [
                int(s["season_number"])
                for s in state.get("all_seasons") or []
                if s.get("library_status") != "available"
            ]
            state["selected_seasons"] = missing if missing else "all"
            await self._show_quality_picker(chat_id, msg_id, tok)
            return

        # Step 2c: Proceed from seasons to quality (`wq:<tok>`)
        if data.startswith("wq:"):
            tok = data.split(":", 1)[1]
            if tok in self._wizard:
                await self._show_quality_picker(chat_id, msg_id, tok)
            return

        # Step 3: Picked quality -> Submit to Seerr (`wgo:<tok>:<profile_id>`)
        if data.startswith("wgo:"):
            _, tok, raw_pid = data.split(":", 2)
            state = self._wizard.pop(tok, None)
            if not state:
                await self.send_message(chat_id, "⏳ Ez a kérés már lejárt vagy el lett küldve.")
                return

            profile_id: int | None = int(raw_pid) if raw_pid.isdigit() and int(raw_pid) > 0 else None
            profile_name = (state.get("profiles") or {}).get(profile_id, "Alapértelmezett")
            is_4k_requested = raw_pid == "4k" or "ultra" in profile_name.lower() or "4k" in profile_name.lower()

            # Match Seerr's configured Radarr/Sonarr server_id & root_folder cleanly
            servers = state.get("seerr_servers") or []
            chosen_srv = None
            if is_4k_requested:
                chosen_srv = next((s for s in servers if s.get("is_4k")), None)
            if chosen_srv is None:
                chosen_srv = next((s for s in servers if s.get("is_default")), None) or (servers[0] if servers else None)

            server_id = chosen_srv.get("server_id") if chosen_srv else None
            root_folder = chosen_srv.get("active_directory") if chosen_srv else None
            # Only pass is_4k=True to Seerr if a dedicated 4K Arr server exists in Seerr;
            # otherwise pass profile_id on the default server!
            seerr_is_4k = bool(chosen_srv.get("is_4k")) if chosen_srv else False

            seasons_arg = state.get("selected_seasons") if state["media_type"] == "tv" else None
            auto = bool(user_record["auto_approve"]) or user_record["role"] == "admin"

            if auto:
                await self._submit_to_seerr(
                    chat_id=chat_id,
                    message_id=msg_id,
                    requester_name=user_record.get("display_name") or state["requester_name"],
                    media_type=state["media_type"],
                    tmdb_id=state["tmdb_id"],
                    title=state["title"],
                    year=state["year"],
                    seasons=seasons_arg,
                    profile_id=profile_id,
                    profile_name=profile_name,
                    server_id=server_id,
                    root_folder=root_folder,
                    is_4k=seerr_is_4k,
                    notify_admin=(user_record["role"] != "admin"),
                )
            else:
                req_id = self.memory.create_pending_request(
                    requester_telegram_id=uid,
                    requester_name=user_record.get("display_name") or state["requester_name"],
                    media_type=state["media_type"],
                    tmdb_id=state["tmdb_id"],
                    title=state["title"],
                    year=state["year"],
                )
                # Store extra params in KV for approval callback
                self.memory.set_kv(
                    f"pending_meta:{req_id}",
                    {
                        "seasons": seasons_arg,
                        "profile_id": profile_id,
                        "profile_name": profile_name,
                        "server_id": server_id,
                        "root_folder": root_folder,
                        "is_4k": seerr_is_4k,
                    },
                )
                await self.edit_message(
                    chat_id, msg_id,
                    f"⏳ <b>{html.escape(state['title'])} ({state['year']})</b> [{html.escape(profile_name)}] elküldve jóváhagyásra!",
                )
                await self._send_admin_approval_prompt(req_id, state, user_record, profile_name)
            return

        # Loki delete plan confirmation callbacks (`loki_go:<id>` / `loki_no:<id>`)
        if (data.startswith("loki_go:") or data.startswith("loki_no:")) and user_record["role"] == "admin":
            action, plan_id = data.split(":", 1)
            if not self.loki:
                return
            if action == "loki_no":
                self.loki.cancel_plan(plan_id)
                await self.edit_message(chat_id, msg_id, f"🛡️ <b>Loki terv #{plan_id} visszavonva.</b> Semmi nem lett törölve.")
                return
            await self.edit_message(chat_id, msg_id, f"🔥 <b>Loki dolgozik (#{plan_id})...</b> Törlés és Plex scan folyamatban...")
            res = await self.loki.execute_plan(plan_id, approved_by=f"telegram:{uid}")
            lines = [f"😈 <b>Loki végzett (#{plan_id})!</b>"]
            for d_item in res.get("deleted") or []:
                lines.append(f"✅ {html.escape(d_item)}")
            for err in res.get("errors") or []:
                lines.append(f"❌ {html.escape(err)}")
            if res.get("actual_freed_gb") is not None:
                lines.append(
                    f"\n💾 <b>Ténylegesen felszabadult hely: +{res['actual_freed_gb']} GB</b> "
                    f"(most szabad: {res.get('after_free_gb')} GB)"
                )
            await self.edit_message(chat_id, msg_id, "\n".join(lines))
            return

        # Admin approval callbacks (`approve:<req_id>` / `decline:<req_id>`)
        if (data.startswith("approve:") or data.startswith("decline:")) and user_record["role"] == "admin":
            action, raw_id = data.split(":", 1)
            if not raw_id.isdigit():
                return
            req = self.memory.get_pending_request(int(raw_id))
            if not req or req["status"] != "pending":
                await self.send_message(chat_id, "Ez a kérés már fel lett dolgozva.")
                return
            if action == "approve":
                self.memory.set_pending_request_status(req["id"], "approved")
                meta = self.memory.get_kv(f"pending_meta:{req['id']}") or {}
                await self._submit_to_seerr(
                    chat_id=chat_id,
                    message_id=None,
                    requester_name=req["requester_name"],
                    media_type=req["media_type"],
                    tmdb_id=req["tmdb_id"],
                    title=req["title"],
                    year=req["year"],
                    seasons=meta.get("seasons"),
                    profile_id=meta.get("profile_id"),
                    profile_name=meta.get("profile_name", "Alapértelmezett"),
                    server_id=meta.get("server_id"),
                    root_folder=meta.get("root_folder"),
                    is_4k=bool(meta.get("is_4k", False)),
                    notify_admin=False,
                )
                await self.send_message(
                    req["requester_telegram_id"],
                    f"✅ Az admin jóváhagyta: <b>{html.escape(req['title'])} ({req['year']})</b> → beküldve Seerr-be!",
                )
            else:
                self.memory.set_pending_request_status(req["id"], "declined")
                await self.send_message(chat_id, f"❌ Elutasítva: {html.escape(req['title'])}.")
                await self.send_message(
                    req["requester_telegram_id"],
                    f"❌ A kérésedet elutasította az admin: <b>{html.escape(req['title'])}</b>.",
                )

    async def _submit_to_seerr(
        self,
        *,
        chat_id: int,
        message_id: int | None,
        requester_name: str,
        media_type: str,
        tmdb_id: int,
        title: str,
        year: str,
        seasons: list[int] | str | None,
        profile_id: int | None,
        profile_name: str,
        server_id: int | None,
        root_folder: str | None,
        is_4k: bool,
        notify_admin: bool,
    ) -> None:
        args: dict[str, Any] = {
            "media_type": media_type,
            "media_id": tmdb_id,
            "is_4k": is_4k,
        }
        if media_type == "tv" and seasons is not None:
            args["seasons"] = seasons
        if profile_id is not None:
            args["profile_id"] = profile_id
        if server_id is not None:
            args["server_id"] = server_id
        if root_folder:
            args["root_folder"] = root_folder

        try:
            await self.mcp.call_tool("seerr_create_request", args)
            season_txt = ""
            if media_type == "tv":
                if isinstance(seasons, list):
                    season_txt = f" | Évadok: {', '.join(str(s) for s in seasons)}"
                else:
                    season_txt = " | Összes évad"
            ok_msg = (
                f"✅ <b>{html.escape(title)} ({year})</b> beküldve a Seerr-be!\n"
                f"Minőség: <b>{html.escape(profile_name)}</b>{season_txt}"
            )
            if message_id:
                await self.edit_message(chat_id, message_id, ok_msg)
            else:
                await self.send_message(chat_id, ok_msg)
            if notify_admin:
                await self.notify_admins(
                    f"📩 <b>Új Seerr kérés ({html.escape(requester_name)}):</b> "
                    f"{html.escape(title)} ({year}) | <b>{html.escape(profile_name)}</b>{season_txt}"
                )
        except Exception as exc:  # noqa: BLE001
            err_msg = f"❌ Nem sikerült beküldeni a Seerr-be: {html.escape(str(exc))}"
            if message_id:
                await self.edit_message(chat_id, message_id, err_msg)
            else:
                await self.send_message(chat_id, err_msg)

    async def _send_admin_approval_prompt(
        self, req_id: int, state: dict[str, Any], user_record: dict[str, Any], profile_name: str
    ) -> None:
        who = html.escape(user_record.get("display_name") or str(user_record["telegram_id"]))
        markup = {
            "inline_keyboard": [
                [
                    {"text": "✅ Jóváhagy", "callback_data": f"approve:{req_id}"},
                    {"text": "❌ Elutasít", "callback_data": f"decline:{req_id}"},
                ]
            ]
        }
        for admin_id in self.memory.get_admin_ids():
            await self.send_message(
                admin_id,
                f"📩 <b>Jóváhagyásra váró kérés (#{req_id})</b>\n"
                f"Kérő: <b>{who}</b>\n"
                f"Cím: <b>{html.escape(state['title'])} ({state['year']})</b> [{state['media_type']}]\n"
                f"Minőség: <b>{html.escape(profile_name)}</b>",
                reply_markup=markup,
            )

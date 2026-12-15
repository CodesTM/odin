"""Telegram Long-Polling Bot for Odin 1.0 with strict ADMIN / REQUESTER RBAC.

Zero incoming ports required (outbound HTTPS polling to api.telegram.org only).
"""

from __future__ import annotations

import asyncio
import html
import logging
from typing import Any

import httpx

from odin.config import OdinSettings
from odin.huginn import HuginnSentinel
from odin.llm import OdinBrain
from odin.mcp_hub import MCPHub
from odin.memory import MuninnMemory

logger = logging.getLogger("odin.telegram")


class OdinTelegramBot:
    """Async Telegram Bot API client with RBAC and inline Seerr request workflow."""

    def __init__(
        self,
        settings: OdinSettings,
        mcp_hub: MCPHub,
        memory: MuninnMemory,
        brain: OdinBrain,
        huginn: HuginnSentinel | None = None,
    ) -> None:
        self.settings = settings
        self.mcp = mcp_hub
        self.memory = memory
        self.brain = brain
        self.huginn = huginn
        self._stop_event = asyncio.Event()
        self._client = httpx.AsyncClient(timeout=45.0)
        self._offset = 0
        # Short-lived in-memory cache of search results for inline button selection
        self._search_cache: dict[str, dict[str, Any]] = {}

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
    ) -> None:
        if not self.settings.telegram_enabled:
            return
        # Telegram 4096-char message limit
        chunks = [text[i : i + 3900] for i in range(0, len(text), 3900)] or [""]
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
                # Fallback to plain text if HTML entity formatting fails
                payload.pop("parse_mode", None)
                await self._api("sendMessage", payload)

    async def notify_admins(self, html_text: str) -> None:
        if not self.settings.telegram_enabled:
            return
        for admin_id in self.memory.get_admin_ids():
            try:
                await self.send_message(admin_id, html_text, parse_mode="HTML")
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
        display_name = (
            sender.get("first_name")
            or sender.get("username")
            or f"User {uid}"
        )

        user_record = self.memory.get_user(uid)
        if user_record is None:
            await self.send_message(
                chat_id,
                "🔒 <b>Nincs hozzáférésed Odinhoz.</b>\n"
                f"Ha film/sorozat kérési jogot szeretnél, küldd el ezt az ID-t az adminnak:\n"
                f"<code>{uid}</code>",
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
                    "🎬 <b>Szia! Én vagyok Odin (RavenFlix Kérő Bot).</b>\n\n"
                    "Írd be egyszerűen a film vagy sorozat címét (vagy használd a <code>/request cím</code> parancsot), "
                    "és kiválaszthatod, mit küldjek be a szerverre!",
                )
                return
            query = text[len("/request") :].strip() if text.lower().startswith("/request") else text
            if not query or query.startswith("/"):
                await self.send_message(
                    chat_id,
                    "Írd be egy film vagy sorozat címét (pl. <code>Dűne 2</code> vagy <code>/request Fallout</code>)!",
                )
                return
            await self._start_seerr_search(chat_id, uid, display_name, query)
            return

        # --------------------------------------------------------------
        # ADMIN ROLE: Full Odin Master Agent control
        # --------------------------------------------------------------
        cmd_lower = text.split()[0].lower()

        if cmd_lower in ("/start", "/help"):
            await self.send_message(
                chat_id,
                "🦉 <b>ODIN 1.0 — Admin Parancsok</b>\n\n"
                "• <code>/brief</code> vagy <code>/status</code> — Azonnali élő briefing\n"
                "• <code>/huginn</code> — Azonnali konténer health-check\n"
                "• <code>/immich</code> — Immich GitHub release-note ellenőrzés\n"
                "• <code>/request &lt;cím&gt;</code> — Gyors Seerr keresés & kérés\n"
                "• <code>/remember &lt;szabály&gt;</code> — Mentés Muninn memóriába\n"
                "• <code>/memories</code> / <code>/forget &lt;id&gt;</code> — Memória kezelése\n"
                "• <code>/users</code> — Telegram felhasználók\n"
                "• <code>/grant &lt;id&gt; [név]</code> — Requester jog adása (pl. öcsédnek)\n"
                "• <code>/revoke &lt;id&gt;</code> — Jog visszavonása\n"
                "• <code>/clear</code> — Chat előzmény törlése\n\n"
                "💬 Bármilyen sima üzenettel pedig közvetlenül chatelhetsz Odin AI agyával (teljes MCP hozzáféréssel)!",
            )
            return

        if cmd_lower in ("/brief", "/status"):
            if self.huginn:
                brief = await self.huginn.build_evening_brief(record_disk=False)
                await self.send_message(chat_id, brief)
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

        if cmd_lower == "/request":
            query = text[len("/request") :].strip()
            if not query:
                await self.send_message(chat_id, "Használat: <code>/request Dűne 2</code>")
                return
            await self._start_seerr_search(chat_id, uid, display_name, query)
            return

        if cmd_lower == "/remember":
            content = text[len("/remember") :].strip()
            if not content:
                await self.send_message(
                    chat_id, "Használat: <code>/remember Filmeknél mindig 4K profilt kérek</code>"
                )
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
            await self.send_message(
                chat_id, "🗑️ Törölve." if ok else "Nem találtam ilyen ID-jú emléket."
            )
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
                f"<b>REQUESTER</b> jogot (csak Seerr keresés/kérés).",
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
                chat_id,
                f"🔒 Jog visszavonva (<code>{target_id}</code>)." if ok else "Nem találtam ilyen felhasználót.",
            )
            return

        if cmd_lower == "/clear":
            self.memory.clear_chat(f"tg:{uid}")
            await self.send_message(chat_id, "🧹 Beszélgetési előzmény törölve.")
            return

        # Natural language Admin chat via OdinBrain (with full MCP tool calling!)
        await self._api("sendChatAction", {"chat_id": chat_id, "action": "typing"})
        reply = await self.brain.chat(f"tg:{uid}", text)
        await self.send_message(chat_id, reply, parse_mode="")

    async def _start_seerr_search(
        self, chat_id: int, uid: int, display_name: str, query: str
    ) -> None:
        try:
            results = await self.mcp.call_tool("seerr_search", {"query": query, "limit": 5})
        except Exception as exc:  # noqa: BLE001
            await self.send_message(chat_id, f"❌ Nem sikerült a Seerr keresés: {html.escape(str(exc))}")
            return

        if not results or not isinstance(results, list):
            await self.send_message(chat_id, f"🔍 Nem találtam találatot erre: <i>{html.escape(query)}</i>")
            return

        buttons = []
        for idx, item in enumerate(results[:5]):
            mtype = str(item.get("media_type") or "")
            if mtype not in ("movie", "tv"):
                continue
            tmdb_id = int(item.get("tmdb_id") or 0)
            title = str(item.get("title") or "Ismeretlen")
            year = str(item.get("release_date") or "")[:4]
            lib_status = str(item.get("library_status") or "not_in_library")
            icon = "🎬" if mtype == "movie" else "📺"
            suffix = " ✅ (fent van)" if lib_status == "available" else ""
            cache_key = f"s:{uid}:{mtype}:{tmdb_id}"
            self._search_cache[cache_key] = {
                "media_type": mtype,
                "tmdb_id": tmdb_id,
                "title": title,
                "year": year,
                "library_status": lib_status,
                "requester_name": display_name,
            }
            label = f"{icon} {title} ({year}){suffix}"[:60]
            buttons.append([{"text": label, "callback_data": cache_key}])

        if not buttons:
            await self.send_message(chat_id, "Nem találtam kérhető filmet vagy sorozatot.")
            return

        await self.send_message(
            chat_id,
            f"🔍 Találatok erre: <b>{html.escape(query)}</b>\nVálaszd ki, melyiket kérjem be a RavenFlix-re:",
            reply_markup={"inline_keyboard": buttons},
        )

    async def _handle_callback(self, cb: dict[str, Any]) -> None:
        cb_id = cb["id"]
        data = str(cb.get("data") or "")
        sender = cb.get("from") or {}
        uid = int(sender.get("id", 0))
        chat_id = int(((cb.get("message") or {}).get("chat") or {}).get("id", uid))
        user_record = self.memory.get_user(uid)

        await self._api("answerCallbackQuery", {"callback_query_id": cb_id})
        if user_record is None:
            return

        # 1. Media selection callback (`s:<uid>:<type>:<tmdb_id>`)
        if data.startswith("s:"):
            item = self._search_cache.get(data)
            if not item:
                await self.send_message(chat_id, "⏳ Ez a keresés lejárt, kérlek keress rá újra!")
                return

            if item["library_status"] == "available":
                await self.send_message(
                    chat_id,
                    f"✅ <b>{html.escape(item['title'])} ({item['year']})</b> már fent van a RavenFlix-en!",
                )
                return

            auto = bool(user_record["auto_approve"]) or user_record["role"] == "admin"
            if auto:
                await self._submit_to_seerr(
                    chat_id=chat_id,
                    requester_id=uid,
                    requester_name=user_record.get("display_name") or item["requester_name"],
                    media_type=item["media_type"],
                    tmdb_id=item["tmdb_id"],
                    title=item["title"],
                    year=item["year"],
                    notify_admin=(user_record["role"] != "admin"),
                )
            else:
                req_id = self.memory.create_pending_request(
                    requester_telegram_id=uid,
                    requester_name=user_record.get("display_name") or item["requester_name"],
                    media_type=item["media_type"],
                    tmdb_id=item["tmdb_id"],
                    title=item["title"],
                    year=item["year"],
                )
                await self.send_message(
                    chat_id,
                    f"⏳ <b>{html.escape(item['title'])} ({item['year']})</b> elküldve jóváhagyásra az adminnak!",
                )
                await self._send_admin_approval_prompt(req_id, item, user_record)
            return

        # 2. Admin approval callbacks (`approve:<req_id>` / `decline:<req_id>`)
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
                await self._submit_to_seerr(
                    chat_id=chat_id,
                    requester_id=req["requester_telegram_id"],
                    requester_name=req["requester_name"],
                    media_type=req["media_type"],
                    tmdb_id=req["tmdb_id"],
                    title=req["title"],
                    year=req["year"],
                    notify_admin=False,
                )
                await self.send_message(
                    req["requester_telegram_id"],
                    f"✅ Az admin jóváhagyta: <b>{html.escape(req['title'])} ({req['year']})</b> → letöltés elindítva!",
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
        requester_id: int,
        requester_name: str,
        media_type: str,
        tmdb_id: int,
        title: str,
        year: str,
        notify_admin: bool,
    ) -> None:
        try:
            await self.mcp.call_tool(
                "seerr_create_request",
                {"media_type": media_type, "media_id": tmdb_id, "is_4k": False},
            )
            await self.send_message(
                chat_id,
                f"✅ <b>{html.escape(title)} ({year})</b> sikeresen beküldve a RavenFlix-re!",
            )
            if notify_admin:
                await self.notify_admins(
                    f"📩 <b>Új kérés ({html.escape(requester_name)}):</b> "
                    f"{html.escape(title)} ({year}) [{media_type}] → automatikusan beküldve Seerr-be."
                )
        except Exception as exc:  # noqa: BLE001
            await self.send_message(
                chat_id,
                f"❌ Nem sikerült beküldeni a Seerr-be: {html.escape(str(exc))}",
            )

    async def _send_admin_approval_prompt(
        self, req_id: int, item: dict[str, Any], user_record: dict[str, Any]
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
                f"Cím: <b>{html.escape(item['title'])} ({item['year']})</b> [{item['media_type']}]",
                reply_markup=markup,
            )

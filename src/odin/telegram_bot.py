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
from odin.loki import LokiCleaner, _extract_disk_stats
from odin.mcp_hub import MCPHub
from odin.memory import MuninnMemory

logger = logging.getLogger("odin.telegram")

IMDB_ID_RE = re.compile(r"\b(tt\d{6,10})\b", re.IGNORECASE)

QUALITY_HINT_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("4k", re.compile(r"\b(?:4k|2160p?|uhd|ultra\s*hd)\b", re.IGNORECASE)),
    ("1080p", re.compile(r"\b(?:1080p?|full\s*hd|fhd)\b", re.IGNORECASE)),
    ("720p", re.compile(r"\b(?:720p?)\b", re.IGNORECASE)),
    ("sd", re.compile(r"\b(?:480p?|sd)\b", re.IGNORECASE)),
]

NOISE_PHRASE_RE = re.compile(
    r"(?i)(?:"
    r"\b(?:ultra\s*hd|full\s*hd|blu-?ray|web-?dl|webrip|hdr10\+?|dovi|dolby\s*vision)\b|"
    r"\b(?:4k|2160p?|1080p?|720p?|480p?|uhd|fhd|hd|sd|remux|hevc|x265|x264|h\.?265|h\.?264|av1)\b|"
    r"\b(?:hun|hungarian|szinkronos|szinkron|magyarul|magyar|feliratos|felirat|sub|dub)\b|"
    r"\b(?:töltsd\s+le|toldsd\s+le|szerezd\s+be|kérem|kerem|kérném|kernem|filmet|sorozatot|please|download)\b|"
    r"\b(?:s\d{1,2}(?:\s*-\s*s?\d{1,2})?|\d{1,2}\s*(?:-\s*\d{1,2})?\.?\s*(?:évad|evad|season)s?)\b"
    r")"
)


def _clean_request_query(raw: str) -> tuple[str, str | None]:
    """Strip quality/codec/language/filler tokens from a media search query and extract quality hint."""
    text = raw.strip()
    quality_hint: str | None = None
    for hint, pat in QUALITY_HINT_PATTERNS:
        if pat.search(text):
            quality_hint = hint
            break
    stripped = NOISE_PHRASE_RE.sub(" ", text)
    stripped = re.sub(r"[\[\]()|,;]+", " ", stripped)
    stripped = re.sub(r"\s+", " ", stripped).strip(" -–—:")
    # Safety: never erase the entire title (e.g. if someone searched literally "HD")
    if len(stripped) >= 2:
        return stripped, quality_hint
    return text, quality_hint


def _profile_matches_hint(profile_name: str, hint: str | None) -> bool:
    if not hint:
        return False
    low = profile_name.lower()
    if hint == "4k":
        return "ultra" in low or "4k" in low or "2160" in low
    if hint == "1080p":
        return "1080" in low
    if hint == "720p":
        return "720" in low and "1080" not in low
    if hint == "sd":
        return low == "sd" or "480" in low
    return False


def _friendly_seerr_error(exc: Exception) -> tuple[str, bool]:
    """Translate raw Seerr/MCP errors into friendly Hungarian text + whether Admin should be alerted."""
    low = str(exc).lower()
    if "409" in low or "already requested" in low or "duplicate" in low:
        return "ℹ️ Ez a film/sorozat már korábban be lett kérve (vagy már letöltés alatt van)!", False
    if "already available" in low:
        return "✅ Ez a film/sorozat már fent van a RavenFlix-en!", False
    if any(k in low for k in ("timed out", "timeout", "connection failed", "502", "503", "unreachable")):
        return "⚠️ A médiaszerver átmenetileg nem elérhető, próbáld meg pár perc múlva!", True
    return "❌ Hiba történt a kérés feldolgozása közben. Próbáld meg később, vagy szólj az adminnak!", True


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
            cmd_req = text.split()[0].lower()
            effective_name = user_record.get("display_name") or display_name
            if cmd_req in ("/start", "/help"):
                await self.send_message(
                    chat_id,
                    "🎬 <b>Szia! Én vagyok Ratatoskr (RavenFlix Kérő Bot).</b>\n\n"
                    "Dobj be egy <b>IMDb linket</b> vagy írd be simán a film/sorozat címét "
                    "(magyarul vagy angolul — a minőséget majd gombokkal tudod kiválasztani)!\n\n"
                    "• <code>/myrequests</code> — Saját eddigi kéréseid listája\n"
                    "• <code>/torles</code> (vagy <code>/loki</code>) — Saját kéréseid törlése",
                )
                return
            if cmd_req in ("/myrequests", "/kereseim"):
                await self._send_user_requests(chat_id, uid, only_mine=True)
                return
            if cmd_req in ("/torles", "/törlés", "/loki", "/mydeletes"):
                arg = text.split(maxsplit=1)[1].strip() if len(text.split(maxsplit=1)) > 1 else ""
                await self._start_requester_delete(chat_id, uid, effective_name, arg)
                return
            query = text[len("/request") :].strip() if text.lower().startswith("/request") else text
            if not query or query.startswith("/"):
                await self.send_message(
                    chat_id,
                    "Dobj be egy IMDb linket vagy film/sorozat címet (pl. <code>The Green Mile</code> vagy <code>Fallout</code>)!\n"
                    "Saját kérés törléséhez: <code>/torles</code>",
                )
                return
            await self._start_request_flow(chat_id, uid, effective_name, query)
            return

        # --------------------------------------------------------------
        # ADMIN ROLE: Full Odin Master Agent control
        # --------------------------------------------------------------
        cmd_lower = text.split()[0].lower()

        if cmd_lower in ("/start", "/help"):
            await self.send_message(
                chat_id,
                "🦉 <b>ODIN 1.9 — Admin Parancsok</b>\n\n"
                "• <code>/request &lt;cím vagy IMDb link&gt;</code> — Seerr kérés (okos keresés + typo javítás)\n"
                "• <code>/imports</code> — Elakadt Radarr/Sonarr Manual Importok megoldása 1 gombbal\n"
                "• <code>/pack &lt;sorozatnév&gt;</code> — nCore/Prowlarr több évados pack kereső (S01-S04 → qBit <code>tv</code>)\n"
                "• <code>/plexstats</code> — Élő + 30 napos Plex használat | <code>/plexnotify on|off</code>\n"
                "• <code>/requests</code> — Ki mit kért napló | <code>/myrequests</code> — Saját kéréseid\n"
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

        if cmd_lower in ("/imports", "/import"):
            await self._send_blocked_imports(chat_id)
            return

        if cmd_lower == "/plexnotify":
            parts = text.split()
            arg = parts[1].lower() if len(parts) > 1 else ""
            if arg in ("on", "be", "1", "true"):
                self.memory.set_kv("plex_play_notify_enabled", True)
                await self.send_message(chat_id, "▶️ <b>Élő Plex lejátszás-értesítés: BEKAPCSOLVA</b>")
                return
            if arg in ("off", "ki", "0", "false"):
                self.memory.set_kv("plex_play_notify_enabled", False)
                await self.send_message(chat_id, "🔇 <b>Élő Plex lejátszás-értesítés: KIKAPCSOLVA</b>")
                return
            cur = bool(self.memory.get_kv("plex_play_notify_enabled", True))
            await self.send_message(
                chat_id,
                f"Élő Plex lejátszás-értesítés állapota: <b>{'BE' if cur else 'KI'}</b>\n"
                "Használat: <code>/plexnotify on</code> vagy <code>/plexnotify off</code>",
            )
            return

        if cmd_lower == "/plexstats":
            await self._send_plex_stats(chat_id)
            return

        if cmd_lower == "/pack":
            query = text[len("/pack") :].strip()
            if not query:
                await self.send_message(
                    chat_id,
                    "Használat: <code>/pack Breaking Bad</code> — megkeresi az nCore/Prowlarr S01-S0X packokat és 1 kattintással bedobja qBittorrentbe (<code>tv</code> kategória).",
                )
                return
            await self._start_pack_search(chat_id, query)
            return

        if cmd_lower in ("/requests", "/keresek"):
            await self._send_user_requests(chat_id, uid, only_mine=False)
            return

        if cmd_lower in ("/myrequests", "/kereseim"):
            await self._send_user_requests(chat_id, uid, only_mine=True)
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

    async def _send_user_requests(self, chat_id: int, uid: int, *, only_mine: bool) -> None:
        items = self.memory.list_media_requests(telegram_id=uid if only_mine else None, limit=20)
        if not items:
            msg = "Még nincs rögzített saját kérésed." if only_mine else "Még nincs rögzített Seerr kérés."
            await self.send_message(chat_id, f"📋 {msg}")
            return

        lines: list[str] = []
        if only_mine:
            lines.append("🎬 <b>Saját eddigi kéréseid:</b>")
        else:
            stats = self.memory.request_stats_by_user()
            lines.append("📋 <b>RavenFlix Kérések (Ki mit kért)</b>")
            if stats:
                summary = " | ".join(
                    f"<b>{html.escape(s['requester_name'])}</b>: {s['total']} db" for s in stats
                )
                lines.append(f"👥 Összesítés: {summary}\n")

        for r in items:
            icon = "🎬" if r["media_type"] == "movie" else "📺"
            who = "" if only_mine else f"<b>{html.escape(r['requester_name'])}</b> · "
            seasons_val = r.get("seasons")
            s_txt = ""
            if r["media_type"] == "tv" and seasons_val:
                if isinstance(seasons_val, list):
                    s_txt = f" [S{','.join(str(x) for x in seasons_val)}]"
                elif seasons_val == "all":
                    s_txt = " [összes]"
            prof = f" · {html.escape(r['profile_name'])}" if r.get("profile_name") else ""
            date_s = str(r.get("created_at") or "")[:10]
            lines.append(
                f"• {icon} {who}{html.escape(r['title'])} ({html.escape(r['year'])}){s_txt}{prof} <i>({date_s})</i>"
            )
        await self.send_message(chat_id, "\n".join(lines))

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
                "quality_hint": None,
                "selected_seasons": [],
                "all_seasons": [],
            }
            tok = self._new_wizard_token(state)
            if resolved["media_type"] == "tv":
                await self._show_season_picker(chat_id, None, tok)
            else:
                exists_msg = await self._check_movie_already_exists(
                    tmdb_id=resolved["tmdb_id"],
                    title=resolved["title"],
                    year=resolved["year"],
                    seerr_status=resolved["library_status"],
                )
                if exists_msg:
                    await self.send_message(chat_id, exists_msg)
                    return
                await self._show_quality_picker(chat_id, None, tok)
            return

        # Layer 1: Strip quality/codec/language/filler words (e.g. "The green mile 1080p" -> "The green mile")
        cleaned_query, quality_hint = _clean_request_query(query)
        corrected_from: str | None = None
        suggested_titles: list[str] = []

        # Standard title search via Seerr
        try:
            raw_results = await self.mcp.call_tool("seerr_search", {"query": cleaned_query, "limit": 6})
            results = [r for r in (raw_results if isinstance(raw_results, list) else []) if r.get("media_type") in ("movie", "tv")]
        except Exception as exc:  # noqa: BLE001
            friendly, alert_admin = _friendly_seerr_error(exc)
            await self.send_message(chat_id, friendly)
            if alert_admin:
                await self.notify_admins(f"⚠️ <b>Seerr keresési hiba ({html.escape(display_name)}):</b> {html.escape(str(exc)[:300])}")
            return

        # Layer 2: Automatic typo / fuzzy recovery via Odin LLM when 0 or sparse (<3) hits
        if len(results) < 3:
            suggested_titles = await self.brain.suggest_media_titles(query)
            seen_keys: set[tuple[str, int]] = set()
            merged: list[dict[str, Any]] = []
            # Put AI-corrected hits FIRST if raw search had 0 hits, or merge cleanly
            for cand_title in suggested_titles:
                try:
                    cand_res = await self.mcp.call_tool("seerr_search", {"query": cand_title, "limit": 3})
                except Exception:  # noqa: BLE001
                    continue
                for item in cand_res if isinstance(cand_res, list) else []:
                    mtype = str(item.get("media_type") or "")
                    tid = int(item.get("tmdb_id") or 0)
                    if mtype not in ("movie", "tv") or not tid:
                        continue
                    if (mtype, tid) not in seen_keys:
                        seen_keys.add((mtype, tid))
                        merged.append(item)
            for item in results:
                mtype = str(item.get("media_type") or "")
                tid = int(item.get("tmdb_id") or 0)
                if (mtype, tid) not in seen_keys:
                    seen_keys.add((mtype, tid))
                    merged.append(item)
            if merged and (not results or len(merged) > len(results)):
                if not results:
                    corrected_from = query
                results = merged[:5]

        # Layer 3: Deterministic franchise prefix fallback (works even if LLM is down!)
        if not results:
            words = cleaned_query.split()
            if len(words) >= 3:
                prefix = " ".join(words[:2])
                try:
                    pref_res = await self.mcp.call_tool("seerr_search", {"query": prefix, "limit": 5})
                    pref_hits = [r for r in (pref_res if isinstance(pref_res, list) else []) if r.get("media_type") in ("movie", "tv")]
                    if pref_hits:
                        results = pref_hits[:5]
                        corrected_from = query
                        suggested_titles = [prefix]
                except Exception:  # noqa: BLE001
                    pass

        if not results:
            await self.send_message(
                chat_id,
                f"🔍 Sajnos nem találtam filmet vagy sorozatot erre: <i>{html.escape(query)}</i>\n\n"
                "💡 <b>Tippek:</b>\n"
                "• Ellenőrizd az elírásokat (magyar vagy angol címmel is próbálhatod)\n"
                "• Vagy dobj be közvetlenül egy <b>IMDb linket</b> (pl. <code>https://www.imdb.com/title/tt...</code>)!",
            )
            return

        buttons = []
        for item in results[:5]:
            mtype = str(item.get("media_type") or "")
            if mtype not in ("movie", "tv"):
                continue
            tmdb_id = int(item.get("tmdb_id") or 0)
            title = str(item.get("title") or "Ismeretlen")
            title_hu = str(item.get("title_hu") or "").strip()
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
                    "title_hu": title_hu,
                    "year": year,
                    "library_status": lib_status,
                    "quality_hint": quality_hint,
                    "selected_seasons": [],
                    "all_seasons": [],
                }
            )
            display_title = f"{title} ({title_hu})" if title_hu and title_hu.lower() != title.lower() else title
            label = f"{icon} {display_title} ({year}){suffix}"[:60]
            buttons.append([{"text": label, "callback_data": f"wp:{tok}"}])

        if not buttons:
            await self.send_message(chat_id, "Nem találtam kérhető filmet vagy sorozatot.")
            return

        # Always add a 1-tap AI suggestion button if AI wasn't already the primary source
        if not corrected_from and self.settings.llm_enabled:
            sug_tok = self._new_wizard_token(
                {
                    "uid": uid,
                    "requester_name": display_name,
                    "raw_query": query,
                    "quality_hint": quality_hint,
                }
            )
            buttons.append([{"text": "🔍 Nem ezt kerested? (AI javaslatok)", "callback_data": f"wsug:{sug_tok}"}])

        if corrected_from:
            sugg_lbl = ", ".join(suggested_titles[:2])
            header = (
                f"🔎 Erre gondoltál? <i>(„{html.escape(corrected_from)}” → <b>{html.escape(sugg_lbl)}</b>)</i>\n"
                "Válaszd ki, melyiket szeretnéd:"
            )
        elif cleaned_query.lower() != query.strip().lower():
            hint_note = f" · kért minőség: <b>{quality_hint.upper()}</b>" if quality_hint else ""
            header = (
                f"🔍 Találatok erre: <b>{html.escape(cleaned_query)}</b>{hint_note}\n"
                "Válaszd ki, melyiket szeretnéd:"
            )
        else:
            header = f"🔍 Találatok erre: <b>{html.escape(cleaned_query)}</b>\nVálaszd ki, melyiket szeretnéd:"

        await self.send_message(
            chat_id,
            header,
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

        q_hint = state.get("quality_hint")
        rows: list[list[dict[str, str]]] = []
        if profiles:
            row: list[dict[str, str]] = []
            for p in profiles:
                pid = int(p["id"])
                pname = str(p["name"])
                if _profile_matches_hint(pname, q_hint):
                    icon = "⭐"
                elif "ultra" in pname.lower() or "4k" in pname.lower():
                    icon = "✨"
                else:
                    icon = "🎬"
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
            if state["media_type"] == "movie":
                exists_msg = await self._check_movie_already_exists(
                    tmdb_id=state["tmdb_id"],
                    title=state["title"],
                    year=state["year"],
                    seerr_status=state["library_status"],
                )
                if exists_msg:
                    await self.edit_message(chat_id, msg_id, exists_msg)
                    return
                await self._show_quality_picker(chat_id, msg_id, tok)
                return
            await self._show_season_picker(chat_id, msg_id, tok)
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

        # On-demand AI typo suggestions (`wsug:<tok>`)
        if data.startswith("wsug:"):
            tok = data.split(":", 1)[1]
            s_state = self._wizard.pop(tok, None)
            if not s_state:
                await self.send_message(chat_id, "⏳ Ez a keresés lejárt, írd be újra a címet!")
                return
            raw_q = str(s_state.get("raw_query") or "")
            await self.edit_message(chat_id, msg_id, f"🔎 Keresek jobb javaslatokat erre: <i>{html.escape(raw_q)}</i>...")
            sug_titles = await self.brain.suggest_media_titles(raw_q)
            seen_keys: set[tuple[str, int]] = set()
            merged: list[dict[str, Any]] = []
            for cand_title in sug_titles:
                try:
                    cand_res = await self.mcp.call_tool("seerr_search", {"query": cand_title, "limit": 3})
                except Exception:  # noqa: BLE001
                    continue
                for item in cand_res if isinstance(cand_res, list) else []:
                    mtype = str(item.get("media_type") or "")
                    tid = int(item.get("tmdb_id") or 0)
                    if mtype not in ("movie", "tv") or not tid:
                        continue
                    if (mtype, tid) not in seen_keys:
                        seen_keys.add((mtype, tid))
                        merged.append(item)
            if not merged:
                await self.edit_message(
                    chat_id,
                    msg_id,
                    f"🔍 Nem találtam további javaslatot erre: <i>{html.escape(raw_q)}</i>\n"
                    "Tipp: dobj be egy <b>IMDb linket</b> (<code>https://www.imdb.com/title/tt...</code>), az 100%-os!",
                )
                return
            new_btns = []
            for item in merged[:5]:
                mtype = str(item.get("media_type") or "")
                tmdb_id = int(item.get("tmdb_id") or 0)
                title = str(item.get("title") or "Ismeretlen")
                year = str(item.get("release_date") or "")[:4]
                lib_status = str(item.get("library_status") or "not_in_library")
                icon = "🎬" if mtype == "movie" else "📺"
                suffix = " ✅ (fent)" if lib_status == "available" and mtype == "movie" else ""
                item_tok = self._new_wizard_token(
                    {
                        "uid": uid,
                        "requester_name": s_state["requester_name"],
                        "media_type": mtype,
                        "tmdb_id": tmdb_id,
                        "title": title,
                        "year": year,
                        "library_status": lib_status,
                        "quality_hint": s_state.get("quality_hint"),
                        "selected_seasons": [],
                        "all_seasons": [],
                    }
                )
                new_btns.append([{"text": f"{icon} {title} ({year}){suffix}"[:60], "callback_data": f"wp:{item_tok}"}])
            await self.edit_message(
                chat_id,
                msg_id,
                f"🔎 <b>AI javaslatok erre:</b> <i>{html.escape(raw_q)}</i>\nVálaszd ki, melyikre gondoltál:",
                reply_markup={"inline_keyboard": new_btns},
            )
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

            # Disk Space Guard BEFORE submitting to Seerr!
            pool_free = await self._get_pool_free_gb()
            if pool_free is not None:
                if pool_free < self.settings.min_free_gb_for_request:
                    who_name = user_record.get("display_name") or state["requester_name"]
                    await self.edit_message(
                        chat_id,
                        msg_id,
                        f"⚠️ <b>Nincs elég szabad tárhely a szerveren!</b>\n"
                        f"Jelenleg csak <b>{pool_free} GB</b> szabad (minimum {int(self.settings.min_free_gb_for_request)} GB kell).\n"
                        "Szóltam az adminnak, amint felszabadít helyet, újra kérheted!",
                    )
                    if user_record["role"] != "admin":
                        await self.notify_admins(
                            f"💾 <b>Tárhely figyelmeztetés!</b> {html.escape(who_name)} kérni próbálta: "
                            f"<b>{html.escape(state['title'])}</b>, de csak <b>{pool_free} GB</b> szabad a poolon! "
                            "(Futtass <code>/loki</code> auditot!)"
                        )
                    return
                if is_4k_requested and pool_free < self.settings.min_free_gb_for_4k:
                    # Offer 1-tap fallback to HD-1080p!
                    hd_pid = next(
                        (pid for pid, pname in (state.get("profiles") or {}).items() if "1080" in pname.lower()),
                        None,
                    )
                    fallback_tok = self._new_wizard_token(state)
                    fb_rows = []
                    if hd_pid is not None:
                        fb_rows.append(
                            [{"text": "🎬 Inkább HD-1080p-ben kérem", "callback_data": f"wgo:{fallback_tok}:{hd_pid}"}]
                        )
                    await self.edit_message(
                        chat_id,
                        msg_id,
                        f"⚠️ <b>4K-hoz kevés a szabad hely ({pool_free} GB szabad)!</b>\n"
                        f"A 4K / Ultra-HD profilhoz legalább {int(self.settings.min_free_gb_for_4k)} GB szabad hely kell.\n"
                        "Válaszd inkább a <b>HD-1080p</b> profilt!",
                        reply_markup={"inline_keyboard": fb_rows} if fb_rows else None,
                    )
                    return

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
                    requester_telegram_id=uid,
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

        # Multi-season pack grab callback (`pack_go:<tok>`) — Admin ONLY
        if data.startswith("pack_go:") and user_record["role"] == "admin":
            tok = data.split(":", 1)[1]
            p_state = self._wizard.pop(tok, None)
            if not p_state:
                await self.send_message(chat_id, "⏳ Ez a pack ajánlat lejárt — futtass új <code>/pack</code> keresést!")
                return
            size_gb = float(p_state.get("size_gb") or 0.0)
            pool_free = await self._get_pool_free_gb()
            if pool_free is not None and size_gb > 0 and size_gb > (pool_free - 20.0):
                await self.edit_message(
                    chat_id,
                    msg_id,
                    f"⚠️ <b>Túl nagy a pack a jelenlegi tárhelyhez!</b>\n"
                    f"Pack mérete: <b>{size_gb:.1f} GB</b> | Szabad hely: <b>{pool_free:.1f} GB</b>\n"
                    "Futtass előbb <code>/loki</code> takarítást, vagy válassz kisebb (pl. 1080p) kiadást!",
                )
                return
            await self.edit_message(
                chat_id,
                msg_id,
                f"⬇️ <b>Pack letöltés indítása...</b>\n<code>{html.escape(p_state['title'][:120])}</code>",
            )
            try:
                await self.mcp.call_tool(
                    "prowlarr_grab_to_qbit",
                    {
                        "indexer_id": int(p_state["indexer_id"]),
                        "guid": str(p_state["guid"]),
                        "title": str(p_state["title"]),
                        "category": "tv",
                        "sequential": True,
                    },
                )
                self.memory.log_incident(
                    severity="info",
                    source="pack_rescue",
                    title=f"Multi-season pack elindítva: {p_state['title'][:80]}",
                    details=f"{size_gb:.1f} GB · {p_state.get('seeders', 0)} seeder · category=tv · sequential=true",
                    action_taken=f"Admin {uid} indította",
                )
                await self.edit_message(
                    chat_id,
                    msg_id,
                    f"✅ <b>Multi-season pack bedobva qBittorrentbe!</b>\n"
                    f"📦 <code>{html.escape(p_state['title'])}</code>\n"
                    f"💾 Méret: <b>{size_gb:.1f} GB</b> | Kategória: <code>tv</code> | <b>Sequential: BE</b>\n"
                    "Amint kész, Sonarr automatikusan látja (vagy Manual Importtal 2 kattintással behúzható)!",
                )
            except Exception as exc:  # noqa: BLE001
                await self.edit_message(
                    chat_id,
                    msg_id,
                    f"❌ Nem sikerült elindítani a packot: <code>{html.escape(str(exc)[:300])}</code>\n"
                    "(Ha régebbi volt az üzenet, futtass újra <code>/pack</code> keresést!)",
                )
            return

        # Requester self-delete picker callback (`rdel:<req_id>`)
        if data.startswith("rdel:"):
            raw_id = data.split(":", 1)[1]
            if not raw_id.isdigit() or not self.loki:
                return
            req_id = int(raw_id)
            mine = self.memory.list_media_requests(telegram_id=uid, limit=100)
            target = next((r for r in mine if int(r["id"]) == req_id and r.get("status") != "deleted"), None)
            if not target:
                await self.send_message(chat_id, "🔒 Csak a saját aktív kéréseidet törölheted!")
                return
            plan = await self.loki.prepare_delete_plan(
                str(target["title"]),
                send_telegram_buttons=False,
                owner_telegram_id=uid,
                owner_name=str(target.get("requester_name") or user_record.get("display_name") or uid),
                media_request_id=req_id,
            )
            if not plan.get("found"):
                await self.send_message(chat_id, f"😈 {html.escape(plan.get('message', 'Nem találtam a szerveren.'))}")
                return
            full_plan = self.loki.get_plan(plan["plan_id"])
            if full_plan:
                await self.send_message(
                    chat_id,
                    self.loki.format_plan_html(full_plan),
                    reply_markup=self.loki.plan_markup(plan["plan_id"]),
                )
            return

        # Manual import approval callback (`mimp:<tok>`) — Admin ONLY
        if data.startswith("mimp:") and user_record["role"] == "admin":
            tok = data.split(":", 1)[1]
            imp = self._wizard.pop(tok, None)
            if not imp:
                await self.send_message(chat_id, "⏳ Ez az import ajánlat lejárt — futtasd a <code>/imports</code> parancsot!")
                return
            svc = imp["service"]
            title = imp["title"]
            await self.edit_message(chat_id, msg_id, f"📥 <b>Manual Import indítása ({svc}):</b> {html.escape(title)}...")
            try:
                if svc == "radarr":
                    res = await self.mcp.call_tool(
                        "radarr_manual_import",
                        {"download_id": imp["download_id"], "movie_id": int(imp["target_id"])},
                    )
                else:
                    res = await self.mcp.call_tool(
                        "sonarr_manual_import",
                        {"download_id": imp["download_id"], "series_id": int(imp["target_id"])},
                    )
                await self.edit_message(
                    chat_id,
                    msg_id,
                    f"✅ <b>Manual Import elindítva ({svc.upper()})!</b>\n"
                    f"🎬 <b>{html.escape(title)}</b> ({res.get('files_count', 1)} fájl)\n"
                    "Pár másodperc múlva beugrik a Plex könyvtárba!",
                )
            except Exception as exc:  # noqa: BLE001
                await self.edit_message(
                    chat_id,
                    msg_id,
                    f"❌ Manual Import hiba ({svc}): <code>{html.escape(str(exc)[:300])}</code>",
                )
            return

        # Loki delete plan confirmation callbacks (`loki_go:<id>` / `loki_no:<id>`)
        if data.startswith("loki_go:") or data.startswith("loki_no:"):
            action, plan_id = data.split(":", 1)
            if not self.loki:
                return
            plan_obj = self.loki.get_plan(plan_id)
            if not plan_obj:
                await self.send_message(chat_id, "Nem találtam ezt a Loki tervet.")
                return
            is_admin = user_record["role"] == "admin"
            is_owner = plan_obj.get("owner_telegram_id") is not None and int(plan_obj["owner_telegram_id"]) == uid
            if not is_admin and not is_owner:
                await self.send_message(chat_id, "🔒 Nincs jogosultságod ehhez a törléshez!")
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
            est_gb = float(res.get("estimated_freed_gb") or plan_obj.get("estimated_freed_gb") or 0.0)
            act_gb = res.get("actual_freed_gb")
            if act_gb is not None and (est_gb <= 0 or float(act_gb) >= est_gb * 0.5):
                freed_line = f"+{act_gb} GB"
            elif est_gb > 0:
                freed_line = f"~{est_gb} GB (MergerFS még ürít; eddig mérve: +{act_gb if act_gb is not None else 0} GB)"
            else:
                freed_line = f"+{act_gb if act_gb is not None else 0} GB"
            lines.append(
                f"\n💾 <b>Felszabadult hely: {freed_line}</b> "
                f"(most szabad: {res.get('after_free_gb')} GB)"
            )
            await self.edit_message(chat_id, msg_id, "\n".join(lines))
            if not is_admin:
                owner_lbl = html.escape(str(plan_obj.get("owner_name") or user_record.get("display_name") or uid))
                await self.notify_admins(
                    f"🗑️ <b>Önkiszolgáló törlés ({owner_lbl}):</b> "
                    f"{html.escape(str(plan_obj.get('query', '?')))} ({freed_line})"
                )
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
                    requester_telegram_id=int(req["requester_telegram_id"]),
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
        requester_telegram_id: int,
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
            seerr_res = await self.mcp.call_tool("seerr_create_request", args)
            seerr_req_id = (
                int(seerr_res["request_id"])
                if isinstance(seerr_res, dict) and seerr_res.get("request_id") is not None
                else (
                    int(seerr_res["id"])
                    if isinstance(seerr_res, dict) and seerr_res.get("id") is not None
                    else None
                )
            )
            self.memory.record_media_request(
                telegram_id=requester_telegram_id,
                requester_name=requester_name,
                media_type=media_type,
                tmdb_id=tmdb_id,
                title=title,
                year=year,
                seasons=seasons,
                profile_id=profile_id,
                profile_name=profile_name,
                seerr_request_id=seerr_req_id,
            )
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
            friendly, alert_admin = _friendly_seerr_error(exc)
            if message_id:
                await self.edit_message(chat_id, message_id, friendly)
            else:
                await self.send_message(chat_id, friendly)
            if alert_admin:
                await self.notify_admins(
                    f"⚠️ <b>Seerr beküldési hiba ({html.escape(requester_name)} — {html.escape(title)}):</b>\n"
                    f"<code>{html.escape(str(exc)[:300])}</code>"
                )

    async def _start_requester_delete(
        self, chat_id: int, uid: int, display_name: str, query: str
    ) -> None:
        """Strictly scoped self-service Loki delete for REQUESTER users (own requests only)."""
        if not self.loki:
            return
        mine = [
            r
            for r in self.memory.list_media_requests(telegram_id=uid, limit=50)
            if r.get("status") != "deleted"
        ]
        if not mine:
            await self.send_message(chat_id, "ℹ️ Még nincs olyan saját aktív kérésed, amit törölhetnél.")
            return

        if not query:
            buttons = []
            for r in mine[:10]:
                icon = "🎬" if r["media_type"] == "movie" else "📺"
                label = f"🗑️ {icon} {r['title']} ({r['year']})"[:60]
                buttons.append([{"text": label, "callback_data": f"rdel:{r['id']}"}])
            await self.send_message(
                chat_id,
                "😈 <b>Loki — Saját kéréseid törlése</b>\nVálaszd ki, melyiket szeretnéd törölni (csak a sajátjaid látszanak):",
                reply_markup={"inline_keyboard": buttons},
            )
            return

        from odin.loki import _tokens_match

        matched = [r for r in mine if _tokens_match(query, str(r.get("title") or ""))]
        if not matched:
            await self.send_message(
                chat_id,
                f"🔒 Nem találtam <i>„{html.escape(query)}”</i> című tételt a <b>saját kéréseid</b> között!\n"
                "Használd a <code>/torles</code> parancsot a listához.",
            )
            return
        target = matched[0]
        plan = await self.loki.prepare_delete_plan(
            str(target["title"]),
            send_telegram_buttons=False,
            owner_telegram_id=uid,
            owner_name=display_name,
            media_request_id=int(target["id"]),
        )
        if not plan.get("found"):
            await self.send_message(chat_id, f"😈 {html.escape(plan.get('message', 'Nem találtam a szerveren.'))}")
            return
        full_plan = self.loki.get_plan(plan["plan_id"])
        if full_plan:
            await self.send_message(
                chat_id,
                self.loki.format_plan_html(full_plan),
                reply_markup=self.loki.plan_markup(plan["plan_id"]),
            )

    async def send_blocked_import_alert(self, items: list[dict[str, Any]]) -> None:
        """Send proactive Telegram alert with 1-tap Manual Import buttons to Admin."""
        for admin_id in self.memory.get_admin_ids():
            await self._render_blocked_imports(admin_id, items, is_alert=True)

    async def _send_blocked_imports(self, chat_id: int) -> None:
        items: list[dict[str, Any]] = []
        for svc, tool, id_key in (
            ("radarr", "radarr_blocked_imports", "movie_id"),
            ("sonarr", "sonarr_blocked_imports", "series_id"),
        ):
            try:
                res = await self.mcp.call_tool(tool, {})
                for it in res if isinstance(res, list) else []:
                    if it.get("download_id") and it.get(id_key):
                        items.append(
                            {
                                "service": svc,
                                "download_id": str(it["download_id"]),
                                "target_id": int(it[id_key]),
                                "title": str(it.get("title") or "?"),
                                "release_title": str(it.get("release_title") or ""),
                                "size_gb": float(it.get("size_gb") or 0.0),
                                "messages": it.get("messages") or [],
                            }
                        )
            except Exception as exc:  # noqa: BLE001
                logger.warning("Blocked import fetch failed for %s: %s", svc, exc)

        if not items:
            await self.send_message(chat_id, "✅ Nincs egyetlen elakadt Manual Import sem Radarrban vagy Sonarrban!")
            return
        await self._render_blocked_imports(chat_id, items, is_alert=False)

    async def _render_blocked_imports(
        self, chat_id: int, items: list[dict[str, Any]], *, is_alert: bool
    ) -> None:
        lines = [
            "📥 <b>Elakadt Manual Import — Jóváhagyásra vár</b>"
            if is_alert
            else "📥 <b>Radarr / Sonarr Elakadt Importok</b>"
        ]
        buttons: list[list[dict[str, str]]] = []
        for idx, it in enumerate(items[:8], 1):
            reason = str((it.get("messages") or [""])[0])[:90]
            svc_up = it["service"].upper()
            lines.append(
                f"\n<b>{idx}. [{svc_up}] {html.escape(it['title'])}</b> ({it['size_gb']:.2f} GB)\n"
                f"   <code>{html.escape(it['release_title'][:80])}</code>"
                + (f"\n   <i>{html.escape(reason)}</i>" if reason else "")
            )
            tok = self._new_wizard_token(it)
            buttons.append(
                [{"text": f"📥 Importálás #{idx}: {it['title'][:28]}", "callback_data": f"mimp:{tok}"}]
            )
        await self.send_message(
            chat_id, "\n".join(lines), reply_markup={"inline_keyboard": buttons}
        )

    async def _send_plex_stats(self, chat_id: int) -> None:
        """Send live active Plex streams + 30-day per-user usage stats in crisp Heimdall-style format."""
        try:
            active_res = await self.mcp.call_tool("tautulli_active_sessions", {})
            stats_res = await self.mcp.call_tool("tautulli_home_stats", {"time_range": 30, "stats_count": 10})
            hist_res = await self.mcp.call_tool("tautulli_history", {"length": 60})
        except Exception as exc:  # noqa: BLE001
            await self.send_message(chat_id, f"❌ Nem sikerült lekérni a Plex statisztikákat: {html.escape(str(exc)[:200])}")
            return

        lines = ["📊 <b>RavenFlix — Plex Használat (30 nap)</b>"]

        sessions = active_res if isinstance(active_res, list) else []
        if sessions:
            lines.append("\n▶️ <b>Most megy élőben:</b>")
            for s in sessions[:6]:
                lines.append(
                    f"• <b>{html.escape(str(s.get('user', '?')))}</b> — "
                    f"{html.escape(str(s.get('title', '?')))} "
                    f"<i>({html.escape(str(s.get('player', '?')))}, <code>{html.escape(str(s.get('ip_address', '-')))}</code>)</i>"
                )
        else:
            lines.append("\n⏸️ Most épp senki nem néz semmit.")

        watched_by_user: dict[str, list[str]] = {}
        for h in ((hist_res.get("history") if isinstance(hist_res, dict) else []) or []):
            u = str(h.get("user") or "").strip()
            t = str(h.get("title") or "").strip()
            if u and t:
                b = watched_by_user.setdefault(u, [])
                if t not in b and len(b) < 3:
                    b.append(t)

        blocks = stats_res if isinstance(stats_res, list) else []
        top_users = next((b.get("rows") or [] for b in blocks if isinstance(b, dict) and b.get("stat_id") == "top_users"), [])
        if top_users:
            lines.append("\n👥 <b>Felhasználók:</b>")
            for r in top_users:
                uname = str(r.get("title") or "?").strip()
                plays = int(r.get("total_plays") or 0)
                mins = round(float(r.get("total_duration_min") or 0.0))
                h, m = divmod(mins, 60)
                dur = f"{h} ó {m} p" if h > 0 else f"{m} perc"
                recent = ", ".join(watched_by_user.get(uname, [])[:2])
                rec_line = f"\n   <i>Legutóbb: {html.escape(recent)}</i>" if recent else ""
                lines.append(f"• <b>{html.escape(uname)}</b> — {dur} · {plays} lejátszás{rec_line}")

        await self.send_message(chat_id, "\n".join(lines))

    async def _start_pack_search(self, chat_id: int, query: str) -> None:
        """Search Prowlarr for TV multi-season / complete packs (S01-S04) and show 1-tap qBit grab buttons."""
        await self.send_message(chat_id, f"📦 Multi-season pack keresése Prowlarrban: <b>{html.escape(query)}</b>...")
        packs: list[dict[str, Any]] = []
        search_terms = [query]
        try:
            seerr_hits = await self.mcp.call_tool("seerr_search", {"query": query, "limit": 2})
            for h in seerr_hits if isinstance(seerr_hits, list) else []:
                t = str(h.get("title") or "").strip()
                if h.get("media_type") == "tv" and t and t.lower() != query.lower():
                    search_terms.append(t)
        except Exception:  # noqa: BLE001
            pass

        seen_guids: set[str] = set()
        for term in search_terms[:2]:
            try:
                res = await self.mcp.call_tool(
                    "prowlarr_search",
                    {"query": term, "limit": 10, "categories": [5000], "multi_season_only": True},
                )
                for p in res if isinstance(res, list) else []:
                    g = str(p.get("guid") or "")
                    if g and g not in seen_guids:
                        seen_guids.add(g)
                        packs.append(p)
            except Exception as exc:  # noqa: BLE001
                await self.send_message(chat_id, f"❌ Prowlarr keresési hiba: {html.escape(str(exc)[:250])}")
                return

        if not packs:
            await self.send_message(
                chat_id,
                f"🔍 Nem találtam több évados (S01-S0X / Complete) packot erre: <i>{html.escape(query)}</i>.",
            )
            return

        await self._send_pack_buttons(
            chat_id=chat_id,
            header=f"📦 <b>Multi-Season Pack találatok:</b> <code>{html.escape(query)}</code>",
            packs=packs[:6],
        )

    async def send_pack_rescue_offer(
        self, title: str, requester_name: str, packs: list[dict[str, Any]]
    ) -> None:
        """Called by Huginn when Sonarr found 0 downloads for a TV request but Prowlarr has multi-season packs."""
        header = (
            f"📦 <b>MULTI-SEASON PACK MENTŐ!</b>\n"
            f"Sonarr nem talált egyes évadokat ehhez: <b>{html.escape(title)}</b> "
            f"<i>({html.escape(requester_name)} kérése)</i>\n"
            "Prowlarr viszont talált teljes/több évados packot nCore-on:"
        )
        for admin_id in self.memory.get_admin_ids():
            await self._send_pack_buttons(chat_id=admin_id, header=header, packs=packs[:5])

    async def _send_pack_buttons(
        self, *, chat_id: int, header: str, packs: list[dict[str, Any]]
    ) -> None:
        pool_free = await self._get_pool_free_gb()
        lines = [header]
        if pool_free is not None:
            lines.append(f"💾 Szabad tárhely a poolon: <b>{pool_free:.1f} GB</b>")
        lines.append("")

        buttons: list[list[dict[str, str]]] = []
        for idx, p in enumerate(packs, 1):
            sz = float(p.get("size_gb") or 0.0)
            seeds = int(p.get("seeders") or 0)
            title = str(p.get("title") or "Ismeretlen")
            too_big = pool_free is not None and sz > (pool_free - 20.0)
            warn = " ⚠️ (TÚL NAGY!)" if too_big else ""
            lines.append(f"<b>{idx}.</b> <code>{html.escape(title)}</code>\n   💾 <b>{sz:.1f} GB</b> · 🌱 {seeds} seeder{warn}")
            tok = self._new_wizard_token(
                {
                    "indexer_id": p.get("indexer_id"),
                    "guid": p.get("guid"),
                    "title": title,
                    "size_gb": sz,
                    "seeders": seeds,
                }
            )
            btn_label = f"⬇️ #{idx} ({sz:.1f} GB · {seeds}🌱) {title[:26]}"[:60]
            buttons.append([{"text": btn_label, "callback_data": f"pack_go:{tok}"}])

        await self.send_message(
            chat_id,
            "\n".join(lines),
            reply_markup={"inline_keyboard": buttons},
        )

    async def _check_movie_already_exists(
        self, *, tmdb_id: int, title: str, year: str, seerr_status: str
    ) -> str | None:
        """3-source live duplicate guard (Seerr + Plex + Radarr) so manually downloaded movies are never re-downloaded."""
        if seerr_status == "available":
            return f"✅ <b>{html.escape(title)} ({html.escape(year)})</b> már fent van a RavenFlix-en!"
        if seerr_status in ("processing", "pending"):
            return f"⏳ <b>{html.escape(title)} ({html.escape(year)})</b> már be van kérve és feldolgozás/letöltés alatt van!"

        from odin.loki import _norm

        # 1. Check live Plex library (matches localized HU titles via Plex's originalTitle index too!)
        try:
            plex_hits = await self.mcp.call_tool("plex_search", {"query": title})
            for item in plex_hits if isinstance(plex_hits, list) else []:
                if item.get("type") != "movie":
                    continue
                p_year = str(item.get("year") or "")
                p_title = str(item.get("title") or "")
                if (year and p_year == year) or (_norm(p_title) == _norm(title)):
                    return (
                        f"✅ <b>{html.escape(title)} ({html.escape(year)})</b> már fent van a RavenFlix-en "
                        f"(Plex: <i>{html.escape(p_title)}</i>)! Nem kell újra letölteni."
                    )
        except Exception:  # noqa: BLE001
            pass

        # 2. Check live Radarr library by exact TMDB ID
        try:
            r_lib = await self.mcp.call_tool("radarr_library", {"limit": 500})
            for m in (r_lib.get("movies") if isinstance(r_lib, dict) else []) or []:
                if int(m.get("tmdb_id") or 0) == int(tmdb_id):
                    if m.get("has_file"):
                        return (
                            f"✅ <b>{html.escape(title)} ({html.escape(year)})</b> már fent van a szerveren "
                            f"({m.get('size_on_disk_gb', 0)} GB)!"
                        )
                    return f"⏳ <b>{html.escape(title)} ({html.escape(year)})</b> már bent van Radarrban, letöltésre vár!"
        except Exception:  # noqa: BLE001
            pass

        return None

    async def _get_pool_free_gb(self) -> float | None:
        try:
            ov = await self.mcp.call_tool("media_server_overview", {})
            val = _extract_disk_stats(ov).get("pool_free_gb")
            return float(val) if val is not None else None
        except Exception:  # noqa: BLE001
            return None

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

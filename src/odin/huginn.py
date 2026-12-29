"""Huginn — Proactive Sentinel, Auto-Healer, Immich Release Guard, and 20:00 Evening Brief.

Runs deterministically in pure Python (0 LLM calls required for monitoring or
briefings), optionally enriching crash logs & Immich release notes via OdinBrain.
"""

from __future__ import annotations

import asyncio
import html
import logging
import time
from datetime import datetime
from typing import Any, Awaitable, Callable
from zoneinfo import ZoneInfo

import httpx

from odin.config import OdinSettings
from odin.llm import OdinBrain
from odin.mcp_hub import MCPHub
from odin.memory import MuninnMemory

logger = logging.getLogger("odin.huginn")

NotifierFn = Callable[[str], Awaitable[None]]
UserNotifyFn = Callable[[int, str], Awaitable[Any]]
PackRescueFn = Callable[[str, str, list[dict[str, Any]]], Awaitable[None]]
BlockedImportFn = Callable[[list[dict[str, Any]]], Awaitable[None]]


def _extract_disk_stats(overview: dict[str, Any]) -> dict[str, float | None]:
    """Extract root SSD and MergerFS pool disk metrics from Radarr/Sonarr overview."""
    ssd_free = ssd_total = pool_free = pool_total = None
    services = overview.get("services") or {}
    for key in ("radarr", "sonarr"):
        svc = services.get(key) or {}
        summary = svc.get("summary") or {}
        for d in summary.get("diskspace") or []:
            path = str(d.get("path") or "")
            if path == "/" and ssd_total is None:
                ssd_free = d.get("free_gb")
                ssd_total = d.get("total_gb")
            if path in ("/movies", "/tv", "/downloads") and pool_total is None:
                pool_free = d.get("free_gb")
                pool_total = d.get("total_gb")
    return {
        "ssd_free_gb": ssd_free,
        "ssd_total_gb": ssd_total,
        "pool_free_gb": pool_free,
        "pool_total_gb": pool_total,
    }


class HuginnSentinel:
    """Background watcher and daily briefing engine."""

    def __init__(
        self,
        settings: OdinSettings,
        mcp_hub: MCPHub,
        memory: MuninnMemory,
        brain: OdinBrain,
        notify_admins: NotifierFn,
        notify_user: UserNotifyFn | None = None,
        notify_pack_rescue: PackRescueFn | None = None,
        notify_blocked_imports: BlockedImportFn | None = None,
    ) -> None:
        self.settings = settings
        self.mcp = mcp_hub
        self.memory = memory
        self.brain = brain
        self._notify_admins = notify_admins
        self._notify_user = notify_user
        self._notify_pack_rescue = notify_pack_rescue
        self._notify_blocked_imports = notify_blocked_imports
        self._stop_event = asyncio.Event()
        self._last_alert_ts: dict[str, float] = {}
        self._seen_plex_sessions: set[str] = set()
        self._plex_sessions_seeded: bool = False
        self._http = httpx.AsyncClient(timeout=20.0)

    async def aclose(self) -> None:
        self._stop_event.set()
        await self._http.aclose()

    def _can_alert(self, key: str, cooldown_sec: int = 3600) -> bool:
        now = time.monotonic()
        last = self._last_alert_ts.get(key, 0.0)
        if now - last >= cooldown_sec:
            self._last_alert_ts[key] = now
            return True
        return False

    async def run_forever(self) -> None:
        """Main async loop for Huginn sentinel and scheduled daily jobs."""
        if not self.settings.huginn_enabled:
            logger.info("Huginn sentinel is disabled via HUGINN_ENABLED=false.")
            return

        logger.info(
            "Huginn sentinel started (interval=%ss, brief=%s, watchtower=%s, immich=%s, tz=%s)",
            self.settings.huginn_interval_seconds,
            self.settings.brief_time,
            self.settings.watchtower_check_time,
            self.settings.immich_release_check_time,
            self.settings.tz,
        )

        # Initial short delay to let downstream servers settle
        await asyncio.sleep(5)
        last_poll = 0.0
        last_dl_poll = 0.0

        while not self._stop_event.is_set():
            try:
                now_mono = time.monotonic()
                if now_mono - last_poll >= self.settings.huginn_interval_seconds:
                    last_poll = now_mono
                    await self.run_health_sweep()
                    await self.check_blocked_imports()

                if now_mono - last_dl_poll >= self.settings.download_check_interval_seconds:
                    last_dl_poll = now_mono
                    await self.check_completed_requests()

                await self.check_live_plex_sessions()
                await self._check_daily_schedules()
            except Exception:  # noqa: BLE001
                logger.exception("Huginn loop iteration failed")

            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=30.0)
            except asyncio.TimeoutError:
                pass

    async def _check_daily_schedules(self) -> None:
        tz = ZoneInfo(self.settings.tz)
        now = datetime.now(tz)
        today = now.strftime("%Y-%m-%d")
        hhmm = now.strftime("%H:%M")

        if hhmm >= self.settings.watchtower_check_time:
            if self.memory.get_kv("last_watchtower_check_date") != today:
                self.memory.set_kv("last_watchtower_check_date", today)
                await self.run_watchtower_check()

        if hhmm >= self.settings.immich_release_check_time:
            if self.memory.get_kv("last_immich_check_date") != today:
                self.memory.set_kv("last_immich_check_date", today)
                await self.run_immich_release_check()

        if hhmm >= self.settings.brief_time:
            if self.memory.get_kv("last_brief_date") != today:
                self.memory.set_kv("last_brief_date", today)
                brief = await self.build_evening_brief(record_disk=True)
                await self._notify_admins(brief)

    async def check_blocked_imports(self) -> None:
        """Proactively alert Admin once per newly stuck Radarr/Sonarr importBlocked item with 1-tap import button."""
        if not self._notify_blocked_imports:
            return
        seen: set[str] = set(self.memory.get_kv("alerted_blocked_imports") or [])
        newly_stuck: list[dict[str, Any]] = []
        changed = False
        for svc, tool, id_key in (
            ("radarr", "radarr_blocked_imports", "movie_id"),
            ("sonarr", "sonarr_blocked_imports", "series_id"),
        ):
            try:
                res = await self.mcp.call_tool(tool, {})
                for it in res if isinstance(res, list) else []:
                    dl_id = str(it.get("download_id") or "").strip()
                    tid = it.get(id_key)
                    if not dl_id or not tid:
                        continue
                    key = f"{svc}:{dl_id}"
                    if key in seen:
                        continue
                    seen.add(key)
                    changed = True
                    newly_stuck.append(
                        {
                            "service": svc,
                            "download_id": dl_id,
                            "target_id": int(tid),
                            "title": str(it.get("title") or "?"),
                            "release_title": str(it.get("release_title") or ""),
                            "size_gb": float(it.get("size_gb") or 0.0),
                            "messages": it.get("messages") or [],
                        }
                    )
            except Exception:  # noqa: BLE001
                continue
        if changed:
            self.memory.set_kv("alerted_blocked_imports", sorted(seen)[-200:])
        if newly_stuck:
            await self._notify_blocked_imports(newly_stuck)

    async def check_live_plex_sessions(self) -> None:
        """Send a one-time Telegram alert whenever a genuinely NEW live Plex stream starts (never from old history)."""
        if not self.memory.get_kv("plex_play_notify_enabled", True):
            return
        try:
            sessions = await self.mcp.call_tool("tautulli_active_sessions", {})
        except Exception:  # noqa: BLE001
            return
        if not isinstance(sessions, list):
            return

        current_keys: set[str] = set()
        for s in sessions:
            if not isinstance(s, dict):
                continue
            key = f"{s.get('session_key', '')}:{s.get('user', '')}:{s.get('title', '')}"
            current_keys.add(key)

        if not self._plex_sessions_seeded:
            # Seed already-active streams on boot so restarts never produce fake start alerts
            self._seen_plex_sessions = current_keys
            self._plex_sessions_seeded = True
            return

        for s in sessions:
            if not isinstance(s, dict):
                continue
            key = f"{s.get('session_key', '')}:{s.get('user', '')}:{s.get('title', '')}"
            if key in self._seen_plex_sessions:
                continue
            state = str(s.get("state") or "").lower()
            if state == "buffering":
                continue
            user = html.escape(str(s.get("user") or "?"))
            title = html.escape(str(s.get("title") or "?"))
            player = html.escape(str(s.get("player") or "?"))
            ip = html.escape(str(s.get("ip_address") or "-"))
            decision = str(s.get("transcode_decision") or "").strip()
            res = str(s.get("video_resolution") or "").strip()
            extra = " · ".join(x for x in (res, decision) if x)
            extra_line = f"\nMinőség: <code>{html.escape(extra)}</code>" if extra else ""
            await self._notify_admins(
                f"▶️ <b>RavenFlix — Új lejátszás indult!</b>\n"
                f"Felhasználó: <b>{user}</b>\n"
                f"Tartalom: <b>{title}</b>\n"
                f"Eszköz: {player}\n"
                f"IP: <code>{ip}</code>{extra_line}"
            )

        # Keep only currently active sessions so a brand-new stream later with the same key re-alerts properly
        self._seen_plex_sessions = current_keys

    async def check_completed_requests(self) -> dict[str, Any]:
        """Notify requesters on Telegram the moment their requested movie/TV show finishes downloading."""
        active = self.memory.list_active_media_requests()
        if not active:
            return {"checked": 0, "notified": 0}

        from odin.loki import _norm

        async def _safe_call(tool: str, args: dict[str, Any]) -> Any:
            try:
                return await self.mcp.call_tool(tool, args)
            except Exception:  # noqa: BLE001
                return {}

        need_movies = any(r["media_type"] == "movie" for r in active)
        need_tv = any(r["media_type"] == "tv" for r in active)

        radarr_res, sonarr_res, sonarr_q = await asyncio.gather(
            _safe_call("radarr_library", {"limit": 500}) if need_movies else asyncio.sleep(0, result={}),
            _safe_call("sonarr_library", {"limit": 200}) if need_tv else asyncio.sleep(0, result={}),
            _safe_call("sonarr_queue", {"page": 1, "page_size": 50}) if need_tv else asyncio.sleep(0, result={}),
        )

        movies_by_tmdb: dict[int, dict[str, Any]] = {}
        movies_by_norm: dict[str, dict[str, Any]] = {}
        for m in (radarr_res.get("movies") if isinstance(radarr_res, dict) else []) or []:
            if m.get("tmdb_id") is not None:
                movies_by_tmdb[int(m["tmdb_id"])] = m
            if m.get("title"):
                movies_by_norm[_norm(str(m["title"]))] = m

        series_by_norm: dict[str, dict[str, Any]] = {
            _norm(str(s.get("title") or "")): s
            for s in ((sonarr_res.get("series") if isinstance(sonarr_res, dict) else []) or [])
            if s.get("title")
        }
        active_sonarr_ids: set[int] = {
            int(q["series_id"])
            for q in ((sonarr_q.get("records") if isinstance(sonarr_q, dict) else []) or [])
            if q.get("series_id") is not None
        }

        notified = 0
        scanned_sections: set[str] = set()

        for req in active:
            ready = False
            size_gb = 0.0
            extra_info = ""

            if req["media_type"] == "movie":
                m = movies_by_tmdb.get(int(req["tmdb_id"])) or movies_by_norm.get(_norm(req["title"]))
                if m and m.get("has_file") and float(m.get("size_on_disk_gb") or 0.0) > 0:
                    ready = True
                    size_gb = float(m.get("size_on_disk_gb") or 0.0)
            else:
                s = series_by_norm.get(_norm(req["title"]))
                if s:
                    sid = int(s.get("id") or 0)
                    eps = int(s.get("episodes_on_disk") or 0)
                    sz = float(s.get("size_on_disk_gb") or 0.0)
                    # Wait until at least 1 episode is imported AND nothing for this series is still downloading
                    if eps > 0 and sz > 0 and sid not in active_sonarr_ids:
                        ready = True
                        size_gb = sz
                        extra_info = f" ({eps} rész)"

            if not ready:
                # Auto-rescue: if a TV request is >= 10 min old with 0 episodes & 0 active downloads,
                # check Prowlarr for multi-season packs (S01-S04) that Sonarr ignores!
                if (
                    req["media_type"] == "tv"
                    and self._notify_pack_rescue is not None
                    and not self.memory.get_kv(f"pack_rescued:{req['id']}")
                ):
                    s = series_by_norm.get(_norm(req["title"]))
                    sid = int(s.get("id") or 0) if s else 0
                    eps = int(s.get("episodes_on_disk") or 0) if s else 0
                    if eps == 0 and sid not in active_sonarr_ids:
                        try:
                            created_dt = datetime.fromisoformat(str(req["created_at"]))
                            age_sec = (datetime.now(created_dt.tzinfo) - created_dt).total_seconds()
                        except Exception:  # noqa: BLE001
                            age_sec = 0
                        if 600 <= age_sec <= 86400:
                            self.memory.set_kv(f"pack_rescued:{req['id']}", True)
                            try:
                                packs = await self.mcp.call_tool(
                                    "prowlarr_search",
                                    {
                                        "query": req["title"],
                                        "limit": 6,
                                        "categories": [5000],
                                        "multi_season_only": True,
                                    },
                                )
                                if isinstance(packs, list) and packs:
                                    await self._notify_pack_rescue(
                                        req["title"], req["requester_name"], packs
                                    )
                            except Exception as exc:  # noqa: BLE001
                                logger.warning("Auto pack rescue check failed for %s: %s", req["title"], exc)
                continue

            self.memory.mark_media_request_status(req["id"], "available")

            # Refresh the corresponding Plex library section once per cycle
            sec_id = "1" if req["media_type"] == "movie" else "2"
            if sec_id not in scanned_sections:
                scanned_sections.add(sec_id)
                try:
                    await self.mcp.call_tool("plex_scan_library", {"section_id": sec_id})
                except Exception:  # noqa: BLE001
                    pass

            if self._notify_user:
                icon = "🎬" if req["media_type"] == "movie" else "📺"
                prof = f" · {html.escape(req['profile_name'])}" if req.get("profile_name") else ""
                msg = (
                    f"🍿 <b>Elkészült a kérésed a RavenFlix-en!</b>\n\n"
                    f"{icon} <b>{html.escape(req['title'])} ({html.escape(req['year'])})</b>{extra_info}\n"
                    f"💾 Méret: <b>{size_gb:.2f} GB</b>{prof}\n"
                    "Jó szórakozást! 🎥"
                )
                try:
                    await self._notify_user(int(req["telegram_id"]), msg)
                    notified += 1
                except Exception as exc:  # noqa: BLE001
                    logger.warning("Failed to notify requester %s: %s", req["telegram_id"], exc)

            self.memory.log_incident(
                severity="info",
                source="huginn",
                title=f"Letöltés kész: {req['title']} ({req['requester_name']})",
                details=f"{size_gb:.2f} GB{extra_info}",
                action_taken="Requester értesítve Telegramon + Plex scan",
            )

        return {"checked": len(active), "notified": notified}

    async def run_health_sweep(self) -> dict[str, Any]:
        """Check all allowlisted containers; diagnose & auto-heal failures safely."""
        report: dict[str, Any] = {"checked": 0, "issues": [], "healed": []}
        try:
            data = await self.mcp.call_tool("list_observed_containers", {})
        except Exception as exc:  # noqa: BLE001
            logger.warning("Huginn could not query observed containers: %s", exc)
            report["error"] = str(exc)
            return report

        containers = data.get("containers") or []
        report["checked"] = len(containers)

        for c in containers:
            name = str(c.get("name") or "")
            state = str(c.get("state") or "").lower()
            status_text = str(c.get("status") or "").lower()
            can_restart = bool(c.get("can_restart"))

            is_bad = state != "running" or "unhealthy" in status_text
            if not is_bad:
                continue

            report["issues"].append({"name": name, "state": state, "status": status_text})
            if not self._can_alert(f"container:{name}", cooldown_sec=3600):
                continue

            # Gather logs for diagnosis
            logs_tail = ""
            try:
                log_res = await self.mcp.call_tool(
                    "observed_container_logs", {"container_name": name, "tail": 40}
                )
                logs_tail = str(log_res.get("logs") or "")[-1500:]
            except Exception:  # noqa: BLE001
                pass

            diagnosis = await self.brain.summarize_text(
                f"Röviden (2 mondatban, magyarul) írd le a '{name}' Docker konténer hibájának okát a log alapján:",
                logs_tail,
            ) if logs_tail else None

            action_taken = "Csak riasztás (restart nincs engedélyezve)"
            if self.settings.huginn_auto_heal and can_restart:
                skip_plex = False
                if name.lower() == "plex":
                    try:
                        sess = await self.mcp.call_tool("plex_sessions", {})
                        if int(sess.get("active_streams") or 0) > 0:
                            skip_plex = True
                            action_taken = "Plex restart kihagyva (aktív stream fut!)"
                    except Exception:  # noqa: BLE001
                        skip_plex = True
                        action_taken = "Plex restart kihagyva (stream státusz bizonytalan)"

                if not skip_plex:
                    try:
                        await self.mcp.call_tool(
                            "restart_observed_container", {"container_name": name}
                        )
                        action_taken = "Graceful restart végrehajtva"
                        report["healed"].append(name)
                    except Exception as exc:  # noqa: BLE001
                        action_taken = f"Restart sikertelen: {exc}"

            self.memory.log_incident(
                severity="warning" if name in report["healed"] else "critical",
                source="huginn",
                title=f"Konténer hiba: {name} ({state} / {status_text})",
                details=diagnosis or logs_tail[-500:],
                action_taken=action_taken,
            )

            msg_lines = [
                f"⚠️ <b>Huginn riasztás — {name}</b>",
                f"Állapot: <code>{state}</code> ({status_text})",
                f"Intézkedés: {action_taken}",
            ]
            if diagnosis:
                msg_lines.append(f"Diagnózis: {diagnosis}")
            await self._notify_admins("\n".join(msg_lines))

        return report

    async def run_watchtower_check(self) -> dict[str, Any]:
        """Inspect post-04:00 Watchtower logs and notify Admin if updates or errors happened."""
        try:
            res = await self.mcp.call_tool(
                "observed_container_logs",
                {"container_name": "watchtower", "tail": 40, "since": "2h"},
            )
            logs = str(res.get("logs") or "").strip()
        except Exception as exc:  # noqa: BLE001
            logger.warning("Watchtower check failed: %s", exc)
            return {"error": str(exc)}

        if not logs:
            return {"updated": False, "logs": ""}

        has_updates = "Found new " in logs or "Updating " in logs or "Failed=" in logs and "Failed=0" not in logs
        if has_updates:
            summary = await self.brain.summarize_text(
                "Foglald össze röviden magyarul (3-4 pontban), mit frissített a Watchtower éjjel és volt-e hiba:",
                logs,
            )
            self.memory.log_incident(
                severity="info",
                source="watchtower",
                title="Éjszakai Watchtower futás",
                details=summary or logs[-800:],
            )
            await self._notify_admins(
                "🔄 <b>Huginn — Éjszakai Watchtower jelentés</b>\n"
                + (summary or f"<pre>{logs[-900:]}</pre>")
            )
        return {"updated": has_updates}

    async def run_immich_release_check(self) -> dict[str, Any]:
        """Compare live Immich version against latest GitHub release and check breaking changes."""
        try:
            immich = await self.mcp.call_tool("immich_status", {})
            current_ver = str(immich.get("version") or "").lstrip("v").strip()
            if not current_ver:
                return {"checked": False, "reason": "Immich version unavailable"}

            gh_resp = await self._http.get(
                "https://api.github.com/repos/immich-app/immich/releases/latest",
                headers={"Accept": "application/vnd.github+json", "User-Agent": "Odin-Homelab/1.0"},
            )
            if gh_resp.status_code != 200:
                return {"checked": False, "status_code": gh_resp.status_code}
            rel = gh_resp.json()
            latest_tag = str(rel.get("tag_name") or "").strip()
            latest_ver = latest_tag.lstrip("v")
            body = str(rel.get("body") or "")
            url = str(rel.get("html_url") or "")

            if not latest_ver or latest_ver == current_ver:
                return {"checked": True, "current": current_ver, "latest": latest_ver, "update": False}

            last_notified = self.memory.get_kv("immich_last_notified_tag")
            if last_notified == latest_tag:
                return {"checked": True, "current": current_ver, "latest": latest_ver, "already_notified": True}

            has_breaking = "breaking" in body.lower()
            ai_summary = await self.brain.summarize_text(
                "Elemezd magyarul (max 5 rövid pontban) ezt az Immich release note-ot: "
                "van-e benne BREAKING CHANGE, kell-e docker-compose.yml vagy .env módosítás frissítés előtt?",
                body[:6000],
            )
            self.memory.set_kv("immich_last_notified_tag", latest_tag)
            self.memory.log_incident(
                severity="warning" if has_breaking else "info",
                source="immich-guard",
                title=f"Új Immich kiadás: v{current_ver} → {latest_tag}",
                details=ai_summary or ("Breaking change említve!" if has_breaking else "Új verzió elérhető."),
            )

            flag = "🚨 <b>BREAKING CHANGE gyanús!</b>" if has_breaking else "✅ Első ránézésre nincs breaking change."
            msg = (
                f"📸 <b>Huginn — Immich Frissítés Őr</b>\n"
                f"Jelenlegi: <code>v{current_ver}</code> → Új: <code>{latest_tag}</code>\n"
                f"{flag}\n"
                + (f"\n{ai_summary}\n" if ai_summary else "")
                + (f"\nRelease: {url}" if url else "")
            )
            await self._notify_admins(msg)
            return {"checked": True, "current": current_ver, "latest": latest_ver, "update": True}
        except Exception as exc:  # noqa: BLE001
            logger.warning("Immich release check failed: %s", exc)
            return {"checked": False, "error": str(exc)}

    async def build_evening_brief(self, record_disk: bool = False) -> str:
        """Assemble the crisp 20:00 Hungarian Executive Briefing."""
        tz = ZoneInfo(self.settings.tz)
        date_str = datetime.now(tz).strftime("%Y.%m.%d. %H:%M")

        overview: dict[str, Any] = {}
        containers_data: dict[str, Any] = {}
        try:
            overview = await self.mcp.call_tool("media_server_overview", {})
        except Exception as exc:  # noqa: BLE001
            overview = {"error": str(exc)}

        try:
            containers_data = await self.mcp.call_tool("list_observed_containers", {})
        except Exception as exc:  # noqa: BLE001
            containers_data = {"error": str(exc)}

        services = overview.get("services") or {}
        up_svcs = [k for k, v in services.items() if isinstance(v, dict) and v.get("reachable")]
        down_svcs = [k for k, v in services.items() if isinstance(v, dict) and not v.get("reachable")]

        containers = containers_data.get("containers") or []
        bad_containers = [
            c["name"]
            for c in containers
            if str(c.get("state", "")).lower() != "running"
            or "unhealthy" in str(c.get("status", "")).lower()
        ]

        # Disk stats + optional snapshot
        disks = _extract_disk_stats(overview)
        if record_disk and (disks["pool_free_gb"] is not None or disks["ssd_free_gb"] is not None):
            self.memory.record_disk_snapshot(
                disks["pool_free_gb"],
                disks["pool_total_gb"],
                disks["ssd_free_gb"],
                disks["ssd_total_gb"],
            )
        trend = self.memory.get_disk_trend(days=7)

        lines = [f"🦉 <b>ODIN — Esti Briefing ({date_str})</b>", ""]

        # 1. Services & Containers
        if not down_svcs and not bad_containers:
            lines.append(
                f"✅ <b>Rendszer:</b> {len(up_svcs)}/{len(services)} API és "
                f"{len(containers)}/{len(containers)} konténer zöld."
            )
        else:
            lines.append(
                f"⚠️ <b>Rendszer:</b> {len(up_svcs)}/{len(services)} API zöld"
                + (f" | Hibás API: {', '.join(down_svcs)}" if down_svcs else "")
                + (f" | Konténer gond: {', '.join(bad_containers)}" if bad_containers else "")
            )

        # 2. Disk Space
        if disks["pool_free_gb"] is not None and disks["pool_total_gb"]:
            used_pct = (1.0 - disks["pool_free_gb"] / disks["pool_total_gb"]) * 100
            delta = trend.get("pool_free_delta_gb")
            delta_str = f" ({delta:+.1f} GB / 7 nap)" if delta is not None and trend.get("samples", 0) > 1 else ""
            warn = " 🚨" if used_pct >= self.settings.disk_warn_pct else ""
            lines.append(
                f"💾 <b>Média pool:</b> {disks['pool_free_gb']:.1f} GB szabad / "
                f"{disks['pool_total_gb']:.0f} GB ({used_pct:.1f}%){delta_str}{warn}"
            )
        if disks["ssd_free_gb"] is not None and disks["ssd_total_gb"]:
            ssd_pct = (1.0 - disks["ssd_free_gb"] / disks["ssd_total_gb"]) * 100
            lines.append(
                f"🖥️ <b>Rendszer SSD:</b> {disks['ssd_free_gb']:.1f} GB szabad / "
                f"{disks['ssd_total_gb']:.0f} GB ({ssd_pct:.1f}%)"
            )

        # 3. Plex + qBittorrent + Seerr quick line
        plex_sum = (services.get("plex") or {}).get("summary") or {}
        qbit_sum = (services.get("qbittorrent") or {}).get("summary") or {}
        seerr_sum = (services.get("seerr") or {}).get("summary") or {}
        immich_sum = (services.get("immich") or {}).get("summary") or {}

        active_streams = plex_sum.get("active_streams", 0)
        qbit_states = qbit_sum.get("torrents_by_state") or {}
        missing_files = qbit_states.get("missingFiles", 0)
        pending_reqs = (seerr_sum.get("requests") or {}).get("pending", 0)
        open_issues = (seerr_sum.get("issues") or {}).get("open", 0)

        lines.append(
            f"🎬 <b>RavenFlix:</b> {active_streams} aktív stream | "
            f"<b>Seerr:</b> {pending_reqs} függő kérés, {open_issues} nyitott hiba"
        )
        lines.append(
            f"🧲 <b>qBittorrent:</b> {qbit_sum.get('total_torrents', '?')} torrent"
            + (f" (⚠️ {missing_files} missingFiles)" if missing_files else "")
            + (f" | <b>Immich:</b> {immich_sum.get('version', '?')}" if immich_sum else "")
        )

        # 4. Arr warnings summary
        warnings: list[str] = []
        for arr_key in ("radarr", "sonarr", "prowlarr"):
            hw = ((services.get(arr_key) or {}).get("summary") or {}).get("health_warnings") or []
            for w in hw:
                warnings.append(f"{arr_key.title()}: {w.get('message')}")
        if warnings:
            lines.append("")
            lines.append("⚠️ <b>Figyelmeztetések:</b>")
            for w in warnings[:4]:
                lines.append(f"• {w}")

        return "\n".join(lines)

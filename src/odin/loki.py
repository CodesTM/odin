"""Loki — Guarded Media Cleaner & Storage Curator sub-agent under Odin.

Safety invariants ("Loki's Chains"):
- NEVER deletes without an explicit Admin approval click (Telegram or Web UI).
- ALWAYS pairs Radarr/Sonarr items with matching qBittorrent torrents (hardlink-aware).
- ALWAYS flags torrents with ratio < 1.0 for nCore HnR awareness.
- NEVER touches Immich (Immich remains 100% read-only).
"""

from __future__ import annotations

import asyncio
import html
import logging
import re
import secrets
import unicodedata
from typing import Any, Awaitable, Callable

from odin.mcp_hub import MCPHub
from odin.memory import MuninnMemory

logger = logging.getLogger("odin.loki")

SendPlanFn = Callable[[str, dict[str, Any]], Awaitable[None]]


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
            if (path in ("/movies", "/tv", "/downloads") or path.startswith("/downloads")) and pool_total is None:
                pool_free = d.get("free_gb")
                pool_total = d.get("total_gb")
    return {
        "ssd_free_gb": ssd_free,
        "ssd_total_gb": ssd_total,
        "pool_free_gb": pool_free,
        "pool_total_gb": pool_total,
    }


def _norm(text: str) -> str:
    """Accent-insensitive, punctuation-stripped lowercase normalizer for matching titles."""
    nfkd = unicodedata.normalize("NFKD", text or "")
    ascii_only = "".join(ch for ch in nfkd if not unicodedata.combining(ch))
    return re.sub(r"[^a-z0-9]+", " ", ascii_only.lower()).strip()


def _tokens_match(query: str, candidate: str) -> bool:
    q_norm = _norm(query)
    c_norm = _norm(candidate)
    if not q_norm or not c_norm:
        return False
    if q_norm in c_norm:
        return True
    q_words = [w for w in q_norm.split() if len(w) >= 3]
    if not q_words:
        return False
    return all(w in c_norm for w in q_words)


class LokiCleaner:
    """Plans, audits, and (only after explicit Admin approval) executes media cleanup."""

    def __init__(self, mcp_hub: MCPHub, memory: MuninnMemory) -> None:
        self.mcp = mcp_hub
        self.memory = memory
        self._notify_plan: SendPlanFn | None = None

    def attach_notifier(self, fn: SendPlanFn) -> None:
        self._notify_plan = fn

    def _save_plan(self, plan: dict[str, Any]) -> str:
        plan_id = secrets.token_hex(4)
        plan["plan_id"] = plan_id
        plan["status"] = "pending"
        self.memory.set_kv(f"loki_plan:{plan_id}", plan)
        recent = self.memory.get_kv("loki_recent_plans") or []
        recent = [plan_id] + [p for p in recent if p != plan_id]
        self.memory.set_kv("loki_recent_plans", recent[:15])
        return plan_id

    def get_plan(self, plan_id: str) -> dict[str, Any] | None:
        val = self.memory.get_kv(f"loki_plan:{plan_id}")
        return val if isinstance(val, dict) else None

    def list_pending_plans(self) -> list[dict[str, Any]]:
        ids = self.memory.get_kv("loki_recent_plans") or []
        out = []
        for pid in ids:
            p = self.get_plan(pid)
            if p and p.get("status") == "pending":
                out.append(p)
        return out

    def cancel_plan(self, plan_id: str) -> dict[str, Any]:
        plan = self.get_plan(plan_id)
        if not plan:
            return {"ok": False, "error": "Plan not found."}
        plan["status"] = "cancelled"
        self.memory.set_kv(f"loki_plan:{plan_id}", plan)
        return {"ok": True, "plan_id": plan_id, "status": "cancelled"}

    async def storage_audit(self) -> dict[str, Any]:
        """Produce a crisp storage breakdown of largest movies, shows, and broken torrents."""
        overview = await self.mcp.call_tool("media_server_overview", {})
        disks = _extract_disk_stats(overview)

        top_movies: list[dict[str, Any]] = []
        try:
            m_info = await self.mcp.call_tool(
                "tautulli_library_media_info",
                {"section_id": "1", "length": 10, "order_column": "file_size", "order_dir": "desc"},
            )
            top_movies = m_info.get("items") or []
        except Exception:  # noqa: BLE001
            pass

        top_series: list[dict[str, Any]] = []
        try:
            s_lib = await self.mcp.call_tool("sonarr_library", {"limit": 100})
            series = s_lib.get("series") or []
            top_series = sorted(
                series, key=lambda x: float(x.get("size_on_disk_gb") or 0), reverse=True
            )[:10]
        except Exception:  # noqa: BLE001
            pass

        missing_torrents: list[dict[str, Any]] = []
        try:
            errored = await self.mcp.call_tool(
                "qbit_torrents", {"state_filter": "errored", "limit": 50}
            )
            missing_torrents = [
                t for t in (errored.get("torrents") or []) if t.get("state") == "missingFiles"
            ]
        except Exception:  # noqa: BLE001
            pass

        return {
            "disks": disks,
            "top_movies": top_movies[:8],
            "top_sonarr_series": top_series[:8],
            "missing_files_torrents_count": len(missing_torrents),
        }

    async def prepare_delete_plan(
        self,
        query: str,
        *,
        send_telegram_buttons: bool = True,
        owner_telegram_id: int | None = None,
        owner_name: str = "",
        media_request_id: int | None = None,
    ) -> dict[str, Any]:
        """Find matching Radarr movies, Sonarr series, and qBittorrent torrents; create a pending plan."""
        q = query.strip()
        if not q:
            raise ValueError("Add meg a törlendő film vagy sorozat nevét!")

        matched_movies: list[dict[str, Any]] = []
        matched_series: list[dict[str, Any]] = []
        matched_torrents: list[dict[str, Any]] = []

        # 0. Build bilingual search terms (original query + English/canonical titles via Seerr/TMDB)
        bilingual_terms: list[str] = [q]
        try:
            seerr_hits = await self.mcp.call_tool("seerr_search", {"query": q, "limit": 3})
            if isinstance(seerr_hits, list):
                for h in seerr_hits[:2]:
                    t = str(h.get("title") or "").strip()
                    if t and _norm(t) != _norm(q) and t not in bilingual_terms:
                        bilingual_terms.append(t)
        except Exception:  # noqa: BLE001
            pass

        # 1. Search Radarr library (matches Hungarian OR English canonical title)
        try:
            r_lib = await self.mcp.call_tool("radarr_library", {"limit": 500})
            for m in r_lib.get("movies") or []:
                mtitle = str(m.get("title") or "")
                if any(_tokens_match(term, mtitle) for term in bilingual_terms):
                    matched_movies.append(
                        {
                            "id": m["id"],
                            "title": m["title"],
                            "year": m.get("year"),
                            "size_gb": float(m.get("size_on_disk_gb") or 0.0),
                        }
                    )
        except Exception as exc:  # noqa: BLE001
            logger.warning("Loki Radarr lookup failed: %s", exc)

        # 2. Search Sonarr library (matches Hungarian OR English canonical title)
        try:
            s_lib = await self.mcp.call_tool("sonarr_library", {"limit": 200})
            for s in s_lib.get("series") or []:
                stitle = str(s.get("title") or "")
                if any(_tokens_match(term, stitle) for term in bilingual_terms):
                    matched_series.append(
                        {
                            "id": s["id"],
                            "title": s["title"],
                            "year": s.get("year"),
                            "episodes": s.get("episodes_on_disk", 0),
                            "size_gb": float(s.get("size_on_disk_gb") or 0.0),
                        }
                    )
        except Exception as exc:  # noqa: BLE001
            logger.warning("Loki Sonarr lookup failed: %s", exc)

        # 3. Search qBittorrent torrents matching query, bilingual canonical titles, OR matched Arr titles
        search_terms = list(bilingual_terms)
        search_terms.extend(m["title"] for m in matched_movies)
        search_terms.extend(s["title"] for s in matched_series)

        try:
            q_res = await self.mcp.call_tool("qbit_torrents", {"state_filter": "all", "limit": 500})
            seen_hashes: set[str] = set()
            for t in q_res.get("torrents") or []:
                tname = str(t.get("name") or "")
                thash = str(t.get("hash") or "")
                if not thash or thash in seen_hashes:
                    continue
                if any(_tokens_match(term, tname) for term in search_terms):
                    seen_hashes.add(thash)
                    matched_torrents.append(
                        {
                            "hash": thash,
                            "name": tname,
                            "size_gb": float(t.get("size_gb") or 0.0),
                            "ratio": float(t.get("ratio") or 0.0),
                            "state": t.get("state"),
                        }
                    )
        except Exception as exc:  # noqa: BLE001
            logger.warning("Loki qBit lookup failed: %s", exc)

        if not matched_movies and not matched_series and not matched_torrents:
            return {
                "found": False,
                "query": q,
                "message": f"Loki nem talált semmit erre: '{q}' (Radarr / Sonarr / qBittorrent).",
            }

        # Guard against overly broad matches (e.g. "the" matching 50 items)
        if len(matched_movies) > 5 or len(matched_series) > 5 or len(matched_torrents) > 10:
            return {
                "found": False,
                "query": q,
                "message": (
                    f"Túl sok találat ({len(matched_movies)} film, {len(matched_series)} sorozat, "
                    f"{len(matched_torrents)} torrent) — kérlek adj meg pontosabb címet!"
                ),
            }

        arr_gb = sum(m["size_gb"] for m in matched_movies) + sum(s["size_gb"] for s in matched_series)
        qbit_gb = sum(t["size_gb"] for t in matched_torrents if t.get("state") != "missingFiles")
        # Hardlinks share blocks, so estimated actual freed space is max(arr_gb, qbit_gb)
        est_freed = round(max(arr_gb, qbit_gb), 2)
        low_ratio = [t for t in matched_torrents if t.get("ratio", 0.0) < 1.0 and t.get("state") != "missingFiles"]

        plan: dict[str, Any] = {
            "kind": "media",
            "query": q,
            "movies": matched_movies,
            "series": matched_series,
            "torrents": matched_torrents,
            "delete_files": True,
            "estimated_freed_gb": est_freed,
            "hnr_warning_count": len(low_ratio),
            "owner_telegram_id": owner_telegram_id,
            "owner_name": owner_name,
            "media_request_id": media_request_id,
        }
        plan_id = self._save_plan(plan)

        if send_telegram_buttons and self._notify_plan and owner_telegram_id is None:
            await self._notify_plan(self.format_plan_html(plan), self.plan_markup(plan_id))

        return {
            "found": True,
            "plan_id": plan_id,
            "status": "awaiting_admin_confirmation",
            "estimated_freed_gb": est_freed,
            "movies": matched_movies,
            "series": matched_series,
            "torrents": matched_torrents,
            "hnr_warning_count": len(low_ratio),
            "message": "Loki elkészítette a törlési tervet és elküldte jóváhagyásra Telegramon (és a Web UI-ban)!",
        }

    async def prepare_missing_torrents_plan(
        self, *, send_telegram_buttons: bool = True
    ) -> dict[str, Any]:
        """Prepare a safe cleanup plan removing ONLY missingFiles torrent entries from qBittorrent."""
        errored = await self.mcp.call_tool(
            "qbit_torrents", {"state_filter": "errored", "limit": 50}
        )
        missing = [
            {
                "hash": t["hash"],
                "name": t["name"],
                "size_gb": float(t.get("size_gb") or 0.0),
                "ratio": float(t.get("ratio") or 0.0),
                "state": t.get("state"),
            }
            for t in (errored.get("torrents") or [])
            if t.get("state") == "missingFiles"
        ][:10]

        if not missing:
            return {"found": False, "message": "✅ Nincs egyetlen missingFiles torrent sem a qBittorrentben!"}

        plan: dict[str, Any] = {
            "kind": "missing_torrents",
            "query": "missingFiles",
            "movies": [],
            "series": [],
            "torrents": missing,
            "delete_files": False,
            "estimated_freed_gb": 0.0,
            "hnr_warning_count": len([t for t in missing if t["ratio"] < 1.0]),
        }
        plan_id = self._save_plan(plan)

        if send_telegram_buttons and self._notify_plan:
            await self._notify_plan(self.format_plan_html(plan), self.plan_markup(plan_id))

        return {"found": True, "plan_id": plan_id, "count": len(missing)}

    @staticmethod
    def plan_markup(plan_id: str) -> dict[str, Any]:
        return {
            "inline_keyboard": [
                [
                    {"text": "🔥 Loki: Törölheted!", "callback_data": f"loki_go:{plan_id}"},
                    {"text": "❌ Mégse", "callback_data": f"loki_no:{plan_id}"},
                ]
            ]
        }

    @staticmethod
    def format_plan_html(plan: dict[str, Any]) -> str:
        lines = [
            f"😈 <b>LOKI — Törlési Terv (#{plan['plan_id']})</b>",
            f"Keresés: <code>{html.escape(str(plan['query']))}</code>",
            "",
        ]
        if plan["movies"]:
            lines.append("🎬 <b>Radarr filmek (fájlokkal):</b>")
            for m in plan["movies"]:
                lines.append(f"• {html.escape(m['title'])} ({m.get('year', '')}) — <b>{m['size_gb']} GB</b>")
        if plan["series"]:
            lines.append("📺 <b>Sonarr sorozatok (fájlokkal):</b>")
            for s in plan["series"]:
                lines.append(
                    f"• {html.escape(s['title'])} ({s.get('episodes', 0)} rész) — <b>{s['size_gb']} GB</b>"
                )
        if plan["torrents"]:
            mode = "fájlokkal együtt" if plan.get("delete_files") else "csak listából"
            lines.append(f"🧲 <b>qBittorrent torrentek ({mode}):</b>")
            for t in plan["torrents"]:
                warn = " ⚠️" if t.get("ratio", 0) < 1.0 else ""
                lines.append(
                    f"• {html.escape(t['name'][:55])} — {t['size_gb']} GB (ratio: {t['ratio']}{warn})"
                )

        lines.append("")
        lines.append(f"💾 Becsült felszabaduló hely: <b>~{plan['estimated_freed_gb']} GB</b>")
        if plan.get("hnr_warning_count"):
            lines.append(
                f"⚠️ <b>nCore HnR figyelmeztetés:</b> {plan['hnr_warning_count']} torrent ratioja &lt; 1.0 — "
                "csak akkor hagyd jóvá, ha lejárt a 48 órás seed!"
            )
        return "\n".join(lines)

    async def execute_plan(self, plan_id: str, approved_by: str) -> dict[str, Any]:
        """Execute an Admin-approved Loki cleanup plan and measure exact freed GB."""
        plan = self.get_plan(plan_id)
        if not plan:
            raise ValueError(f"Loki plan #{plan_id} not found.")
        if plan.get("status") != "pending":
            return {"ok": False, "status": plan.get("status"), "message": "Ez a terv már fel lett dolgozva."}

        # Measure disk free space BEFORE deletion
        before_free: float | None = None
        try:
            ov = await self.mcp.call_tool("media_server_overview", {})
            before_free = _extract_disk_stats(ov).get("pool_free_gb")
        except Exception:  # noqa: BLE001
            pass

        deleted_items: list[str] = []
        errors: list[str] = []

        for m in plan.get("movies") or []:
            try:
                await self.mcp.call_tool(
                    "radarr_delete_movie",
                    {"movie_id": int(m["id"]), "confirm_title": m["title"], "delete_files": True},
                )
                deleted_items.append(f"Radarr: {m['title']} ({m['size_gb']} GB)")
            except Exception as exc:  # noqa: BLE001
                errors.append(f"Radarr {m['title']}: {exc}")

        for s in plan.get("series") or []:
            try:
                await self.mcp.call_tool(
                    "sonarr_delete_series",
                    {"series_id": int(s["id"]), "confirm_title": s["title"], "delete_files": True},
                )
                deleted_items.append(f"Sonarr: {s['title']} ({s['size_gb']} GB)")
            except Exception as exc:  # noqa: BLE001
                errors.append(f"Sonarr {s['title']}: {exc}")

        torrents = plan.get("torrents") or []
        if torrents:
            hashes = [t["hash"] for t in torrents]
            try:
                await self.mcp.call_tool(
                    "qbit_delete_torrents",
                    {
                        "hashes": hashes,
                        "confirm_count": len(hashes),
                        "delete_files": bool(plan.get("delete_files", True)),
                    },
                )
                deleted_items.append(f"qBittorrent: {len(hashes)} torrent törölve")
            except Exception as exc:  # noqa: BLE001
                errors.append(f"qBittorrent: {exc}")

        # Refresh Plex libraries so deleted items vanish immediately
        for sec_id in ("1", "2"):
            try:
                if (sec_id == "1" and plan.get("movies")) or (sec_id == "2" and plan.get("series")):
                    await self.mcp.call_tool("plex_scan_library", {"section_id": sec_id})
            except Exception:  # noqa: BLE001
                pass

        # Wait for MergerFS / qBittorrent async unlink to settle before reading after_free_gb
        est_freed = float(plan.get("estimated_freed_gb") or 0.0)
        after_free: float | None = before_free
        prev_sample: float | None = before_free
        for _ in range(5):
            await asyncio.sleep(3.0)
            try:
                ov_after = await self.mcp.call_tool("media_server_overview", {})
                cur = _extract_disk_stats(ov_after).get("pool_free_gb")
                if cur is not None:
                    after_free = cur
                    if prev_sample is not None and before_free is not None:
                        gained = cur - before_free
                        delta = cur - prev_sample
                        # Stop polling early once full expected size is freed or disk stopped changing after gaining
                        if (est_freed > 0 and gained >= est_freed * 0.9) or (gained > 0.5 and abs(delta) < 0.05):
                            break
                    prev_sample = cur
            except Exception:  # noqa: BLE001
                break

        actual_freed = (
            round(after_free - before_free, 2)
            if (before_free is not None and after_free is not None)
            else None
        )
        freed_display = actual_freed if (actual_freed is not None and actual_freed >= est_freed * 0.5) else est_freed

        plan["status"] = "executed" if not errors else "partial"
        plan["approved_by"] = approved_by
        plan["actual_freed_gb"] = actual_freed
        plan["estimated_freed_gb"] = est_freed
        self.memory.set_kv(f"loki_plan:{plan_id}", plan)
        if plan.get("media_request_id") is not None and not errors:
            self.memory.mark_media_request_status(int(plan["media_request_id"]), "deleted")

        self.memory.log_incident(
            severity="info",
            source="loki",
            title=f"Loki törlés végrehajtva (#{plan_id}): {plan['query']}",
            details="; ".join(deleted_items + errors),
            action_taken=f"Jóváhagyta: {approved_by} | Felszabadult: ~{freed_display} GB (mért: {actual_freed} GB)",
        )

        return {
            "ok": len(errors) == 0,
            "plan_id": plan_id,
            "deleted": deleted_items,
            "errors": errors,
            "before_free_gb": before_free,
            "after_free_gb": after_free,
            "actual_freed_gb": actual_freed,
            "estimated_freed_gb": est_freed,
        }

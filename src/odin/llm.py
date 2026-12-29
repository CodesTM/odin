"""Pluggable LLM Brain for Odin 1.0 (Google Gemini REST + OpenAI-compatible REST).

Supports full multi-turn MCP tool calling + built-in Muninn memory tools.
"""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

import httpx

from odin.config import OdinSettings
from odin.loki import LokiCleaner
from odin.mcp_hub import DiscoveredTool, MCPHub
from odin.memory import MuninnMemory

logger = logging.getLogger("odin.llm")

MAX_TOOL_ROUNDS = 8
TRANSIENT_HTTP_STATUSES = frozenset({429, 500, 502, 503, 504})

# Destructive or high-impact MCP tools are NEVER callable directly by the LLM; gated via Loki / Admin buttons!
BLOCKED_DIRECT_MCP_TOOLS = frozenset(
    {
        "radarr_delete_movie",
        "sonarr_delete_series",
        "qbit_delete_torrents",
        "prowlarr_grab_to_qbit",
        "radarr_manual_import",
        "sonarr_manual_import",
        "remove_app",
    }
)

BUILTIN_MUNINN_TOOLS: list[dict[str, Any]] = [
    {
        "name": "loki_prepare_delete",
        "description": (
            "Delegate media deletion to Loki. Searches Radarr, Sonarr, and matching qBittorrent "
            "torrents (hardlink-aware), checks seed ratios for nCore HnR, and sends an approval "
            "button to Admin. NEVER deletes until Admin clicks approve."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Movie or TV series title to prepare for deletion (e.g. 'The Vampire Diaries' or 'Westworld').",
                }
            },
            "required": ["query"],
        },
    },
    {
        "name": "loki_prepare_missing_torrents",
        "description": "Ask Loki to prepare a cleanup plan for broken missingFiles torrents in qBittorrent (awaits Admin confirmation button).",
        "parameters": {"type": "object", "properties": {}},
    },
    {
        "name": "loki_storage_audit",
        "description": "Ask Loki for a storage audit showing disk free space, largest movies/series, and broken missingFiles torrents.",
        "parameters": {"type": "object", "properties": {}},
    },
    {
        "name": "muninn_remember",
        "description": "Save a persistent rule, preference, or fact to Odin's Muninn long-term memory.",
        "parameters": {
            "type": "object",
            "properties": {
                "content": {
                    "type": "string",
                    "description": "The rule or preference to remember (e.g. 'Always prefer 4K for movies').",
                },
                "category": {
                    "type": "string",
                    "description": "Category such as 'rule', 'preference', 'media', or 'ops'.",
                },
            },
            "required": ["content"],
        },
    },
    {
        "name": "muninn_list_memories",
        "description": "List all saved rules and preferences currently stored in Muninn memory.",
        "parameters": {"type": "object", "properties": {}},
    },
    {
        "name": "muninn_list_requests",
        "description": "List media requests submitted via Ratatoskr (tracks who requested each movie/TV show and per-user totals).",
        "parameters": {
            "type": "object",
            "properties": {
                "limit": {
                    "type": "integer",
                    "description": "Max number of recent requests to return (default 30).",
                }
            },
        },
    },
    {
        "name": "muninn_forget",
        "description": "Delete a saved memory item from Muninn by its numeric ID.",
        "parameters": {
            "type": "object",
            "properties": {
                "memory_id": {"type": "integer", "description": "ID of the memory to delete."}
            },
            "required": ["memory_id"],
        },
    },
]


def sanitize_schema_for_gemini(schema: Any) -> dict[str, Any]:
    """Convert standard JSON Schema (from FastMCP/Pydantic) into Gemini-compatible OpenAPI schema."""
    if not isinstance(schema, dict):
        return {"type": "OBJECT", "properties": {}}

    # Unwrap anyOf / oneOf with null (Pydantic Optional[T])
    for union_key in ("anyOf", "oneOf"):
        if union_key in schema and isinstance(schema[union_key], list):
            non_null = [
                s for s in schema[union_key] if isinstance(s, dict) and s.get("type") != "null"
            ]
            has_null = any(isinstance(s, dict) and s.get("type") == "null" for s in schema[union_key])
            chosen = sanitize_schema_for_gemini(non_null[0]) if non_null else {"type": "STRING"}
            if has_null:
                chosen["nullable"] = True
            if "description" in schema and "description" not in chosen:
                chosen["description"] = str(schema["description"])
            return chosen

    raw_type = schema.get("type", "object")
    if isinstance(raw_type, list):
        non_null_types = [t for t in raw_type if t != "null"]
        raw_type = non_null_types[0] if non_null_types else "string"

    type_map = {
        "object": "OBJECT",
        "string": "STRING",
        "integer": "INTEGER",
        "number": "NUMBER",
        "boolean": "BOOLEAN",
        "array": "ARRAY",
    }
    g_type = type_map.get(str(raw_type).lower(), "STRING")
    out: dict[str, Any] = {"type": g_type}

    if "description" in schema and schema["description"]:
        out["description"] = str(schema["description"])
    if "enum" in schema and isinstance(schema["enum"], list) and g_type == "STRING":
        out["enum"] = [str(x) for x in schema["enum"]]

    if g_type == "OBJECT":
        props = schema.get("properties")
        if isinstance(props, dict) and props:
            out["properties"] = {
                k: sanitize_schema_for_gemini(v) for k, v in props.items()
            }
            req = schema.get("required")
            if isinstance(req, list):
                valid_req = [r for r in req if r in out["properties"]]
                if valid_req:
                    out["required"] = valid_req
        else:
            out["properties"] = {}
    elif g_type == "ARRAY":
        items = schema.get("items")
        out["items"] = (
            sanitize_schema_for_gemini(items)
            if isinstance(items, dict)
            else {"type": "STRING"}
        )

    return out


class OdinBrain:
    """Provider-agnostic LLM orchestrator backed by MCPHub and MuninnMemory."""

    def __init__(
        self,
        settings: OdinSettings,
        mcp_hub: MCPHub,
        memory: MuninnMemory,
        loki: LokiCleaner | None = None,
    ) -> None:
        self.settings = settings
        self.mcp = mcp_hub
        self.memory = memory
        self.loki = loki
        self._client = httpx.AsyncClient(timeout=60.0)

    async def aclose(self) -> None:
        await self._client.aclose()

    def _build_system_prompt(self) -> str:
        now_local = datetime.now(ZoneInfo(self.settings.tz)).strftime("%Y-%m-%d %H:%M %Z")
        memories_block = self.memory.format_memories_for_prompt()
        return (
            "Te vagy ODIN, az OpenMediaVault / RavenFlix otthoni szerver Fő Agentje és karmestere.\n"
            f"Aktuális helyi idő: {now_local}\n"
            "Stílusod: tömör, pontos, magyar nyelvű, gyakorlatias, nulla felesleges körítés.\n"
            "Szabályaid:\n"
            "- Használd az MCP eszközeidet valós adatok lekérésére — soha ne találj ki adatot vagy státuszt!\n"
            "- Soha ne indítsd újra a Plexet, ha aktív stream fut rajta, hacsak az Admin kifejezetten nem kéri.\n"
            "- Ha az Admin egy tartós preferenciát vagy szabályt mond, mentsd el a `muninn_remember` eszközzel.\n"
            "- Ha az Admin filmet, sorozatot vagy torrentet akar törölni, MINDIG a `loki_prepare_delete` (vagy `loki_prepare_missing_torrents`) eszközt hívd meg — Loki összeállítja a tervet és jóváhagyó gombot küld neki!\n"
            "- Mindig röviden, átlátható pontokban válaszolj.\n\n"
            f"Muninn tartós memória (mentett szabályok):\n{memories_block}"
        )

    def _collect_tools(self) -> list[dict[str, Any]]:
        tools: list[dict[str, Any]] = list(BUILTIN_MUNINN_TOOLS)
        for t in self.mcp.list_tools():
            if t.tool_name in BLOCKED_DIRECT_MCP_TOOLS:
                continue
            tools.append(
                {
                    "name": t.tool_name,
                    "description": t.description or f"MCP tool {t.tool_name} ({t.server_name})",
                    "parameters": t.input_schema,
                }
            )
        return tools

    async def _execute_tool(self, name: str, args: dict[str, Any]) -> Any:
        if name == "loki_prepare_delete":
            if self.loki is None:
                return {"error": "Loki module is not attached."}
            return await self.loki.prepare_delete_plan(str(args.get("query", "")))
        if name == "loki_prepare_missing_torrents":
            if self.loki is None:
                return {"error": "Loki module is not attached."}
            return await self.loki.prepare_missing_torrents_plan()
        if name == "loki_storage_audit":
            if self.loki is None:
                return {"error": "Loki module is not attached."}
            return await self.loki.storage_audit()
        if name == "muninn_remember":
            return self.memory.add_memory(
                content=str(args.get("content", "")),
                category=str(args.get("category", "rule")),
            )
        if name == "muninn_list_memories":
            return self.memory.list_memories()
        if name == "muninn_list_requests":
            lim = max(1, min(int(args.get("limit") or 30), 100))
            return {
                "stats": self.memory.request_stats_by_user(),
                "requests": self.memory.list_media_requests(limit=lim),
            }
        if name == "muninn_forget":
            ok = self.memory.delete_memory(int(args["memory_id"]))
            return {"deleted": ok, "memory_id": args["memory_id"]}
        return await self.mcp.call_tool(name, args)

    async def chat(self, session_id: str, user_message: str) -> str:
        """Process a user message with full MCP tool-calling and Muninn memory."""
        if not self.settings.llm_enabled:
            return (
                "Az LLM 'Agy' jelenleg nincs bekapcsolva (hiányzik az `LLM_API_KEY` a `.env`-ből). "
                "A Huginn őrszem, az esti brief, a `/status`, `/brief`, `/request`, `/remember` parancsok "
                "és a Web Dashboard ettől függetlenül 100%-osan működnek!"
            )

        history = self.memory.recent_chat(session_id, limit=10)
        self.memory.append_chat(session_id, "user", user_message)

        try:
            if self.settings.llm_provider.lower() == "gemini":
                reply = await self._chat_gemini(history, user_message)
            else:
                reply = await self._chat_openai_compatible(history, user_message)
        except Exception as exc:  # noqa: BLE001
            logger.exception("LLM chat failed")
            reply = f"Hiba történt az LLM hívás közben: {exc}"

        self.memory.append_chat(session_id, "assistant", reply)
        return reply

    def _gemini_model_chain(self) -> list[str]:
        chain = [self.settings.llm_model.strip()]
        for part in self.settings.llm_fallback_models.split(","):
            m = part.strip()
            if m and m not in chain:
                chain.append(m)
        return [m for m in chain if m]

    async def _gemini_post_with_fallback(self, payload: dict[str, Any]) -> httpx.Response:
        """Call Gemini generateContent with short backoff retry and automatic fallback models."""
        models = self._gemini_model_chain()
        last_err: str = "No Gemini models configured."

        for m_idx, model in enumerate(models):
            url = (
                f"https://generativelanguage.googleapis.com/v1beta/models/"
                f"{model}:generateContent"
            )
            attempts = 2 if m_idx == 0 else 1
            for attempt in range(attempts):
                try:
                    resp = await self._client.post(
                        url, params={"key": self.settings.llm_api_key}, json=payload
                    )
                except httpx.RequestError as exc:
                    last_err = f"Gemini connection error on {model}: {exc.__class__.__name__}"
                    if attempt + 1 < attempts:
                        await asyncio.sleep(1.2)
                        continue
                    break

                if resp.status_code < 400:
                    if m_idx > 0:
                        logger.info("Gemini fallback succeeded with model '%s'", model)
                    return resp

                last_err = f"Gemini API HTTP {resp.status_code}: {resp.text[:400]}"
                if resp.status_code in TRANSIENT_HTTP_STATUSES:
                    logger.warning(
                        "Gemini model '%s' returned HTTP %s (attempt %d/%d) — retrying/falling back",
                        model,
                        resp.status_code,
                        attempt + 1,
                        attempts,
                    )
                    if attempt + 1 < attempts:
                        await asyncio.sleep(1.2)
                        continue
                    break
                # On 404 (model unavailable/retired), try the next fallback model
                if resp.status_code == 404:
                    logger.warning("Gemini model '%s' returned 404 — trying fallback", model)
                    break
                # Hard client error (e.g. 400/401/403) — fail fast without retrying
                raise RuntimeError(last_err)

        raise RuntimeError(last_err)

    async def summarize_text(self, instruction: str, text: str) -> str | None:
        """One-shot non-tool summarization (e.g. Immich release notes or crash logs)."""
        if not self.settings.llm_enabled:
            return None
        prompt = f"{instruction}\n\n---\n{text[:8000]}"
        try:
            if self.settings.llm_provider.lower() == "gemini":
                resp = await self._gemini_post_with_fallback(
                    {"contents": [{"role": "user", "parts": [{"text": prompt}]}]}
                )
                data = resp.json()
                parts = data["candidates"][0]["content"].get("parts", [])
                return "".join(p.get("text", "") for p in parts).strip() or None
            else:
                base = self.settings.llm_base_url.rstrip("/") or "https://api.openai.com/v1"
                headers = {"Content-Type": "application/json"}
                if self.settings.llm_api_key:
                    headers["Authorization"] = f"Bearer {self.settings.llm_api_key}"
                resp = await self._client.post(
                    f"{base}/chat/completions",
                    headers=headers,
                    json={
                        "model": self.settings.llm_model,
                        "messages": [{"role": "user", "content": prompt}],
                    },
                )
                resp.raise_for_status()
                return resp.json()["choices"][0]["message"]["content"].strip() or None
        except Exception as exc:  # noqa: BLE001
            logger.warning("LLM summarize failed: %s", exc)
            return None

    async def _chat_gemini(self, history: list[dict[str, Any]], user_message: str) -> str:
        raw_tools = self._collect_tools()
        function_declarations = [
            {
                "name": t["name"],
                "description": t["description"][:512],
                "parameters": sanitize_schema_for_gemini(t["parameters"]),
            }
            for t in raw_tools
        ]

        contents: list[dict[str, Any]] = []
        for msg in history:
            g_role = "model" if msg["role"] == "assistant" else "user"
            contents.append({"role": g_role, "parts": [{"text": msg["content"]}]})
        contents.append({"role": "user", "parts": [{"text": user_message}]})

        for _ in range(MAX_TOOL_ROUNDS):
            payload: dict[str, Any] = {
                "system_instruction": {"parts": [{"text": self._build_system_prompt()}]},
                "contents": contents,
                "tools": [{"functionDeclarations": function_declarations}],
            }
            resp = await self._gemini_post_with_fallback(payload)

            data = resp.json()
            candidates = data.get("candidates") or []
            if not candidates:
                return "A modell nem adott vissza választ."
            content = candidates[0].get("content") or {}
            parts = content.get("parts") or []
            contents.append({"role": "model", "parts": parts})

            fn_calls = [p["functionCall"] for p in parts if "functionCall" in p]
            if not fn_calls:
                text_out = "".join(p.get("text", "") for p in parts).strip()
                return text_out or "(Üres válasz)"

            tool_response_parts: list[dict[str, Any]] = []
            for call in fn_calls:
                fname = call["name"]
                fargs = call.get("args") or {}
                try:
                    res = await self._execute_tool(fname, fargs)
                    res_payload = res if isinstance(res, dict) else {"result": res}
                except Exception as exc:  # noqa: BLE001
                    res_payload = {"error": str(exc)}
                # Truncate very large JSON payloads so context stays snappy
                serialized = json.dumps(res_payload, ensure_ascii=False)
                if len(serialized) > 14000:
                    res_payload = {"truncated_preview": serialized[:14000]}
                tool_response_parts.append(
                    {
                        "functionResponse": {
                            "name": fname,
                            "response": res_payload,
                        }
                    }
                )
            contents.append({"role": "user", "parts": tool_response_parts})

        return "Elértem a maximális eszköz-hívási kört erre a kérdésre."

    async def _chat_openai_compatible(
        self, history: list[dict[str, Any]], user_message: str
    ) -> str:
        base = self.settings.llm_base_url.rstrip("/") or "https://api.openai.com/v1"
        headers = {"Content-Type": "application/json"}
        if self.settings.llm_api_key:
            headers["Authorization"] = f"Bearer {self.settings.llm_api_key}"

        tools = [
            {
                "type": "function",
                "function": {
                    "name": t["name"],
                    "description": t["description"][:512],
                    "parameters": t["parameters"],
                },
            }
            for t in self._collect_tools()
        ]

        messages: list[dict[str, Any]] = [{"role": "system", "content": self._build_system_prompt()}]
        for msg in history:
            messages.append({"role": msg["role"], "content": msg["content"]})
        messages.append({"role": "user", "content": user_message})

        for _ in range(MAX_TOOL_ROUNDS):
            resp = await self._client.post(
                f"{base}/chat/completions",
                headers=headers,
                json={
                    "model": self.settings.llm_model,
                    "messages": messages,
                    "tools": tools,
                },
            )
            if resp.status_code >= 400:
                raise RuntimeError(f"LLM API HTTP {resp.status_code}: {resp.text[:400]}")
            msg = resp.json()["choices"][0]["message"]
            messages.append(msg)

            tool_calls = msg.get("tool_calls") or []
            if not tool_calls:
                return (msg.get("content") or "").strip() or "(Üres válasz)"

            for tc in tool_calls:
                fname = tc["function"]["name"]
                raw_args = tc["function"].get("arguments") or "{}"
                try:
                    fargs = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
                except json.JSONDecodeError:
                    fargs = {}
                try:
                    res = await self._execute_tool(fname, fargs)
                    res_str = json.dumps(res, ensure_ascii=False)[:14000]
                except Exception as exc:  # noqa: BLE001
                    res_str = json.dumps({"error": str(exc)}, ensure_ascii=False)
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": tc["id"],
                        "content": res_str,
                    }
                )

        return "Elértem a maximális eszköz-hívási kört erre a kérdésre."

    async def suggest_media_titles(self, raw_query: str) -> list[str]:
        """Fast 1-shot LLM typo/title correction returning up to 4 exact official EN + HU movie/TV titles."""
        if not self.settings.llm_enabled or not raw_query.strip():
            return []
        prompt = (
            "The user searched for a movie or TV series (often Hungarian, English, or a mixed HU+EN title "
            "with typos, wrong spacing like 'vadonat új' vs 'vadonatúj', missing accents, or extra quality words).\n"
            f"Query: {raw_query.strip()!r}\n"
            "Return ONLY a JSON array of up to 4 exact official titles — include BOTH the likely official "
            "English title AND the properly spelled official Hungarian title (no markdown, no explanation). "
            "Example for 'Spider man vadonat új nap': "
            "[\"Spider-Man: Brand New Day\", \"Pókember: Vadonatúj nap\", \"Spider-Man\"]"
        )
        try:
            if self.settings.llm_provider.lower() == "gemini":
                resp = await self._gemini_post_with_fallback(
                    {
                        "contents": [{"role": "user", "parts": [{"text": prompt}]}],
                        "generationConfig": {"temperature": 0.1, "maxOutputTokens": 160},
                    }
                )
                cands = resp.json().get("candidates") or []
                parts = ((cands[0].get("content") or {}).get("parts") or []) if cands else []
                raw_text = "".join(p.get("text", "") for p in parts).strip()
            else:
                base = self.settings.llm_base_url.rstrip("/") or "https://api.openai.com/v1"
                headers = {"Content-Type": "application/json"}
                if self.settings.llm_api_key:
                    headers["Authorization"] = f"Bearer {self.settings.llm_api_key}"
                resp = await self._client.post(
                    f"{base}/chat/completions",
                    headers=headers,
                    json={
                        "model": self.settings.llm_model,
                        "messages": [{"role": "user", "content": prompt}],
                        "temperature": 0.1,
                        "max_tokens": 160,
                    },
                )
                if resp.status_code >= 400:
                    return []
                raw_text = (resp.json()["choices"][0]["message"].get("content") or "").strip()

            cleaned = raw_text.strip()
            if "```" in cleaned:
                cleaned = cleaned.split("```")[1]
                if cleaned.lower().startswith("json"):
                    cleaned = cleaned[4:]
                cleaned = cleaned.strip()
            start = cleaned.find("[")
            end = cleaned.rfind("]")
            if start != -1 and end != -1 and end > start:
                parsed = json.loads(cleaned[start : end + 1])
                if isinstance(parsed, list):
                    return [str(x).strip() for x in parsed if str(x).strip()][:4]
        except Exception as exc:  # noqa: BLE001
            logger.warning("Title suggestion fallback error: %s", exc)
        return []

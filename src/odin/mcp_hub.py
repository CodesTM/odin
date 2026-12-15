"""Extensible Streamable HTTP MCP Orchestrator Hub.

Dynamically discovers tools from any number of remote Streamable HTTP MCP servers
(media-server, omv-deployer, and any future servers added via EXTRA_MCP_SERVERS_JSON).
"""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass
from typing import Any

import httpx

from odin.config import MCPServerSpec

logger = logging.getLogger("odin.mcp_hub")


@dataclass
class DiscoveredTool:
    """Metadata for a single MCP tool exposed by a downstream server."""

    server_name: str
    tool_name: str
    description: str
    input_schema: dict[str, Any]


def _parse_mcp_http_payload(response: httpx.Response) -> dict[str, Any]:
    """Parse either JSON or SSE ('event: message\\ndata: {...}') Streamable HTTP responses."""
    ctype = (response.headers.get("content-type") or "").lower()
    text = response.text.strip()
    if "text/event-stream" in ctype or text.startswith("event:") or text.startswith("data:"):
        last_json: dict[str, Any] | None = None
        for line in text.splitlines():
            if line.startswith("data:"):
                payload = line[5:].strip()
                if payload:
                    try:
                        last_json = json.loads(payload)
                    except json.JSONDecodeError:
                        continue
        if last_json is not None:
            return last_json
        raise RuntimeError(f"Empty or malformed SSE payload from MCP server: {text[:200]}")
    return response.json()


class MCPHub:
    """Connects to multiple stateless Streamable HTTP MCP servers and routes tool calls."""

    def __init__(self, servers: list[MCPServerSpec], timeout: float = 35.0) -> None:
        self._servers: dict[str, MCPServerSpec] = {s.name: s for s in servers}
        self._client = httpx.AsyncClient(timeout=timeout, follow_redirects=True)
        self._tools: dict[str, DiscoveredTool] = {}
        self._server_health: dict[str, dict[str, Any]] = {}
        self._req_id = 0

    async def aclose(self) -> None:
        await self._client.aclose()

    def _next_id(self) -> int:
        self._req_id += 1
        return self._req_id

    async def _rpc(
        self, spec: MCPServerSpec, method: str, params: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        headers = {
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
        }
        if spec.token:
            headers["Authorization"] = f"Bearer {spec.token}"
        body = {
            "jsonrpc": "2.0",
            "id": self._next_id(),
            "method": method,
            "params": params or {},
        }
        resp = await self._client.post(spec.url, headers=headers, json=body)
        if resp.status_code >= 400:
            raise RuntimeError(
                f"MCP '{spec.name}' HTTP {resp.status_code}: {resp.text.strip()[:250]}"
            )
        parsed = _parse_mcp_http_payload(resp)
        if "error" in parsed and parsed["error"]:
            raise RuntimeError(f"MCP '{spec.name}' RPC error: {parsed['error']}")
        return parsed.get("result") or {}

    async def refresh_tools(self) -> dict[str, Any]:
        """Discover all tools from every configured MCP server in parallel."""

        async def _discover_one(spec: MCPServerSpec) -> tuple[str, list[DiscoveredTool], str | None]:
            try:
                res = await self._rpc(spec, "tools/list", {})
                tools: list[DiscoveredTool] = []
                for item in res.get("tools", []):
                    name = str(item.get("name") or "").strip()
                    if not name:
                        continue
                    tools.append(
                        DiscoveredTool(
                            server_name=spec.name,
                            tool_name=name,
                            description=str(item.get("description") or "").strip(),
                            input_schema=item.get("inputSchema")
                            or {"type": "object", "properties": {}},
                        )
                    )
                return spec.name, tools, None
            except Exception as exc:  # noqa: BLE001
                logger.warning("Failed to discover tools from MCP '%s': %s", spec.name, exc)
                return spec.name, [], str(exc)

        results = await asyncio.gather(*(_discover_one(s) for s in self._servers.values()))
        new_tools: dict[str, DiscoveredTool] = {}
        health: dict[str, dict[str, Any]] = {}
        for server_name, tools, err in results:
            health[server_name] = {
                "reachable": err is None,
                "tool_count": len(tools),
                "error": err,
            }
            for t in tools:
                new_tools[t.tool_name] = t

        self._tools = new_tools
        self._server_health = health
        logger.info(
            "MCP Hub refreshed: %d tools across %d server(s)",
            len(self._tools),
            len(self._servers),
        )
        return self.summary()

    def summary(self) -> dict[str, Any]:
        return {
            "servers": self._server_health,
            "total_tools": len(self._tools),
            "tool_names": sorted(self._tools.keys()),
        }

    def list_tools(self, allowed_names: set[str] | None = None) -> list[DiscoveredTool]:
        if allowed_names is None:
            return list(self._tools.values())
        return [t for name, t in self._tools.items() if name in allowed_names]

    async def call_tool(
        self, tool_name: str, arguments: dict[str, Any] | None = None
    ) -> Any:
        """Invoke a discovered MCP tool and return structured JSON or text."""
        tool = self._tools.get(tool_name)
        if tool is None:
            # Refresh once in case a downstream MCP server restarted with new tools
            await self.refresh_tools()
            tool = self._tools.get(tool_name)
        if tool is None:
            raise KeyError(f"Unknown MCP tool '{tool_name}'.")

        spec = self._servers[tool.server_name]
        result = await self._rpc(
            spec,
            "tools/call",
            {"name": tool.tool_name, "arguments": arguments or {}},
        )
        if result.get("isError"):
            content_parts = [
                c.get("text", "") for c in result.get("content", []) if isinstance(c, dict)
            ]
            raise RuntimeError(" ".join(content_parts) or f"Tool '{tool_name}' returned error.")

        if "structuredContent" in result and result["structuredContent"] is not None:
            sc = result["structuredContent"]
            if (
                isinstance(sc, dict)
                and len(sc) == 1
                and "result" in sc
                and isinstance(sc["result"], list)
            ):
                return sc["result"]
            return sc

        texts = [c.get("text", "") for c in result.get("content", []) if isinstance(c, dict)]
        joined = "\n".join(t for t in texts if t).strip()
        if not joined:
            return {"ok": True}
        try:
            return json.loads(joined)
        except json.JSONDecodeError:
            return joined

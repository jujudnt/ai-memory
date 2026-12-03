"""Exercise the actual packaged helper without touching the user's installation."""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import tomllib


async def check_mcp(executable: str, env: dict) -> None:
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    async with stdio_client(StdioServerParameters(command=executable, args=["mcp-server"], env=env)) as (reader, writer):
        async with ClientSession(reader, writer) as session:
            await session.initialize()
            result = await session.list_tools()
            assert {"search_conversations", "list_projects", "list_devices", "get_message", "get_sync_status"} <= {t.name for t in result.tools}
            response = await session.call_tool("search_conversations", {"query": "packaged-smoke-marker"})
            assert not getattr(response, "is_error", getattr(response, "isError", False)), response
            assert "packaged-smoke-marker" in str(response.content)
            listing = await session.call_tool("list_conversations", {"limit": 1})
            rows = json.loads(next(item.text for item in listing.content if item.type == "text"))
            # SDK versions may emit each list item in a separate text block.
            item = rows[0] if isinstance(rows, list) else rows
            page = await session.call_tool("get_conversation", {
                "conversation_id": item["id"], "latest": True, "limit": 6})
            assert not getattr(page, "is_error", getattr(page, "isError", False)), page
            assert "packaged-smoke-marker" in str(page.content)
            assert len(str(page.content)) < 20000


def main() -> None:
    executable = str(Path(sys.argv[1]).resolve())
    with TemporaryDirectory(prefix="ai-memory-packaged-test-") as directory:
        root = Path(directory)
        env = {**os.environ, "HOME": directory, "USERPROFILE": directory,
               "APPDATA": str(root / "appdata"), "LOCALAPPDATA": str(root / "localappdata"),
               "XDG_CONFIG_HOME": str(root / "config"),
               "AI_MEMORY_VSCODE_MCP_CONFIG": str(root / "vscode" / "mcp.json"),
               "AI_MEMORY_HOME": str(root / "memory"), "CODEX_HOME": str(root / "codex"),
               "CLAUDE_CONFIG_DIR": str(root / "claude")}
        source = root / "codex" / "sessions" / "smoke.jsonl"
        source.parent.mkdir(parents=True)
        source.write_text("\n".join(json.dumps(r) for r in [
            {"type": "session_meta", "payload": {"id": "smoke"}},
            {"type": "response_item", "timestamp": "2026-09-21T00:00:00Z", "payload": {
                "type": "message", "role": "user", "content": "packaged-smoke-marker"}},
        ]) + "\n")
        def run(*args, environment=None):
            return subprocess.run([executable, *args], env=environment or env, capture_output=True,
                                  text=True, timeout=60, check=True).stdout
        run("--help")
        run("watch", "--once")
        status = json.loads(run("doctor"))
        assert status["conversation_count"] == 1, status
        assert status["watcher"]["last_error"] is None, status
        assert json.loads(run("install-mcp"))["changed"]
        codex_config_path = Path(env["CODEX_HOME"]) / "config.toml"
        codex_config = codex_config_path.read_text(encoding="utf-8")
        server = tomllib.loads(codex_config)["mcp_servers"]["ai-memory"]
        installed_helper = Path(server["command"])
        assert installed_helper.is_relative_to(root) and installed_helper.is_file()
        assert installed_helper != Path(executable)
        assert server["args"] == ["mcp-server"]
        assert not json.loads(run("install-mcp"))["changed"]
        assert codex_config_path.read_text(encoding="utf-8") == codex_config
        asyncio.run(asyncio.wait_for(check_mcp(str(installed_helper), env), timeout=60))
        # Use the shipped executable on both sides of an isolated shared folder:
        # import -> upload -> receive -> search, then repeat without duplication.
        other = {**env, "AI_MEMORY_HOME": str(root / "second memory"), "CODEX_HOME": str(root / "other codex")}
        cloud = {"provider": "local-folder", "root": str(root / "shared cloud")}
        for environment in (env, other):
            state = Path(environment["AI_MEMORY_HOME"]) / "state"
            state.mkdir(parents=True, exist_ok=True)
            (state / "cloud.json").write_text(json.dumps(cloud), encoding="utf-8")
        run("sync")
        run("sync", environment=other)
        assert "packaged-smoke-marker" in run("search", "packaged-smoke-marker", environment=other)
        second_source = Path(other["CODEX_HOME"]) / "sessions/second.jsonl"
        second_source.parent.mkdir(parents=True)
        second_source.write_text("\n".join(json.dumps(row) for row in [
            {"type": "session_meta", "payload": {"id": "second-device"}},
            {"type": "response_item", "timestamp": "2026-09-28T00:00:00Z", "payload": {
                "type": "message", "role": "user", "content": "second-device-sync-marker"}},
        ]) + "\n", encoding="utf-8")
        run("import-codex", environment=other)
        run("sync", environment=other)
        run("sync")
        assert "second-device-sync-marker" in run("search", "second-device-sync-marker")
        # Renames must reach the other computer without creating message revisions.
        index = Path(env["CODEX_HOME"]) / "session_index.jsonl"
        index.write_text(json.dumps({"id": "smoke", "thread_name": "Renamed cloud conversation",
                                     "updated_at": "2026-09-28T12:00:00Z"}) + "\n", encoding="utf-8")
        snapshots_before = {str(path) for path in (Path(cloud["root"]) / "snapshots").rglob("*.json.*")}
        run("import-codex")
        run("sync")
        run("sync", environment=other)
        assert "Renamed cloud conversation" in run("search", "Renamed", environment=other)
        assert snapshots_before == {str(path) for path in (Path(cloud["root"]) / "snapshots").rglob("*.json.*")}
        def inventory():
            remote = Path(cloud["root"])
            return {str(path.relative_to(remote)): path.stat().st_size for path in remote.rglob("*") if path.is_file()}
        before = inventory()
        run("sync")
        assert inventory() == before, "An unchanged sync must not duplicate cloud objects"
        for environment in (env, other):
            status = json.loads(run("doctor", environment=environment))
            assert status["conversation_count"] == 2, status
            assert not list((Path(environment["AI_MEMORY_HOME"]) / "archive/raw").rglob("*.gz"))
    print("Packaged CLI, watcher, repeatable MCP setup and search, two-device sync, deduplication and local retention passed.")


if __name__ == "__main__":
    main()

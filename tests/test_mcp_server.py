"""Offline tests for Filtergeist MCP server (stdio + Streamable HTTP)."""
from __future__ import annotations

import io
import json
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from tempfile import TemporaryDirectory

from filtergeist import load_stream, save_stream
from filtergeist.mcp_server import FiltergeistMcpServer, make_http_server, serve_stdio


class TestFiltergeistMcpServer(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.streams_dir = self.root / "streams"
        self.out_root = self.root / "out"
        self.streams_dir.mkdir(parents=True)
        self.out_root.mkdir(parents=True)

        base = load_stream("systems-and-craft")
        save_stream(base, self.streams_dir)
        self.server = FiltergeistMcpServer(
            streams_dir=self.streams_dir,
            out_root=self.out_root,
            enable_jev_configs=False,
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_streams_sources_podcasts_and_filters(self) -> None:
        listed = self.server.call_tool("list_streams")
        self.assertEqual(listed["count"], 1)

        created = self.server.call_tool(
            "create_stream",
            {
                "slug": "infra-podcasts",
                "newsletter": "Infra Podcasts",
                "template_slug": "systems-and-craft",
                "enable_podcast": True,
                "podcast_title": "Infra Podcasts — Listen Queue",
            },
        )
        self.assertTrue(created["ok"])

        added = self.server.call_tool(
            "upsert_source",
            {
                "slug": "infra-podcasts",
                "name": "Oxide and Friends",
                "url": "https://feeds.transistor.fm/oxide-and-friends",
                "platform": "podcast",
            },
        )
        self.assertTrue(added["ok"])
        self.assertEqual(added["source"]["platform"], "podcast")

        pods = self.server.call_tool("list_sources", {"slug": "infra-podcasts", "platform": "podcast"})
        self.assertEqual(pods["count"], 1)

        flt = self.server.call_tool(
            "manage_filters",
            {"slug": "infra-podcasts", "operation": "add_deny_domains", "values": ["spam.example.com"]},
        )
        self.assertIn("spam.example.com", flt["deny_domains"])

        deleted = self.server.call_tool("delete_stream", {"slug": "infra-podcasts", "confirm": True})
        self.assertTrue(deleted["ok"])

    def test_stdio_and_http_transports(self) -> None:
        inp = io.StringIO(
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}}) + "\n"
            + json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}) + "\n"
        )
        out = io.StringIO()
        self.assertEqual(serve_stdio(self.server, stdin=inp, stdout=out), 0)
        resps = [json.loads(line) for line in out.getvalue().strip().splitlines()]
        self.assertEqual(len(resps), 2)
        names = [t["name"] for t in resps[1]["result"]["tools"]]
        self.assertIn("create_stream", names)
        self.assertNotIn("update_jev_config", names)

        httpd = make_http_server(self.server, host="127.0.0.1", port=0, token="fg-token")
        port = httpd.server_address[1]
        t = threading.Thread(target=httpd.serve_forever, daemon=True)
        t.start()
        try:
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/mcp",
                data=json.dumps({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "list_streams", "arguments": {}}}).encode("utf-8"),
                headers={"Content-Type": "application/json", "Authorization": "Bearer fg-token"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                body = json.loads(resp.read().decode("utf-8"))
                data = json.loads(body["result"]["content"][0]["text"])
                self.assertEqual(data["count"], 1)
        finally:
            httpd.shutdown()
            httpd.server_close()
            t.join(timeout=2)


if __name__ == "__main__":
    unittest.main()

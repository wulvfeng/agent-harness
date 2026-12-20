"""MCP 凭据承载扩展测试（v1.3.0）：header / query / env 与旧行为兼容。"""

from __future__ import annotations

import unittest

from agent_harness.mcp import (
    mcp_overrides,
    placement_supported,
    render_dsh_mcp_patch,
)


class McpCarrierTests(unittest.TestCase):
    def test_placement_supported_matrix(self):
        self.assertTrue(placement_supported("codex", "header"))
        self.assertTrue(placement_supported("codex", "env"))
        self.assertFalse(placement_supported("codex", "query"))
        self.assertTrue(placement_supported("dsh", "header"))
        self.assertTrue(placement_supported("dsh", "query"))
        self.assertTrue(placement_supported("dsh", "env"))
        self.assertFalse(placement_supported("dsh", "bogus"))

    def test_codex_legacy_unchanged(self):
        out = mcp_overrides([
            {
                "name": "legacy", "transport": "http",
                "url": "https://m.example/mcp", "env_ref": ["MCP_USER_AUTH_LEGACY"],
            }
        ])
        joined = "\n".join(out)
        self.assertIn('mcp_servers.legacy.url="https://m.example/mcp"', joined)
        self.assertIn(
            'mcp_servers.legacy.bearer_token_env_var="MCP_USER_AUTH_LEGACY"', joined
        )
        self.assertNotIn("env_http_headers", joined)

    def test_codex_default_bearer_auth(self):
        out = mcp_overrides([
            {
                "name": "demo", "transport": "http",
                "url": "https://m.example/mcp",
                "auth": {
                    "location": "header", "name": "Authorization", "prefix": "Bearer ",
                    "env_var": "MCP_USER_AUTH_DEMO", "value_env": "DSH_MCP_AUTH_DEMO",
                },
            }
        ])
        joined = "\n".join(out)
        self.assertIn(
            'mcp_servers.demo.bearer_token_env_var="MCP_USER_AUTH_DEMO"', joined
        )

    def test_codex_custom_header_uses_env_http_headers(self):
        out = mcp_overrides([
            {
                "name": "demo2", "transport": "http",
                "url": "https://m.example/mcp",
                "auth": {
                    "location": "header", "name": "X-Api-Key", "prefix": "",
                    "env_var": "MCP_USER_AUTH_DEMO2", "value_env": "DSH_MCP_AUTH_DEMO2",
                },
            }
        ])
        joined = "\n".join(out)
        self.assertIn(
            'mcp_servers.demo2.env_http_headers={"X-Api-Key" = "DSH_MCP_AUTH_DEMO2"}',
            joined,
        )
        self.assertNotIn("bearer_token_env_var", joined)

    def test_codex_query_skipped(self):
        out = mcp_overrides([
            {
                "name": "demoq", "transport": "http",
                "url": "https://m.example/mcp",
                "auth": {
                    "location": "query", "name": "access_token", "prefix": "",
                    "env_var": "", "value_env": "DSH_MCP_AUTH_DEMOQ",
                },
            }
        ])
        self.assertEqual(out, ())

    def test_codex_stdio_env_auth(self):
        out = mcp_overrides([
            {
                "name": "netdisk", "transport": "stdio",
                "command": "python", "args": ["server.py"],
                "auth": {
                    "location": "env", "name": "BAIDU_NETDISK_ACCESS_TOKEN",
                    "prefix": "", "env_var": "BAIDU_NETDISK_ACCESS_TOKEN",
                    "value_env": "BAIDU_NETDISK_ACCESS_TOKEN",
                },
            }
        ])
        joined = "\n".join(out)
        self.assertIn(
            'mcp_servers.netdisk.env_vars=["BAIDU_NETDISK_ACCESS_TOKEN"]', joined
        )

    def test_dsh_legacy_header_unchanged(self):
        text = render_dsh_mcp_patch([
            {
                "name": "legacy", "transport": "http",
                "url": "https://m.example/mcp", "env_ref": ["MCP_USER_AUTH_LEGACY"],
            }
        ])
        self.assertIn('url: "https://m.example/mcp"', text)
        self.assertIn(
            "Authorization: !!js process.env.DSH_MCP_AUTH_LEGACY", text
        )

    def test_dsh_query_builds_js_url(self):
        text = render_dsh_mcp_patch([
            {
                "name": "demoq", "transport": "sse",
                "url": "https://mcp-pan.baidu.com/sse",
                "auth": {
                    "location": "query", "name": "access_token", "prefix": "",
                    "env_var": "", "value_env": "DSH_MCP_AUTH_DEMOQ",
                },
            }
        ])
        self.assertIn("transport: sse", text)
        self.assertIn(
            "url: !!js '\"https://mcp-pan.baidu.com/sse?access_token=\" "
            "+ encodeURIComponent(process.env.DSH_MCP_AUTH_DEMOQ)'",
            text,
        )

    def test_dsh_custom_header(self):
        text = render_dsh_mcp_patch([
            {
                "name": "demoh", "transport": "http",
                "url": "https://m.example/mcp",
                "auth": {
                    "location": "header", "name": "X-Api-Key", "prefix": "",
                    "env_var": "MCP_USER_AUTH_DEMOH", "value_env": "DSH_MCP_AUTH_DEMOH",
                },
            }
        ])
        self.assertIn("X-Api-Key: !!js process.env.DSH_MCP_AUTH_DEMOH", text)
        self.assertNotIn("Authorization:", text)

    def test_dsh_stdio_env(self):
        text = render_dsh_mcp_patch([
            {
                "name": "netdisk", "transport": "stdio",
                "command": "python", "args": ["server.py"],
                "auth": {
                    "location": "env", "name": "BAIDU_NETDISK_ACCESS_TOKEN",
                    "prefix": "", "env_var": "BAIDU_NETDISK_ACCESS_TOKEN",
                    "value_env": "BAIDU_NETDISK_ACCESS_TOKEN",
                },
            }
        ])
        self.assertIn(
            "BAIDU_NETDISK_ACCESS_TOKEN: !!js process.env.BAIDU_NETDISK_ACCESS_TOKEN",
            text,
        )

    def test_invalid_auth_is_skipped_not_downgraded(self):
        """显式 auth 不完整/不合法时必须跳过，不能静默按无鉴权挂载。"""
        bad_header = {
            "name": "badsrv", "transport": "http",
            "url": "https://m.example/mcp",
            "auth": {
                "location": "header", "name": "X-Api-Key", "prefix": "",
                "env_var": "RAW_VAR", "value_env": "",
            },
        }
        self.assertEqual(mcp_overrides([bad_header]), ())
        self.assertEqual(render_dsh_mcp_patch([bad_header]), "")

        remote_env = {
            "name": "remoteenv", "transport": "http",
            "url": "https://m.example/mcp",
            "auth": {
                "location": "env", "name": "MY_TOKEN", "prefix": "",
                "env_var": "MY_TOKEN", "value_env": "MY_TOKEN",
            },
        }
        self.assertEqual(mcp_overrides([remote_env]), ())
        self.assertEqual(render_dsh_mcp_patch([remote_env]), "")

        stdio_header = {
            "name": "stdiohdr", "transport": "stdio",
            "command": "python", "args": ["server.py"],
            "auth": {
                "location": "header", "name": "X-Api-Key", "prefix": "",
                "env_var": "RAW_VAR", "value_env": "VAL_ENV",
            },
        }
        self.assertEqual(mcp_overrides([stdio_header]), ())
        self.assertEqual(render_dsh_mcp_patch([stdio_header]), "")


if __name__ == "__main__":
    unittest.main()

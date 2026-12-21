"""ACP 后端跑 BackendContract（acp / codex-acp / dsh-acp 三预设各一份）。

用假 ACP agent 子进程（_fake_acp_agent.py），不连真实模型。开启 1.4 opt-in：
- require_native_event_stream=True（ACP 暴露 stream_events）
- expected_capabilities（能力声明与 placement_supported 一致）

⚠️ BackendContract 不在模块顶层 import（避免 unittest 收集基类本身）。
"""

from __future__ import annotations

import pathlib
import sys
import tempfile
import unittest

try:
    import acp  # noqa: F401

    _HAS_ACP = True
except ImportError:  # pragma: no cover
    _HAS_ACP = False

_FAKE_AGENT = str(pathlib.Path(__file__).with_name("_fake_acp_agent.py"))


def _make_test_class(name: str, class_name: str):
    from agent_harness import HarnessCapabilities
    from agent_harness.backends.acp import (
        build_acp_agent,
        build_codex_acp_agent,
        build_dsh_acp_agent,
    )
    from agent_harness.testing import BackendContract

    def _config() -> dict:
        if name == "codex-acp":
            return {"acp": {
                "codex_acp_command": sys.executable,
                "codex_acp_args": [_FAKE_AGENT],
                "timeout": 15.0,
            }}
        if name == "dsh-acp":
            return {"acp": {
                "dsh_command": sys.executable,
                "dsh_acp_args": [_FAKE_AGENT],
                "dsh_home": tempfile.mkdtemp(prefix="acp_contract_dsh_"),
                "timeout": 15.0,
            }}
        return {"acp": {
            "command": sys.executable, "args": [_FAKE_AGENT], "timeout": 15.0,
        }}

    def _build(config):
        if name == "codex-acp":
            return build_codex_acp_agent(config=config)
        if name == "dsh-acp":
            return build_dsh_acp_agent(config=config)
        return build_acp_agent(config=config)

    class _AcpContract(BackendContract):
        # P2-8：未装 ACP SDK 时整类跳过（与 test_acp_integration 一致）
        __unittest_skip__ = not _HAS_ACP
        __unittest_skip_why__ = "agent-client-protocol 未安装"

        backend_name = name
        prompt = "pong"
        raw_stream_timeout = 20.0
        require_native_event_stream = True
        expected_capabilities = HarnessCapabilities(
            event_stream=True, stream_items=False, interrupt=False,
            user_input=False, apply_skills=False, mcp_carrier_locations=(),
            capabilities_negotiated=True,
        )

        def create_backend(self):
            return _build(_config())

    _AcpContract.__name__ = class_name
    _AcpContract.__qualname__ = class_name
    return _AcpContract


AcpBackendContract = _make_test_class("acp", "AcpBackendContract")
CodexAcpBackendContract = _make_test_class("codex-acp", "CodexAcpBackendContract")
DshAcpBackendContract = _make_test_class("dsh-acp", "DshAcpBackendContract")

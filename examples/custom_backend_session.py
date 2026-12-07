"""第三方 harness 接入会话恢复（P3 验证）：只写适配器 + 注册一行。

运行：
    python examples/custom_backend_session.py

与 custom_backend.py 的区别：本例专门验证**会话状态抽象对第三方零改动** ——
适配器实现三个可选会话方法（或声明 resume=False 走新会话路径），注册即可被
同一套 SessionManager 编排消费，系统/前端代码一行不用改。
"""

from __future__ import annotations

import asyncio
import sys
import time
from pathlib import Path
from typing import Any

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from agent_harness import (  # noqa: E402
    HarnessCapabilities,
    HarnessRegistry,
    HarnessSpec,
    InMemorySessionStore,
    SessionManager,
    SessionState,
    StreamChunkSpec,
)


class MySession:
    def __init__(self, thread_id: str = "") -> None:
        self.thread_id = thread_id
        self.last_record: Any = None

    async def __aenter__(self) -> "MySession":
        return self

    async def __aexit__(self, *exc: Any) -> None:
        pass

    async def ask(self, prompt: str, **_kw: Any) -> str:
        return f"echo: {prompt}"

    async def stream(self, prompt: str, **_kw: Any):
        yield StreamChunkSpec(type="delta", text=f"echo: {prompt}")
        yield StreamChunkSpec(type="done", text=f"echo: {prompt}")

    async def cancel(self, reason: str = "user") -> None:
        pass


class MyRuntime:
    def __init__(self, *, config=None, logger=None) -> None:
        # 演示用：进程内假 home；真实基座这里指向自己的持久化目录
        self._home = Path((config or {}).get("home") or ".my-agent-home")
        self._home.mkdir(parents=True, exist_ok=True)

    async def start(self) -> None:
        pass

    async def close(self) -> None:
        pass

    def session(self, *, thread_id=None, cwd=None, **_kw) -> MySession:
        return MySession(thread_id=thread_id or "")

    # ---- 可选会话方法：不实现也能跑（声明 resume=False 走新会话） ----
    def session_home_exists(self, session_id: str) -> bool:
        return (self._home / f"{session_id}.json").is_file()

    def export_session(self, session_id: str, *, portable: bool = False) -> bytes:
        return b"my-backup" if portable else b""

    def import_session(self, state: Any) -> None:
        pass


CAP = HarnessCapabilities(
    resume=True, resume_scope="thread", resume_requires=("session_id",),
    portable_export=True,
)


async def main() -> None:
    reg = HarnessRegistry()
    reg.register(HarnessSpec("my-agent", MyRuntime, capabilities=CAP))  # 注册一行

    store = InMemorySessionStore()
    # 预置会话状态 + 对应的 home 记录（真实基座由 SDK 自己写，这里手动模拟），
    # 否则 SessionManager 会正确判定「home 丢失」而走新会话路径。
    demo_home = Path(".my-agent-home-demo")
    demo_home.mkdir(parents=True, exist_ok=True)
    (demo_home / "th-1.json").write_text("{}", encoding="utf-8")
    await store.save("u:1", SessionState(
        backend="my-agent", session_id="th-1", cwd="/w", last_active_at=time.time(),
    ))

    events: list[Any] = []
    mgr = SessionManager(store, registry=reg, on_event=events.append)
    chat = await mgr.resume(
        "u:1", backend="my-agent", config={"home": ".my-agent-home-demo"}, cwd="/w",
    )
    print("thread_id:", chat.thread_id)
    print("events:", [e.kind for e in events])
    assert chat.thread_id == "th-1", "第三方基座未走快路径"
    assert "resumed" in [e.kind for e in events]

    state = await mgr.checkpoint("u:1", chat)
    print("checkpoint backend:", state.backend, "session_id:", state.session_id)
    await mgr.close_all()

    # 清理演示目录
    import shutil

    shutil.rmtree(".my-agent-home-demo", ignore_errors=True)
    print("OK: 第三方基座只写适配器 + 注册一行，会话层零改动")


if __name__ == "__main__":
    asyncio.run(main())

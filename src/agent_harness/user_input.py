"""用户输入桥（提问 / 权限申请）——把两个基座的「问用户」通道统一起来。

两个基座的「需要用户参与」通道形状完全不同：

- codex：SDK 以 ``_approval_handler(method, params) -> dict`` 在 reader 线程里
  同步询问（``item/commandExecution/requestApproval`` /
  ``item/fileChange/requestApproval``），返回 ``{"decision": ...}``；
- dsh：``on_user_question(request, cancelled_event) -> UserQuestionAnswer``
  在独立线程里询问（``user-question/ask``）；审批则走 ``approval/request``
  服务端请求（需握手 ``approvalRequests: true``，由适配层泵线程应答）。

本模块提供：

- :class:`UserInputBridge`：一轮对话一个，负责「发请求事件 + 阻塞等待回答」；
  事件循环线程调用 ``answer()`` 落回答，SDK 线程由 ``request()`` 阻塞取回。
- codex / dsh 两侧的负载归一化与回答转换函数（纯函数，方便测试）。

统一事件数据（``user.input.request`` / ``user.input.resolved``）::

    请求: {"request_id", "kind": "approval"|"question", "question": str,
           "detail": str, "options": list, "questions": [{"id","question",
           "options"?,"detail"?}], "tool": str?}
    决定: {"request_id", "approved": bool|None, "answer": str,
           "answers": [{"id","selected": [str], "custom": str?}]}

回答约定：``approved`` 是审批的布尔结果；``answers`` 是 dsh 多问题批量的
逐题回答（每项带题目 id）；单题的文本回复走 ``answer``。
"""

from __future__ import annotations

import asyncio
import threading
import uuid
from typing import Any

__all__ = [
    "UserInputBridge",
    "UserInputRouter",
    "codex_approval_payload",
    "codex_decision",
    "codex_question_payload",
    "codex_question_response",
    "dsh_approval_payload",
    "dsh_approval_response",
    "dsh_question_payload",
    "dsh_question_response",
]


class _Pending:
    __slots__ = ("event", "answer")

    def __init__(self) -> None:
        self.event = threading.Event()
        self.answer: dict[str, Any] | None = None


class UserInputBridge:
    """一轮对话的用户输入通道（线程安全：SDK 线程阻塞等，事件循环线程答）。"""

    def __init__(self, loop: asyncio.AbstractEventLoop, turn_id: str = "") -> None:
        self._loop = loop
        self._turn_id = str(turn_id or "")
        self._queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self._pending: dict[str, _Pending] = {}
        self._lock = threading.Lock()
        self._aborted = threading.Event()

    @property
    def aborted(self) -> bool:
        return self._aborted.is_set()

    async def next_event(self) -> dict[str, Any]:
        """取出一条待转发事件：``{"op": "request"|"resolved", "data": {...}}``。"""
        return await self._queue.get()

    def _put(self, item: dict[str, Any]) -> None:
        try:
            self._loop.call_soon_threadsafe(self._queue.put_nowait, item)
        except RuntimeError:  # 事件循环已关闭：丢弃，不让 SDK 线程崩
            pass

    def request(
        self,
        payload: dict[str, Any],
        *,
        cancel_event: threading.Event | None = None,
    ) -> dict[str, Any] | None:
        """向用户发出请求并阻塞，直到 ``answer()`` 或取消/中止。

        返回回答 dict；被中止 / 取消 / 当前无事件循环时返回 ``None``。
        由 SDK 线程调用（可以安全阻塞）。
        """
        if self._aborted.is_set():
            return None
        rid = f"q{uuid.uuid4().hex[:12]}"
        pending = _Pending()
        with self._lock:
            if self._aborted.is_set():
                return None
            self._pending[rid] = pending
        data = dict(payload)
        data["request_id"] = rid
        data["turn_id"] = self._turn_id
        self._put({"op": "request", "data": data})
        try:
            while True:
                if pending.event.wait(0.1):
                    return pending.answer
                if self._aborted.is_set():
                    return None
                if cancel_event is not None and cancel_event.is_set():
                    return None
        finally:
            with self._lock:
                self._pending.pop(rid, None)

    def answer(
        self,
        request_id: str,
        *,
        approved: bool | None = None,
        answer: str = "",
        answers: list[dict[str, Any]] | None = None,
    ) -> bool:
        """提交用户回答（事件循环线程或 HTTP 线程均可调用）。"""
        rid = str(request_id or "").strip()
        if not rid:
            return False
        # 严格类型校验（1.1.1）：审批结果只接受 bool 或 None。非布尔值（如
        # 字符串 "false"）在真值判断下会被当成允许，必须在最靠近入口处拒绝，
        # 不能把「字符串 false」误放行成同意。
        if approved is not None and not isinstance(approved, bool):
            raise ValueError("approved 必须是 bool 或 None")
        with self._lock:
            # 1.1.3：已中止（取消 / 轮次结束）的桥绝不再接受回答 —— 与 abort()
            # 共用同一把锁确定先后：取消先拿到锁则这里一律拒绝，回答先拿到锁
            # 则视为取消前已提交（无法事后撤销）。
            if self._aborted.is_set():
                return False
            pending = self._pending.get(rid)
            if pending is None or pending.event.is_set():
                return False
            record: dict[str, Any] = {
                "request_id": rid,
                "approved": approved,
                "answer": str(answer or ""),
            }
            if isinstance(answers, list):
                record["answers"] = answers
            pending.answer = record
            # ⚠️ 先投递 resolved 事件再唤醒阻塞的 SDK 线程：否则 SDK 可能先产出
            # 后续 delta / 终态，pump 先收到终态就退出，resolved 事件被吞掉。
            self._put({"op": "resolved", "data": record})
            pending.event.set()
        return True

    def abort(self) -> None:
        """中止本轮全部等待中的请求（轮次结束 / 被取消时调用）。

        幂等且线程安全；``_aborted`` 在锁外先置位（让并发 ``answer()`` 在锁内
        立刻看到），再在锁内唤醒所有阻塞的 SDK 线程。
        """
        self._aborted.set()
        with self._lock:
            for pending in self._pending.values():
                if not pending.event.is_set():
                    pending.answer = None
                    pending.event.set()

    def has_pending(self) -> bool:
        with self._lock:
            return any(not p.event.is_set() for p in self._pending.values())


# ---------------------------------------------------------------------------
# codex：审批请求（item/commandExecution/requestApproval 等）
# ---------------------------------------------------------------------------
def codex_approval_payload(method: str, params: Any) -> dict[str, Any]:
    """把 codex 的 server-request 归一成统一请求负载。

    codex 的 ``_approval_handler`` 在 reader 线程同步调用；``method`` 形如
    ``item/commandExecution/requestApproval``、``item/fileChange/requestApproval``，
    ``params`` 里通常有 ``command`` / ``cwd`` / ``reason`` / ``grantRoot`` 等。
    这里做「有什么取什么」的宽松提取（SDK 字段会随版本演进），不依赖单一字段名。
    """
    p = params if isinstance(params, dict) else {}
    command = p.get("command") or p.get("cmd")
    reason = p.get("reason")
    grant_root = p.get("grantRoot") or p.get("grant_root")
    paths = p.get("paths") or p.get("files")
    method_s = str(method or "")
    if isinstance(command, str) and command.strip():
        question = "需要你授权执行命令"
        detail = command.strip()
    elif grant_root or paths or "fileChange" in method_s:
        question = "需要你授权修改文件"
        detail = str(grant_root or paths or "")
    else:
        question = "需要你的授权才能继续"
        detail = str(reason or "")
    if isinstance(reason, str) and reason.strip() and reason.strip() != detail:
        detail = f"{detail}\n{reason.strip()}" if detail else reason.strip()
    return {
        "kind": "approval",
        "question": question,
        "detail": detail,
        "options": [],
        "questions": [],
        "tool": method_s,
        # 支持按 codex 语义授予「本会话内允许」（acceptForSession）
        "allow_session": True,
    }


def codex_decision(answer: dict[str, Any] | None) -> dict[str, Any]:
    """统一回答 → codex ``{"decision": ...}``。

    合法取值：``accept`` / ``acceptForSession`` / ``decline`` / ``cancel``。
    未回答 / 中止 → ``cancel``（让 CLI 结束这一轮，不继续越权动作）。
    """
    if not answer:
        return {"decision": "cancel"}
    approved = answer.get("approved")
    if approved is None:
        text = str(answer.get("answer") or "").strip().lower()
        approved = text in ("allow", "approve", "yes", "accept", "允许", "同意")
    elif not isinstance(approved, bool):
        # 非布尔类型严格拒绝（1.1.1）：避免 "false" / 1 / [] 等被真值判断误当允许
        return {"decision": "decline"}
    if approved:
        scope = str(answer.get("answer") or "").strip().lower()
        return {"decision": "acceptForSession" if scope in ("session", "always") else "accept"}
    return {"decision": "decline"}


def _norm_option(raw: Any) -> dict[str, str] | None:
    """把选项归一成 ``{"label","description"}``（codex / dsh 选项形状不同）。"""
    if isinstance(raw, dict):
        label = str(raw.get("label") or raw.get("title") or raw.get("value") or "").strip()
        desc = str(raw.get("description") or raw.get("detail") or "").strip()
        if not label:
            return None
        return {"label": label, "description": desc}
    text = str(raw or "").strip()
    return {"label": text, "description": ""} if text else None


def codex_question_payload(params: Any) -> dict[str, Any]:
    """把 codex ``item/tool/requestUserInput`` 负载归一成统一请求。

    codex 协议形状::

        params = {"threadId", "turnId", "itemId",
                  "questions": [{"id", "header", "question", "isOther",
                                 "isSecret", "options": [{"label","description"}]}]}

    统一负载里的 options 一律归一为 ``[{"label","description"}]``。
    """
    p = params if isinstance(params, dict) else {}
    raw_questions = p.get("questions") if isinstance(p.get("questions"), list) else []
    questions: list[dict[str, Any]] = []
    for q in raw_questions:
        if not isinstance(q, dict):
            continue
        qid = str(q.get("id") or "")
        if not qid:
            continue
        opts = [o for o in (_norm_option(x) for x in (q.get("options") or [])) if o]
        item: dict[str, Any] = {
            "id": qid,
            "question": str(q.get("question") or ""),
            "header": str(q.get("header") or ""),
        }
        if opts:
            item["options"] = opts
        if q.get("isOther"):
            item["isOther"] = True
        if q.get("isSecret"):
            item["isSecret"] = True
        questions.append(item)
    first = questions[0] if questions else {"id": "", "question": ""}
    return {
        "kind": "question",
        "question": str(first.get("question") or "需要你的回复"),
        "detail": str(first.get("header") or ""),
        "options": _pick_options(first.get("options")),
        "questions": questions,
        "tool": "requestUserInput",
        "allow_custom": True,
    }


def codex_question_response(
    payload: dict[str, Any], answer: dict[str, Any] | None,
) -> dict[str, Any]:
    """统一回答 → codex ``ToolRequestUserInputResponse`` 的 wire dict。

    codex 响应形状：``{"answers": {questionId: {"answers": [str, ...]}}}``。
    每道题都给条目（即使空），避免 CLI 侧缺键解析失败；中止 / 取消时给空答案。
    """
    questions = payload.get("questions") if isinstance(payload.get("questions"), list) else []
    q_ids = [str(q.get("id") or "") for q in questions if isinstance(q, dict) and q.get("id")]
    out: dict[str, dict[str, list[str]]] = {qid: {"answers": []} for qid in q_ids}
    if isinstance(answer, dict):
        raw_answers = answer.get("answers")
        if isinstance(raw_answers, list) and raw_answers:
            for item in raw_answers:
                if not isinstance(item, dict):
                    continue
                qid = str(item.get("id") or "")
                if qid not in out:
                    continue
                values = [str(s) for s in (item.get("selected") or []) if str(s).strip()]
                custom = str(item.get("custom") or "").strip()
                if custom and custom not in values:
                    values.append(custom)
                out[qid] = {"answers": values}
        elif isinstance(answer.get("answer"), str) and answer["answer"].strip():
            first_id = q_ids[0] if q_ids else ""
            if first_id:
                out[first_id] = {"answers": [answer["answer"].strip()]}
    return {"answers": out}


# ---------------------------------------------------------------------------
# dsh：提问（on_user_question）与审批（approval/request）
# ---------------------------------------------------------------------------
def _pick_options(raw: Any) -> list[Any]:
    if isinstance(raw, list):
        return list(raw)
    return []


def dsh_question_payload(request: Any) -> dict[str, Any]:
    """把 dsh ``UserQuestionRequest`` 归一成统一请求负载（保留多问题批量）。"""
    if isinstance(request, dict):
        raw_questions = request.get("questions")
        sdk_id = str(request.get("requestId") or request.get("request_id") or "")
    else:
        raw_questions = getattr(request, "questions", None)
        sdk_id = str(getattr(request, "request_id", "") or "")
    questions: list[dict[str, Any]] = []
    for q in raw_questions or []:
        if not isinstance(q, dict):
            continue
        item: dict[str, Any] = {
            "id": str(q.get("id") or ""),
            "question": str(q.get("question") or ""),
        }
        options = _pick_options(q.get("options"))
        if options:
            item["options"] = options
        for key in ("detail", "presentation", "description", "multiSelect"):
            if q.get(key) not in (None, "", [], {}):
                item[key] = q[key]
        questions.append(item)
    first = questions[0] if questions else {"id": "", "question": ""}
    return {
        "kind": "question",
        "question": str(first.get("question") or "需要你的回复"),
        "detail": str(first.get("detail") or ""),
        "options": _pick_options(first.get("options")),
        "questions": questions,
        "tool": sdk_id,
    }


def dsh_question_response(
    payload: dict[str, Any], answer: dict[str, Any] | None,
) -> dict[str, Any]:
    """统一回答 → dsh ``UserQuestionAnswer`` 的 wire dict。

    ``answer is None`` 表示请求被中止 / 取消（轮次取消或用户放弃）→ 返回
    ``{"cancelled": True}``，这是 dsh 原生的「驳回提问」回执（结束本轮）。
    有回答时逐题给出条目（没答的题给空答案，空批不是默认同意）。
    """
    if answer is None:
        return {"cancelled": True}
    questions = payload.get("questions") if isinstance(payload.get("questions"), list) else []
    q_ids = [str(q.get("id") or "") for q in questions if isinstance(q, dict)]
    out: list[dict[str, Any]] = []
    if isinstance(answer, dict):
        raw_answers = answer.get("answers")
        if isinstance(raw_answers, list) and raw_answers:
            for item in raw_answers:
                if not isinstance(item, dict):
                    continue
                a: dict[str, Any] = {
                    "id": str(item.get("id") or ""),
                    "selected": [str(s) for s in (item.get("selected") or []) if str(s).strip()],
                }
                custom = item.get("custom")
                if custom not in (None, ""):
                    a["custom"] = str(custom)
                out.append(a)
        elif isinstance(answer.get("answer"), str) and answer["answer"].strip():
            # 简版回答（只有文本）：归到第一个问题
            first_id = q_ids[0] if q_ids else ""
            out.append({
                "id": first_id, "selected": [], "custom": answer["answer"].strip(),
            })
    if not out:
        # 没有有效回答：逐题给空答案（SDK 要求每个问题都有条目；空批不是默认同意）
        out = [{"id": qid, "selected": []} for qid in q_ids]
    return {"answers": out}


def dsh_approval_payload(params: Any) -> dict[str, Any]:
    """把 dsh ``approval/request`` 负载（ApprovalRequestParams）归一成统一负载。"""
    p = params if isinstance(params, dict) else {}
    tool = str(p.get("toolName") or p.get("tool_name") or "")
    reason = str(p.get("reason") or "")
    question = f"允许执行工具「{tool}」？" if tool else "需要你的授权才能继续"
    return {
        "kind": "approval",
        "question": question,
        "detail": reason,
        "options": [],
        "questions": [],
        "tool": tool,
    }


def dsh_approval_response(answer: dict[str, Any] | None) -> dict[str, Any]:
    """统一回答 → dsh ``ApprovalRequestResult`` 的 wire dict。

    合法 outcome：``allowed-once``（唯一授予）/ ``rejected`` / ``cancelled``。
    """
    if not answer:
        return {"outcome": "cancelled"}
    approved = answer.get("approved")
    if approved is None:
        text = str(answer.get("answer") or "").strip().lower()
        approved = text in ("allow", "approve", "yes", "accept", "允许", "同意")
    elif not isinstance(approved, bool):
        # 非布尔类型严格拒绝（1.1.1）：默认拒绝，绝不把 "false" 当允许
        return {"outcome": "rejected"}
    return {"outcome": "allowed-once" if approved else "rejected"}


# ---------------------------------------------------------------------------
# 管理器级稳定路由（runtime 只构建一次，当前轮通过 set_bridge 切换）
# ---------------------------------------------------------------------------
class UserInputRouter:
    """把基座侧的固定回调转发给「当前轮」的 :class:`UserInputBridge`。

    为什么需要它：runtime / 子进程在会话首次创建时构建并缓存，而用户输入桥
    是**每轮一个**。基座回调必须绑定一个生命周期 == runtime 的稳定对象，
    再由它按当前轮查找桥；没有桥（未启用 / 两轮间隙）时一律 fail-closed。

    同时是 codex 的 ``_approval_handler(method, params) -> dict`` 可调用对象。
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._bridge: UserInputBridge | None = None

    def set_bridge(self, bridge: UserInputBridge | None) -> None:
        with self._lock:
            self._bridge = bridge

    def clear_bridge(self, bridge: UserInputBridge | None = None) -> None:
        """清除当前桥（只清自己那一个，避免误清下一轮已注册的桥）。"""
        with self._lock:
            if bridge is None or self._bridge is bridge:
                self._bridge = None

    def has_bridge(self) -> bool:
        with self._lock:
            return self._bridge is not None

    def request(
        self,
        payload: dict[str, Any],
        *,
        cancel_event: threading.Event | None = None,
    ) -> dict[str, Any] | None:
        with self._lock:
            bridge = self._bridge
        if bridge is None:
            return None
        return bridge.request(payload, cancel_event=cancel_event)

    # ---- codex：_approval_handler(method, params) -> dict ----
    def __call__(self, method: str, params: Any = None) -> dict[str, Any]:
        method_s = str(method or "")
        if method_s == "item/tool/requestUserInput":
            payload = codex_question_payload(params)
            return codex_question_response(payload, self.request(payload))
        if method_s in (
            "item/commandExecution/requestApproval",
            "item/fileChange/requestApproval",
        ):
            payload = codex_approval_payload(method_s, params)
            return codex_decision(self.request(payload))
        # 未识别的服务端请求：保持 SDK 默认回执（空对象）
        return {}

    # ---- dsh：on_user_question(request, cancelled_event) -> dict ----
    def dsh_question_handler(
        self, request: Any, cancelled: threading.Event | None = None,
    ) -> dict[str, Any]:
        payload = dsh_question_payload(request)
        return dsh_question_response(
            payload, self.request(payload, cancel_event=cancelled),
        )

    # ---- dsh：approval/request 负载 -> 回执 dict ----
    def dsh_approval_handler(self, params: Any) -> dict[str, Any]:
        payload = dsh_approval_payload(params)
        return dsh_approval_response(self.request(payload))

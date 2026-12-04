"""Telegram Channel — remote control from your phone (B5).

OpenClaw channel pattern, single-channel v1: long-polling bot that
forwards chat text as agent goals and replies back. Pairing-code gate
(only the chat that presents the code may talk to the agent); approval
requests are notified with a hint to open the app (inline approve
buttons are v2).

Live use requires a bot token: POST /api/v1/system/telegram
{"bot_token": "..."} (stored in <data>/telegram.json), then the channel
starts on the next server boot or POST {"action": "start"}.
"""

from __future__ import annotations

import json
import logging
import secrets
import threading
import time
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

API = "https://api.telegram.org"

_pairing_codes: dict[str, float] = {}  # code -> expiry ts
_lock = threading.Lock()
PAIRING_TTL_S = 600


def _config_path() -> Path:
    import os

    data = os.environ.get("ZCODE_DATA_DIR") or str(
        Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "zcode"
    )
    return Path(data) / "telegram.json"


def read_config() -> dict[str, Any]:
    try:
        cfg = json.loads(_config_path().read_text(encoding="utf-8"))
        if isinstance(cfg, dict):
            cfg.pop("bot_token", None)  # never echo the token
            return cfg
    except Exception:
        pass
    return {}


def write_config(bot_token: str | None = None, allowed_chat_id: str | None = None) -> dict[str, Any]:
    cfg: dict[str, Any] = {}
    try:
        cfg = json.loads(_config_path().read_text(encoding="utf-8"))
    except Exception:
        pass
    if bot_token is not None:
        cfg["bot_token"] = bot_token
    if allowed_chat_id is not None:
        cfg["allowed_chat_id"] = allowed_chat_id
    _config_path().parent.mkdir(parents=True, exist_ok=True)
    _config_path().write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
    out = dict(cfg)
    out.pop("bot_token", None)
    return out


# ── pairing ─────────────────────────────────────────────────────────

def issue_pairing_code() -> str:
    code = secrets.token_hex(3).upper()
    with _lock:
        now = time.time()
        for k in [k for k, exp in _pairing_codes.items() if exp < now]:
            del _pairing_codes[k]
        _pairing_codes[code] = now + PAIRING_TTL_S
    return code


def try_pair(code: str, chat_id: str) -> bool:
    """Bind a chat via a valid pairing code (single-use)."""
    with _lock:
        exp = _pairing_codes.get(code.strip().upper())
        if exp is None or exp < time.time():
            return False
        del _pairing_codes[code.strip().upper()]
    write_config(allowed_chat_id=str(chat_id))
    logger.info("telegram chat %s paired", chat_id)
    return True


def is_allowed(chat_id: str) -> bool:
    try:
        cfg = json.loads(_config_path().read_text(encoding="utf-8"))
        return str(cfg.get("allowed_chat_id")) == str(chat_id)
    except Exception:
        return False


# ── updates handling (pure, testable without network) ───────────────

def handle_update(
    update: dict[str, Any],
    *,
    send_fn,
    run_goal_fn,
    edit_fn=None,
    react_fn=None,
    transcribe_fn=None,
    resolve_approval_fn=None,
) -> str | None:
    """Route one Telegram update. Returns the outcome (or None).

    Delivery is dependency-injected so tests run fully offline:
    send_fn(chat_id, text) -> msg_id | None
    edit_fn(chat_id, msg_id, text)            (draft streaming lite)
    react_fn(chat_id, message_id)             (ack 👀 reaction)
    transcribe_fn(file_id) -> text | None     (voice messages)
    resolve_approval_fn(request_id, approve)  (inline buttons)
    run_goal_fn(goal) runs the agent.
    """
    # F1-3: inline keyboard callbacks (approval buttons)
    cq = update.get("callback_query")
    if cq:
        data = str(cq.get("data") or "")
        if data.startswith("apr:") and resolve_approval_fn is not None:
            # A′9-fix2: the resolve itself sits behind the pairing gate —
            # an unpaired chat pressing the button must not be able to
            # approve or deny a high-risk action.
            cq_chat = str((cq.get("message") or {}).get("chat", {}).get("id", ""))
            if not is_allowed(cq_chat):
                send_fn(cq_chat, "⛔ 未授权。仅配对聊天可以处理审批按钮。")
                return "denied"
            # NIT (A′9-fix): button presses count as user activity too —
            # paired chats only (same gate as text messages).
            try:
                from packages.kernel.heartbeat import get_heartbeat_service

                get_heartbeat_service().note_user_activity()
            except Exception:
                logger.debug("heartbeat activity hook failed", exc_info=True)
            _, req_id, decision = data.split(":", 2)
            try:
                resolve_approval_fn(req_id, decision == "approve")
                return f"approval_{decision}"
            except Exception as e:
                logger.warning("telegram approval resolve failed: %s", e)
                return "approval_error"
        return None

    msg = update.get("message") or {}
    chat_id = str(msg.get("chat", {}).get("id", ""))
    text = str(msg.get("text", "")).strip()

    # F3-2: voice message → transcribe → treat as text
    voice = msg.get("voice")
    if voice and not text:
        if transcribe_fn is None:
            send_fn(chat_id, "🗣 语音识别引擎不可用（安装 whisper 或配置 STT_API_URL 后可用）。")
            return "voice_unavailable"
        transcript = transcribe_fn(str(voice.get("file_id", "")))
        if not transcript:
            send_fn(chat_id, "🗣 未能识别该语音内容。")
            return "voice_empty"
        text = transcript

    if not chat_id or not text:
        return None

    # F1-4: ack — react to the user's message immediately (👀)
    if react_fn is not None and msg.get("message_id"):
        react_fn(chat_id, msg["message_id"])

    if text.startswith("/start"):
        parts = text.split()
        if len(parts) > 1 and try_pair(parts[1], chat_id):
            send_fn(chat_id, "✅ 配对成功，现在可以直接发消息指挥你的助手了。")
            return "paired"
        send_fn(chat_id, "❌ 配对码无效或已过期。请在应用里生成新配对码。")
        return "pair_failed"

    # A′9-fix: everything below only for the paired chat — a stranger's
    # message must not reset the unanswered-LLM-outbound streak nor touch
    # the local clipboard.
    if not is_allowed(chat_id):
        send_fn(chat_id, "⛔ 未配对。请先在应用里生成配对码并发送 /start <配对码>。")
        return "denied"

    try:
        from packages.kernel.heartbeat import get_heartbeat_service

        get_heartbeat_service().note_user_activity()
    except Exception:
        logger.debug("heartbeat activity hook failed", exc_info=True)

    # F3-5: cross-device clipboard
    if text == "/clip":
        clip = _read_local_clipboard()
        send_fn(chat_id, f"📋 电脑剪贴板当前内容：\n{clip[:3500]}" if clip else "📋 电脑剪贴板为空")
        return "clip_read"
    if text.startswith("/clip "):
        content = text[len("/clip "):].strip()
        _write_local_clipboard(content)
        send_fn(chat_id, f"📋 已写入电脑剪贴板（{len(content)} 字符）。")
        return "clip_write"

    # F1-4: draft streaming lite — placeholder edited to the final result
    draft_id = send_fn(chat_id, "⏳ 收到，正在处理…")
    try:
        result = run_goal_fn(text)
        reply = str(result)[:3500] or "(done)"
    except Exception as e:
        reply = f"❌ 执行失败: {e}"
    if draft_id is not None and edit_fn is not None:
        edit_fn(chat_id, draft_id, reply)
    else:
        send_fn(chat_id, reply)
    return "handled"


def _read_local_clipboard() -> str:
    import subprocess

    try:
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-Command",
             "[Console]::OutputEncoding=[Text.Encoding]::UTF8; Get-Clipboard -Raw"],
            capture_output=True, timeout=15, creationflags=0x08000000,
        )
        return proc.stdout.decode("utf-8", errors="replace").strip()
    except Exception:
        return ""


def _write_local_clipboard(content: str) -> bool:
    import base64
    import subprocess

    try:
        b64 = base64.b64encode(content.encode("utf-8")).decode()
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-Command",
             f"Set-Clipboard -Value ([Text.Encoding]::UTF8.GetString("
             f"[Convert]::FromBase64String('{b64}')))"],
            capture_output=True, timeout=15,
            creationflags=0x08000000,
        )
        return proc.returncode == 0
    except Exception:
        return False


# ── the long-polling channel thread ─────────────────────────────────

class TelegramChannel:
    def __init__(self) -> None:
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._offset = 0
        self._pushed_approvals: set = set()  # approval ids already sent to TG

    def status(self) -> dict[str, Any]:
        return {
            "running": self._thread is not None and self._thread.is_alive(),
            "configured": self._token() is not None,
            "paired": read_config().get("allowed_chat_id") is not None,
        }

    @staticmethod
    def _token() -> str | None:
        try:
            return json.loads(_config_path().read_text(encoding="utf-8")).get("bot_token")
        except Exception:
            return None

    def start(self) -> dict[str, Any]:
        if not self._token():
            return {"started": False, "reason": "no bot_token configured"}
        if self._thread is not None and self._thread.is_alive():
            return self.status()
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, daemon=True, name="telegram-channel")
        self._thread.start()
        return self.status()

    def _run(self) -> None:
        import httpx

        token = self._token()
        self._pushed_approvals = set()
        while not self._stop.wait(1):
            try:
                self._push_pending_approvals(token)
                resp = httpx.get(
                    f"{API}/bot{token}/getUpdates",
                    params={"timeout": 25, "offset": self._offset},
                    timeout=30,
                )
                for upd in resp.json().get("result", []):
                    self._offset = upd["update_id"] + 1
                    self._dispatch(upd, token)
            except Exception:
                logger.debug("telegram poll failed", exc_info=True)
                time.sleep(3)

    def _push_pending_approvals(self, token: str) -> None:
        """F1-3: new pending gateway approvals → Telegram inline buttons."""
        import httpx

        chat_id = read_config().get("allowed_chat_id")
        if not chat_id:
            return
        try:
            from packages.db.session import SessionLocal
            from packages.db.repositories.approval_request_repo import (
                ApprovalRequestRepository,
            )

            db = SessionLocal()
            try:
                pending = ApprovalRequestRepository.get_pending(db, tenant_id="default")
            finally:
                db.close()
            for req in pending:
                rid = str(req.id)
                if rid in self._pushed_approvals:
                    continue
                self._pushed_approvals.add(rid)
                try:
                    httpx.post(
                        f"{API}/bot{token}/sendMessage",
                        json={
                            "chat_id": chat_id,
                            "text": f"⚠️ 需要审批：{getattr(req, 'tool_name', '操作')}"
                                    f"（风险 {getattr(req, 'risk_level', '?')}）",
                            "reply_markup": {
                                "inline_keyboard": [[
                                    {"text": "✅ 批准", "callback_data": f"apr:{rid}:approve"},
                                    {"text": "❌ 拒绝", "callback_data": f"apr:{rid}:reject"},
                                ]]
                            },
                        },
                        timeout=15,
                    )
                except Exception:
                    logger.debug("approval push failed", exc_info=True)
        except Exception:
            logger.debug("approval scan failed", exc_info=True)

    @staticmethod
    def _resolve_approval(request_id: str, approve: bool) -> None:
        """F1-3: inline-button callback → in-process gateway resolve."""
        import asyncio as _a

        from apps.api_server.dependencies import get_orchestrator
        from packages.db.models import ApprovalRequestStatus, TaskStep
        from packages.db.session import SessionLocal
        from packages.execution.approval_service import ApprovalService
        from packages.db.repositories.approval_request_repo import (
            ApprovalRequestRepository,
        )

        db = SessionLocal()
        try:
            req = ApprovalRequestRepository.get_by_id(db, request_id)
            svc = ApprovalService(db)
            svc.vote(request_id, "telegram-user", "approve" if approve else "reject")
            result = svc.resolve(request_id)
            db.commit()
            if result.status in (ApprovalRequestStatus.APPROVED, ApprovalRequestStatus.REJECTED):
                if db.get(TaskStep, req.step_run_id) is not None:
                    coro = get_orchestrator().resume_after_approval(request_id)
                    try:
                        _a.get_event_loop()
                        _a.run(coro)  # channel thread has no running loop
                    except RuntimeError:
                        pass
        finally:
            db.close()

    def _dispatch(self, update: dict[str, Any], token: str) -> None:
        import httpx

        def send(chat_id: str, text: str):
            try:
                resp = httpx.post(
                    f"{API}/bot{token}/sendMessage",
                    json={"chat_id": chat_id, "text": text}, timeout=15,
                )
                return resp.json().get("result", {}).get("message_id")
            except Exception:
                logger.debug("telegram send failed", exc_info=True)
                return None

        def edit(chat_id: str, msg_id, text: str) -> None:
            try:
                httpx.post(f"{API}/bot{token}/editMessageText",
                           json={"chat_id": chat_id, "message_id": msg_id, "text": text},
                           timeout=15)
            except Exception:
                logger.debug("telegram edit failed", exc_info=True)

        def react(chat_id: str, message_id) -> None:
            try:
                httpx.post(f"{API}/bot{token}/setMessageReaction",
                           json={"chat_id": chat_id, "message_id": message_id,
                                 "reaction": [{"type": "emoji", "emoji": "👀"}]},
                           timeout=15)
            except Exception:
                logger.debug("telegram react failed", exc_info=True)

        def transcribe(file_id: str) -> str | None:
            try:
                info = httpx.get(f"{API}/bot{token}/getFile",
                                 params={"file_path": file_id}, timeout=15).json()
                path = info.get("result", {}).get("file_path")
                if not path:
                    return None
                import tempfile

                ogg = tempfile.mktemp(suffix=".ogg")
                with httpx.stream("GET", f"{API}/file/bot{token}/{path}", timeout=60) as r, \
                        open(ogg, "wb") as f:
                    for chunk in r.iter_bytes():
                        f.write(chunk)
                from packages.voice.voice_service import SpeechToText

                stt = SpeechToText()
                if not stt.is_available:
                    return None
                return stt.transcribe(ogg, language="zh")
            except Exception:
                logger.debug("telegram voice transcribe failed", exc_info=True)
                return None

        def run_goal(goal: str) -> str:
            # run through the production orchestrator path
            from apps.api_server.dependencies import get_orchestrator
            from packages.executor.tools.base import ExecutionContext
            from packages.db.session import run_async as ra
            from packages.db.repositories.task_repo import TaskRepository
            from packages.agent_core.schemas import TaskCreate

            task = ra(TaskRepository.create, TaskCreate(goal=goal, edition="personal"))
            context = ExecutionContext(
                task_id=task.id, step_id="telegram",
                principal_id=str(task.user_id), edition="personal",
            )
            result = get_orchestrator().execute_existing(task.id, context=context)
            try:
                import asyncio as _a

                if _a.get_event_loop().is_running():
                    import concurrent.futures

                    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
                        result = pool.submit(_a.run, result).result(timeout=600)
                else:
                    result = _a.run(result)
            except RuntimeError:
                pass
            return str(result)

        handle_update(
            update,
            send_fn=send, run_goal_fn=run_goal,
            edit_fn=edit, react_fn=react,
            transcribe_fn=transcribe,
            resolve_approval_fn=self._resolve_approval,
        )


_channel: TelegramChannel | None = None


def get_telegram_channel() -> TelegramChannel:
    global _channel
    if _channel is None:
        _channel = TelegramChannel()
    return _channel

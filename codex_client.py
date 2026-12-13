"""Versioned Codex 0.177.3 app-server transport for the local voice client.

Public API (no microphone, TTS, shell execution or automatic approvals here):
    client = CodexClient(executable, workspace, on_event=None)
    client.start(timeout=30)  # initialize + initialized, no model turn
    client.read_account()    # local managed-auth state, no token refresh
    client.start_thread(instructions="...", model=None) -> thread_id
    client.send_turn(text, effort=None) -> turn_id  # same model/thread, one active turn
    client.latency  # numeric millisecond metadata only; no text/audio
    client.interrupt() -> bool
    client.resolve_approval(request_id, accept: bool)  # explicit one-time decision
    client.answer_user_input(request_id, {question_id: "answer"})
    client.reject_request(request_id, reason="...")  # secrets/unsupported UI input
    client.close()

Without on_event, consume dictionaries from client.events (queue.Queue).
With on_event, an independent dispatcher calls the callback; callbacks may call
RPC methods without blocking the stdout reader. Use one delivery mode, not both.
Important event types: message, turn_started, turn_completed, error, approval,
user_input, unsupported_request, disconnected. Text only comes from completed
agentMessage items; partial model/tool output is not presented as an answer.

Wire fields were checked against this installed CLI's generated JSON schemas
in work/voice-api-schema and https://developers.openai.com/codex/app-server/.
"""

from __future__ import annotations

from collections import deque
from copy import deepcopy
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import queue
import subprocess
import threading
import time
from typing import Callable


class CodexClientError(RuntimeError):
    pass


class CodexRpcError(CodexClientError):
    def __init__(self, method, error):
        self.method = method
        self.error = error
        super().__init__(f"{method}: {error.get('message', 'Codex RPC failed')}")


@dataclass
class _Pending:
    event: threading.Event = field(default_factory=threading.Event)
    result: object = None
    error: object = None


class CodexClient:
    MAX_LINE_BYTES = 8 * 1024 * 1024
    COMMAND_APPROVAL = "item/commandExecution/requestApproval"
    FILE_APPROVAL = "item/fileChange/requestApproval"
    PERMISSION_APPROVAL = "item/permissions/requestApproval"
    USER_INPUT = "item/tool/requestUserInput"

    def __init__(self, executable, workspace, on_event: Callable | None = None, *, clock=time.monotonic):
        self.executable = str(executable)
        self.workspace = Path(workspace).resolve()
        if self.workspace in {Path(self.workspace.anchor), Path.home().resolve()}:
            raise ValueError("Select a project workspace, not a drive or user profile root")
        self.on_event = on_event
        self._clock = clock
        self.events = queue.Queue(maxsize=256)
        self._callbacks = queue.Queue(maxsize=256)
        self._process = None
        self._reader = self._stderr_reader = self._dispatcher = None
        self._write_lock = threading.Lock()
        self._state_lock = threading.RLock()
        self._thread_start_lock = threading.Lock()
        self._pending = {}
        self._server_requests = {}
        self._next_id = 1
        self._closed = threading.Event()
        self._ready = False
        self._initialize_result = None
        self.thread_id = None
        self._active_turn_id = None
        self._turn_starting = False
        self._finished_turns = deque(maxlen=64)
        self._seen_messages = deque(maxlen=256)
        self._stderr_tail = deque(maxlen=20)
        self._latency = {}
        self._turn_sent_at = None
        self._first_output_recorded = False

    @property
    def latency(self):
        with self._state_lock:
            return dict(self._latency)

    def _record_latency(self, name, started):
        with self._state_lock:
            self._latency[name] = round(max(0, self._clock() - started) * 1000, 1)

    def _record_first_output(self):
        with self._state_lock:
            if self._turn_sent_at is not None and not self._first_output_recorded:
                self._record_latency("first_output_ms", self._turn_sent_at)
                self._first_output_recorded = True

    @property
    def busy(self):
        with self._state_lock:
            return self._turn_starting or self._active_turn_id is not None

    @property
    def active_turn_id(self):
        with self._state_lock:
            return self._active_turn_id

    def start(self, timeout=30):
        if self._process is not None:
            if self._ready and self._process.poll() is None:
                return self._initialize_result
            raise CodexClientError("Create a new CodexClient after shutdown")
        if not self.workspace.is_dir():
            raise CodexClientError("Codex workspace does not exist")
        started = self._clock()
        self._process = subprocess.Popen(
            [self.executable, "app-server", "--listen", "stdio://"],
            cwd=str(self.workspace), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace",
            bufsize=1, shell=False,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        if self.on_event:
            self._dispatcher = threading.Thread(target=self._dispatch, daemon=True)
            self._dispatcher.start()
        self._reader = threading.Thread(target=self._read_stdout, daemon=True)
        self._stderr_reader = threading.Thread(target=self._read_stderr, daemon=True)
        self._reader.start()
        self._stderr_reader.start()
        try:
            result = self._rpc("initialize", {
                "clientInfo": {"name": "codex_voice_local", "title": "Codex Voice", "version": "0.2.0"},
                "capabilities": {"experimentalApi": True, "requiredHumanApproval": True},
            }, timeout)
            self._write({"method": "initialized", "params": {}})
            self._initialize_result, self._ready = result, True
            self._record_latency("initialize_ms", started)
            return result
        except Exception:
            self.close()
            raise

    def read_account(self, timeout=15):
        self._require_ready()
        return self._rpc("account/read", {"refreshToken": False}, timeout)

    def start_thread(self, instructions="", model=None, timeout=30):
        self._require_ready()
        with self._thread_start_lock:
            if self.thread_id:
                return self.thread_id
            params = {"cwd": str(self.workspace), "sandbox": "workspace-write",
                      "approvalPolicy": "on-request", "approvalsReviewer": "user"}
            if instructions:
                params["developerInstructions"] = instructions
            if model:
                params["model"] = model
            started = self._clock()
            result = self._rpc("thread/start", params, timeout)
            self._record_latency("thread_start_ms", started)
            thread_id = result.get("thread", {}).get("id")
            if not isinstance(thread_id, str) or not thread_id:
                raise CodexClientError("Codex did not return a thread identifier")
            self.thread_id = thread_id
            return thread_id

    def send_turn(self, text, timeout=30, *, effort=None):
        self._require_ready()
        if not self.thread_id:
            raise CodexClientError("Call start_thread before sending a task")
        if not isinstance(text, str) or not text.strip() or len(text) > 16000:
            raise ValueError("Task must be nonempty text of at most 16000 characters")
        if effort is not None and (not isinstance(effort, str) or not effort.strip() or len(effort) > 32):
            raise ValueError("Effort must be a nonempty native model effort value")
        with self._state_lock:
            if self.busy:
                raise CodexClientError("A Codex turn is already active")
            self._turn_starting = True
            finished_before = tuple(self._finished_turns)
            self._turn_sent_at = self._clock()
            self._first_output_recorded = False
            self._latency = {key: value for key, value in self._latency.items()
                             if key in {"initialize_ms", "thread_start_ms"}}
        timed_out = False
        try:
            params = {"threadId": self.thread_id, "input": [{"type": "text", "text": text}]}
            if effort is not None:
                params["effort"] = effort
            result = self._rpc("turn/start", params, timeout)
            self._record_latency("turn_ack_ms", self._turn_sent_at)
            turn_id = result.get("turn", {}).get("id")
            if not isinstance(turn_id, str) or not turn_id:
                raise CodexClientError("Codex did not return a turn identifier")
            with self._state_lock:
                if turn_id not in self._finished_turns:
                    self._active_turn_id = turn_id
            return turn_id
        except TimeoutError:
            timed_out = True
            raise
        finally:
            with self._state_lock:
                # A timed-out acknowledgement does not prove that the server
                # rejected the task. Keep followups blocked until a native turn
                # notification reconciles state or the client is closed.
                self._turn_starting = bool(timed_out and not self._closed.is_set()
                    and self._active_turn_id is None and tuple(self._finished_turns) == finished_before)

    def interrupt(self, timeout=10):
        with self._state_lock:
            turn_id, thread_id = self._active_turn_id, self.thread_id
        if not turn_id or not thread_id:
            return False
        self._rpc("turn/interrupt", {"threadId": thread_id, "turnId": turn_id}, timeout)
        return True

    def resolve_approval(self, request_id, accept: bool):
        if not isinstance(accept, bool):
            raise ValueError("Approval must be an explicit boolean decision")
        with self._state_lock:
            request = self._server_requests.get(request_id)
            if not request or request["method"] not in {
                self.COMMAND_APPROVAL, self.FILE_APPROVAL, self.PERMISSION_APPROVAL
            }:
                raise CodexClientError("Unknown or already resolved approval")
            if request["method"] == self.PERMISSION_APPROVAL:
                result = {"permissions": request["params"].get("permissions", {}) if accept else {},
                          "scope": "turn"}
            else:
                # Never grant a session cache or persistent policy amendment.
                result = {"decision": "accept" if accept else "decline"}
            self._write({"id": request_id, "result": result})
            del self._server_requests[request_id]

    def answer_user_input(self, request_id, answers):
        with self._state_lock:
            request = self._server_requests.get(request_id)
            if not request or request["method"] != self.USER_INPUT:
                raise CodexClientError("Unknown or already answered question")
            if any(q.get("isSecret") for q in request["params"].get("questions", [])):
                raise CodexClientError("Secret input requires a supported native client")
            allowed = {q["id"] for q in request["params"].get("questions", [])}
            if not isinstance(answers, dict) or set(answers) != allowed:
                raise ValueError("Answer every requested question by its identifier")
            payload = {}
            for key, value in answers.items():
                if not isinstance(value, str) or not value.strip() or len(value) > 4000:
                    raise ValueError("Question answers must be nonempty bounded text")
                payload[key] = {"answers": [value]}
            self._write({"id": request_id, "result": {"answers": payload}})
            del self._server_requests[request_id]

    def reject_request(self, request_id, reason="Use a supported native client for this request"):
        """Cancel a pending request, especially secret/credential user input.

        No empty answer, fabricated credential or approval is submitted. The
        server receives a JSON-RPC error and can report the action as blocked.
        """
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError("Provide a nonempty rejection reason")
        reason = " ".join(reason.split())[:500]
        with self._state_lock:
            if request_id not in self._server_requests:
                raise CodexClientError("Unknown or already resolved request")
            self._write({"id": request_id, "error": {"code": -32000, "message": reason}})
            del self._server_requests[request_id]

    def _require_ready(self):
        if not self._ready or self._closed.is_set():
            raise CodexClientError("Codex app-server is not connected")

    def _rpc(self, method, params, timeout=30):
        if timeout <= 0:
            raise ValueError("RPC timeout must be positive")
        with self._state_lock:
            if self._closed.is_set():
                raise CodexClientError("Codex app-server disconnected")
            request_id = self._next_id
            self._next_id += 1
            pending = self._pending[request_id] = _Pending()
        try:
            self._write({"id": request_id, "method": method, "params": params})
            if not pending.event.wait(timeout):
                raise TimeoutError(f"Codex {method} timed out")
            if pending.error is not None:
                if isinstance(pending.error, Exception):
                    raise pending.error
                raise CodexRpcError(method, pending.error)
            return pending.result
        finally:
            with self._state_lock:
                self._pending.pop(request_id, None)

    def _write(self, packet):
        with self._write_lock:
            if self._process is None or self._process.stdin is None or self._closed.is_set():
                raise CodexClientError("Codex app-server is not running")
            try:
                self._process.stdin.write(json.dumps(packet, ensure_ascii=False) + "\n")
                self._process.stdin.flush()
            except (OSError, ValueError) as error:
                raise CodexClientError("Unable to write to Codex app-server") from error

    def _emit(self, event):
        target = self._callbacks if self.on_event else self.events
        try:
            target.put_nowait(event)
        except queue.Full as error:
            raise CodexClientError("Voice client event queue is full") from error

    def _dispatch(self):
        while not self._closed.is_set() or not self._callbacks.empty():
            try:
                event = self._callbacks.get(timeout=0.25)
            except queue.Empty:
                continue
            try:
                self.on_event(event)
            except Exception:
                # A UI callback must not kill the protocol reader or approve a request.
                pass

    def _read_stdout(self):
        try:
            while not self._closed.is_set():
                line = self._process.stdout.readline(self.MAX_LINE_BYTES + 1)
                if not line:
                    break
                if len(line) > self.MAX_LINE_BYTES:
                    raise CodexClientError("Codex protocol message exceeds limit")
                try:
                    packet = json.loads(line)
                except json.JSONDecodeError as error:
                    raise CodexClientError("Codex returned invalid JSON protocol data") from error
                self._handle_packet(packet)
        except Exception as error:
            try:
                self._emit({"type": "error", "message": str(error)[:1000]})
            except CodexClientError:
                pass
        finally:
            self._disconnect()

    def _read_stderr(self):
        try:
            for line in self._process.stderr:
                # Keep diagnostics only in memory. Never log auth state or model text.
                self._stderr_tail.append(line.rstrip()[:1000])
        except (OSError, ValueError):
            pass

    def _handle_packet(self, packet):
        if not isinstance(packet, dict):
            raise CodexClientError("Unexpected Codex protocol message")
        if "method" not in packet:
            with self._state_lock:
                pending = self._pending.get(packet.get("id"))
                if pending:
                    pending.result, pending.error = packet.get("result"), packet.get("error")
                    pending.event.set()
            return
        method, params = packet["method"], packet.get("params") or {}
        if "id" in packet:
            self._handle_server_request(packet, params)
            return
        thread_id = params.get("threadId")
        if thread_id and self.thread_id and thread_id != self.thread_id:
            return
        if method == "turn/started":
            turn = params.get("turn") or {}
            with self._state_lock:
                self._active_turn_id = turn.get("id")
                self._turn_starting = False
            self._emit({"type": "turn_started", "thread_id": thread_id, "turn_id": turn.get("id")})
        elif method == "item/agentMessage/delta":
            self._record_first_output()
        elif method == "item/completed":
            item = params.get("item") or {}
            if item.get("type") == "agentMessage" and isinstance(item.get("text"), str):
                self._record_first_output()
                if self._turn_sent_at is not None and item.get("phase") != "commentary":
                    self._record_latency("answer_complete_ms", self._turn_sent_at)
                key = (thread_id, params.get("turnId"), item.get("id"))
                if key not in self._seen_messages:
                    self._seen_messages.append(key)
                    # Preserve the native client's explicit presentation decision.
                    # A blocked/recovered answer's original text is not speech.
                    display = (item.get("moderation") or {}).get("display") or {}
                    if display.get("mode") in {"hide", "block"}:
                        self._emit({"type": "message_suppressed", "thread_id": thread_id,
                                    "turn_id": params.get("turnId"), "item_id": item.get("id")})
                        return
                    self._emit({"type": "message", "text": item["text"], "phase": item.get("phase"),
                        "thread_id": thread_id, "turn_id": params.get("turnId"), "item_id": item.get("id"),
                        "questions": item.get("questions"), "native_latency_ms": self.latency})
        elif method == "turn/completed":
            turn = params.get("turn") or {}
            turn_id = turn.get("id")
            if self._turn_sent_at is not None:
                self._record_latency("turn_total_ms", self._turn_sent_at)
            with self._state_lock:
                self._finished_turns.append(turn_id)
                self._turn_starting = False
                if self._active_turn_id == turn_id:
                    self._active_turn_id = None
                stale = [key for key, value in self._server_requests.items()
                         if value["params"].get("turnId") == turn_id]
                for key in stale:
                    del self._server_requests[key]
            self._emit({"type": "turn_completed", "thread_id": thread_id, "turn_id": turn_id,
                        "status": turn.get("status"), "error": turn.get("error"),
                        "native_latency_ms": self.latency})
        elif method == "serverRequest/resolved":
            with self._state_lock:
                self._server_requests.pop(params.get("requestId"), None)
        elif method == "error":
            self._emit({"type": "warning" if params.get("willRetry") else "error",
                        "message": (params.get("error") or {}).get("message", "Codex error"),
                        "thread_id": thread_id, "turn_id": params.get("turnId")})

    def _handle_server_request(self, packet, params):
        method, request_id = packet["method"], packet["id"]
        if self.thread_id and params.get("threadId") not in {None, self.thread_id}:
            self._write({"id": request_id, "error": {"code": -32602, "message": "Unexpected thread"}})
            return
        if method == self.FILE_APPROVAL and params.get("grantRoot") is not None:
            # The installed schema describes this as a session-wide write grant.
            # The voice interface promises explicit one-time approvals only.
            self._write({"id": request_id, "result": {"decision": "decline"}})
            self._emit({"type": "unsupported_request", "method": method, "request_id": request_id,
                        "reason": "Session-wide filesystem grants require a supported native client"})
            return
        if method in {self.COMMAND_APPROVAL, self.FILE_APPROVAL, self.PERMISSION_APPROVAL, self.USER_INPUT}:
            with self._state_lock:
                if request_id in self._server_requests:
                    return
                self._server_requests[request_id] = {"method": method, "params": deepcopy(params)}
            self._emit({"type": "user_input" if method == self.USER_INPUT else "approval",
                        "request_id": request_id, "method": method, "params": deepcopy(params)})
        else:
            # Unknown capabilities, MCP authorization and token refresh never get auto-approved.
            self._write({"id": request_id, "error": {"code": -32601,
                         "message": "This voice client cannot handle this request; use a supported native client"}})
            self._emit({"type": "unsupported_request", "method": method, "request_id": request_id})

    def _disconnect(self):
        with self._state_lock:
            already_closed = self._closed.is_set()
            self._closed.set()
            self._ready = False
            self._active_turn_id = None
            self._turn_starting = False
            for pending in self._pending.values():
                if not pending.event.is_set():
                    pending.error = CodexClientError("Codex app-server disconnected")
                    pending.event.set()
        if not already_closed:
            try:
                self._emit({"type": "disconnected"})
            except CodexClientError:
                pass

    def close(self):
        process = self._process
        if process is None:
            return
        self._disconnect()
        try:
            if process.stdin:
                process.stdin.close()
            if process.poll() is None:
                try:
                    process.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    process.terminate()
                    try:
                        process.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait(timeout=3)
        finally:
            for stream in (process.stdout, process.stderr):
                if stream:
                    stream.close()
            for thread in (self._reader, self._stderr_reader, self._dispatcher):
                if thread and thread is not threading.current_thread():
                    thread.join(timeout=1)


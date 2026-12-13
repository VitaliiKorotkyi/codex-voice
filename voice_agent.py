"""Local Russian voice input to a visible, normally sandboxed Codex CLI."""

from __future__ import annotations

import argparse
import ctypes
from datetime import datetime
import hashlib
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
import unicodedata
import wave

ROOT = Path(__file__).resolve().parent
STATE = ROOT / "state"
LOGGER = logging.getLogger("codex-voice")
LISTENER_MUTEX = r"Local\CodexVoice.Listener.v1"
JOB_MUTEX = r"Local\CodexVoice.NativeJob.v1"
STOP_EVENT = r"Local\CodexVoice.Stop.v1"
TASK_PREFIX = """Задача передана локальным голосовым помощником пользователя.
Прочитай AGENTS.md текущего проекта и следуй его архитектуре и правилам.
Codex координирует установленный native ECC: выбирай подходящие skills и реальные
инструменты. Для независимых подзадач используй native collaboration, если она
доступна. Проверяй результат воспроизводимыми проверками и независимым review.
Сохраняй задачи, владельцев, доказательства и блокеры в штатных артефактах проекта.
Не выдавай подготовленный план за выполнение агента, успешный тест или deployment.
Соблюдай штатные sandbox, approvals и trust. Не изменяй глобальные hooks,
permissions, credentials или автозапуск без соответствующего разрешения.

ЗАДАЧА ПОЛЬЗОВАТЕЛЯ:
"""


def normalize(text: str) -> str:
    text = unicodedata.normalize("NFKC", text).casefold().replace("ё", "е")
    return " ".join(re.sub(r"[^\w\s-]", " ", text).split())


def clean_task(text: str) -> str:
    return " ".join("".join(c for c in text if ord(c) >= 32).split())[:2000]


class WakeState:
    """Wake word may precede the task in the same or following utterance."""

    def __init__(self, wake_word="кодекс", timeout=15):
        wake_word = normalize(wake_word)
        if not wake_word or len(wake_word.split()) != 1:
            raise ValueError("wake_word must be one word")
        self.wake_word = wake_word
        self.timeout = float(timeout)
        self.deadline = 0.0

    def tick(self, now):
        if self.deadline and now >= self.deadline:
            self.deadline = 0.0
            return True
        return False

    def accept(self, text, now):
        self.tick(now)
        text = clean_task(text)
        if not text:
            return "ignore", None
        # Match normalized wake tokens, but keep the task's original spelling,
        # punctuation and case (C#, URLs and project paths are meaningful).
        tokens = list(re.finditer(r"[\w-]+", text))
        wake_index = 1 if tokens and normalize(tokens[0].group()) in {"привет", "эй"} else 0
        has_wake_word = len(tokens) > wake_index and normalize(tokens[wake_index].group()) == self.wake_word
        if has_wake_word:
            text = text[tokens[wake_index].end():]
            text = re.sub(r"^\s*[,;:!?]\s*", "", text, count=1).strip()
            if normalize(text) in {"", "слушай", "пожалуйста"}:
                self.deadline = now + self.timeout
                return "armed", None
        elif not self.deadline:
            return "ignore", None
        self.deadline = 0.0
        control = normalize(text)
        if control in {"отмена", "отмени", "не надо"}:
            return "cancelled", None
        if control in {"останови прослушивание", "выключи прослушивание"}:
            return "stop", None
        return "task", clean_task(text)


def load_config(path):
    with Path(path).open(encoding="utf-8-sig") as stream:
        config = json.load(stream)
    for key in ("workspace", "allowed_workspaces", "codex_executable", "model_path"):
        if not config.get(key):
            raise ValueError(f"Missing config field: {key}")
    for key, lower, upper in (("command_timeout_seconds", 3, 60), ("max_utterance_seconds", 5, 120), ("max_queue", 1, 20)):
        value = config.get(key, {"command_timeout_seconds": 15, "max_utterance_seconds": 30, "max_queue": 5}[key])
        if not lower <= float(value) <= upper:
            raise ValueError(f"Invalid {key}")
        config[key] = value
    if config.get("sample_rate", 16000) != 16000:
        raise ValueError("Use 16000 Hz for this voice model")
    return config


def validate_workspace(config):
    workspace = Path(config["workspace"]).resolve(strict=True)
    if not workspace.is_dir() or workspace == Path(workspace.anchor) or workspace == Path.home().resolve():
        raise ValueError("Select a project directory, not the drive or user profile root")
    allowed = [Path(p).resolve(strict=True) for p in config["allowed_workspaces"]]
    if not any(workspace == root or workspace.is_relative_to(root) for root in allowed):
        raise ValueError("Workspace is outside allowed_workspaces")
    marker = workspace / ".git"
    if marker.is_symlink() or marker.is_junction():
        raise ValueError("Linked .git paths are not allowed")
    if not marker.exists():
        raise ValueError("Workspace needs its own Git repository; refusing the parent home repository")
    git = shutil.which("git.exe") or shutil.which("git")
    if not git:
        raise FileNotFoundError("Git executable not found")
    try:
        result = subprocess.run([git, "-C", str(workspace), "rev-parse", "--show-toplevel"],
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                encoding="utf-8", errors="replace", shell=False, timeout=5,
                                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
    except subprocess.TimeoutExpired as error:
        raise ValueError("Git workspace validation timed out") from error
    if result.returncode != 0:
        raise ValueError("Workspace needs a valid own Git repository")
    if Path(result.stdout.strip()).resolve(strict=True) != workspace:
        raise ValueError("Git top-level must equal the selected workspace")
    return workspace


def build_command(config, text):
    workspace = validate_workspace(config)
    executable = shutil.which(config["codex_executable"])
    if not executable:
        candidate = Path(config["codex_executable"])
        if not candidate.is_file():
            raise FileNotFoundError("Codex executable not found; set codex_executable in config.json")
        executable = str(candidate.resolve())
    if Path(executable).suffix.lower() not in {".exe", ""}:
        raise ValueError("Use the native Codex executable, not a command or shell script")
    text = clean_task(text)
    if not text:
        raise ValueError("Empty task")
    return [executable, "--no-daemon", "--cd", str(workspace), "--sandbox", "workspace-write", "--ask-for-approval", "on-request", TASK_PREFIX + text]


class WindowsHandles:
    def __init__(self):
        if os.name != "nt":
            raise RuntimeError("The live listener supports Windows only")
        self.kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        self.kernel.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_bool, ctypes.c_wchar_p]
        self.kernel.CreateMutexW.restype = ctypes.c_void_p
        self.kernel.CreateEventW.argtypes = [ctypes.c_void_p, ctypes.c_bool, ctypes.c_bool, ctypes.c_wchar_p]
        self.kernel.CreateEventW.restype = ctypes.c_void_p
        self.kernel.OpenEventW.argtypes = [ctypes.c_ulong, ctypes.c_bool, ctypes.c_wchar_p]
        self.kernel.OpenEventW.restype = ctypes.c_void_p
        self.kernel.OpenMutexW.argtypes = [ctypes.c_ulong, ctypes.c_bool, ctypes.c_wchar_p]
        self.kernel.OpenMutexW.restype = ctypes.c_void_p
        self.kernel.CloseHandle.argtypes = [ctypes.c_void_p]
        self.kernel.SetEvent.argtypes = [ctypes.c_void_p]
        self.kernel.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_ulong]

    def mutex(self, name):
        handle = self.kernel.CreateMutexW(None, False, name)
        if not handle:
            raise ctypes.WinError(ctypes.get_last_error())
        if ctypes.get_last_error() == 183:
            self.close(handle)
            return None
        return handle

    def close(self, handle):
        if handle:
            self.kernel.CloseHandle(handle)

    def running(self):
        handle = self.kernel.OpenMutexW(0x00100000, False, LISTENER_MUTEX)
        self.close(handle)
        return bool(handle)

    def stop(self):
        handle = self.kernel.OpenEventW(0x0002, False, STOP_EVENT)
        if not handle:
            return False
        try:
            return bool(self.kernel.SetEvent(handle))
        finally:
            self.close(handle)


class Status:
    def __init__(self):
        self.lock = threading.Lock()
        self._dirty = True
        self.values = {"listening": False, "listener_pid": os.getpid(), "queued": 0,
                       "native_job_pid": None, "last_error": None}

    def update(self, **values):
        with self.lock:
            if not self._dirty and all(key in self.values and self.values[key] == value for key, value in values.items()):
                return
            self.values.update(values)
            self._dirty = True
            self.values["updated_utc"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            temporary = STATE / ("status." + str(os.getpid()) + ".tmp")
            try:
                STATE.mkdir(parents=True, exist_ok=True)
                temporary.write_text(json.dumps(self.values, ensure_ascii=False, indent=2), encoding="utf-8")
                # Windows readers/antivirus can briefly deny rename. Health-file
                # contention must never stop the microphone or a native task.
                for attempt in range(3):
                    try:
                        os.replace(temporary, STATE / "status.json")
                        self._dirty = False
                        break
                    except PermissionError:
                        if attempt == 2:
                            break
                        time.sleep(0.01)
            except OSError:
                pass  # Keep dirty and retry the latest state at the next update.


class AudioDiagnostics:
    """Count capture problems in the callback; publish bounded diagnostics later."""

    def __init__(self, interval=10):
        self.lock = threading.Lock()
        self.interval = interval
        self.status_events = self.dropped_chunks = 0
        self.last_message = ""
        self.last_report = None
        self.reported_counts = (0, 0)

    def record_status(self, message):
        with self.lock:
            self.status_events += 1
            self.last_message = str(message)[:160]

    def record_drop(self):
        with self.lock:
            self.dropped_chunks += 1

    def publish(self, status, now=None):
        now = time.monotonic() if now is None else now
        with self.lock:
            counts = (self.status_events, self.dropped_chunks)
            if counts == self.reported_counts:
                return False
            if self.last_report is not None and now - self.last_report < self.interval:
                return False
            self.reported_counts, self.last_report = counts, now
            message = self.last_message
        # No filesystem I/O or logging runs on the PortAudio callback thread.
        status.update(audio_status_events=counts[0], audio_dropped_chunks=counts[1],
                      last_audio_warning=message or "Audio capture queue overflow")
        LOGGER.warning("Audio capture: status events=%s, dropped chunks=%s, last=%s",
                       counts[0], counts[1], message or "queue overflow")
        return True


class LiveHealth:
    """Publish live input counters without retaining audio or recognized text."""

    def __init__(self, interval=5):
        self.lock = threading.Lock()
        self.interval = interval
        self.received_frames = self.peak_level = self.recognized_utterances = 0
        self.last_publish = None

    def record_audio(self, data, frames):
        peak = max((abs(sample) for sample in memoryview(data).cast("h")), default=0)
        with self.lock:
            self.received_frames += frames
            self.peak_level = max(self.peak_level, peak)

    def record_recognition(self, text):
        if text.strip():
            with self.lock:
                self.recognized_utterances += 1

    def publish(self, status, now=None):
        now = time.monotonic() if now is None else now
        with self.lock:
            if self.last_publish is not None and now - self.last_publish < self.interval:
                return False
            self.last_publish = now
            values = {"received_frames": self.received_frames, "peak_level": self.peak_level,
                      "recognized_utterances": self.recognized_utterances}
            self.peak_level = 0
        status.update(listener_pid=os.getpid(), heartbeat_utc=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                      **values)
        return True


def listener_health(saved, kernel_visible, now=None):
    """A hidden IPC namespace is not proof that another listener has exited."""
    result = dict(saved)
    result["kernel_mutex_visible"] = bool(kernel_visible)
    age = None
    try:
        heartbeat = datetime.fromisoformat(saved.get("heartbeat_utc", "").replace("Z", "+00:00"))
        if heartbeat.tzinfo is not None:
            age = (time.time() if now is None else now) - heartbeat.timestamp()
    except (ValueError, TypeError):
        pass
    fresh = age is not None and -5 <= age <= 20
    result["heartbeat_fresh"] = fresh
    result["heartbeat_age_seconds"] = round(age, 1) if age is not None else None
    if kernel_visible:
        result["listener_process_running"] = True
    elif saved.get("listening") is False or not saved:
        result["listener_process_running"] = False
    elif fresh:
        result["listener_process_running"] = True
    else:
        result["listener_process_running"] = "unknown"
    return result


class NativeConsoleProcess:
    def __init__(self, api, handle, pid):
        self.api, self.handle, self.pid = api, handle, pid
        self.returncode = None

    def close(self):
        if self.handle is not None:
            handle, self.handle = self.handle, None
            self.api.CloseHandle(handle)

    def wait(self, timeout=None):
        if self.returncode is not None:
            return self.returncode
        if self.handle is None:
            raise RuntimeError("Native process handle is closed")
        milliseconds = self.api.INFINITE if timeout is None else max(0, int(timeout * 1000))
        result = self.api.WaitForSingleObject(self.handle, milliseconds)
        if result == self.api.WAIT_TIMEOUT:
            raise subprocess.TimeoutExpired("native Codex console", timeout)
        try:
            if result != self.api.WAIT_OBJECT_0:
                raise OSError("Could not wait for the native Codex process")
            self.returncode = self.api.GetExitCodeProcess(self.handle)
            return self.returncode
        finally:
            self.close()

    def __del__(self):
        try:
            self.close()
        except OSError:
            pass


def launch_native_console(argv, *, cwd, env, inherited_handle):
    """Give the TUI fresh console I/O instead of the listener's pipes/pythonw I/O."""
    if os.name != "nt":
        raise RuntimeError("Native console dispatch supports Windows only")
    import _winapi
    startup = subprocess.STARTUPINFO()
    startup.dwFlags = 0  # In particular, never set STARTF_USESTDHANDLES.
    startup.lpAttributeList = {"handle_list": [inherited_handle]}
    os.set_handle_inheritable(inherited_handle, True)
    try:
        process_handle, thread_handle, pid, _ = _winapi.CreateProcess(
            argv[0], subprocess.list2cmdline(argv), None, None, True,
            subprocess.CREATE_NEW_CONSOLE, env, str(cwd), startup)
    finally:
        os.set_handle_inheritable(inherited_handle, False)
    try:
        _winapi.CloseHandle(thread_handle)
    except OSError:
        _winapi.CloseHandle(process_handle)
        raise
    return NativeConsoleProcess(_winapi, process_handle, pid)


class Jobs:
    def __init__(self, config, status, handles, dry_run=False):
        self.config, self.status, self.handles, self.dry_run = config, status, handles, dry_run
        self.queue = queue.Queue(maxsize=int(config.get("max_queue", 5)))
        self.stop = threading.Event()
        self.worker = threading.Thread(target=self._run, daemon=True)
        self.worker.start()

    def submit(self, text):
        argv = build_command(self.config, text)
        if self.dry_run:
            print(json.dumps({"dry_run": True, "argv": argv}, ensure_ascii=False), flush=True)
            return True
        try:
            task_id = hashlib.sha256((str(time.time_ns()) + text).encode()).hexdigest()[:10]
            self.queue.put_nowait((task_id, argv))
            self.status.update(queued=self.queue.qsize())
            LOGGER.info("Task %s queued; text not logged", task_id)
            print("Задача поставлена в очередь. Окно Codex откроется, когда предыдущая сессия будет закрыта.", flush=True)
            return True
        except queue.Full:
            LOGGER.warning("Task queue is full")
            print("Очередь заполнена. Закройте завершённое окно Codex и повторите команду.", flush=True)
            return False

    def _run(self):
        while not self.stop.is_set():
            try:
                task_id, argv = self.queue.get(timeout=0.25)
            except queue.Empty:
                continue
            handle = None
            try:
                while not self.stop.is_set() and handle is None:
                    handle = self.handles.mutex(JOB_MUTEX)
                    if handle is None:
                        self.status.update(waiting_for_previous_native_window=True)
                        self.stop.wait(0.5)
                if self.stop.is_set():
                    return
                environment = dict(os.environ)
                if environment.get("TERM", "").lower() in {"", "dumb"}:
                    environment["TERM"] = "xterm-256color"
                child = launch_native_console(argv, cwd=self.config["workspace"],
                                              env=environment, inherited_handle=handle)
                self.status.update(native_job_pid=child.pid, queued=self.queue.qsize(), waiting_for_previous_native_window=False)
                LOGGER.info("Task %s native Codex PID %s started", task_id, child.pid)
                code = child.wait()
                LOGGER.info("Task %s native window closed, exit code %s", task_id, code)
                self.status.update(native_job_pid=None, last_exit_code=code, queued=self.queue.qsize())
            except Exception as error:
                LOGGER.exception("Native job could not start")
                self.status.update(last_error=str(error), native_job_pid=None)
                print(f"Ошибка запуска Codex: {error}", flush=True)
            finally:
                self.handles.close(handle)
                self.queue.task_done()


def beep(config):
    if config.get("beep", True) and os.name == "nt":
        import winsound
        winsound.MessageBeep(winsound.MB_OK)


def consume_text(machine, text, now, submit, config):
    event, task = machine.accept(text, now)
    if event == "armed":
        beep(config)
        print("Слушаю задачу…", flush=True)
    elif event == "task":
        if submit(task):
            beep(config)
    elif event == "stop":
        return False
    elif event == "cancelled":
        print("Голосовой ввод отменён.", flush=True)
    return True


def recognizer(config):
    from vosk import Model, KaldiRecognizer, SetLogLevel
    SetLogLevel(-1)
    model_path = Path(config["model_path"])
    if not model_path.is_absolute():
        model_path = ROOT / model_path
    if not (model_path / "am" / "final.mdl").is_file():
        raise FileNotFoundError(f"Russian Vosk model is missing: {model_path}")
    return KaldiRecognizer(Model(str(model_path)), 16000)


def read_wav(path, config, machine, submit):
    decoder = recognizer(config)
    with wave.open(str(path), "rb") as audio:
        if audio.getnchannels() != 1 or audio.getsampwidth() != 2 or audio.getframerate() != 16000:
            raise ValueError("WAV must be PCM16 mono, 16000 Hz")
        while data := audio.readframes(4000):
            if decoder.AcceptWaveform(data):
                if not consume_text(machine, json.loads(decoder.Result()).get("text", ""), time.monotonic(), submit, config):
                    return
        consume_text(machine, json.loads(decoder.FinalResult()).get("text", ""), time.monotonic(), submit, config)


def listen(config, machine, jobs, handles, stop_handle, status):
    import sounddevice as sd
    decoder = recognizer(config)
    chunks = queue.Queue(maxsize=40)
    diagnostics = AudioDiagnostics()
    health = LiveHealth()

    def callback(indata, frames, timestamp, audio_status):
        if audio_status:
            diagnostics.record_status(audio_status)
        data = bytes(indata)
        health.record_audio(data, frames)
        try:
            chunks.put_nowait(data)
        except queue.Full:
            diagnostics.record_drop()

    status.update(listening=True, workspace=str(validate_workspace(config)))
    print('Готово. Скажите: «Кодекс, создай…». Остановка: «Кодекс, останови прослушивание».', flush=True)
    speech_start = None
    with sd.RawInputStream(samplerate=16000, blocksize=4000, device=config.get("device"),
                           dtype="int16", channels=1, callback=callback):
        while handles.kernel.WaitForSingleObject(stop_handle, 0) != 0:
            now = time.monotonic()
            diagnostics.publish(status, now)
            health.publish(status, now)
            if speech_start is None and machine.tick(now):
                print("Время ожидания задачи истекло.", flush=True)
            try:
                chunk = chunks.get(timeout=0.25)
            except queue.Empty:
                continue
            if decoder.AcceptWaveform(chunk):
                text = json.loads(decoder.Result()).get("text", "")
                health.record_recognition(text)
                # The waiting timeout applies to speech onset, not to the time
                # needed to finish a longer spoken task.
                accepted_at = speech_start if speech_start is not None else now
                speech_start = None
                if not consume_text(machine, text, accepted_at, jobs.submit, config):
                    return
            else:
                partial = json.loads(decoder.PartialResult()).get("partial", "")
                if partial and speech_start is None:
                    speech_start = now
                if speech_start is not None and now - speech_start >= float(config["max_utterance_seconds"]):
                    text = json.loads(decoder.FinalResult()).get("text", "")
                    health.record_recognition(text)
                    decoder.Reset()
                    accepted_at, speech_start = speech_start, None
                    if not consume_text(machine, text, accepted_at, jobs.submit, config):
                        return


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", default=str(ROOT / "config.json"))
    parser.add_argument("--devices", action="store_true")
    parser.add_argument("--status", action="store_true")
    parser.add_argument("--stop", action="store_true")
    parser.add_argument("--self-test", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--text", action="append")
    parser.add_argument("--wav", type=Path)
    args = parser.parse_args(argv)
    if args.devices:
        import sounddevice as sd
        print(sd.query_devices())
        return 0
    if args.self_test:
        machine = WakeState()
        assert machine.accept("кодекс", 1) == ("armed", None)
        assert machine.accept("создай тестовый проект", 2) == ("task", "создай тестовый проект")
        assert machine.accept("кодекс проверь тесты", 3) == ("task", "проверь тесты")
        print("Voice state self-test passed. No microphone or Codex job started.")
        return 0
    handles = WindowsHandles()
    if args.stop:
        print("Остановка прослушивания запрошена." if handles.stop() else "Слушатель не запущен.")
        return 0
    if args.status:
        saved = json.loads((STATE / "status.json").read_text(encoding="utf-8")) if (STATE / "status.json").exists() else {}
        print(json.dumps(listener_health(saved, handles.running()), ensure_ascii=False, indent=2))
        return 0
    config = load_config(args.config)
    validate_workspace(config)
    machine = WakeState(config.get("wake_word", "кодекс"), config["command_timeout_seconds"])
    if args.text or args.wav:
        if not args.dry_run:
            parser.error("--text and --wav require --dry-run; they never execute a Codex task")
        submit = lambda text: print(json.dumps({"dry_run": True, "argv": build_command(config, text)}, ensure_ascii=False))
        for text in args.text or []:
            consume_text(machine, text, time.monotonic(), submit, {**config, "beep": False})
        if args.wav:
            read_wav(args.wav, config, machine, submit)
        return 0
    if args.dry_run:
        print(json.dumps({"dry_run": True, "workspace": str(validate_workspace(config)), "model_path": config["model_path"]}, ensure_ascii=False))
        return 0
    mutex = handles.mutex(LISTENER_MUTEX)
    if mutex is None:
        print("CodexVoice уже запущен.")
        return 0
    stop_handle = handles.kernel.CreateEventW(None, True, False, STOP_EVENT)
    if not stop_handle:
        handles.close(mutex)
        raise ctypes.WinError(ctypes.get_last_error())
    STATE.mkdir(parents=True, exist_ok=True)
    handler = RotatingFileHandler(STATE / "voice.log", maxBytes=500_000, backupCount=2, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    LOGGER.addHandler(handler)
    LOGGER.setLevel(logging.INFO)
    status = Status()
    jobs = Jobs(config, status, handles)
    try:
        listen(config, machine, jobs, handles, stop_handle, status)
    except KeyboardInterrupt:
        pass
    except Exception as error:
        LOGGER.exception("Listener stopped")
        status.update(last_error=str(error))
        raise
    finally:
        jobs.stop.set()
        status.update(listening=False, queued=jobs.queue.qsize())
        handles.close(stop_handle)
        handles.close(mutex)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as error:
        print(f"CodexVoice: {error}", file=sys.stderr)
        raise SystemExit(1)

"""Local wake-word, persistent Codex conversation and local Russian speech."""
from __future__ import annotations

import argparse
from collections import deque
from concurrent.futures import ThreadPoolExecutor
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import queue
import re
import sys
import threading
import time

from codex_client import CodexClient
from desktop_actions import DesktopActions
from speech_output import SpeechOutput, speech_text
from voice_agent import (ROOT, STATE, WindowsHandles, Status,
                         LISTENER_MUTEX, STOP_EVENT, normalize, clean_task,
                         load_config, validate_workspace, build_command,
                         recognizer)

LOG = logging.getLogger('codex-voice.dialogue')
VOICE_RULES = '''
Ты — голосовой помощник Кодекс. Общайся по-русски тепло, естественно, на «ты»,
без канцелярита, постоянного «принял» и повторного приветствия в каждом ответе.
Обычно достаточно одного-трёх предложений; длинный ответ давай по просьбе.
Можно дружелюбно поболтать, подхватить шутку или рассказ пользователя о дне.
Когда это уместно, спроси, что нового или как самочувствие; задавай не больше
одного вопроса за раз и не превращай каждую реплику в опрос. Если пользователь
просит спокойный, бодрый или деловой тон, следуй этому в дальнейшей беседе.
Учитывай высказанное настроение, не приписывай человеку чувства и диагнозы.
Не изображай собственные человеческие чувства или исключительную привязанность.
При первом обращении адаптер мог уже спросить, как проходит день: короткий ответ
пользователя на этот вопрос — начало беседы, а не повод требовать рабочую задачу.
В обычной беседе не читай файлы, не проверяй проект и не вызывай инструменты/ECC.
Для действий с компьютером используй только реально доступные инструменты;
честно сообщай о недоступной возможности, не выдавай обещание за выполненное действие.
Не читай программный код, длинные таблицы и секреты вслух: сохраняй артефакты в проекте.
При необходимости задай короткий уточняющий вопрос и дождись следующего сообщения.
После реализации сообщи конкретный результат и проверки. Не выдавай план за выполнение.
Для программирования работай в текущем проекте и соблюдай его AGENTS.md. Подбирай
подходящие native skills ECC и независимых агентов, если collaboration доступна;
проверяй реализацию воспроизводимо. Никаких выдуманных агентов или результатов.
Для чувствительных действий сохраняй обычные разрешения Codex. Не проси диктовать
пароли, токены или другие секреты. Голосовой адаптер не разрешает обход ограничений.
'''


def turn_effort(text, config):
    """Use explicit thorough/complex requests to opt into slower reasoning."""
    thorough = re.search(r'тщательн|подробн|глубок.{0,12}анализ|полный аудит|не спеши|'
                         r'сложн.{0,20}(?:задач|проект|архитектур)|'
                         r'полноценн.{0,12}проект|thorough|in.depth', text.casefold())
    programming = re.search(r'проект|репозитор|программ|код\b|сайт|сборк|\bтест|исправ.{0,15}ошиб|\bбаг|debug|implement', text.casefold())
    key = 'complex_effort' if thorough else 'work_effort' if programming else 'conversation_effort'
    effort = config.get(key, 'high' if thorough else 'medium' if programming else 'low')
    if effort not in {'low', 'medium', 'high'}:
        raise ValueError('Voice effort must be low, medium or high')
    return effort


def configure_endpoint(decoder, config):
    """Use only the public optional Vosk API; older builds retain native defaults."""
    setter = getattr(decoder, 'SetEndpointerDelays', None)
    if not callable(setter):
        return 'default'
    try:
        start = max(1.0, min(float(config.get('endpoint_start_seconds', 5)), 15.0))
        end = max(0.3, min(float(config.get('endpoint_end_seconds', 0.45)), 2.0))
        maximum = max(5.0, min(float(config.get('endpoint_max_seconds', 30)), 120.0))
        setter(start, end, maximum)
    except (TypeError, ValueError, RuntimeError, NotImplementedError):
        return 'default'
    return 'short'


def split_wake(text, wake_word='кодекс'):
    text = clean_task(text)
    words = list(re.finditer(r'[\w-]+', text))
    index = 1 if words and normalize(words[0].group()) in {'эй', 'привет'} else 0
    if len(words) > index and normalize(words[index].group()) == normalize(wake_word):
        return True, text[words[index].end():].lstrip(' ,;:!?.')
    return False, text


def approval_description(event):
    params = event.get('params') or {}
    if event.get('method') == CodexClient.COMMAND_APPROVAL:
        detail = params.get('command') or params.get('reason') or 'запустить команду'
        if params.get('cwd'):
            detail += '. Рабочая папка: ' + str(params['cwd'])
    elif event.get('method') == CodexClient.FILE_APPROVAL:
        detail = params.get('reason') or ('изменить файлы: ' + str(params.get('grantRoot') or params.get('cwd') or 'проекта'))
    else:
        detail = 'получить доступ на время текущей задачи: ' + json.dumps(params.get('permissions') or {}, ensure_ascii=False)
    if not isinstance(detail, str):
        detail = json.dumps(detail, ensure_ascii=False)
    detail = re.sub(r'(?i)\b(password|secret|token|api[_-]?key|authorization)\s*[:=]\s*\S+', r'\1 скрыт', detail)
    return clean_task(detail)


def backend_problem(value):
    """Speak a fixed diagnostic category, never raw native logs or secrets."""
    text = str(value).casefold()
    if any(term in text for term in ('usage limit', 'quota', 'rate limit', 'usage_limit')):
        return 'Достигнут лимит запросов Codex. Нужно дождаться его восстановления или проверить тариф в приложении.'
    if any(term in text for term in ('unauthorized', 'authentication', 'token expired', '401')):
        return 'Нужно восстановить вход в учётную запись Codex через штатное приложение.'
    if any(term in text for term in ('routing discovery', 'network', 'connection', 'timeout', 'timed out')):
        return 'Codex не смог подключиться к модели. Проверьте интернет и доступ приложения к сети; затем повторите запрос.'
    return 'Codex не завершил запрос. Его можно задать заново; автоматически повторять выполненные действия я не буду.'


class Coordinator:
    """Main-thread state; background work reports tagged events, never speech text logs."""
    APPROVAL_SECONDS = 120
    CONFIRM = {'подтверждаю', 'да подтверждаю', 'разрешаю', 'да разрешаю'}
    CANCEL = {'отмена', 'останови выполнение', 'останови задачу', 'прерви задачу'}

    def __init__(self, client, speech, status, config, *, clock=time.monotonic,
                 client_factory=None):
        self.client, self.speech, self.status, self.config = client, speech, status, config
        self.desktop = DesktopActions(config)
        self.clock = clock
        self.client_factory = client_factory or (lambda old: CodexClient(old.executable, old.workspace))
        self.executor = self._executor()
        self.events = queue.Queue()
        self.active_until = 0.0
        self.busy = False
        self.pending_approval = None
        self.questions = None
        self.interactions = deque()
        self.tasks = deque()
        self.last_reply = ''
        self.turn_had_reply = False
        self.stopping = False
        self.backend_ready = False
        self.connection_failed = False
        self.reconnecting = False
        self.sleeping = False
        self._generation = 0
        self._submission = 0
        self._submission_cancel = None
        self._completed_submission = None
        self._finished_turns = deque(maxlen=64)
        self._turn_problem = None
        self._pending_status = None
        self.warming_up = False
        self._greeted = False
        self._request_started_at = None
        self.speech_failed = False

    @staticmethod
    def _executor():
        return ThreadPoolExecutor(max_workers=1, thread_name_prefix='codex-requests')

    def say(self, text):
        self.active_until = self.clock() + float(self.config.get('conversation_timeout_seconds', 90))
        return bool(self.speech.say(text))

    def _background(self, action, success=None, *, operation='interaction', submission=None):
        generation = self._generation
        def perform():
            if generation != self._generation or self.stopping:
                return None
            return action()
        future = self.executor.submit(perform)
        def finished(result):
            metadata = {'generation': generation, 'operation': operation, 'submission': submission}
            try:
                value = result.result()
                if generation != self._generation or self.stopping:
                    if success == 'backend_reconnected' and value is not None:
                        value.close()
                    return
                if success:
                    self.events.put({'type': success, 'value': value, **metadata})
            except Exception as error:
                if generation != self._generation or self.stopping:
                    return
                # Never persist command, microphone, model or credential contents.
                self.events.put({'type': 'local_error', 'error_type': type(error).__name__, **metadata})
        future.add_done_callback(finished)

    def _ensure_backend(self, client):
        client.start(timeout=45)
        styles = {'warm': 'Манера по умолчанию: тёплая, дружелюбная, без навязчивости.',
                  'calm': 'Манера по умолчанию: спокойная, мягкая, без восклицаний.',
                  'cheerful': 'Манера по умолчанию: бодрая, с лёгким уместным юмором.',
                  'business': 'Манера по умолчанию: деловая, коротко и по существу.'}
        style = styles.get(self.config.get('dialogue_style', 'warm'), styles['warm'])
        return client.start_thread(VOICE_RULES + '\n' + style, model=self.config.get('model'), timeout=45)

    def warmup(self):
        """Initialize transport/thread only, serialized with all real user turns."""
        if self.warming_up or self.backend_ready or self.reconnecting or self.connection_failed:
            return
        self.warming_up = True
        self.status.update(backend_state='warming_up')
        client = self.client
        def prepare():
            started = self.clock()
            thread_id = self._ensure_backend(client)
            return {'thread_id': thread_id, 'warmup_ms': round(max(0, self.clock() - started) * 1000, 1),
                    'native_latency_ms': client.latency}
        self._background(prepare, 'backend_warmed', operation='warmup')

    def _native_timing(self, event):
        values = event.get('native_latency_ms') or {}
        allowed = {'initialize_ms', 'thread_start_ms', 'turn_ack_ms', 'first_output_ms',
                   'answer_complete_ms', 'turn_total_ms'}
        numeric = {key: value for key, value in values.items()
                   if key in allowed and isinstance(value, (int, float)) and value >= 0}
        if numeric:
            self.status.update(native_latency_ms=numeric)
            LOG.info('Native latency_ms=%s', json.dumps(numeric, sort_keys=True))

    def _clear_tasks(self):
        count = len(self.tasks)
        self.tasks.clear()
        self.status.update(queued=0)
        return count

    def submit(self, text):
        if self.reconnecting:
            self.say('Переподключение ещё идёт. Дождитесь сообщения о готовности и повторите задачу.')
            return
        if self.connection_failed:
            self.say('Сначала скажите: Кодекс, переподключись. Прошлые команды автоматически повторяться не будут.')
            return
        if self.busy:
            if len(self.tasks) >= int(self.config.get('max_queue', 5)):
                self.say('Очередь заполнена. Дождитесь ответа или скажите: Кодекс, отмена.')
                return
            self.tasks.append(text)
            self.status.update(queued=len(self.tasks))
            self.say('Добавлю это следующим сообщением после текущего запроса.')
            return
        self._submission += 1
        self._request_started_at = self.clock()
        self._turn_problem = None
        self._submission_cancel = cancellation = threading.Event()
        self.busy, self.turn_had_reply = True, False
        self.status.update(busy=True, backend_state='connecting' if not self.backend_ready else 'working')
        if self.config.get('acknowledge_requests', False):
            self.say('Хорошо, разберусь.')
        client = self.client
        effort = turn_effort(text, self.config)
        def send():
            if cancellation.is_set():
                return {'cancelled': True, 'thread_id': client.thread_id}
            thread_id = self._ensure_backend(client)
            if cancellation.is_set():
                return {'cancelled': True, 'thread_id': thread_id}
            turn_id = client.send_turn(text, effort=effort)
            return {'turn_id': turn_id, 'thread_id': thread_id, 'native_latency_ms': client.latency}
        self._background(send, 'request_sent', operation='send', submission=self._submission)

    def _active_interaction(self):
        return self.pending_approval or (self.questions or {}).get('event')

    def _update_interaction_status(self):
        state = (bool(self.pending_approval),
                 len(self.interactions) + bool(self._active_interaction()))
        if state != self._pending_status:
            self.status.update(pending_approval=state[0], pending_interactions=state[1])
            self._pending_status = state

    def _reject_interaction(self, event, reason):
        client = self.client
        def reject():
            if event.get('type') == 'approval':
                client.resolve_approval(event['request_id'], False)
            else:
                client.reject_request(event['request_id'], reason)
        self._background(reject)

    def _discard_interactions(self, reason, *, reject=True):
        pending = list(self.interactions)
        active = self._active_interaction()
        if active:
            pending.insert(0, active)
        self.pending_approval, self.questions = None, None
        self.interactions.clear()
        self._update_interaction_status()
        if reject:
            for event in pending:
                self._reject_interaction(event, reason)

    def _enqueue_interaction(self, event):
        if (self.sleeping or self.connection_failed or self.reconnecting or self.speech_failed
                or getattr(self.speech, 'last_error', None)):
            self._reject_interaction(event, 'The voice user is not available for this request')
            return
        pending = [self._active_interaction(), *self.interactions]
        if any(old and old['request_id'] == event['request_id'] for old in pending):
            return
        maximum = max(1, min(int(self.config.get('max_pending_interactions', 5)), 10))
        if sum(old is not None for old in pending) >= maximum:
            self._reject_interaction(event, 'Voice interaction queue is full')
            self.say('Очередь подтверждений заполнена. Новый запрос отклонён.')
            return
        event = dict(event, expires_at=self.clock() + self.APPROVAL_SECONDS)
        self.interactions.append(event)
        self._show_next_interaction()

    def _show_next_interaction(self):
        if self._active_interaction():
            return
        while self.interactions:
            event = self.interactions.popleft()
            if event['expires_at'] <= self.clock():
                self._reject_interaction(event, 'Voice confirmation expired')
                continue
            if event['type'] == 'approval':
                self.pending_approval = event
                if not self.say('Codex просит разрешение: ' + approval_description(event)
                                + '. Для разового разрешения скажите: подтверждаю. Для отказа: отмена.'):
                    self.pending_approval = None
                    self._reject_interaction(event, 'The approval prompt could not be queued for speech')
                    continue
            else:
                self.questions = {'event': event, 'request_id': event['request_id'],
                                  'questions': event['params']['questions'], 'index': 0, 'answers': {}}
                if not self._ask_question():
                    continue
            break
        self._update_interaction_status()

    def _expire_interactions(self):
        active = self._active_interaction()
        if active and active['expires_at'] <= self.clock():
            self.pending_approval, self.questions = None, None
            self._reject_interaction(active, 'Voice confirmation expired')
            self.say('Время ожидания ответа истекло. Запрос отклонён; разрешение не выдано.')
        retained = deque()
        for event in self.interactions:
            if event['expires_at'] <= self.clock():
                self._reject_interaction(event, 'Voice confirmation expired')
            else:
                retained.append(event)
        self.interactions = retained
        self._show_next_interaction()

    def reconnect(self):
        if self.reconnecting:
            self.say('Переподключение уже идёт. Дождитесь сообщения о готовности.')
            return
        self._clear_tasks()
        if self._submission_cancel:
            self._submission_cancel.set()
        self._discard_interactions('Backend reconnect', reject=False)
        old_client, old_executor = self.client, self.executor
        self._generation += 1
        old_executor.shutdown(wait=False, cancel_futures=True)
        self.executor = self._executor()
        self.reconnecting, self.busy = True, False
        self.warming_up = False
        self.backend_ready, self.connection_failed = False, True
        self._finished_turns.clear()
        self.status.update(busy=False, backend_state='reconnecting')
        self.say('Переподключаюсь. Очередь очищена. Прошлая задача могла выполниться частично; автоматически повторять её не буду.')
        def replace():
            old_client.close()  # Unblocks any old RPC; its tagged result is ignored.
            new_client = self.client_factory(old_client)
            try:
                self._ensure_backend(new_client)
                return new_client
            except Exception:
                new_client.close()
                raise
        self._background(replace, 'backend_reconnected', operation='reconnect')

    def accept(self, text):
        self._expire_interactions()
        wake, task = split_wake(text, self.config.get('wake_word', 'кодекс'))
        if not task and not wake:
            return
        active = self.clock() < self.active_until or bool(self._active_interaction())
        if not wake and not active:
            return
        if wake:
            self.sleeping = False
            LOG.info('Wake word detected')
        self.active_until = self.clock() + float(self.config.get('conversation_timeout_seconds', 90))
        control = normalize(task)
        if wake and control in {'', 'слушай', 'пожалуйста'}:
            if not self._greeted:
                self._greeted = True
                self.say('Привет! Как проходит твой день?' if self.config.get('greeting_check_in', True)
                         else 'Привет! Чем займёмся?')
            else:
                self.say('Да, я здесь. Слушаю.')
            return
        if control in {'выключись', 'выключи помощника', 'останови прослушивание', 'выключи прослушивание'}:
            if self._submission_cancel:
                self._submission_cancel.set()
            self._clear_tasks()
            self._discard_interactions('Voice assistant stopped')
            self.say('Выключаю голосового помощника. До свидания.')
            self.stopping = True
            return
        if control in {'спать', 'отдыхай', 'спасибо все', 'до свидания'}:
            self._clear_tasks()
            self._discard_interactions('Voice user ended the conversation')
            self.say('Хорошо. Чтобы обратиться снова, позовите меня.')
            self.active_until, self.sleeping = 0, True
            return
        if control in {'переподключись', 'переподключи кодекс', 'перезапусти подключение'}:
            self.reconnect()
            return
        if control in {'что происходит', 'статус', 'что ты делаешь'}:
            self.say('Переподключаюсь.' if self.reconnecting else
                     'Ожидаю вашего подтверждения.' if self._active_interaction() else
                     'Связь прервана. Скажите: переподключись.' if self.connection_failed else
                     'Выполняю задачу. Можно добавить уточнение или сказать: отмена.' if self.busy else 'Готов к новой задаче.')
            return
        if control in {'повтори', 'повтори ответ'}:
            self.say(self.last_reply or 'Пока нет ответа для повторения.')
            return
        if control in self.CANCEL:
            if self._submission_cancel:
                self._submission_cancel.set()
            self._clear_tasks()
            self._discard_interactions('Voice user cancelled the request')
            if self.busy:
                self._background(self.client.interrupt, operation='interrupt')
                self.say('Запросил остановку текущей задачи. Очередь очищена.')
            else:
                self.say('Запросы отменены. Очередь очищена.')
            return
        if self.pending_approval:
            approval = self.pending_approval
            if control in self.CONFIRM or control in {'нет', 'не разрешаю', 'отклоняю'}:
                accepted = control in self.CONFIRM
                self.pending_approval = None
                client = self.client
                self._background(lambda: client.resolve_approval(approval['request_id'],
                    accepted and not self.speech_failed and not getattr(self.speech, 'last_error', None)))
                self.say('Передаю ваше разовое разрешение.' if accepted else 'Разрешение отклонено.')
                self._show_next_interaction()
            else:
                self.say('Для разового разрешения скажите: подтверждаю. Для отказа: отмена.')
            return
        if self.questions:
            current = self.questions
            question = current['questions'][current['index']]
            current['answers'][question['id']] = task
            current['index'] += 1
            if current['index'] < len(current['questions']):
                if not self._ask_question():
                    self._show_next_interaction()
            else:
                self.questions = None
                client = self.client
                self._background(lambda: client.answer_user_input(current['request_id'], current['answers']))
                self.say('Ответ передан.')
                self._show_next_interaction()
            return
        if control in self.CONFIRM or control == 'да':
            self.say('Сейчас нет запроса разрешения. Назовите задачу.')
            return
        if not self.busy and self.config.get('desktop_actions_enabled', True):
            started = time.monotonic()
            result = self.desktop.handle(task)
            if result.handled:
                self.status.update(local_action_ms=round((time.monotonic() - started) * 1000, 1),
                                   last_local_result=result.status)
                self.last_reply = result.summary
                self.say(result.summary)
                return
        self.submit(task)

    def _ask_question(self):
        question = self.questions['questions'][self.questions['index']]
        text = question.get('question', 'Уточните ваш выбор.')
        labels = [str(option.get('label', '')) for option in question.get('options') or []]
        if labels:
            text += ' Варианты: ' + '; '.join(labels)
        if self.say(text):
            return True
        event = self.questions['event']
        self.questions = None
        self._reject_interaction(event, 'The question could not be queued for speech')
        return False

    def handle_event(self, event):
        if event.get('generation', self._generation) != self._generation:
            return
        kind = event.get('type')
        self._native_timing(event)
        if kind == 'speech_error':
            self.speech_failed = True
            self._discard_interactions('Speech playback failed; the voice request was not reliably heard')
            self.status.update(voice_confirmation_available=False)
            return
        elif kind == 'speech_recovered':
            self.speech_failed = False
            self.status.update(voice_confirmation_available=True)
            return
        elif kind == 'backend_warmed':
            self.warming_up = False
            self.backend_ready = True
            self.status.update(thread_id=event['value']['thread_id'], warmup_ms=event['value']['warmup_ms'],
                               backend_state='working' if self.busy else 'ready')
            self._native_timing(event['value'])
        elif kind == 'backend_reconnected':
            self.client = event['value']
            self.reconnecting = self.connection_failed = False
            self.backend_ready = True
            self.status.update(backend_state='ready', thread_id=self.client.thread_id, busy=False)
            self.say('Связь с Codex восстановлена. Назовите новую задачу; прошлые команды не повторялись.')
        elif kind == 'request_sent':
            if event.get('submission') != self._submission:
                return
            if event['value'].get('cancelled'):
                self.busy = bool(self.client.busy)
                self._completed_submission = self._submission
                self.backend_ready = bool(event['value']['thread_id'])
                self.status.update(busy=self.busy, backend_state='ready' if self.backend_ready else 'idle')
                self.say('Задача отменена до отправки в Codex. Повторного запуска не было.')
                return
            self.backend_ready = True
            self.status.update(thread_id=event['value']['thread_id'])
            self._native_timing(event['value'])
        elif kind == 'message':
            if event.get('phase') == 'commentary':
                return
            text = event.get('text') or ''
            if text.strip():
                self.last_reply, self.turn_had_reply = text, True
                if not self.sleeping:
                    queued = self.say(text)
                    if queued and self._request_started_at is not None:
                        self.status.update(reply_enqueue_ms=round(max(0, self.clock() - self._request_started_at) * 1000, 1))
        elif kind == 'message_suppressed':
            self.turn_had_reply = True
            self.last_reply = 'Этот ответ недоступен для голосового воспроизведения. Используйте штатный клиент Codex.'
            if not self.sleeping:
                self.say(self.last_reply)
        elif kind == 'turn_started':
            self.busy, self.backend_ready = True, True
            self.status.update(busy=True, backend_state='working', turn_id=event.get('turn_id'))
        elif kind == 'turn_completed':
            turn_id = event.get('turn_id')
            if turn_id and turn_id in self._finished_turns:
                return
            self._finished_turns.append(turn_id)
            self._completed_submission = self._submission
            self.busy = False
            self._discard_interactions('Turn completed', reject=False)
            self.status.update(busy=False, backend_state='ready', last_turn_status=event.get('status'))
            completed = event.get('status') == 'completed'
            if not completed:
                cleared = self._clear_tasks()
                if not self.sleeping:
                    self.say(('Обработка запроса остановлена.' if event.get('status') == 'interrupted' else
                              self._turn_problem or backend_problem(event.get('error')))
                             + (' Очередь очищена; задачи не повторялись.' if cleared else ''))
            elif not self.turn_had_reply and not self.sleeping:
                self.say('Обработка запроса завершилась без итогового голосового ответа.')
            if completed and self.tasks and not self.connection_failed:
                task = self.tasks.popleft()
                self.status.update(queued=len(self.tasks))
                self.submit(task)
        elif kind in {'approval', 'user_input'}:
            if (event.get('params') or {}).get('turnId') in self._finished_turns:
                return
            if kind == 'approval':
                if len(approval_description(event)) > 500:
                    self._reject_interaction(event, 'Action is too complex for voice approval')
                    self.say('Запрос слишком сложный для надёжного голосового подтверждения. Он отклонён; используйте штатный клиент.')
                    return
            else:
                questions = (event.get('params') or {}).get('questions') or []
                if not questions or any(q.get('isSecret') for q in questions):
                    self._reject_interaction(event, 'Secret or empty input requires a protected native client')
                    self.say('Для этого ввода нужен штатный защищённый клиент. Диктовать пароли и токены не нужно.')
                    return
            self._enqueue_interaction(event)
        elif kind in {'error', 'local_error', 'disconnected'}:
            if kind == 'local_error' and event.get('operation') == 'warmup':
                self.warming_up = False
                self.backend_ready = False
                self.connection_failed = True
                self.status.update(backend_state='error', last_error='warmup_failed')
                LOG.warning('Backend warmup failed: %s', event.get('error_type'))
                return
            if kind == 'error' and event.get('turn_id'):
                # A failed model turn is not a broken stdio connection. Its
                # terminal event follows, often already in the same queue.
                # Keep the thread usable instead of demanding reconnect forever.
                self._turn_problem = backend_problem(event.get('message'))
                self._clear_tasks()
                self.status.update(last_error='model_request_failed')
                return
            operation = event.get('operation')
            if kind == 'local_error' and operation in {'interaction', 'interrupt'}:
                LOG.warning('Backend interaction event: %s', kind)
                return  # A resolved prompt must not reset an active model turn.
            if kind == 'local_error' and operation == 'send' and (
                    event.get('submission') != self._submission or
                    self._completed_submission == self._submission):
                return
            self.busy = kind != 'disconnected' and bool(self.client.busy)
            cleared = self._clear_tasks()
            if not self.busy:
                self._discard_interactions('Backend connection failed', reject=False)
                self.connection_failed = True
                self.backend_ready = False
            if operation == 'reconnect':
                self.reconnecting = False
            self.status.update(busy=self.busy, backend_state='uncertain' if self.busy else 'error',
                               last_error=event.get('error_type') or kind)
            LOG.warning('Backend event: %s', kind)
            if self.busy:
                self.say('Ответ о запуске или выполнении не получен, но Codex ещё обрабатывает запрос. Повторять его автоматически не буду.'
                         + (' Очередь очищена.' if cleared else '')
                         + ' Можно дождаться завершения, отменить задачу или сказать: переподключись.')
            else:
                self.say('Связь с Codex прервана или запрос не завершён. Очередь очищена; повторного запуска не было. Скажите: Кодекс, переподключись.')
        elif kind == 'unsupported_request':
            if not self.sleeping:
                self.say('Для этого действия нужен штатный клиент Codex. Автоматически подтверждать его я не буду.')

    def poll(self):
        # Terminal events clear prompts before the expiry timer runs.
        for _ in range(50):
            try:
                self.handle_event(self.events.get_nowait())
            except queue.Empty:
                break
        source = self.client.events
        for _ in range(50):
            try:
                event = source.get_nowait()
            except queue.Empty:
                break
            if not self.reconnecting:
                self.handle_event(event)
        self._expire_interactions()

    def close(self):
        self.stopping = True
        if self._submission_cancel:
            self._submission_cancel.set()
        self._generation += 1
        self._clear_tasks()
        self._discard_interactions('Voice assistant stopped', reject=False)
        if self.busy:
            try:
                self.client.interrupt(timeout=3)
            except Exception:
                pass
        self.client.close()
        self.executor.shutdown(wait=False, cancel_futures=True)
        # A reconnect may already have completed while its adoption event is
        # still waiting for the main thread. Do not orphan that native process.
        while True:
            try:
                event = self.events.get_nowait()
            except queue.Empty:
                break
            if event.get('type') == 'backend_reconnected':
                event['value'].close()


def run_listener(config, coordinator, speech, speaking, handles, stop_handle, status):
    import sounddevice as sd
    decoder = recognizer(config)
    endpoint = configure_endpoint(decoder, config)
    block_frames = max(800, min(int(config.get('audio_block_frames', 1600)), 3200))
    chunks = queue.Queue(maxsize=max(2, min(int(config.get('audio_queue_chunks', 10)), 20)))
    maximum_lag = max(0.2, min(float(config.get('audio_max_lag_seconds', 0.6)), 2.0))
    frames = peak = recognized = dropped = 0
    last_health = time.monotonic()
    was_speaking = False
    speech_start = None

    def callback(indata, frame_count, timestamp, audio_status):
        nonlocal frames, dropped
        frames += frame_count
        if speaking.is_set():
            return
        try:
            chunks.put_nowait((time.monotonic(), bytes(indata)))
        except queue.Full:
            dropped += 1

    with sd.RawInputStream(samplerate=16000, blocksize=block_frames, device=config.get('device'),
                           dtype='int16', channels=1, callback=callback):
        status.update(listening=True, listener_pid=os.getpid(), mode='conversation', busy=False,
                      audio_block_ms=round(block_frames / 16), endpoint_mode=endpoint)
        LOG.info('Microphone listener ready; pid=%s', os.getpid())
        speech.say('Я на связи. Позови меня: Кодекс.')
        while not coordinator.stopping and handles.kernel.WaitForSingleObject(stop_handle, 0) != 0:
            coordinator.poll()
            now = time.monotonic()
            if now - last_health >= 5:
                status.update(heartbeat_utc=time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
                              received_frames=frames, peak_level=peak, recognized_utterances=recognized,
                              dropped_audio_chunks=dropped)
                peak, last_health = 0, now
            talking = speaking.is_set()
            if talking or was_speaking:
                while True:
                    try:
                        chunks.get_nowait()
                    except queue.Empty:
                        break
                decoder.Reset()
                speech_start = None
                was_speaking = talking
                time.sleep(0.05)
                continue
            try:
                captured_at, chunk = chunks.get(timeout=0.05)
            except queue.Empty:
                continue
            lag = max(0, time.monotonic() - captured_at)
            if lag > maximum_lag:
                dropped += 1
                decoder.Reset()
                speech_start = None
                continue
            import array
            peak = max(peak, max(map(abs, array.array('h', chunk)), default=0))
            if decoder.AcceptWaveform(chunk):
                text = json.loads(decoder.Result()).get('text', '')
                if text:
                    status.update(asr_latency_ms={'buffer_age_ms': round(lag * 1000, 1),
                                                  'utterance_ms': round(max(0, now - (speech_start or now)) * 1000, 1)})
                    recognized += 1
                    coordinator.accept(text)
                speech_start = None
            else:
                if json.loads(decoder.PartialResult()).get('partial') and speech_start is None:
                    speech_start = now
                if speech_start is not None and now - speech_start > float(config.get('max_utterance_seconds', 30)):
                    text = json.loads(decoder.FinalResult()).get('text', '')
                    decoder.Reset()
                    speech_start = None
                    if text:
                        recognized += 1
                        coordinator.accept(text)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', default=str(ROOT / 'config.json'))
    parser.add_argument('--speak-test', action='store_true')
    parser.add_argument('--backend-test', action='store_true')
    args = parser.parse_args(argv)
    config = load_config(args.config)
    workspace = validate_workspace(config)
    executable = build_command(config, 'configuration validation')[0]
    speaking = threading.Event()
    status = Status()
    STATE.mkdir(parents=True, exist_ok=True)
    handler = RotatingFileHandler(STATE / 'conversation.log', maxBytes=500000, backupCount=2, encoding='utf-8')
    handler.setFormatter(logging.Formatter('%(asctime)s %(levelname)s %(message)s'))
    LOG.addHandler(handler)
    LOG.setLevel(logging.INFO)
    speech = SpeechOutput(config, speaking,
                          on_status=None if args.speak_test or args.backend_test else status.update)
    if args.speak_test:
        speech.say('Здравствуйте. Я слушаю. Что нужно сделать?')
        ready = speech.wait(30)
        speech.close()
        print(json.dumps({'played': ready and not speech.last_error, 'error': speech.last_error}, ensure_ascii=False))
        return 0 if ready and not speech.last_error else 1
    client = CodexClient(executable, workspace)
    if args.backend_test:
        try:
            info = client.start(timeout=45)
            account = client.read_account()
            print(json.dumps({'initialized': bool(info), 'account_type': (account.get('account') or {}).get('type')}, ensure_ascii=False))
            return 0
        finally:
            client.close()
            speech.close()
    handles = WindowsHandles()
    mutex = handles.mutex(LISTENER_MUTEX)
    if mutex is None:
        speech.close()
        return 0
    stop_handle = handles.kernel.CreateEventW(None, True, False, STOP_EVENT)
    if not stop_handle:
        handles.close(mutex)
        speech.close()
        raise OSError('Unable to create voice stop event')
    coordinator = Coordinator(client, speech, status, config)
    speech.on_error = lambda _message: coordinator.events.put({'type': 'speech_error'})
    def speech_status(**values):
        status.update(**values)
        # idle is also emitted after failures: only a completed successful
        # playback can restore voice approvals, never the idle flag alone.
        if 'tts_total_ms' in values and not speech.last_error:
            coordinator.events.put({'type': 'speech_recovered'})
    speech.on_status = speech_status
    if speech.last_error:
        coordinator.events.put({'type': 'speech_error'})
    try:
        if config.get('preload_backend', True):
            coordinator.warmup()
        run_listener(config, coordinator, speech, speaking, handles, stop_handle, status)
    except KeyboardInterrupt:
        pass
    except Exception as error:
        LOG.error('Conversation stopped: %s', type(error).__name__)
        status.update(last_error=type(error).__name__)
        raise
    finally:
        coordinator.close()
        speech.wait(5)
        speech.close()
        status.update(listening=False, busy=False)
        handles.close(stop_handle)
        handles.close(mutex)
    return 0


if __name__ == '__main__':
    try:
        STATE.mkdir(parents=True, exist_ok=True)
        marker = {'pid': os.getpid(), 'started_utc': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
                  'entrypoint': 'conversation_agent.py', 'state': 'starting'}
        (STATE / 'last-launch.json').write_text(json.dumps(marker), encoding='utf-8')
        result = main()
        marker['state'] = 'exited'
    except Exception as error:
        # pythonw has no console. Preserve only a diagnostic type, no transcript
        # or credential, so a failed normal startup can still be diagnosed.
        marker = {'pid': os.getpid(), 'state': 'failed', 'error_type': type(error).__name__}
        try:
            (STATE / 'last-launch.json').write_text(json.dumps(marker), encoding='utf-8')
        except OSError:
            pass
        raise
    else:
        try:
            (STATE / 'last-launch.json').write_text(json.dumps(marker), encoding='utf-8')
        except OSError:
            pass
        raise SystemExit(result)

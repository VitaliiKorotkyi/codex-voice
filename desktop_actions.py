"""Small, explicit Windows voice actions with no shell or arbitrary command input.

Unknown, negative, compound and high-impact requests return handled=False for
the native Codex path. Only fixed app executables and fixed known folders open
here. No persistent permissions, external messages or user files are changed.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
import ctypes
import os
from pathlib import Path
import re
import shutil
import subprocess
import unicodedata


@dataclass(frozen=True)
class ActionResult:
    handled: bool
    summary: str = ''
    status: str = 'success'
    artifacts: list[str] = field(default_factory=list)
    next_actions: list[str] = field(default_factory=list)


def _command(text):
    text = unicodedata.normalize('NFKC', str(text)).casefold().replace('ё', 'е')
    if any(char in text for char in ';|&<>\r\n'):
        return ''
    text = ' '.join(text.split()).strip(' .,!?')
    if text.startswith('пожалуйста '):
        text = text[len('пожалуйста '):]
    if text.endswith(' пожалуйста'):
        text = text[:-len(' пожалуйста')]
    return text


def _known_folder(name):
    """Use redirected Windows folders (including OneDrive), without shell code."""
    keys = {'desktop': 'Desktop', 'documents': 'Personal',
            'downloads': '{374DE290-123F-4565-9164-39C4925E467B}'}
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                            r'Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders') as key:
            value, _ = winreg.QueryValueEx(key, keys[name])
        if isinstance(value, str) and value:
            return Path(os.path.expandvars(value))
    except (ImportError, OSError):
        pass
    return Path.home() / {'desktop': 'Desktop', 'documents': 'Documents', 'downloads': 'Downloads'}[name]


def _memory_status():
    class MemoryStatus(ctypes.Structure):
        _fields_ = [('dwLength', ctypes.c_ulong), ('dwMemoryLoad', ctypes.c_ulong),
                    ('ullTotalPhys', ctypes.c_ulonglong), ('ullAvailPhys', ctypes.c_ulonglong),
                    ('ullTotalPageFile', ctypes.c_ulonglong), ('ullAvailPageFile', ctypes.c_ulonglong),
                    ('ullTotalVirtual', ctypes.c_ulonglong), ('ullAvailVirtual', ctypes.c_ulonglong),
                    ('ullAvailExtendedVirtual', ctypes.c_ulonglong)]
    status = MemoryStatus()
    status.dwLength = ctypes.sizeof(status)
    if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
        raise OSError('Memory information is unavailable')
    return status.ullAvailPhys, status.ullTotalPhys


def _display_gib(size):
    return str(round(size / (1024 ** 3), 1)).replace('.', ',')


class DesktopActions:
    TIME = {'который час', 'сколько времени', 'сколько сейчас времени', 'скажи время', 'текущее время'}
    DATE = {'какое сегодня число', 'какая сегодня дата', 'скажи дату', 'сегодняшняя дата', 'какой сегодня день'}
    DISK = {'сколько свободного места', 'сколько места на диске', 'проверь свободное место',
            'свободное место на диске', 'проверь место на диске'}
    MEMORY = {'сколько оперативной памяти', 'сколько свободной оперативной памяти',
              'проверь оперативную память', 'состояние оперативной памяти'}
    CAPABILITIES = {'что ты можешь на компьютере', 'какие команды компьютера доступны',
                    'что ты умеешь на компьютере'}
    APPS = {'какие программы ты можешь открыть', 'какие приложения ты можешь открыть',
            'список доступных программ'}
    APP_ALIASES = {'калькулятор': 'calculator', 'блокнот': 'notepad', 'проводник': 'explorer',
                   'браузер': 'browser', 'хром': 'chrome', 'гугл хром': 'chrome',
                   'chrome': 'chrome', 'эдж': 'edge', 'edge': 'edge',
                   'файрфокс': 'firefox', 'firefox': 'firefox',
                   'висуал студио код': 'vscode', 'visual studio code': 'vscode',
                   'vs code': 'vscode', 'редактор кода': 'vscode'}
    APP_LABELS = {'calculator': 'калькулятор', 'notepad': 'блокнот', 'explorer': 'проводник',
                  'browser': 'браузер по умолчанию', 'chrome': 'Google Chrome',
                  'edge': 'Microsoft Edge', 'firefox': 'Firefox', 'vscode': 'Visual Studio Code'}
    FOLDERS = {'рабочий стол': 'desktop', 'папку рабочего стола': 'desktop',
               'документы': 'documents', 'папку документов': 'documents',
               'загрузки': 'downloads', 'папку загрузок': 'downloads',
               'папку проекта': 'workspace', 'текущий проект': 'workspace'}

    def __init__(self, config):
        self.config = dict(config)
        self._programs = None

    def _installed_programs(self):
        if self._programs is not None:
            return self._programs
        windows = Path(os.environ.get('SystemRoot', r'C:\Windows'))
        local = Path(os.environ.get('LOCALAPPDATA', str(Path.home() / 'AppData/Local')))
        programs = [Path(os.environ.get('ProgramFiles', r'C:\Program Files')),
                    Path(os.environ.get('ProgramFiles(x86)', r'C:\Program Files (x86)'))]
        candidates = {
            'calculator': [windows / 'System32/calc.exe'],
            'notepad': [windows / 'System32/notepad.exe'],
            'explorer': [windows / 'explorer.exe'],
            'chrome': [local / 'Google/Chrome/Application/chrome.exe'] +
                      [root / 'Google/Chrome/Application/chrome.exe' for root in programs],
            'edge': [root / 'Microsoft/Edge/Application/msedge.exe' for root in programs],
            'firefox': [root / 'Mozilla Firefox/firefox.exe' for root in programs],
            'vscode': [local / 'Programs/Microsoft VS Code/Code.exe'] +
                      [root / 'Microsoft VS Code/Code.exe' for root in programs],
        }
        self._programs = {name: next((path for path in paths if path.is_file()), None)
                          for name, paths in candidates.items()}
        return self._programs

    def _open_app(self, app):
        label = self.APP_LABELS[app]
        if app == 'browser':
            # A fixed public home page, never a URL or argument from speech.
            os.startfile('https://www.google.com')
        else:
            executable = self._installed_programs().get(app)
            if executable is None:
                return ActionResult(True, f'{label} не найден в стандартных папках установки.', 'warning',
                                    next_actions=['Уточните установленную программу через Codex.'])
            subprocess.Popen([str(executable)], shell=False, close_fds=True)
        return ActionResult(True, f'Открываю {label}.')

    def _open_folder(self, name):
        if name == 'workspace':
            value = self.config.get('workspace')
            if not isinstance(value, str) or not value:
                return ActionResult(True, 'Рабочая папка проекта не настроена.', 'error')
            target = Path(value)
        else:
            target = _known_folder(name)
        if not target.is_dir():
            return ActionResult(True, 'Эта папка сейчас недоступна.', 'warning',
                                next_actions=['Проверьте папку в проводнике.'])
        os.startfile(str(target.resolve()))
        label = {'desktop': 'рабочий стол', 'documents': 'документы',
                 'downloads': 'загрузки', 'workspace': 'папку проекта'}[name]
        return ActionResult(True, f'Открываю {label}.', artifacts=[str(target.resolve())])

    def handle(self, text):
        command = _command(text)
        if not command:
            return ActionResult(False)
        try:
            if command in self.TIME:
                now = datetime.now().astimezone()
                return ActionResult(True, f'Сейчас {now.hour:02d}:{now.minute:02d}.')
            if command in self.DATE:
                now = datetime.now().astimezone()
                months = ('января', 'февраля', 'марта', 'апреля', 'мая', 'июня',
                          'июля', 'августа', 'сентября', 'октября', 'ноября', 'декабря')
                days = ('понедельник', 'вторник', 'среда', 'четверг', 'пятница', 'суббота', 'воскресенье')
                return ActionResult(True, f'Сегодня {days[now.weekday()]}, {now.day} {months[now.month - 1]} {now.year} года.')
            if command in self.DISK:
                drive = os.environ.get('SystemDrive', 'C:')
                if not re.fullmatch(r'[A-Za-z]:', drive):
                    drive = 'C:'
                usage = shutil.disk_usage(drive + '\\')
                return ActionResult(True, f'На диске {drive[0].upper()} свободно {_display_gib(usage.free)} '
                                    f'гигабайт из {_display_gib(usage.total)}.')
            if command in self.MEMORY:
                available, total = _memory_status()
                return ActionResult(True, f'Свободно {_display_gib(available)} гигабайт оперативной памяти '
                                    f'из {_display_gib(total)}.')
            if command in self.CAPABILITIES:
                return ActionResult(True, 'Могу быстро открыть калькулятор, блокнот, проводник, браузер и основные папки, '
                                    'сказать время, дату, свободное место и память. Остальные задачи передаю Codex '
                                    'с обычными разрешениями. Какие программы открыть — тоже можно спросить.')
            if command in self.APPS:
                available = ['браузер по умолчанию']
                available += [self.APP_LABELS[name] for name, path in self._installed_programs().items() if path]
                return ActionResult(True, 'Могу открыть: ' + ', '.join(available) + '.')
            match = re.fullmatch(r'(?:открой|запусти|покажи) (.+)', command)
            if not match:
                return ActionResult(False)
            target = match.group(1)
            if target in self.FOLDERS:
                return self._open_folder(self.FOLDERS[target])
            if target in self.APP_ALIASES:
                return self._open_app(self.APP_ALIASES[target])
            return ActionResult(False)
        except (OSError, AttributeError, ValueError):
            return ActionResult(True, 'Не удалось выполнить эту команду Windows.', 'error',
                                next_actions=['Повторите запрос или уточните задачу для Codex.'])

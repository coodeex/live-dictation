#!/usr/bin/env python3
"""Azure live dictation, with a GTK buffer and durable per-session history."""
import asyncio
import audioop
import concurrent.futures
import datetime as dt
import difflib
import json
import math
import os
import pathlib
import re
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import unicodedata
import wave
import meeting
import meeting_cleanup
import meeting_gemini
import gemini_api

import gi
gi.require_version('Gtk', '3.0')
gi.require_version('Gdk', '3.0')
gi.require_version('Gio', '2.0')
gi.require_version('Atspi', '2.0')
gi.require_version('Pango', '1.0')
from gi.repository import Atspi, Gdk, Gio, GLib, Gtk, Pango

INSTANCE = os.environ.get('LIVE_DICTATION_INSTANCE', 'production')
if INSTANCE not in ('production', 'dev'):
    raise RuntimeError('LIVE_DICTATION_INSTANCE must be production or dev')
IS_DEV = INSTANCE == 'dev'
ROOT = pathlib.Path.home() / ('.local/share/live-dictation-dev' if IS_DEV else
                              '.local/share/live-dictation')
HISTORY = ROOT / 'history'
SETTINGS = ROOT / 'settings.json'
DRAFT = ROOT / 'buffer-draft.txt'
TIMINGS = ROOT / 'timings.jsonl'
STYLE = pathlib.Path(__file__).with_name('style.css')
DEV_STYLE = pathlib.Path(__file__).with_name('style.dev.css')
SOCKET = pathlib.Path(os.environ.get('XDG_RUNTIME_DIR', f'/run/user/{os.getuid()}')) / (
    'live-dictation-dev.sock' if IS_DEV else 'live-dictation.sock')
CONFIG_HOME = pathlib.Path(os.environ.get(
    'XDG_CONFIG_HOME', pathlib.Path.home() / '.config')).expanduser()
CONFIG_PATH = pathlib.Path(os.environ.get(
    'LIVE_DICTATION_CONFIG', CONFIG_HOME / 'live-dictation/config.json')).expanduser()
BRIDGE = 'org.gnome.Shell.Extensions.LiveDictation'
BRIDGE_PATH = '/org/gnome/Shell/Extensions/LiveDictation'
HISTORY_PAGE_SIZE = 10
AUDIO_RETENTION_SECONDS = 3 * 24 * 60 * 60
AUDIO_CLEANUP_INTERVAL_SECONDS = 60 * 60
AUDIO_SUFFIXES = frozenset({'.wav', '.mp3'})
PCM_BYTES_PER_SECOND = 24000 * 2
FIRST_SEGMENT_TRIGGER = 50
FIRST_SEGMENT_END = 40
SEGMENT_STEP_SECONDS = 60
SEGMENT_OVERLAP_SECONDS = 10
COMPACT_WINDOW_SIZE = (534, 334)
HISTORY_WINDOW_SIZE = (620, 700)
WORD_CORRECTIONS = {'Klarvo': 'Clarvo'}
FORMAT_PROMPT = ('Lead with the speaker\'s main point in the first sentence, using their own '
                 'wording when possible. Keep a useful topic sentence, but cut conversational '
                 'openers and filler. Examples of direct openings: "Could we move the meeting '
                 'to Thursday?"; "I think we should simplify the signup flow."; "The new '
                 'version is ready for review."; "The latest update is causing the app to '
                 'freeze."; "I\'d like to go with the second option." These are style examples '
                 'only; do not copy their facts into the text. '
                 'Fix grammar, repetition, and capitalization, including the '
                 'pronoun I. Make the text clearer and shorter while keeping the speaker\'s '
                 'words and meaning. Do not use em dashes; use commas or periods instead. '
                 'Add no facts or structure. Output only the revised text.')
GRAMMAR_PROMPT = ('Return the full dictated text with the same words, order, meaning, and detail. '
                  'Fix grammar, spelling, punctuation, and only obvious wrong-word errors. Add '
                  'new lines where natural. Capitalize sentence starts, the pronoun I, and '
                  'people\'s names. Write product and provider names in lowercase, such as '
                  'postgresql, chatgpt, claude, and google, except when one begins a sentence. '
                  'Do not summarize, shorten, or rephrase for style. Output only the revised text.')
PASTE_VERIFY_TIMEOUT_SECONDS = 1.5
# The 10-minute recording that triggered an attachment-style paste was 5,293
# characters. Start splitting at about 70% of that length; make each paste
# much smaller than the trigger so the destination sees separate short pastes.
PASTE_SPLIT_TRIGGER_CHARS = 3700
PASTE_CHUNK_MAX_CHARS = 1800
PASTE_CHUNK_SETTLE_MS = 1500
ENTER_MODE_CYCLE = {'on': 'once', 'once': 'off', 'off': 'on'}
# ydotool key takes shortcut names; numeric press/release tokens type garbage.
PASTE_KEYS = {
    'ctrl+v': ('ctrl+v',),
    'ctrl+shift+v': ('ctrl+shift+v',),
}


class AzureRateLimitError(RuntimeError):
    def __init__(self, message, retry_after):
        super().__init__(message)
        self.retry_after = retry_after


def load_config():
    try:
        config = json.loads(CONFIG_PATH.read_text(encoding='utf-8'))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as error:
        raise RuntimeError(f'Cannot read {CONFIG_PATH}: {error}') from error
    if not isinstance(config, dict):
        raise RuntimeError(f'{CONFIG_PATH} must contain a JSON object')
    return config


CONFIG = load_config()
AZURE_ENDPOINT = (os.environ.get('AZURE_OPENAI_ENDPOINT') or
                  CONFIG.get('azure_endpoint') or '').rstrip('/')
DEPLOYMENT = (os.environ.get('AZURE_OPENAI_DEPLOYMENT') or
              CONFIG.get('deployment') or 'gpt-transcribe')
API_VERSION = (os.environ.get('AZURE_OPENAI_API_VERSION') or
               CONFIG.get('api_version') or '2025-03-01-preview')
FORMAT_DEPLOYMENT = (os.environ.get('AZURE_OPENAI_FORMAT_DEPLOYMENT') or
                     CONFIG.get('format_deployment') or '')
FORMAT_API_VERSION = (os.environ.get('AZURE_OPENAI_FORMAT_API_VERSION') or
                      CONFIG.get('format_api_version') or API_VERSION)
KEYMAP = str.maketrans(CONFIG.get('ydotool_keymap', {}))
PASTE_SHORTCUT = str(CONFIG.get('paste_shortcut', 'ctrl+v')).lower()
if PASTE_SHORTCUT not in PASTE_KEYS:
    raise RuntimeError('paste_shortcut must be ctrl+v or ctrl+shift+v')


def api_key():
    value = os.environ.get('AZURE_OPENAI_API_KEY', '').strip()
    if value:
        return value
    key_file = os.environ.get('AZURE_OPENAI_KEY_FILE') or CONFIG.get('api_key_file')
    if not key_file:
        raise RuntimeError('Set AZURE_OPENAI_API_KEY or api_key_file in the user config')
    path = pathlib.Path(os.path.expandvars(key_file)).expanduser()
    value = None
    try:
        with path.open() as source:
            for line in source:
                line = line.strip()
                if line.startswith('#'):
                    continue
                name, sep, raw = line.partition('=')
                if sep and name.strip() == 'AZURE_OPENAI_API_KEY':
                    value = raw.strip().strip('"').strip("'")
    except OSError as error:
        raise RuntimeError(f'Cannot read Azure key file {path}: {error}') from error
    if not value:
        raise RuntimeError(f'AZURE_OPENAI_API_KEY is missing from {path}')
    return value


def bridge(method):
    if IS_DEV:
        return None  # Never control production's GNOME focus helper from the dev instance.
    try:
        result = subprocess.run(['gdbus', 'call', '--session', '--dest', BRIDGE,
                                 '--object-path', BRIDGE_PATH,
                                 '--method', BRIDGE + '.' + method],
                                capture_output=True, text=True, timeout=1.5)
        if result.returncode != 0:
            return None
        return 'true' in result.stdout.lower()
    except (OSError, subprocess.TimeoutExpired):
        return None


def focused_accessible():
    """Find the deepest currently focused accessible without reading its content."""
    try:
        pending = [(Atspi.get_desktop(0), 0)]
        selected = None
        inspected = 0
        while pending and inspected < 4000:
            accessible, depth = pending.pop()
            inspected += 1
            try:
                if accessible.get_state_set().contains(Atspi.StateType.FOCUSED):
                    if selected is None or depth > selected[1]:
                        selected = (accessible, depth)
                count = min(accessible.get_child_count(), 500)
                for index in range(count - 1, -1, -1):
                    pending.append((accessible.get_child_at_index(index), depth + 1))
            except Exception:
                pass
        return selected[0] if selected else None
    except Exception:
        return None


def atomic_text(path, contents):
    temp = path.with_suffix(path.suffix + '.tmp')
    temp.write_text(contents)
    temp.replace(path)


def prune_old_audio(history_root, now=None, protected_session=None):
    """Remove expired app audio, leaving session text and metadata intact."""
    history_root = pathlib.Path(history_root)
    if history_root.is_symlink() or not history_root.is_dir():
        return 0, 0, 0
    cutoff = (time.time() if now is None else now) - AUDIO_RETENTION_SECONDS
    removed = bytes_removed = errors = 0
    try:
        sessions = list(history_root.iterdir())
    except OSError:
        return 0, 0, 1
    for session in sessions:
        if session == protected_session or session.is_symlink() or not session.is_dir():
            continue
        for folder in (session, session / 'segments', session / 'gemini',
                       session / 'gemini/api'):
            if folder.is_symlink() or not folder.is_dir():
                continue
            try:
                for path in folder.iterdir():
                    if (path.suffix.lower() not in AUDIO_SUFFIXES and
                            not path.name.endswith('.wav.tmp')):
                        continue
                    try:
                        info = path.lstat()
                        if stat.S_ISREG(info.st_mode) and info.st_mtime < cutoff:
                            path.unlink()
                            removed += 1
                            bytes_removed += info.st_size
                    except OSError:
                        errors += 1
            except OSError:
                errors += 1
    return removed, bytes_removed, errors


def split_terminal_cue(transcript, allow_hold=False):
    """Return delivered text and its final spoken command, if any."""
    ending = transcript.rstrip()
    while ending and unicodedata.category(ending[-1])[0] in ('P', 'S'):
        ending = ending[:-1].rstrip()
    match = re.search(r'(?i)(?<!\w)(yolo|boom|hold|format)$', ending)
    if match is None:
        return transcript, None
    cue = match.group(1).lower()
    if cue == 'hold' and not allow_hold:
        return transcript, None
    message = ending[:match.start()].rstrip(' \t\r\n,;:([{\"\'“‘')
    if not message and cue not in ('hold', 'format'):
        return transcript, None
    return message, cue if cue in ('hold', 'format') else 'send'


def normalize_letter_plus(text):
    """Treat a plus between two ASCII letters as a word separator."""
    return re.sub(r'(?<=[A-Za-z])\+(?=[A-Za-z])', ' ', text)


def normalize_transcript_for_display(text):
    """Apply small, explicit corrections without changing the raw history."""
    text = normalize_letter_plus(text)
    for heard, preferred in WORD_CORRECTIONS.items():
        text = re.sub(rf'(?<!\w){re.escape(heard)}(?!\w)', lambda _match: preferred, text,
                      flags=re.IGNORECASE)
    return text


def paste_chunks(text):
    """Split long caret pastes without altering a character of the message."""
    if len(text) <= PASTE_SPLIT_TRIGGER_CHARS:
        return [text]
    chunks = []
    remaining = text
    while len(remaining) > PASTE_CHUNK_MAX_CHARS:
        boundary = list(re.finditer(r'\s+', remaining[:PASTE_CHUNK_MAX_CHARS]))
        end = (boundary[-1].end() if boundary and
               boundary[-1].end() >= PASTE_CHUNK_MAX_CHARS // 2 else
               PASTE_CHUNK_MAX_CHARS)
        chunks.append(remaining[:end])
        remaining = remaining[end:]
    if remaining:
        chunks.append(remaining)
    return chunks


def delivery_plan(transcript, allow_hold=False, format_enabled=False,
                  grammar_enabled=False):
    message, cue = split_terminal_cue(
        normalize_transcript_for_display(transcript), allow_hold=allow_hold)
    format_requested = bool(format_enabled or cue == 'format')
    return {'message': message, 'cue': cue,
            'format_requested': format_requested,
            'grammar_requested': bool(grammar_enabled and not format_requested),
            'format_error': None, 'grammar_error': None, 'grammar_seconds': None}


def should_press_enter(enter_mode, cue, format_requested=False, join_uncertain=False):
    if format_requested or join_uncertain or enter_mode == 'once':
        return False
    return cue == 'send' or (enter_mode == 'on' and cue not in ('hold', 'format'))


def segment_window(index):
    """Start a short first part at 0:50, then continue the overlapping parts."""
    if index == 0:
        return FIRST_SEGMENT_TRIGGER, 0, FIRST_SEGMENT_END
    trigger = 90 + (index - 1) * SEGMENT_STEP_SECONDS
    end = index * SEGMENT_STEP_SECONDS + SEGMENT_OVERLAP_SECONDS
    start = (FIRST_SEGMENT_END - 2 * SEGMENT_OVERLAP_SECONDS if index == 1 else
             (index - 1) * SEGMENT_STEP_SECONDS - SEGMENT_OVERLAP_SECONDS)
    return trigger, start, end


def _speech_in_overlap(pcm, start, end):
    """A quiet overlap needs no repeated words to join safely."""
    section = pcm[int(start * PCM_BYTES_PER_SECOND):int(end * PCM_BYTES_PER_SECOND)]
    frame_size = PCM_BYTES_PER_SECOND // 10
    voiced = sum(audioop.rms(section[offset:offset + frame_size], 2) >= 120
                 for offset in range(0, len(section) - frame_size + 1, frame_size))
    return voiced >= 4


def stitch_segments(parts, pcm):
    """Join adjacent transcripts; return None when a spoken seam is uncertain."""
    combined = parts[0][2].strip()
    previous_end = parts[0][1]
    for start, end, text in parts[1:]:
        text = text.strip()
        overlap_start = start
        overlap_end = min(previous_end, end)
        old_words = list(re.finditer(r"[\w']+", combined, re.UNICODE))[-90:]
        new_words = list(re.finditer(r"[\w']+", text, re.UNICODE))[:90]
        old_norm = [word.group().casefold().strip("'") for word in old_words]
        new_norm = [word.group().casefold().strip("'") for word in new_words]
        exact = next((size for size in range(min(len(old_norm), len(new_norm)), 0, -1)
                      if old_norm[-size:] == new_norm[:size] and
                      (size >= 2 and sum(map(len, old_norm[-size:])) >= 6 or
                       size == 1 and len(old_norm[-1]) >= 10)), 0)
        if exact:
            text = text[new_words[exact - 1].end():].lstrip(' \t\r\n.,;:!?…')
        else:
            matches = difflib.SequenceMatcher(
                None, old_norm, new_norm, autojunk=False).get_matching_blocks()
            matches = [match for match in matches if match.size >= 5 and
                       len(old_words) - (match.a + match.size) <= 5 and match.b <= 50]
            if matches:
                match = max(matches, key=lambda item: (item.a + item.size, item.size))
                text = text[new_words[match.b + match.size - 1].end():].lstrip(
                    ' \t\r\n.,;:!?…')
            elif _speech_in_overlap(pcm, overlap_start, overlap_end):
                return None
        if text:
            combined = (combined.rstrip() + ' ' + text).strip() if combined else text
        previous_end = end
    return combined


def append_timing(session, recording_seconds, processing_seconds, status,
                  transcription_seconds=None, azure_seconds=None,
                  format_seconds=None, format_error=False,
                  grammar_seconds=None, grammar_error=False,
                  delivery_seconds=None, atspi_seconds=None,
                  ydotool_seconds=None, paste_seconds=None,
                  delivery_method=None, delivery_error=False):
    entry = {
        'session': session.path.name,
        'meeting_mode': session.meeting_mode,
        'started': session.started,
        'status': status,
        'recording_seconds': round(recording_seconds, 3),
        'processing_seconds': (round(processing_seconds, 3)
                               if processing_seconds is not None else None),
        'transcription_seconds': (round(transcription_seconds, 3)
                                  if transcription_seconds is not None else None),
        'azure_seconds': (round(azure_seconds, 3) if azure_seconds is not None else None),
        'format_seconds': (round(format_seconds, 3)
                           if format_seconds is not None else None),
        'format_requested': session.format_requested,
        'format_error': format_error,
        'grammar_seconds': (round(grammar_seconds, 3)
                            if grammar_seconds is not None else None),
        'grammar_requested': session.grammar_requested,
        'grammar_error': grammar_error,
        'delivery_seconds': (round(delivery_seconds, 3)
                             if delivery_seconds is not None else None),
        'atspi_seconds': (round(atspi_seconds, 3) if atspi_seconds is not None else None),
        'ydotool_seconds': (round(ydotool_seconds, 3)
                            if ydotool_seconds is not None else None),
        'paste_seconds': (round(paste_seconds, 3)
                          if paste_seconds is not None else None),
        'delivery_method': delivery_method,
        'delivery_error': delivery_error,
    }
    descriptor = os.open(TIMINGS, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    with os.fdopen(descriptor, 'a', encoding='utf-8') as log:
        log.write(json.dumps(entry, ensure_ascii=False) + '\n')
    os.chmod(TIMINGS, 0o600)


def history_page(page, root=HISTORY, timings_path=TIMINGS):
    """Load one page of finished transcripts, newest first."""
    sessions = sorted((path for path in root.iterdir() if path.is_dir() and
                       (path / 'transcript.txt').is_file() and
                       (path / 'transcript.txt').stat().st_size > 1),
                      key=lambda path: path.name, reverse=True)
    total_pages = max(1, (len(sessions) + HISTORY_PAGE_SIZE - 1) // HISTORY_PAGE_SIZE)
    page = max(0, min(page, total_pages - 1))
    timings = {}
    try:
        with timings_path.open(encoding='utf-8') as source:
            for line in source:
                try:
                    entry = json.loads(line)
                except ValueError:
                    continue
                if isinstance(entry, dict) and isinstance(entry.get('session'), str):
                    timings[entry['session']] = entry
    except OSError:
        pass
    items = []
    for path in sessions[page * HISTORY_PAGE_SIZE:(page + 1) * HISTORY_PAGE_SIZE]:
        try:
            metadata = json.loads((path / 'metadata.json').read_text(encoding='utf-8'))
            displayed = path / 'formatted.txt'
            if isinstance(metadata, dict) and metadata.get('meeting_mode'):
                gemini = path / 'meeting-gemini.txt'
                cleaned = path / 'meeting-clean.txt'
                if gemini.is_file():
                    displayed = gemini
                elif cleaned.is_file():
                    displayed = cleaned
            if not displayed.is_file():
                displayed = path / 'grammar.txt'
            if not displayed.is_file():
                displayed = path / 'transcript.txt'
            transcript = normalize_transcript_for_display(
                displayed.read_text(encoding='utf-8').rstrip('\n'))
        except (OSError, ValueError):
            continue
        timing = timings.get(path.name, {})
        recording = timing.get('recording_seconds')
        if not isinstance(recording, (int, float)):
            try:
                with wave.open(str(path / 'audio.wav'), 'rb') as audio:
                    recording = audio.getnframes() / audio.getframerate()
            except (OSError, EOFError, wave.Error, ZeroDivisionError):
                recording = None
        started = metadata.get('started') if isinstance(metadata, dict) else None
        try:
            stamp = dt.datetime.fromisoformat(started).astimezone()
        except (TypeError, ValueError):
            stamp = dt.datetime.fromtimestamp(path.stat().st_mtime).astimezone()
        items.append({'transcript': transcript, 'started': stamp,
                      'gemini_files': (path / 'gemini' if metadata.get('meeting_mode') and
                                       (path / 'gemini').is_dir() else None),
                      'recording_seconds': recording,
                      'processing_seconds': timing.get('processing_seconds'),
                      'transcription_seconds': timing.get('transcription_seconds'),
                      'delivery_seconds': timing.get('delivery_seconds'),
                      'delivery_method': timing.get('delivery_method')})
    return items, page, total_pages


class Session:
    def __init__(self, mode, meeting_mode=False):
        stamp = dt.datetime.now().strftime('%Y%m%d-%H%M%S')
        self.path = HISTORY / f'{stamp}-{uuid.uuid4().hex[:8]}'
        self.path.mkdir(mode=0o700, parents=True)
        self.started = dt.datetime.now().astimezone().isoformat()
        self.mode = mode
        self.meeting_mode = meeting_mode
        self.meeting_results = {}
        self.meeting_lock = threading.Lock()
        self.meeting_turn_count = 0
        self.meeting_pacer = meeting.RequestPacer() if meeting_mode else None
        self.enter_mode = 'off'
        self.enter_mode_revision = 0
        self.events = (self.path / 'events.jsonl').open('a', buffering=1)
        self.events_lock = threading.Lock()
        self.audio = wave.open(str(self.path / 'audio.wav'), 'wb')
        self.audio.setnchannels(1)
        self.audio.setsampwidth(2)
        self.audio.setframerate(24000)
        self.speaker_audio = None
        if meeting_mode:
            self.speaker_audio = wave.open(str(self.path / 'speaker.wav'), 'wb')
            self.speaker_audio.setnchannels(1)
            self.speaker_audio.setsampwidth(2)
            self.speaker_audio.setframerate(24000)
        self.final_text = ''
        self.format_requested = False
        self.grammar_requested = False
        self.allow_hold = False
        self.audio_closed = False
        self.status = 'recording'
        self.write_metadata()

    def write_metadata(self):
        content = json.dumps({
            'started': self.started, 'ended': getattr(self, 'ended', None),
            'model': DEPLOYMENT, 'endpoint': AZURE_ENDPOINT, 'status': self.status,
            'initial_mode': self.mode, 'meeting_mode': self.meeting_mode,
            'microphone_source': getattr(self, 'microphone_source', None),
            'speaker_monitor': getattr(self, 'speaker_monitor', None),
            'format_requested': self.format_requested,
            'grammar_requested': self.grammar_requested},
                    indent=2) + '\n'
        if self.meeting_mode:
            meeting.durable_text(self.path / 'metadata.json', content)
        else:
            atomic_text(self.path / 'metadata.json', content)

    def event(self, kind, **fields):
        with self.events_lock:
            if not self.events.closed:
                self.events.write(json.dumps({'time': dt.datetime.now().astimezone().isoformat(),
                                              'kind': kind, **fields}, ensure_ascii=False) + '\n')

    def segment_path(self, index, start, end):
        folder = self.path / 'segments'
        folder.mkdir(mode=0o700, exist_ok=True)
        return folder / f'{index + 1:03d}-{start:04.0f}-{end:04.0f}'

    def save_segment_text(self, index, start, end, text):
        atomic_text(self.segment_path(index, start, end).with_suffix('.txt'), text + '\n')
        self.event('segment_saved', number=index + 1, start=start, end=end,
                   characters=len(text))

    def set_transcript(self, text):
        self.final_text = text
        self.event('final', text=text)
        self.save_transcript()

    def set_formatted_text(self, text):
        atomic_text(self.path / 'formatted.txt', text + '\n')
        self.event('formatted', chars=len(text))

    def set_grammar_text(self, text):
        atomic_text(self.path / 'grammar.txt', text + '\n')
        self.event('grammar', chars=len(text))

    def set_meeting_clean_text(self, text):
        self.event('meeting_clean_saved', characters=len(text))

    def transcript(self):
        return self.final_text

    def save_transcript(self):
        if self.meeting_mode:
            meeting.durable_text(self.path / 'transcript.txt', self.transcript() + '\n')
        else:
            atomic_text(self.path / 'transcript.txt', self.transcript() + '\n')

    def save_meeting_progress(self, number, start, label, text):
        with self.meeting_lock:
            self.meeting_results[number] = (start, label, text)
            partial = meeting.render_transcript(list(self.meeting_results.values()))
            meeting.durable_text(self.path / 'transcript.partial.txt', partial + '\n')

    def close_audio(self):
        if not self.audio_closed:
            self.audio.close()
            if self.speaker_audio is not None:
                self.speaker_audio.close()
            self.audio_closed = True

    def finish(self, status):
        self.status = status
        self.ended = dt.datetime.now().astimezone().isoformat()
        self.close_audio()
        if self.meeting_mode and status == 'failed' and not self.final_text:
            partial = self.path / 'transcript.partial.txt'
            if partial.is_file():
                self.final_text = (partial.read_text(encoding='utf-8').rstrip() +
                                   '\n[Meeting stopped unexpectedly; audio saved]')
        self.save_transcript()
        self.write_metadata()
        if self.meeting_mode and status in ('complete', 'cancelled'):
            threading.Thread(target=meeting.remove_checkpoints,
                             args=(self.path,), daemon=True).start()
        with self.events_lock:
            self.events.close()


class Dictation:
    def __init__(self):
        ROOT.mkdir(mode=0o700, parents=True, exist_ok=True)
        HISTORY.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(ROOT, 0o700)
        os.chmod(HISTORY, 0o700)
        TIMINGS.touch(mode=0o600, exist_ok=True)
        os.chmod(TIMINGS, 0o600)
        self.prefs = {'mode': 'buffer' if IS_DEV else 'cursor',
                      'press_enter': False, 'pause_music': False,
                      'format': False, 'grammar': False,
                      'caret_insertion': 'paste'}
        if SETTINGS.exists():
            try:
                self.prefs.update(json.loads(SETTINGS.read_text()))
            except (ValueError, OSError):
                pass
        self.mode = self.prefs.get('mode', 'cursor')
        self.enter_mode = 'on' if self.prefs.get('press_enter') is True else 'off'
        self.enter_mode_revision = 0
        self.caret_insertion = self.prefs.get('caret_insertion', 'paste')
        if self.caret_insertion not in ('paste', 'type'):
            self.caret_insertion = 'paste'
        self.clipboard = Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD)
        self.clipboard_snapshot = None
        self.paste_transaction = None
        self.session = None
        self.stop_event = None
        self.cancel_event = None
        self.worker = None
        self.audio_cleanup_last = None
        self.audio_cleanup_timer = None
        self.audio_cleanup_running = False
        self.audio_loop = None
        self.audio_proc = None
        self.speaker_proc = None
        self.last_meeting = False
        self.pre_meeting_mode = None
        self.target_accessible = None
        self.wave_level = 0.0
        self.wave_display = 0.0
        self.wave_phase = 0.0
        self.wave_active = False
        self.wave_processing = False
        self.wave_timer = None
        self.voice_frames = 0
        self.mic_warning_timer = None
        self.mic_warning_dialog = None
        self.timing_timer = None
        self.close_timer = None
        self.record_started = None
        self.record_seconds = 0.0
        self.processing_started = None
        self.processing_seconds = None
        self.transcription_seconds = None
        self.delivery_started = None
        self.delivery_seconds = None
        self.paused_players = {}
        self.history_page_number = 0
        self._install_css()
        self._build_ui()
        self._socket_setup()
        previous_sessions = [path for path in HISTORY.iterdir() if path.is_dir()]
        threading.Thread(target=meeting.recover_interrupted_meetings,
                         args=(previous_sessions,), daemon=True).start()

    def _install_css(self):
        provider = Gtk.CssProvider()
        try:
            provider.load_from_data(STYLE.read_text(encoding='utf-8').encode('utf-8'))
        except GLib.Error as error:
            print(f'CSS error: {error}', file=sys.stderr)
        Gtk.StyleContext.add_provider_for_screen(
            Gdk.Screen.get_default(), provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
        self.css_provider = provider
        if IS_DEV:
            dev_provider = Gtk.CssProvider()
            try:
                dev_provider.load_from_data(DEV_STYLE.read_text(encoding='utf-8').encode('utf-8'))
            except (GLib.Error, OSError) as error:
                print(f'Dev CSS error: {error}', file=sys.stderr)
            Gtk.StyleContext.add_provider_for_screen(
                Gdk.Screen.get_default(), dev_provider,
                Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION + 1)
            self.dev_css_provider = dev_provider

    def _build_ui(self):
        title_text = 'Live dictation · DEV' if IS_DEV else 'Live dictation'
        w = self.window = Gtk.Window(title=title_text)
        wmclass = 'live-dictation-dev' if IS_DEV else 'live-dictation'
        w.set_wmclass(wmclass, wmclass)
        w.set_default_size(*COMPACT_WINDOW_SIZE)
        w.set_size_request(*COMPACT_WINDOW_SIZE)
        w.set_resizable(False)
        w.set_keep_above(True)
        w.set_decorated(False)
        w.set_app_paintable(True)
        w.get_style_context().add_class('ld-window')
        screen = w.get_screen()
        visual = screen.get_rgba_visual()
        if visual is not None and screen.is_composited():
            w.set_visual(visual)
        else:
            w.get_style_context().add_class('ld-opaque')
        w.set_focus_on_map(False)
        w.set_accept_focus(self.mode == 'buffer')
        w.connect('delete-event', self._close_popup)

        card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        card.get_style_context().add_class('ld-card')
        w.add(card)
        self.view_stack = Gtk.Stack()
        self.view_stack.set_hhomogeneous(False)
        self.view_stack.set_vhomogeneous(False)
        card.pack_start(self.view_stack, True, True, 0)
        dictation_view = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        self.view_stack.add_named(dictation_view, 'dictation')

        header = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        dictation_view.pack_start(header, False, False, 0)
        drag_strip = Gtk.EventBox()
        drag_strip.set_visible_window(True)
        drag_strip.set_size_request(-1, 10)
        drag_strip.get_style_context().add_class('ld-drag-area')
        drag_strip.connect('button-press-event', self._drag)
        drag_strip.connect('realize', self._set_drag_cursor)
        header.pack_start(drag_strip, False, False, 0)
        header_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        header.pack_start(header_row, False, False, 0)
        self.recording_dot = Gtk.Box()
        self.recording_dot.set_size_request(8, 8)
        self.recording_dot.set_valign(Gtk.Align.CENTER)
        self.recording_dot.get_style_context().add_class('ld-dot')
        header_row.pack_start(self.recording_dot, False, False, 0)
        title_handle = Gtk.EventBox()
        title_handle.set_visible_window(True)
        title_handle.get_style_context().add_class('ld-drag-area')
        title_handle.connect('button-press-event', self._drag)
        title_handle.connect('realize', self._set_drag_cursor)
        header_row.pack_start(title_handle, True, True, 0)
        title_stack = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        title_handle.add(title_stack)
        title = Gtk.Label(label=title_text)
        title.set_xalign(0)
        title.get_style_context().add_class('ld-title')
        title_stack.pack_start(title, False, False, 0)
        self.status = Gtk.Label(label='Ready · F4 to start')
        self.status.set_xalign(0)
        self.status.set_ellipsize(Pango.EllipsizeMode.END)
        self.status.get_style_context().add_class('ld-status')
        title_stack.pack_start(self.status, False, False, 0)

        modes = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=0)
        modes.get_style_context().add_class('ld-seg')
        header_row.pack_start(modes, False, False, 0)
        self.cursor_button = Gtk.RadioButton.new_with_label_from_widget(None, 'Caret')
        self.buffer_button = Gtk.RadioButton.new_with_label_from_widget(self.cursor_button, 'Buffer')
        for button, edge in ((self.cursor_button, 'ld-seg-first'),
                             (self.buffer_button, 'ld-seg-last')):
            button.set_mode(False)
            button.get_style_context().add_class('ld-seg-btn')
            button.get_style_context().add_class(edge)
        modes.pack_start(self.cursor_button, False, False, 0)
        modes.pack_start(self.buffer_button, False, False, 0)
        (self.cursor_button if self.mode == 'cursor' else self.buffer_button).set_active(True)
        self.cursor_button.connect('toggled', self._mode_changed)
        self.buffer_button.connect('toggled', self._mode_changed)
        self.format_button = Gtk.ToggleButton()
        self.format_button.set_relief(Gtk.ReliefStyle.NONE)
        self.format_button.set_can_focus(False)
        self.format_button.set_size_request(24, 24)
        self.format_icon = Gtk.DrawingArea()
        self.format_icon.set_size_request(18, 18)
        self.format_icon.set_halign(Gtk.Align.CENTER)
        self.format_icon.set_valign(Gtk.Align.CENTER)
        self.format_icon.connect('draw', self._draw_format_icon)
        self.format_button.add(self.format_icon)
        self.format_button.set_active(self.prefs.get('format') is True)
        self.format_button.set_tooltip_text('Format dictated text with AI · never press Enter')
        self.format_button.get_style_context().add_class('ld-format-toggle')
        self.format_button.connect('toggled', self._format_changed)
        header_row.pack_start(self.format_button, False, False, 0)
        self.grammar_button = Gtk.ToggleButton()
        self.grammar_button.set_relief(Gtk.ReliefStyle.NONE)
        self.grammar_button.set_can_focus(False)
        self.grammar_button.set_size_request(24, 24)
        self.grammar_icon = Gtk.DrawingArea()
        self.grammar_icon.set_size_request(16, 16)
        self.grammar_icon.set_halign(Gtk.Align.CENTER)
        self.grammar_icon.set_valign(Gtk.Align.CENTER)
        self.grammar_icon.connect('draw', self._draw_grammar_icon)
        self.grammar_button.add(self.grammar_icon)
        self.grammar_button.set_active(
            self.prefs.get('grammar') is True and not self.format_button.get_active())
        self.grammar_button.set_tooltip_text(
            'Grammar and spelling with AI · keep your wording')
        self.grammar_button.get_style_context().add_class('ld-grammar-toggle')
        self.grammar_button.connect('toggled', self._grammar_changed)
        header_row.pack_start(self.grammar_button, False, False, 0)
        self.enter_button = Gtk.Button(label='↵')
        self.enter_button.set_relief(Gtk.ReliefStyle.NONE)
        self.enter_button.set_can_focus(False)
        self.enter_button.set_size_request(24, 24)
        self.enter_button.set_sensitive(self.mode == 'cursor')
        self.enter_button.get_style_context().add_class('ld-enter-toggle')
        self._refresh_enter_button()
        self.enter_button.connect('clicked', self._enter_changed)
        header_row.pack_start(self.enter_button, False, False, 0)
        self.music_button = Gtk.ToggleButton(label='♫')
        self.music_button.set_relief(Gtk.ReliefStyle.NONE)
        self.music_button.set_can_focus(False)
        self.music_button.set_size_request(24, 24)
        self.music_button.set_active(self.prefs.get('pause_music') is True)
        self.music_button.set_tooltip_text('Pause playing media during dictation')
        self.music_button.get_style_context().add_class('ld-music-toggle')
        self.music_button.connect('toggled', self._music_changed)
        header_row.pack_start(self.music_button, False, False, 0)
        close = Gtk.Button(label='×')
        close.set_relief(Gtk.ReliefStyle.NONE)
        close.set_can_focus(False)
        close.set_size_request(22, 22)
        close.set_tooltip_text('Close popup')
        close.get_style_context().add_class('ld-close')
        close.connect('clicked', self._close_popup)
        header_row.pack_start(close, False, False, 0)

        self.live = Gtk.Label(label='')
        self.live.set_xalign(0)
        self.live.set_line_wrap(True)
        self.live.set_line_wrap_mode(Pango.WrapMode.WORD_CHAR)
        self.live.set_ellipsize(Pango.EllipsizeMode.END)
        self.live.set_lines(3)
        self.live.set_max_width_chars(58)
        self.live.set_size_request(-1, 36)
        self.live.get_style_context().add_class('ld-live')
        live_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        dictation_view.pack_start(live_row, False, False, 0)
        self.timing = Gtk.Label(label='0:00')
        self.timing.set_xalign(0)
        self.timing.set_width_chars(20)
        self.timing.set_tooltip_text('Recording · transcription · delivery')
        self.timing.get_style_context().add_class('ld-timing')
        live_row.pack_start(self.timing, False, False, 0)
        live_row.pack_start(self.live, True, True, 0)
        wave_frame = Gtk.Box()
        wave_frame.get_style_context().add_class('ld-waveform-frame')
        live_row.pack_end(wave_frame, False, False, 0)
        self.waveform = Gtk.DrawingArea()
        self.waveform.set_size_request(96, 30)
        self.waveform.connect('draw', self._draw_waveform)
        wave_frame.add(self.waveform)
        self.wave_frame = wave_frame
        editor_overlay = Gtk.Overlay()
        dictation_view.pack_start(editor_overlay, True, True, 0)
        scroll = Gtk.ScrolledWindow()
        scroll.set_size_request(-1, 95)
        scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scroll.set_overlay_scrolling(True)
        scroll.set_shadow_type(Gtk.ShadowType.NONE)
        scroll.get_style_context().add_class('ld-editor-frame')
        editor_overlay.add(scroll)
        self.text = Gtk.TextView()
        self.text.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
        self.text.set_left_margin(10)
        self.text.set_right_margin(78)
        self.text.set_top_margin(8)
        self.text.set_bottom_margin(8)
        self.text.get_style_context().add_class('ld-editor')
        if DRAFT.exists():
            self.text.get_buffer().set_text(DRAFT.read_text())
        self.text.get_buffer().connect('changed', self._buffer_changed)
        scroll.add(self.text)
        self.copy_icon = Gtk.Image.new_from_icon_name('edit-copy-symbolic', Gtk.IconSize.MENU)
        self.copy_button = Gtk.Button(image=self.copy_icon)
        self.copy_button.set_relief(Gtk.ReliefStyle.NONE)
        self.copy_button.set_can_focus(False)
        self.copy_button.set_size_request(28, 28)
        self.copy_button.set_tooltip_text('Copy buffer, clear it, and close')
        self.copy_button.get_style_context().add_class('ld-copy-icon')
        self.copy_button.connect('clicked', self._copy)
        self.clear_button = Gtk.Button(
            image=Gtk.Image.new_from_icon_name('edit-clear-symbolic', Gtk.IconSize.MENU)
        )
        self.clear_button.set_relief(Gtk.ReliefStyle.NONE)
        self.clear_button.set_can_focus(False)
        self.clear_button.set_size_request(28, 28)
        self.clear_button.set_tooltip_text('Clear buffer')
        self.clear_button.get_style_context().add_class('ld-copy-icon')
        self.clear_button.connect('clicked', self._confirm_clear_buffer)
        editor_actions = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        editor_actions.set_halign(Gtk.Align.END)
        editor_actions.set_valign(Gtk.Align.START)
        editor_actions.set_margin_top(8)
        editor_actions.set_margin_end(8)
        editor_actions.pack_start(self.clear_button, False, False, 0)
        editor_actions.pack_start(self.copy_button, False, False, 0)
        editor_overlay.add_overlay(editor_actions)

        buttons = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        dictation_view.pack_start(buttons, False, False, 0)
        self.cancel_button = Gtk.Button(label='Cancel')
        self.cancel_button.set_no_show_all(True)
        self.cancel_button.get_style_context().add_class('ld-ghost')
        self.cancel_button.connect('clicked', self._cancel_recording)
        buttons.pack_start(self.cancel_button, False, False, 0)
        buttons.pack_start(Gtk.Box(), True, True, 0)
        self.meeting_button = Gtk.ToggleButton(label='Meeting')
        self.meeting_button.set_tooltip_text('Record your microphone and computer audio into a labeled transcript')
        self.meeting_button.get_style_context().add_class('ld-ghost')
        self.meeting_button.get_style_context().add_class('ld-meeting-toggle')
        self.meeting_button.connect('toggled', self._meeting_changed)
        buttons.pack_start(self.meeting_button, False, False, 0)
        self.history_button = Gtk.Button(label='History')
        self.history_button.connect('clicked', self._show_history)
        self.history_button.get_style_context().add_class('ld-ghost')
        buttons.pack_start(self.history_button, False, False, 0)
        self.toggle_button = Gtk.Button(label='Start · F4')
        self.toggle_button.connect('clicked', lambda *_: self.toggle())
        self.toggle_button.get_style_context().add_class('ld-primary')
        buttons.pack_start(self.toggle_button, False, False, 0)
        self._build_history_view()
        self.view_stack.set_visible_child_name('dictation')
        self.window.show_all()
        self.window.hide()

    def _build_history_view(self):
        view = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        self.view_stack.add_named(view, 'history')

        drag_strip = Gtk.EventBox()
        drag_strip.set_visible_window(True)
        drag_strip.set_size_request(-1, 10)
        drag_strip.get_style_context().add_class('ld-drag-area')
        drag_strip.connect('button-press-event', self._drag)
        drag_strip.connect('realize', self._set_drag_cursor)
        view.pack_start(drag_strip, False, False, 0)

        header = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        view.pack_start(header, False, False, 0)
        back = Gtk.Button(label='← Back')
        back.get_style_context().add_class('ld-ghost')
        back.connect('clicked', self._back_from_history)
        header.pack_start(back, False, False, 0)
        title_handle = Gtk.EventBox()
        title_handle.set_visible_window(True)
        title_handle.get_style_context().add_class('ld-drag-area')
        title_handle.connect('button-press-event', self._drag)
        title_handle.connect('realize', self._set_drag_cursor)
        header.pack_start(title_handle, True, True, 0)
        title = Gtk.Label(label='History')
        title.set_xalign(0)
        title.get_style_context().add_class('ld-title')
        title_handle.add(title)
        close = Gtk.Button(label='×')
        close.set_relief(Gtk.ReliefStyle.NONE)
        close.set_can_focus(False)
        close.set_size_request(22, 22)
        close.set_tooltip_text('Close popup')
        close.get_style_context().add_class('ld-close')
        close.connect('clicked', self._close_popup)
        header.pack_end(close, False, False, 0)

        self.history_scroller = Gtk.ScrolledWindow()
        self.history_scroller.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self.history_scroller.set_overlay_scrolling(True)
        self.history_scroller.set_shadow_type(Gtk.ShadowType.NONE)
        self.history_scroller.get_style_context().add_class('ld-history-scroll')
        view.pack_start(self.history_scroller, True, True, 0)
        self.history_list = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        self.history_list.set_margin_end(4)
        viewport = Gtk.Viewport()
        viewport.set_shadow_type(Gtk.ShadowType.NONE)
        viewport.add(self.history_list)
        self.history_scroller.add(viewport)

        pager = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        view.pack_end(pager, False, False, 0)
        self.history_previous = Gtk.Button(label='← Newer')
        self.history_previous.get_style_context().add_class('ld-ghost')
        self.history_previous.connect('clicked', lambda *_: self._change_history_page(-1))
        pager.pack_start(self.history_previous, False, False, 0)
        self.history_page_label = Gtk.Label()
        self.history_page_label.get_style_context().add_class('ld-history-page')
        pager.pack_start(self.history_page_label, True, True, 0)
        self.history_next = Gtk.Button(label='Older →')
        self.history_next.get_style_context().add_class('ld-ghost')
        self.history_next.connect('clicked', lambda *_: self._change_history_page(1))
        pager.pack_end(self.history_next, False, False, 0)

    @staticmethod
    def _history_duration(seconds):
        if not isinstance(seconds, (int, float)) or seconds < 0:
            return '—'
        whole = int(seconds)
        return f'{whole // 60}:{whole % 60:02d}'

    def _history_card(self, item):
        card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        card.get_style_context().add_class('ld-history-card')
        heading = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        card.pack_start(heading, False, False, 0)
        date = item['started'].strftime('%d %b %Y · %H:%M')
        date_label = Gtk.Label(label=date)
        date_label.set_xalign(0)
        date_label.get_style_context().add_class('ld-history-date')
        heading.pack_start(date_label, True, True, 0)
        if item['transcription_seconds'] is not None:
            durations = (f"Recording {self._history_duration(item['recording_seconds'])}"
                         f"  ·  Transcribe {self._history_duration(item['transcription_seconds'])}"
                         f"  ·  Write {self._history_duration(item['delivery_seconds'])}")
        else:
            durations = (f"Recording {self._history_duration(item['recording_seconds'])}"
                         f"  ·  Processing {self._history_duration(item['processing_seconds'])}")
        duration_label = Gtk.Label(label=durations)
        duration_label.get_style_context().add_class('ld-history-duration')
        heading.pack_end(duration_label, False, False, 0)

        excerpt = ' '.join(item['transcript'].split())
        preview = Gtk.Label(label=excerpt[:100] + ('…' if len(excerpt) > 100 else ''))
        preview.set_xalign(0)
        preview.set_line_wrap(True)
        preview.set_line_wrap_mode(Pango.WrapMode.WORD_CHAR)
        preview.set_no_show_all(True)
        preview.get_style_context().add_class('ld-history-preview')
        card.pack_start(preview, False, False, 0)

        full = Gtk.ScrolledWindow()
        full.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        full.set_overlay_scrolling(True)
        full.set_shadow_type(Gtk.ShadowType.NONE)
        full.set_size_request(-1, 170)
        full.set_no_show_all(True)
        full.get_style_context().add_class('ld-history-full')
        full_text = Gtk.TextView()
        full_text.set_editable(False)
        full_text.set_cursor_visible(False)
        full_text.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
        full_text.set_left_margin(10)
        full_text.set_right_margin(10)
        full_text.set_top_margin(8)
        full_text.set_bottom_margin(8)
        full_text.get_style_context().add_class('ld-history-text')
        full_text.get_buffer().set_text(item['transcript'])
        full.add(full_text)
        card.pack_start(full, False, False, 0)

        actions = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        card.pack_start(actions, False, False, 0)
        actions.pack_start(Gtk.Box(), True, True, 0)
        if item['gemini_files'] is not None:
            files = Gtk.Button(label='Gemini files')
            files.get_style_context().add_class('ld-ghost')
            files.connect('clicked', lambda *_: Gio.AppInfo.launch_default_for_uri(
                item['gemini_files'].as_uri(), None))
            actions.pack_start(files, False, False, 0)
        copy = Gtk.Button(label='Copy')
        copy.get_style_context().add_class('ld-ghost')
        copy.connect('clicked', self._copy_history, item['transcript'])
        actions.pack_start(copy, False, False, 0)
        expand = Gtk.Button(label='Expand')
        expand.get_style_context().add_class('ld-ghost')
        def toggle_expansion(button):
            expanded = not full.get_visible()
            full.set_visible(expanded)
            preview.set_visible(not expanded)
            button.set_label('Collapse' if expanded else 'Expand')

        expand.connect('clicked', toggle_expansion)
        actions.pack_start(expand, False, False, 0)
        card.show_all()
        full_text.show()
        full.hide()
        preview.show()
        return card

    def _copy_history(self, button, transcript):
        Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD).set_text(transcript, -1)
        button.set_label('✓ Copied')
        GLib.timeout_add(2000, self._reset_history_copy, button)

    @staticmethod
    def _reset_history_copy(button):
        try:
            button.set_label('Copy')
        except RuntimeError:
            pass  # The card may have been destroyed by paging or Back.
        return False

    def _render_history_page(self):
        for child in self.history_list.get_children():
            child.destroy()
        try:
            items, self.history_page_number, total_pages = history_page(
                self.history_page_number)
        except OSError as error:
            items, total_pages = [], 1
            message = Gtk.Label(label=f'Could not load history: {error}')
            message.get_style_context().add_class('ld-history-empty')
            self.history_list.pack_start(message, False, False, 0)
        if not items and not self.history_list.get_children():
            empty = Gtk.Label(label='No saved transcriptions yet')
            empty.get_style_context().add_class('ld-history-empty')
            self.history_list.pack_start(empty, False, False, 0)
        for item in items:
            self.history_list.pack_start(self._history_card(item), False, False, 0)
        self.history_list.show_all()
        self.history_page_label.set_text(f'{self.history_page_number + 1} / {total_pages}')
        self.history_previous.set_sensitive(self.history_page_number > 0)
        self.history_next.set_sensitive(self.history_page_number + 1 < total_pages)
        self.history_scroller.get_vadjustment().set_value(0)

    def _change_history_page(self, delta):
        self.history_page_number += delta
        self._render_history_page()

    def _show_history(self, *_args):
        if self.stop_event is not None:
            return
        self._cancel_close_timer()
        if self.mode == 'cursor' and not self.window.has_toplevel_focus():
            current = focused_accessible()
            if current is not None:
                self.target_accessible = current
        self.history_page_number = 0
        self._render_history_page()
        self.view_stack.set_visible_child_name('history')
        self.window.set_accept_focus(True)
        self.window.set_size_request(*HISTORY_WINDOW_SIZE)
        self.window.resize(*HISTORY_WINDOW_SIZE)
        self.window.present()
        GLib.idle_add(self._reposition_top_right)
        GLib.timeout_add(100, self._reposition_top_right)
        self._ensure_topmost()

    def _back_from_history(self, *_args):
        if self.view_stack.get_visible_child_name() != 'history':
            return
        self.view_stack.set_visible_child_name('dictation')
        self.window.set_size_request(*COMPACT_WINDOW_SIZE)
        self.window.resize(*COMPACT_WINDOW_SIZE)
        self.window.set_accept_focus(self.mode == 'buffer')
        GLib.idle_add(self._reposition_top_right)
        GLib.timeout_add(100, self._reposition_top_right)
        if self.mode == 'cursor':
            self._restore_target()

    def _set_drag_cursor(self, widget):
        widget.get_window().set_cursor(Gdk.Cursor.new_from_name(widget.get_display(), 'move'))

    def _drag(self, _widget, event):
        if event.button != 1:
            return False
        self.window.begin_move_drag(event.button, int(event.x_root), int(event.y_root), event.time)
        return True

    def _draw_waveform(self, widget, context):
        width = widget.get_allocated_width()
        height = widget.get_allocated_height()
        bar_width, gap, count = 3.0, 3.0, 15
        left = (width - count * bar_width - (count - 1) * gap) / 2
        level = self.wave_display if self.wave_active else 0.0
        for index in range(count):
            distance = abs(index - (count - 1) / 2) / ((count - 1) / 2)
            shape = 0.35 + 0.65 * (1 - distance)
            pulse = 0.60 + 0.40 * math.sin(self.wave_phase + index * 0.83) ** 2
            if self.wave_processing:
                sweep = (count - 1) * (0.5 + 0.5 * math.sin(self.wave_phase))
                glow = math.exp(-((index - sweep) / 2.6) ** 2)
                bar_height = 3 + (height - 7) * glow * (0.62 + 0.38 * pulse)
            else:
                bar_height = 3 + level * (height - 5) * shape * pulse
            x = left + index * (bar_width + gap)
            y = (height - bar_height) / 2
            radius = bar_width / 2
            context.new_sub_path()
            context.arc(x + radius, y + radius, radius, math.pi, 2 * math.pi)
            context.arc(x + radius, y + bar_height - radius, radius, 0, math.pi)
            context.close_path()
            if self.wave_processing:
                if IS_DEV:
                    context.set_source_rgba(0.90, 0.91, 0.94, 0.24 + 0.72 * glow)
                else:
                    context.set_source_rgba(0.431, 0.906, 0.718, 0.24 + 0.72 * glow)
            elif self.wave_active:
                if IS_DEV:
                    context.set_source_rgba(0.76, 0.78, 0.82, 0.55 + 0.35 * level)
                else:
                    context.set_source_rgba(0.204, 0.827, 0.600, 0.55 + 0.35 * level)
            else:
                context.set_source_rgba(1.0, 1.0, 1.0, 0.23)
            context.fill()
        return False

    def _set_wave_active(self, active):
        self.wave_active = active
        self.wave_level = 0.0
        self.wave_display = 0.0
        self.wave_phase = 0.0
        context = self.wave_frame.get_style_context()
        if active:
            context.add_class('ld-waveform-active')
            if self.wave_timer is None:
                self.wave_timer = GLib.timeout_add(45, self._animate_waveform)
        else:
            context.remove_class('ld-waveform-active')
            if self.wave_timer is not None:
                GLib.source_remove(self.wave_timer)
                self.wave_timer = None
        self.waveform.queue_draw()

    def _set_wave_processing(self, processing):
        self.wave_processing = processing
        context = self.wave_frame.get_style_context()
        dot = self.recording_dot.get_style_context()
        if processing:
            context.add_class('ld-waveform-processing')
            dot.add_class('ld-dot-processing')
            if self.wave_timer is None:
                self.wave_timer = GLib.timeout_add(45, self._animate_waveform)
        else:
            context.remove_class('ld-waveform-processing')
            dot.remove_class('ld-dot-processing')
            if not self.wave_active and self.wave_timer is not None:
                GLib.source_remove(self.wave_timer)
                self.wave_timer = None
        self.waveform.queue_draw()

    def _set_wave_level(self, session, level, rms):
        if self.session is session and self.wave_active:
            self.wave_level = level
            if rms >= 270:
                self.voice_frames += 1
            elif self.voice_frames < 3:
                self.voice_frames = 0
        return False

    def _check_initial_voice(self, session):
        self.mic_warning_timer = None
        if (self.session is not session or self.stop_event is None or
                self.stop_event.is_set() or self.voice_frames >= 3):
            return False
        self.status.set_text('No voice detected · check microphone')
        dialog = Gtk.MessageDialog(
            transient_for=self.window,
            modal=True,
            destroy_with_parent=True,
            message_type=Gtk.MessageType.WARNING,
            buttons=Gtk.ButtonsType.CLOSE,
            text='Your microphone may not be hearing you',
        )
        dialog.format_secondary_text(
            'No voice was detected in the first 7 seconds. Check your microphone and input device.'
        )
        dialog.connect('response', self._close_mic_warning)
        self.mic_warning_dialog = dialog
        dialog.show_all()
        return False

    def _close_mic_warning(self, dialog, _response=None):
        if self.mic_warning_dialog is dialog:
            self.mic_warning_dialog = None
        dialog.destroy()
        if self.stop_event is not None and not self.stop_event.is_set() and self.mode == 'cursor':
            GLib.timeout_add(150, self._restore_after_show)

    def _dismiss_mic_warning(self):
        if self.mic_warning_timer is not None:
            GLib.source_remove(self.mic_warning_timer)
            self.mic_warning_timer = None
        if self.mic_warning_dialog is not None:
            dialog = self.mic_warning_dialog
            self.mic_warning_dialog = None
            dialog.destroy()

    def _animate_waveform(self):
        if not self.wave_active and not self.wave_processing:
            self.wave_timer = None
            return False
        self.wave_phase += 0.13 if self.wave_processing else 0.21
        if self.wave_active:
            self.wave_display += (max(0.18, self.wave_level) - self.wave_display) * 0.32
        self.waveform.queue_draw()
        return True

    @staticmethod
    def _clock(seconds):
        whole = max(0, int(seconds))
        return f'{whole // 60}:{whole % 60:02d}'

    def _update_timing(self):
        recording = (time.monotonic() - self.record_started
                     if self.record_started is not None and self.processing_started is None
                     else self.record_seconds)
        display = self._clock(recording)
        if self.processing_started is not None:
            if self.transcription_seconds is None:
                processing = (time.monotonic() - self.processing_started
                              if self.processing_seconds is None else self.processing_seconds)
                display += ' · ' + self._clock(processing)
            elif self.delivery_started is None:
                display += ' · ' + self._clock(self.transcription_seconds)
            else:
                delivery = (time.monotonic() - self.delivery_started
                            if self.delivery_seconds is None
                            else self.delivery_seconds or 0)
                display += (' · ' + self._clock(self.transcription_seconds) +
                            ' · ' + self._clock(delivery))
        self.timing.set_text(display)
        return True

    def _cancel_close_timer(self):
        if self.close_timer is not None:
            GLib.source_remove(self.close_timer)
            self.close_timer = None

    def _hide_completed(self):
        self.close_timer = None
        if self.stop_event is None and self.mode == 'cursor' and not self.delivery_error:
            self.window.hide()
        return False

    def _set_cancel_visible(self, visible):
        self.cancel_button.set_no_show_all(not visible)
        if visible:
            self.cancel_button.show()
        else:
            self.cancel_button.hide()

    def _socket_setup(self):
        if SOCKET.exists():
            try:
                with socket.socket(socket.AF_UNIX) as check:
                    check.settimeout(.2)
                    check.connect(str(SOCKET))
                raise RuntimeError('Live dictation is already running')
            except ConnectionRefusedError:
                SOCKET.unlink()
        self.listener = socket.socket(socket.AF_UNIX)
        self.listener.bind(str(SOCKET))
        os.chmod(SOCKET, 0o600)
        self.listener.listen(4)
        self.listener.setblocking(False)
        GLib.io_add_watch(self.listener.fileno(), GLib.IO_IN, self._command)

    def _command(self, _source, _condition):
        try:
            connection, _ = self.listener.accept()
            with connection:
                command = connection.recv(64).decode().strip()
                if command == 'toggle':
                    self.toggle()
                elif command == 'show':
                    self._open_top_right()
                elif command == 'reassert-topmost':
                    self._ensure_topmost()
                elif command == 'buffer':
                    self.buffer_button.set_active(True)
                elif command == 'cursor':
                    self.cursor_button.set_active(True)
                elif command in ('paste', 'type'):
                    self.caret_insertion = command
                    self.prefs['caret_insertion'] = command
                    self._save_prefs()
                    self.status.set_text(f'Caret insertion: {command}')
                elif command == 'status':
                    gdk_window = self.window.get_window()
                    connection.sendall(json.dumps({'mode': self.mode,
                        'caret_insertion': self.caret_insertion,
                        'recording': self.stop_event is not None and not self.stop_event.is_set(),
                        'finalizing': self.stop_event is not None and self.stop_event.is_set(),
                        'microphone_running': self.audio_proc is not None and self.audio_proc.returncode is None,
                        'popup_visible': self.window.get_visible(),
                        'popup_focused': self.window.has_toplevel_focus(),
                        'popup_above': bool(gdk_window and
                            gdk_window.get_state() & Gdk.WindowState.ABOVE)}).encode())
        except OSError as error:
            self.status.set_text(f'Control error: {error}')
        return True

    def _close_popup(self, *_args):
        self._cancel_close_timer()
        if self.stop_event is not None and not self.stop_event.is_set():
            self._cancel_recording()
        self.window.hide()
        return True

    def _ensure_topmost(self):
        # The GTK property can remain true after hide/show even when the X11
        # _NET_WM_STATE_ABOVE request was lost. Reissue the actual WM request.
        self.window.set_keep_above(False)
        self.window.set_keep_above(True)

    def _move_window(self, x, y):
        self.window.move(x, y)
        return False

    def _top_right_position(self):
        display = self.window.get_display()
        monitor = display.get_primary_monitor() or display.get_monitor(0)
        area = monitor.get_workarea()
        width, height = self.window.get_size()
        return (max(area.x, area.x + area.width - width - 8), area.y + 8)

    def _reposition_top_right(self):
        self._move_window(*self._top_right_position())
        return False

    def _open_top_right(self):
        position = self._top_right_position()
        self._move_window(*position)
        self.window.show_all()
        self._move_window(*position)
        GLib.idle_add(self._move_window, *position)
        self._ensure_topmost()

    def _save_prefs(self):
        self.prefs['mode'] = self.mode
        atomic_text(SETTINGS, json.dumps(self.prefs, indent=2) + '\n')
        os.chmod(SETTINGS, 0o600)

    def _enter_changed(self, button):
        self.enter_mode = ENTER_MODE_CYCLE[self.enter_mode]
        self.enter_mode_revision += 1
        self._refresh_enter_button()
        self.prefs['press_enter'] = self.enter_mode != 'off'
        self._save_prefs()

    def _refresh_enter_button(self):
        context = self.enter_button.get_style_context()
        context.remove_class('ld-enter-on')
        context.remove_class('ld-enter-once')
        if self.enter_mode == 'on':
            context.add_class('ld-enter-on')
            tip = 'Automatic Enter on · click to skip once'
        elif self.enter_mode == 'once':
            context.add_class('ld-enter-once')
            tip = 'Skip Enter for this dictation · then return to automatic'
        else:
            tip = 'Automatic Enter off · click to turn on'
        self.enter_button.set_tooltip_text(tip)

    def _restore_enter_after_one_shot(self, session, result, plan):
        if (result == 'complete' and plan and plan.get('message') and
                session.enter_mode == 'once' and self.enter_mode == 'once' and
                session.enter_mode_revision == self.enter_mode_revision):
            self.enter_mode = 'on'
            self._refresh_enter_button()

    def _format_changed(self, button):
        if button.get_active() and self.grammar_button.get_active():
            self.grammar_button.set_active(False)
        self.prefs['format'] = button.get_active()
        self._save_prefs()
        self.format_icon.queue_draw()

    def _draw_format_icon(self, _widget, context):
        color = self.format_button.get_style_context().get_color(
            self.format_button.get_state_flags())
        context.set_source_rgba(color.red, color.green, color.blue, color.alpha)
        context.scale(self.format_icon.get_allocated_width() / 24.0,
                      self.format_icon.get_allocated_height() / 24.0)
        context.move_to(12, 3)
        for x, y in ((14.3, 9.7), (21, 12), (14.3, 14.3), (12, 21),
                     (9.7, 14.3), (3, 12), (9.7, 9.7)):
            context.line_to(x, y)
        context.close_path()
        context.fill()
        return False

    def _grammar_changed(self, button):
        if button.get_active() and self.format_button.get_active():
            self.format_button.set_active(False)
        self.prefs['grammar'] = button.get_active()
        self._save_prefs()
        self.grammar_icon.queue_draw()

    def _draw_grammar_icon(self, _widget, context):
        color = self.grammar_button.get_style_context().get_color(
            self.grammar_button.get_state_flags())
        context.set_source_rgba(color.red, color.green, color.blue, color.alpha)
        context.scale(self.grammar_icon.get_allocated_width() / 24.0,
                      self.grammar_icon.get_allocated_height() / 24.0)
        context.set_line_width(2.2)
        context.set_line_cap(1)  # Cairo round cap.
        context.set_line_join(1)  # Cairo round join.
        for start, end, y in ((3, 20, 5), (3, 20, 10), (3, 12, 15)):
            context.move_to(start, y)
            context.line_to(end, y)
        context.move_to(11, 18)
        context.line_to(15, 21)
        context.line_to(22, 12)
        context.stroke()
        return False

    def _music_changed(self, button):
        self.prefs['pause_music'] = button.get_active()
        self._save_prefs()
        if self.stop_event is not None and not self.stop_event.is_set():
            if button.get_active():
                self._pause_music()
            else:
                self._resume_music()

    @staticmethod
    def _mpris_call(bus, destination, path, interface, method, parameters=None,
                    reply_type=None):
        return bus.call_sync(destination, path, interface, method, parameters,
                             reply_type, Gio.DBusCallFlags.NONE, 1000, None)

    def _mpris_owner(self, bus, name):
        reply = self._mpris_call(bus, 'org.freedesktop.DBus', '/org/freedesktop/DBus',
                                 'org.freedesktop.DBus', 'GetNameOwner',
                                 GLib.Variant('(s)', (name,)), GLib.VariantType('(s)'))
        return reply.unpack()[0]

    def _mpris_status(self, bus, name):
        reply = self._mpris_call(bus, name, '/org/mpris/MediaPlayer2',
                                 'org.freedesktop.DBus.Properties', 'Get',
                                 GLib.Variant('(ss)', ('org.mpris.MediaPlayer2.Player',
                                                        'PlaybackStatus')),
                                 GLib.VariantType('(v)'))
        return reply.get_child_value(0).get_variant().get_string()

    def _pause_music(self):
        try:
            bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
            names = self._mpris_call(bus, 'org.freedesktop.DBus',
                                      '/org/freedesktop/DBus', 'org.freedesktop.DBus',
                                      'ListNames', reply_type=GLib.VariantType('(as)'))
        except GLib.Error as error:
            print(f'Could not inspect media players: {error}', file=sys.stderr)
            return
        for name in names.unpack()[0]:
            if not name.startswith('org.mpris.MediaPlayer2.') or name in self.paused_players:
                continue
            try:
                owner = self._mpris_owner(bus, name)
                if self._mpris_status(bus, name) != 'Playing':
                    continue
                self._mpris_call(bus, name, '/org/mpris/MediaPlayer2',
                                 'org.mpris.MediaPlayer2.Player', 'Pause')
                self.paused_players[name] = owner
            except GLib.Error as error:
                print(f'Could not pause {name}: {error}', file=sys.stderr)

    def _resume_music(self):
        paused = self.paused_players
        self.paused_players = {}
        if not paused:
            return False
        try:
            bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        except GLib.Error as error:
            print(f'Could not reconnect to media players: {error}', file=sys.stderr)
            return False
        for name, owner in paused.items():
            try:
                if (self._mpris_owner(bus, name) == owner and
                        self._mpris_status(bus, name) == 'Paused'):
                    self._mpris_call(bus, name, '/org/mpris/MediaPlayer2',
                                     'org.mpris.MediaPlayer2.Player', 'Play')
            except GLib.Error as error:
                print(f'Could not resume {name}: {error}', file=sys.stderr)
        return False

    def _mode_changed(self, button):
        if not button.get_active():
            return
        self._cancel_close_timer()
        position = (self.window.get_position() if self.window.get_visible()
                    else self._top_right_position())
        self.mode = 'cursor' if button is self.cursor_button else 'buffer'
        self.enter_button.set_sensitive(self.mode == 'cursor')
        if self.session:
            self.session.event('destination', mode=self.mode)
        self._save_prefs()
        if self.mode == 'cursor':
            self.window.hide()
            self.window.set_accept_focus(False)
            self._move_window(*position)
            self.window.show_all()
            self._move_window(*position)
            GLib.idle_add(self._move_window, *position)
            self._ensure_topmost()
            restored = self._restore_target()
            if restored is False:
                self.status.set_text('Caret target unavailable · switch to Buffer')
        else:
            self.window.set_accept_focus(True)
            self.window.present()
            self._move_window(*position)
            GLib.idle_add(self._move_window, *position)

    def _meeting_changed(self, button):
        if button.get_active():
            self.pre_meeting_mode = self.mode
            self.buffer_button.set_active(True)
            self.status.set_text('Meeting · F4 to start')
        else:
            if self.pre_meeting_mode == 'cursor':
                self.cursor_button.set_active(True)
            self.pre_meeting_mode = None
            self.status.set_text('Ready · F4 to start')
        self.cursor_button.set_sensitive(not button.get_active())
        self.enter_button.set_sensitive(not button.get_active() and self.mode == 'cursor')
        self.format_button.set_sensitive(not button.get_active())
        self.grammar_button.set_sensitive(not button.get_active())
        self.music_button.set_sensitive(not button.get_active())

    def _copy(self, *_args):
        buffer = self.text.get_buffer()
        value = buffer.get_text(buffer.get_start_iter(), buffer.get_end_iter(), True)
        Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD).set_text(value, -1)
        buffer.set_text('')
        if self.meeting_button.get_active():
            self.meeting_button.set_active(False)
        self.cursor_button.set_active(True)
        self._close_popup()

    def _confirm_clear_buffer(self, *_args):
        dialog = Gtk.MessageDialog(
            transient_for=self.window,
            modal=True,
            destroy_with_parent=True,
            message_type=Gtk.MessageType.QUESTION,
            buttons=Gtk.ButtonsType.NONE,
            text='Clear buffer?',
        )
        dialog.format_secondary_text('Do you really want to clear the buffer?')
        dialog.add_button('Cancel', Gtk.ResponseType.CANCEL)
        dialog.add_button('Clear buffer', Gtk.ResponseType.ACCEPT)
        dialog.set_default_response(Gtk.ResponseType.CANCEL)
        response = dialog.run()
        dialog.destroy()
        if response == Gtk.ResponseType.ACCEPT:
            self.text.get_buffer().set_text('')
            self.status.set_text('Buffer cleared')

    def _buffer_changed(self, buffer):
        value = buffer.get_text(buffer.get_start_iter(), buffer.get_end_iter(), True)
        atomic_text(DRAFT, value)
        os.chmod(DRAFT, 0o600)

    def _restore_target(self):
        result = bridge('RestoreTarget')
        if result is not None:
            return result
        if self.target_accessible is not None:
            try:
                return bool(self.target_accessible.grab_focus())
            except Exception:
                return False
        return False

    def _target_focused(self):
        result = bridge('IsTargetFocused')
        if result is not None:
            return result
        if self.target_accessible is not None:
            try:
                return self.target_accessible.get_state_set().contains(Atspi.StateType.FOCUSED)
            except Exception:
                return False
        return not self.window.has_toplevel_focus()

    def _save_clipboard_for_paste(self, session):
        snapshot = {'session': session, 'ready': False, 'text': None}
        self.clipboard_snapshot = snapshot
        self.clipboard.request_text(self._clipboard_snapshot_received, snapshot)

    def _clipboard_snapshot_received(self, _clipboard, text, snapshot):
        if self.clipboard_snapshot is snapshot and self.session is snapshot['session']:
            snapshot['text'] = text
            snapshot['ready'] = True

    def _paste_target(self, session, value, done):
        snapshot = self.clipboard_snapshot
        saved_text = (snapshot['text'] if snapshot is not None and
                      snapshot['session'] is session and snapshot['ready'] else None)
        chunks = paste_chunks(value)
        transaction = {'session': session, 'value': chunks[0], 'chunks': chunks,
                       'chunk_index': 0, 'completed_chunks': 0,
                       'chunk_timer': None, 'saved_text': saved_text,
                       'done': done, 'started': time.monotonic(),
                       'paste_seconds': None, 'sent': False, 'restore_timeout': None,
                       'command_timeout': None, 'process': None, 'timed_out': False,
                       'attempted': False}
        self.paste_transaction = transaction
        self._offer_paste_chunk(transaction)

    def _offer_paste_chunk(self, transaction):
        try:
            self.clipboard.set_text(transaction['value'], -1)
        except Exception as error:
            print(f'Could not offer X11 clipboard text: {error}', file=sys.stderr)
            self._abort_paste_chunk(transaction)
            return
        threading.Thread(target=self._verify_paste_clipboard, args=(transaction,),
                         daemon=True).start()

    def _abort_paste_chunk(self, transaction):
        if transaction['completed_chunks']:
            # Earlier pieces may already be in the target. Never offer the
            # whole message again as a fallback and risk duplicating them.
            transaction['sent'] = None
            transaction['paste_seconds'] = time.monotonic() - transaction['started']
            self._finish_paste(transaction)
        else:
            self._request_paste_restore(transaction)

    def _verify_paste_clipboard(self, transaction):
        # This popup and the target editor run under XWayland. Check the X11
        # selection without invoking wl-paste, which can drop X11 input focus.
        if shutil.which('xclip') is None:
            GLib.idle_add(self._paste_clipboard_verified, transaction, False)
            return
        deadline = time.monotonic() + PASTE_VERIFY_TIMEOUT_SECONDS
        while time.monotonic() < deadline:
            try:
                result = subprocess.run(['xclip', '-o', '-selection', 'clipboard'],
                                        capture_output=True, timeout=0.5)
                if result.returncode == 0 and result.stdout.decode('utf-8') == transaction['value']:
                    GLib.idle_add(self._paste_clipboard_verified, transaction, True)
                    return
            except (OSError, subprocess.SubprocessError, UnicodeError):
                pass
            time.sleep(0.05)
        GLib.idle_add(self._paste_clipboard_verified, transaction, False)

    def _paste_clipboard_verified(self, transaction, ready):
        if self.paste_transaction is not transaction:
            return False
        if not ready:
            self._abort_paste_chunk(transaction)
            return False
        if not self._target_focused():
            self._abort_paste_chunk(transaction)
            return False
        self._send_paste_shortcut(transaction)
        return False

    def _send_paste_shortcut(self, transaction):
        transaction['process'] = None
        try:
            command = ['sudo', '-n', 'ydotool', 'key', *PASTE_KEYS[PASTE_SHORTCUT]]
            process = Gio.Subprocess.new(
                command, Gio.SubprocessFlags.STDOUT_SILENCE | Gio.SubprocessFlags.STDERR_SILENCE)
            transaction['process'] = process
            transaction['attempted'] = True
            process.wait_async(None, self._paste_process_done, transaction)
            transaction['command_timeout'] = GLib.timeout_add(
                6000, self._paste_command_timeout, transaction)
        except (GLib.Error, OSError) as error:
            print(f'Could not start paste shortcut: {error}', file=sys.stderr)
            if transaction['process'] is not None:
                transaction['sent'] = None
            if transaction['process'] is None:
                self._abort_paste_chunk(transaction)
            else:
                self._finish_paste(transaction)

    def _paste_process_done(self, process, result, transaction):
        try:
            sent = bool(process.wait_finish(result) and process.get_successful())
        except GLib.Error:
            sent = False
        if self.paste_transaction is not transaction or transaction['timed_out']:
            return
        if transaction['command_timeout'] is not None:
            GLib.source_remove(transaction['command_timeout'])
            transaction['command_timeout'] = None
        if not sent:
            transaction['sent'] = None if transaction['completed_chunks'] else False
            transaction['paste_seconds'] = time.monotonic() - transaction['started']
            self._finish_paste(transaction)
            return
        transaction['completed_chunks'] += 1
        if len(transaction['chunks']) > 1:
            transaction['chunk_timer'] = GLib.timeout_add(
                PASTE_CHUNK_SETTLE_MS, self._settle_paste_chunk, transaction)
            return
        transaction['sent'] = True
        transaction['paste_seconds'] = time.monotonic() - transaction['started']
        # The shortcut exiting does not mean the target has read the selection.
        # Leave the transcript on the clipboard after any attempted paste, so a
        # busy target can read it whenever it finally handles Ctrl+V.
        self._finish_paste(transaction)

    def _settle_paste_chunk(self, transaction):
        transaction['chunk_timer'] = None
        if self.paste_transaction is not transaction:
            return False
        if transaction['completed_chunks'] == len(transaction['chunks']):
            # The final piece stays on the clipboard for a slow target. The
            # complete message is also durable in History.
            transaction['sent'] = True
            transaction['paste_seconds'] = time.monotonic() - transaction['started']
            self._finish_paste(transaction)
            return False
        self.clipboard.request_text(self._next_paste_chunk, transaction)
        return False

    def _next_paste_chunk(self, _clipboard, current_text, transaction):
        if self.paste_transaction is not transaction:
            return
        if current_text != transaction['value'] or not self._target_focused():
            self._abort_paste_chunk(transaction)
            return
        transaction['chunk_index'] += 1
        transaction['value'] = transaction['chunks'][transaction['chunk_index']]
        self._offer_paste_chunk(transaction)

    def _paste_command_timeout(self, transaction):
        if self.paste_transaction is transaction:
            transaction['command_timeout'] = None
            transaction['timed_out'] = True
            transaction['sent'] = None  # A partial paste may have occurred; do not type again.
            transaction['paste_seconds'] = time.monotonic() - transaction['started']
            transaction['process'].force_exit()
            self._finish_paste(transaction)
        return False

    def _request_paste_restore(self, transaction):
        if self.paste_transaction is not transaction:
            return False
        transaction['restore_timeout'] = GLib.timeout_add(
            2000, self._paste_restore_timeout, transaction)
        try:
            self.clipboard.request_text(self._paste_restore_received, transaction)
        except Exception as error:
            print(f'Could not inspect clipboard after paste: {error}', file=sys.stderr)
            self._finish_paste(transaction)
        return False

    def _paste_restore_received(self, clipboard, current_text, transaction):
        if self.paste_transaction is not transaction:
            return
        try:
            if current_text == transaction['value']:
                if transaction['saved_text'] is not None:
                    clipboard.set_text(transaction['saved_text'], -1)
                else:
                    clipboard.clear()
        except Exception as error:
            print(f'Could not restore clipboard after paste: {error}', file=sys.stderr)
        finally:
            self._finish_paste(transaction)

    def _paste_restore_timeout(self, transaction):
        if self.paste_transaction is transaction:
            transaction['restore_timeout'] = None
            self._finish_paste(transaction)
        return False

    def _finish_paste(self, transaction):
        if self.paste_transaction is not transaction:
            return
        if transaction['chunk_timer'] is not None:
            GLib.source_remove(transaction['chunk_timer'])
        if transaction['restore_timeout'] is not None:
            GLib.source_remove(transaction['restore_timeout'])
        if transaction['command_timeout'] is not None:
            GLib.source_remove(transaction['command_timeout'])
        self.paste_transaction = None
        self.clipboard_snapshot = None
        transaction['done'](transaction['sent'], transaction['paste_seconds'],
                            transaction['attempted'])
        return False

    def _type_target(self, value):
        target = self.target_accessible
        atspi_seconds = None
        if target is not None:
            started = time.monotonic()
            inserted = False
            try:
                focused = target.get_state_set().contains(Atspi.StateType.FOCUSED)
                editable = target.get_editable_text_iface() is not None
                caret = target.get_caret_offset() if editable else -1
                if focused and editable and caret >= 0:
                    inserted = bool(target.insert_text(caret, value, len(value.encode('utf-8'))))
            except Exception:
                pass
            atspi_seconds = time.monotonic() - started
            if inserted:
                return True, 'atspi', atspi_seconds, None
        mapped = value.translate(KEYMAP)
        if not mapped.isascii():
            return False, None, atspi_seconds, None
        started = time.monotonic()
        typed = False
        try:
            # Give Shift and AltGr time to settle on non-US keyboard layouts.
            subprocess.run(['sudo', '-n', 'ydotool', 'type', '--key-delay', '12', '--file', '-'],
                           input=mapped, text=True, timeout=max(4, len(mapped) / 30), check=True,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            typed = True
        except (OSError, subprocess.SubprocessError):
            pass
        ydotool_seconds = time.monotonic() - started
        return typed, 'ydotool' if typed else None, atspi_seconds, ydotool_seconds

    def _press_enter(self):
        if not self._target_focused():
            return False
        try:
            subprocess.run(['sudo', '-n', 'ydotool', 'key', 'enter'], timeout=4,
                           check=True, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL)
            return True
        except (OSError, subprocess.SubprocessError):
            return False

    def toggle(self):
        self._cancel_close_timer()
        if self.stop_event is not None:
            if self.stop_event.is_set():
                return
            self.session.format_requested = (self.format_button.get_active() and
                                             not self.session.meeting_mode)
            self.session.grammar_requested = (self.grammar_button.get_active() and
                                              not self.session.meeting_mode)
            self.session.enter_mode = self.enter_mode
            self.session.enter_mode_revision = self.enter_mode_revision
            self.session.allow_hold = self.mode == 'cursor' and self.enter_mode != 'off'
            if self.caret_insertion == 'paste' and not self.session.meeting_mode:
                self._save_clipboard_for_paste(self.session)
            self._dismiss_mic_warning()
            self.record_seconds = time.monotonic() - self.record_started
            self.processing_started = time.monotonic()
            self.processing_seconds = None
            self._update_timing()
            self.stop_event.set()
            self._set_cancel_visible(False)
            self.recording_dot.get_style_context().remove_class('ld-dot-active')
            self._set_wave_active(False)
            self._set_wave_processing(True)
            self.live.get_style_context().remove_class('ld-segment-saved')
            self._stop_microphone_now()
            self.toggle_button.set_label('···')
            self.toggle_button.set_sensitive(False)
            self.status.set_text('')
            return
        self._back_from_history()
        try:
            if not AZURE_ENDPOINT:
                raise RuntimeError('Set azure_endpoint in the user config or AZURE_OPENAI_ENDPOINT')
            key = api_key()
            monitor = meeting.speaker_monitor() if self.meeting_button.get_active() else None
            mic_source = meeting.microphone_source(
                CONFIG.get('meeting_microphone_source')) if monitor else None
            if self.mode == 'cursor':
                current = focused_accessible()
                if current is not None and not self.window.has_toplevel_focus():
                    self.target_accessible = current
                if bridge('IsTargetFocused') is False and self._restore_target() is False:
                    self.buffer_button.set_active(True)
                    self.status.set_text('No caret target · using Buffer')
            self.session = Session(self.mode, meeting_mode=monitor is not None)
            self.session.speaker_monitor = monitor
            self.session.microphone_source = mic_source
            if monitor:
                self.session.write_metadata()
            self.delivery_error = False
            self.stop_event = threading.Event()
            self.cancel_event = threading.Event()
            self.record_started = time.monotonic()
            self.record_seconds = 0.0
            self.processing_started = None
            self.processing_seconds = None
            self.transcription_seconds = None
            self.delivery_started = None
            self.delivery_seconds = None
            self.clipboard_snapshot = None
            self._update_timing()
            if self.timing_timer is not None:
                GLib.source_remove(self.timing_timer)
            self.timing_timer = GLib.timeout_add(200, self._update_timing)
            self.audio_loop = None
            self.audio_proc = None
            self.speaker_proc = None
            self.voice_frames = 0
            self.segment_successes = set()
            self._open_top_right()
            self._set_cancel_visible(True)
            if self.mode == 'cursor':
                GLib.timeout_add(150, self._restore_after_show)
            self.toggle_button.set_label('Stop · F4')
            self.meeting_button.set_sensitive(False)
            self.history_button.set_sensitive(False)
            self.recording_dot.get_style_context().add_class('ld-dot-active')
            self._set_wave_processing(False)
            self._set_wave_active(True)
            self.status.set_text('Meeting recording · F4 to transcribe' if monitor else
                                 'Recording · F4 to transcribe')
            self.live.set_text('')
            self.live.get_style_context().remove_class('ld-segment-saved')
            self.worker = threading.Thread(target=self._run_thread,
                                           args=(key, self.session, self.stop_event, self.cancel_event),
                                           daemon=True)
            if self.music_button.get_active() and monitor is None:
                self._pause_music()
            self.worker.start()
            if monitor is None:
                self.mic_warning_timer = GLib.timeout_add(7000, self._check_initial_voice,
                                                         self.session)
        except Exception as error:
            self._dismiss_mic_warning()
            self._resume_music()
            self.history_button.set_sensitive(True)
            self.meeting_button.set_sensitive(True)
            self.status.set_text(f'Start failed: {error}')

    def _cancel_recording(self, *_args):
        if self.stop_event is None or self.stop_event.is_set():
            return
        self._dismiss_mic_warning()
        self.record_seconds = time.monotonic() - self.record_started
        self.record_started = None
        self.cancel_event.set()
        self.stop_event.set()
        self._stop_microphone_now()
        self._set_cancel_visible(False)
        self.recording_dot.get_style_context().remove_class('ld-dot-active')
        self._set_wave_active(False)
        self.toggle_button.set_label('···')
        self.toggle_button.set_sensitive(False)
        self.status.set_text('Cancelling…')

    def _stop_microphone_now(self):
        loop = self.audio_loop
        if loop is not None and loop.is_running():
            loop.call_soon_threadsafe(self._terminate_microphone)

    def _terminate_microphone(self):
        for proc in (self.audio_proc, getattr(self, 'speaker_proc', None)):
            if proc is not None and proc.returncode is None:
                try:
                    proc.terminate()
                except ProcessLookupError:
                    pass

    def _run_thread(self, key, session, stop, cancel):
        result = 'complete'
        transcript = None
        error_message = None
        transcription_started = None
        transcription_seconds = None
        azure_seconds = None
        plan = None
        format_seconds = None
        meeting_cleaned = None
        segments = []
        meeting_pool = None
        join_uncertain = False
        try:
            try:
                if session.meeting_mode:
                    meeting_pool = concurrent.futures.ThreadPoolExecutor(max_workers=3)
                    meeting_jobs = asyncio.run(self._capture_meeting(
                        key, session, stop, cancel, meeting_pool))
                else:
                    pcm = asyncio.run(self._capture(key, session, stop, segments))
            finally:
                GLib.idle_add(self._resume_music)
            session.close_audio()
            if cancel.is_set():
                result = 'cancelled'
                session.event('cancelled')
            else:
                transcription_started = time.monotonic()
                if session.meeting_mode:
                    transcript, azure_seconds = self._transcribe_meeting(
                        session, meeting_jobs)
                    join_uncertain = getattr(session, 'meeting_incomplete', False)
                elif segments:
                    duration = len(pcm) / PCM_BYTES_PER_SECOND
                    tail_start = max(0, segments[-1]['end'] - 2 * SEGMENT_OVERLAP_SECONDS)
                    tail_audio = pcm[int(tail_start * PCM_BYTES_PER_SECOND):]
                    segments.append(self._start_segment(
                        key, session, len(segments), tail_start, duration, tail_audio,
                        early=False))
                    try:
                        completed = [segment['future'].result() for segment in segments]
                    except Exception as error:
                        session.event('segment_fallback', message=str(error))
                        transcript, azure_seconds = self._transcribe_file(key, session)
                    else:
                        parts = [(segment['start'], segment['end'], text)
                                 for segment, (text, _seconds) in zip(segments, completed)]
                        unjoined = ' '.join(text.strip() for _start, _end, text in parts)
                        transcript = stitch_segments(parts, pcm)
                        azure_seconds = sum(seconds for _text, seconds in completed)
                        words_before = len(unjoined.split())
                        if (transcript is None or
                                len(transcript.split()) < words_before * .58):
                            atomic_text(session.path / 'segments-unjoined.txt', unjoined + '\n')
                            session.event('segment_join_uncertain')
                            try:
                                full_text, full_seconds = self._transcribe_file(key, session)
                            except Exception as error:
                                session.event('segment_full_fallback_error', message=str(error))
                                transcript = unjoined
                                join_uncertain = True
                            else:
                                azure_seconds += full_seconds
                                if len(full_text.split()) >= words_before * .60:
                                    transcript = full_text
                                else:
                                    session.event('segment_full_fallback_short')
                                    transcript = unjoined
                                    join_uncertain = True
                else:
                    transcript, azure_seconds = self._transcribe_file(key, session)
                transcription_seconds = time.monotonic() - transcription_started
                session.set_transcript(transcript)
                if (session.meeting_mode and FORMAT_DEPLOYMENT and
                        CONFIG.get('meeting_cleanup_enabled', True)):
                    cleanup_started = time.monotonic()
                    try:
                        meeting_cleaned = meeting_cleanup.clean_session(
                            session.path,
                            lambda prompt, source: self._rewrite_text(
                                key, source, prompt, 'meeting cleanup'),
                            progress=lambda part, total: GLib.idle_add(
                                self._meeting_cleanup_ui, session, part, total))
                        session.set_meeting_clean_text(meeting_cleaned)
                    except Exception as error:
                        session.event('meeting_cleanup_error', message=str(error))
                        join_uncertain = True
                    finally:
                        session.event('meeting_cleanup_timing',
                                      seconds=round(time.monotonic() - cleanup_started, 3))
                plan = ({'message': normalize_transcript_for_display(transcript),
                         'cue': None, 'format_requested': False,
                         'grammar_requested': False, 'format_error': None,
                         'grammar_error': None, 'grammar_seconds': None}
                        if session.meeting_mode else
                        delivery_plan(transcript, session.allow_hold,
                                      session.format_requested, session.grammar_requested))
                if meeting_cleaned is not None:
                    plan['message'] = meeting_cleaned.strip()
                plan['join_uncertain'] = join_uncertain
                session.format_requested = plan['format_requested']
                session.grammar_requested = plan['grammar_requested']
                if session.format_requested and plan['message']:
                    format_started = time.monotonic()
                    try:
                        formatted = self._format_text(key, plan['message'])
                        session.set_formatted_text(formatted)
                        plan['message'] = formatted
                    except Exception as error:
                        plan['format_error'] = str(error)
                        session.event('format_error', message=str(error))
                    finally:
                        format_seconds = time.monotonic() - format_started
                elif session.grammar_requested and plan['message']:
                    grammar_started = time.monotonic()
                    try:
                        corrected = self._grammar_text(key, plan['message'])
                        session.set_grammar_text(corrected)
                        plan['message'] = corrected
                    except Exception as error:
                        plan['grammar_error'] = str(error)
                        session.event('grammar_error', message=str(error))
                    finally:
                        plan['grammar_seconds'] = time.monotonic() - grammar_started
        except Exception as error:
            if cancel.is_set():
                result = 'cancelled'
                session.event('cancelled')
            else:
                result = 'failed'
                error_message = str(error)
                session.event('error', message=error_message)
        finally:
            if meeting_pool is not None:
                meeting_pool.shutdown(wait=not cancel.is_set(),
                                      cancel_futures=cancel.is_set())
            if transcription_started is not None and transcription_seconds is None:
                transcription_seconds = time.monotonic() - transcription_started
            recording_seconds = (self.record_seconds if stop.is_set() else
                                 time.monotonic() - self.record_started)
            GLib.idle_add(self._delivery_ready, session, result, recording_seconds,
                          transcription_seconds, azure_seconds, plan, format_seconds,
                          error_message)

    def _delivery_ready(self, session, result, recording_seconds, transcription_seconds,
                        azure_seconds, plan, format_seconds, error_message):
        if self.session is not session:
            return False
        self.transcription_seconds = transcription_seconds
        if result == 'complete':
            self.delivery_started = time.monotonic()
        self._update_timing()
        # Let GTK paint the completed transcription time before a slow target insertion.
        GLib.timeout_add(40, self._finish_delivery, session, result, recording_seconds,
                         transcription_seconds, azure_seconds, plan, format_seconds,
                         error_message)
        return False

    def _finish_delivery(self, session, result, recording_seconds, transcription_seconds,
                         azure_seconds, plan, format_seconds, error_message):
        if self.session is not session:
            return False
        complete = lambda metrics: self._delivery_completed(
            session, result, recording_seconds, transcription_seconds,
            azure_seconds, format_seconds, plan, metrics)
        try:
            if result == 'complete':
                self._text_event(session, plan, complete)
                return False
            if error_message is not None:
                self.status.set_text(f'Error: {error_message}')
        except Exception as error:
            self.delivery_error = True
            self.status.set_text(f'Could not deliver transcript: {error}')
        complete({'delivery_method': None, 'atspi_seconds': None,
                  'ydotool_seconds': None, 'paste_seconds': None})
        return False

    def _delivery_completed(self, session, result, recording_seconds,
                            transcription_seconds, azure_seconds, format_seconds,
                            plan, metrics):
        if self.session is not session:
            return
        self.last_meeting = session.meeting_mode
        self.clipboard_snapshot = None
        if self.delivery_started is not None:
            self.delivery_seconds = time.monotonic() - self.delivery_started
        try:
            session.finish(result)
            if session.meeting_mode and result == 'complete':
                threading.Thread(target=self._prepare_gemini_export,
                                 args=(session.path,), daemon=True).start()
        except Exception as error:
            self.delivery_error = True
            self.status.set_text(f'Could not save session: {error}')
        self._restore_enter_after_one_shot(session, result, plan)
        processing_seconds = (time.monotonic() - self.processing_started
                              if self.processing_started is not None else None)
        self._finished(result, recording_seconds, processing_seconds)
        try:
            append_timing(session, recording_seconds, processing_seconds, result,
                          transcription_seconds=transcription_seconds,
                          azure_seconds=azure_seconds,
                          format_seconds=format_seconds,
                          format_error=bool(plan and plan['format_error']),
                          grammar_seconds=(plan['grammar_seconds'] if plan else None),
                          grammar_error=bool(plan and plan['grammar_error']),
                          delivery_seconds=self.delivery_seconds,
                          atspi_seconds=metrics['atspi_seconds'],
                          ydotool_seconds=metrics['ydotool_seconds'],
                          paste_seconds=metrics['paste_seconds'],
                          delivery_method=metrics['delivery_method'],
                          delivery_error=self.delivery_error)
        except OSError as error:
            print(f'Could not save dictation timing: {error}', file=sys.stderr)

    def _restore_after_show(self):
        if not self._restore_target() and self.window.has_toplevel_focus():
            self.status.set_text('Caret target unavailable · switch to Buffer')
        return False

    def _start_segment(self, key, session, index, start, end, audio, early):
        job = {'start': start, 'end': end, 'future': concurrent.futures.Future()}

        def run():
            try:
                path = session.segment_path(index, start, end).with_suffix('.wav')
                with wave.open(str(path), 'wb') as recording:
                    recording.setnchannels(1)
                    recording.setsampwidth(2)
                    recording.setframerate(24000)
                    recording.writeframes(audio)
                text, seconds = self._transcribe_audio_path(key, path, timeout=90)
                if not text and _speech_in_overlap(
                        audio, 0, len(audio) / PCM_BYTES_PER_SECOND):
                    raise RuntimeError('No words recognized in this part')
                session.save_segment_text(index, start, end, text)
                job['future'].set_result((text, seconds))
                if early:
                    GLib.idle_add(self._segment_saved_ui, session, index)
            except Exception as error:
                try:
                    session.event('segment_error', number=index + 1, message=str(error))
                except OSError:
                    pass
                if not job['future'].done():
                    job['future'].set_exception(error)

        threading.Thread(target=run, daemon=True).start()
        return job

    def _segment_saved_ui(self, session, index):
        if self.session is session and self.stop_event is not None and not self.stop_event.is_set():
            self.segment_successes.add(index)
            count = 0
            while count in self.segment_successes:
                count += 1
            if count:
                self.live.set_text(f'✓ {count} saved')
                self.live.get_style_context().add_class('ld-segment-saved')
        return False

    async def _capture(self, key, session, stop, segments):
        proc = await asyncio.create_subprocess_exec('parec', '--raw', '--format=s16le',
            '--rate=24000', '--channels=1', stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL)
        self.audio_loop = asyncio.get_running_loop()
        self.audio_proc = proc
        pcm = bytearray()
        next_trigger, _, _ = segment_window(0)
        try:
            while not stop.is_set():
                try:
                    chunk = await asyncio.wait_for(proc.stdout.read(4800), .5)
                except asyncio.TimeoutError:
                    continue
                if not chunk:
                    if stop.is_set():
                        break
                    raise RuntimeError('Microphone capture stopped')
                meter_bytes = chunk[:len(chunk) & ~1]
                rms = audioop.rms(meter_bytes, 2) if meter_bytes else 0
                level = min(1.0, max(0.0, (rms - 75) / 550))
                GLib.idle_add(self._set_wave_level, session, level, rms)
                session.audio.writeframesraw(chunk)
                pcm.extend(chunk)
                while len(pcm) >= next_trigger * PCM_BYTES_PER_SECOND:
                    index = len(segments)
                    _, start, end = segment_window(index)
                    audio = bytes(pcm[int(start * PCM_BYTES_PER_SECOND):
                                      int(end * PCM_BYTES_PER_SECOND)])
                    segments.append(self._start_segment(
                        key, session, index, start, end, audio, early=True))
                    next_trigger, _, _ = segment_window(len(segments))
        finally:
            self._terminate_microphone()
            try:
                await asyncio.wait_for(proc.wait(), 2)
            except asyncio.TimeoutError:
                proc.kill()
                await proc.wait()
            self.audio_proc = None
            self.audio_loop = None
        return bytes(pcm)

    async def _capture_meeting(self, key, session, stop, cancel, transcription_pool):
        """Save both sources and begin one transcription per finished speech turn."""
        self.audio_loop = asyncio.get_running_loop()
        processes = []
        started = time.monotonic()
        offsets = []
        jobs = []
        checkpoint_pool = concurrent.futures.ThreadPoolExecutor(max_workers=2)
        checkpoints = []
        folder = session.path / 'segments'
        folder.mkdir(mode=0o700, exist_ok=True)

        def transcribe_turn(number, start, end, label, path):
            text, elapsed = '[audio could not be transcribed]', 0.0
            for attempt in range(4):
                session.meeting_pacer.wait()
                try:
                    text, elapsed = self._transcribe_audio_path(key, path, timeout=180)
                    break
                except AzureRateLimitError as error:
                    if attempt < 3:
                        session.meeting_pacer.backoff(error.retry_after)
                        session.event('meeting_rate_limited', number=number,
                                      wait_seconds=error.retry_after)
                        continue
                    session.event('meeting_turn_error', number=number, source=label,
                                  start=start, end=end, message=str(error))
                except Exception as error:
                    if attempt == 0:
                        continue
                    session.event('meeting_turn_error', number=number, source=label,
                                  start=start, end=end, message=str(error))
                    break
            meeting.durable_text(path.with_suffix('.txt'), text + '\n')
            session.save_meeting_progress(number, start, label, text)
            session.event('meeting_turn_saved', number=number, source=label,
                          start=start, end=end, characters=len(text))
            GLib.idle_add(self._meeting_saved_ui, session)
            return start, label, text, elapsed

        async def queue_turn(label, turn):
            start, end, audio = turn
            session.meeting_turn_count += 1
            number = session.meeting_turn_count
            stem = f'turn-{number:05d}-{label.lower()}-{start:08.1f}'
            path = folder / (stem + '.wav')
            await asyncio.to_thread(meeting.durable_wav, path, audio)
            manifest = {'number': number, 'start': start, 'end': end,
                        'label': label, 'audio': path.name}
            await asyncio.to_thread(meeting.durable_text, path.with_suffix('.json'),
                                    json.dumps(manifest) + '\n')
            session.event('meeting_turn_submitted', **manifest)
            jobs.append(transcription_pool.submit(
                transcribe_turn, number, start, end, label, path))

        try:
            for device, attribute in ((session.microphone_source, 'audio_proc'),
                                      (session.speaker_monitor, 'speaker_proc')):
                command = ['parec', '--raw', '--format=s16le', '--rate=24000',
                           '--channels=1']
                if device is not None:
                    command.append('--device=' + device)
                proc = await asyncio.create_subprocess_exec(
                    *command, stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.DEVNULL)
                offsets.append(time.monotonic() - started)
                setattr(self, attribute, proc)
                processes.append(proc)
            session.meeting_offsets = offsets

            async def guard_routes():
                desired = {self.audio_proc.pid: session.microphone_source,
                           self.speaker_proc.pid: session.speaker_monitor}
                warned = False
                while not stop.is_set():
                    try:
                        routes = await asyncio.to_thread(meeting.capture_routes, desired)
                        for pid, source in desired.items():
                            route = routes.get(pid)
                            if route is None:
                                raise RuntimeError(f'Capture stream {pid} is unavailable')
                            if route[1] == source:
                                continue
                            await asyncio.to_thread(meeting.move_capture, route[0], source)
                            session.event('meeting_source_restored', pid=pid,
                                          from_source=route[1], to_source=source)
                        warned = False
                    except Exception as error:
                        if not warned:
                            session.event('meeting_source_check_error', message=str(error))
                            GLib.idle_add(self._meeting_source_warning, session)
                            warned = True
                    await asyncio.sleep(3)

            guard = asyncio.create_task(guard_routes())

            async def read_source(proc, audio, label, threshold, offset):
                collector = meeting.SpeechCollector(
                    threshold, offset,
                    min_seconds=meeting.MEETING_MIN_CHUNK_SECONDS,
                    max_seconds=meeting.MEETING_MAX_CHUNK_SECONDS,
                    idle_flush_seconds=meeting.MEETING_IDLE_FLUSH_SECONDS)
                checkpoint_pcm = bytearray()
                checkpoint_number = 0
                checkpoint_size = meeting.CHECKPOINT_SECONDS * meeting.BYTES_PER_SECOND

                def save_checkpoint(data):
                    nonlocal checkpoint_number
                    checkpoint_number += 1
                    path = folder / f'checkpoint-{label.lower()}-{checkpoint_number:05d}.wav'
                    checkpoints.append(checkpoint_pool.submit(meeting.durable_wav, path, data))
                    for future in checkpoints:
                        if future.done():
                            future.result()

                try:
                    while not stop.is_set():
                        try:
                            chunk = await asyncio.wait_for(proc.stdout.read(4800), .5)
                        except asyncio.TimeoutError:
                            continue
                        if not chunk:
                            if stop.is_set():
                                break
                            raise RuntimeError(label + ' capture stopped')
                        audio.writeframesraw(chunk)
                        checkpoint_pcm.extend(chunk)
                        while len(checkpoint_pcm) >= checkpoint_size:
                            data = bytes(checkpoint_pcm[:checkpoint_size])
                            del checkpoint_pcm[:checkpoint_size]
                            save_checkpoint(data)
                        for turn in collector.feed(chunk):
                            await queue_turn(label, turn)
                        if label == 'You':
                            rms = audioop.rms(chunk[:len(chunk) & ~1], 2)
                            level = min(1.0, max(0.0, (rms - 75) / 550))
                            GLib.idle_add(self._set_wave_level, session, level, rms)
                    if not cancel.is_set():
                        for turn in collector.finish():
                            await queue_turn(label, turn)
                finally:
                    if checkpoint_pcm:
                        save_checkpoint(bytes(checkpoint_pcm))

            try:
                await asyncio.gather(
                    read_source(self.audio_proc, session.audio, 'You', 65, offsets[0]),
                    read_source(self.speaker_proc, session.speaker_audio, 'Others', 45,
                                offsets[1]))
            finally:
                guard.cancel()
                try:
                    await guard
                except asyncio.CancelledError:
                    pass
            for future in checkpoints:
                future.result()
            return jobs
        finally:
            self._terminate_microphone()
            for proc in processes:
                try:
                    await asyncio.wait_for(proc.wait(), 2)
                except asyncio.TimeoutError:
                    proc.kill()
                    await proc.wait()
            self.audio_proc = self.speaker_proc = self.audio_loop = None
            checkpoint_pool.shutdown(wait=True)

    def _meeting_saved_ui(self, session):
        if self.session is session and self.stop_event is not None and not self.stop_event.is_set():
            self.live.set_text('✓ Transcript saved')
            self.live.get_style_context().add_class('ld-segment-saved')
        return False

    def _meeting_cleanup_ui(self, session, part, total):
        if self.session is session:
            self.live.set_text(f'✓ {part} / {total}')
            self.live.get_style_context().add_class('ld-segment-saved')
        return False

    def _meeting_source_warning(self, session):
        if self.session is session and self.stop_event is not None and not self.stop_event.is_set():
            self.status.set_text('Check microphone source · audio still saving')
        return False

    def _transcribe_meeting(self, session, jobs):
        if not jobs:
            raise RuntimeError('No speech found in either meeting audio source')
        results = [future.result() for future in jobs]
        session.meeting_incomplete = any(
            text == '[audio could not be transcribed]' for
            _start, _label, text, _elapsed in results)
        transcript = meeting.render_transcript(
            [(start, label, text) for start, label, text, _elapsed in results])
        if not transcript:
            raise RuntimeError('No words recognized in the meeting audio')
        return transcript, sum(elapsed for _start, _label, _text, elapsed in results)

    def _transcribe_file(self, key, session):
        audio_path = session.path / 'audio.wav'
        return self._transcribe_audio_path(key, audio_path)

    def _transcribe_audio_path(self, key, audio_path, timeout=300):
        with wave.open(str(audio_path), 'rb') as recorded:
            if recorded.getnframes() == 0:
                raise RuntimeError('No audio captured')
        with tempfile.TemporaryDirectory(prefix='live-dictation-upload-') as temporary:
            upload = audio_path
            # The file API accepts at most 25 MB. Keep the original WAV in
            # history and compress only the copy sent for a long recording.
            if audio_path.stat().st_size > 24_000_000:
                upload = pathlib.Path(temporary) / 'audio.mp3'
                try:
                    subprocess.run(['ffmpeg', '-hide_banner', '-loglevel', 'error', '-y',
                                    '-i', str(audio_path), '-ac', '1', '-b:a', '48k',
                                    str(upload)], check=True, timeout=120,
                                   stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
                except (OSError, subprocess.SubprocessError) as error:
                    raise RuntimeError(f'Could not prepare long audio for upload: {error}') from error
            if upload.stat().st_size > 24_000_000:
                raise RuntimeError('Recording exceeds the 25 MB transcription limit; audio saved in History')
            boundary = '----live-dictation-' + uuid.uuid4().hex
            name = upload.name
            mime = 'audio/mpeg' if upload.suffix == '.mp3' else 'audio/wav'
            body = (f'--{boundary}\r\nContent-Disposition: form-data; name="model"\r\n\r\n'
                    f'{DEPLOYMENT}\r\n--{boundary}\r\n'
                    f'Content-Disposition: form-data; name="file"; filename="{name}"\r\n'
                    f'Content-Type: {mime}\r\n\r\n').encode() + upload.read_bytes() + f'\r\n--{boundary}--\r\n'.encode()
            version = urllib.parse.urlencode({'api-version': API_VERSION})
            url = (f'{AZURE_ENDPOINT}/openai/deployments/{urllib.parse.quote(DEPLOYMENT, safe="")}'
                   f'/audio/transcriptions?{version}')
            request = urllib.request.Request(url, data=body, method='POST', headers={
                'api-key': key, 'Content-Type': f'multipart/form-data; boundary={boundary}'})
            azure_started = time.monotonic()
            try:
                with urllib.request.urlopen(request, timeout=timeout) as response:
                    payload = json.load(response)
            except urllib.error.HTTPError as error:
                try:
                    detail = json.loads(error.read(2048)).get('error', {}).get('message', '')
                except (ValueError, AttributeError):
                    detail = ''
                if error.code == 429:
                    indicated = error.headers.get('Retry-After') if error.headers else None
                    match = re.search(r'retry after\s+(\d+)\s+seconds?', detail, re.I)
                    seconds = float(indicated) if indicated and indicated.isdigit() else (
                        float(match.group(1)) if match else 10.0)
                    raise AzureRateLimitError(
                        f'Azure transcription rate limited: {detail or error.reason}',
                        min(max(seconds, 1.0), 120.0)) from error
                raise RuntimeError(f'Azure transcription failed ({error.code}): {detail or error.reason}') from error
            except urllib.error.URLError as error:
                raise RuntimeError(f'Azure transcription connection failed: {error.reason}') from error
            transcript = payload.get('text')
            if not isinstance(transcript, str):
                raise RuntimeError('Azure transcription returned no text field')
            return transcript.strip(), time.monotonic() - azure_started

    @staticmethod
    def _format_text(key, text):
        content = Dictation._rewrite_text(key, text, FORMAT_PROMPT, 'formatting')
        return re.sub(r'[ \t]*—+[ \t]*', ' ', content).strip()

    @staticmethod
    def _grammar_text(key, text):
        return Dictation._rewrite_text(key, text, GRAMMAR_PROMPT, 'grammar correction')

    @staticmethod
    def _rewrite_text(key, text, prompt, operation):
        if not FORMAT_DEPLOYMENT:
            raise RuntimeError('Set format_deployment in the user config')
        version = urllib.parse.urlencode({'api-version': FORMAT_API_VERSION})
        url = (f'{AZURE_ENDPOINT}/openai/deployments/'
               f'{urllib.parse.quote(FORMAT_DEPLOYMENT, safe="")}/chat/completions?{version}')
        body = json.dumps({'messages': [
            {'role': 'system', 'content': prompt},
            {'role': 'user', 'content': text},
        ], 'temperature': 0.2}, ensure_ascii=False).encode('utf-8')
        request = urllib.request.Request(url, data=body, method='POST', headers={
            'api-key': key, 'Content-Type': 'application/json'})
        try:
            with urllib.request.urlopen(request, timeout=180) as response:
                payload = json.load(response)
        except urllib.error.HTTPError as error:
            try:
                detail = json.loads(error.read(2048)).get('error', {}).get('message', '')
            except (ValueError, AttributeError):
                detail = ''
            if error.code == 429:
                indicated = error.headers.get('Retry-After') if error.headers else None
                match = re.search(r'retry after\s+(\d+)\s+seconds?', detail, re.I)
                seconds = float(indicated) if indicated and indicated.isdigit() else (
                    float(match.group(1)) if match else 10.0)
                raise AzureRateLimitError(
                    f'Azure {operation} rate limited: {detail or error.reason}',
                    min(max(seconds, 1.0), 120.0)) from error
            raise RuntimeError(
                f'Azure {operation} failed ({error.code}): {detail or error.reason}') from error
        except urllib.error.URLError as error:
            raise RuntimeError(f'Azure {operation} connection failed: {error.reason}') from error
        choices = payload.get('choices')
        if not isinstance(choices, list) or not choices:
            raise RuntimeError(f'Azure {operation} returned no choice')
        choice = choices[0]
        if choice.get('finish_reason') != 'stop':
            raise RuntimeError(f'Azure {operation} did not finish cleanly')
        content = choice.get('message', {}).get('content')
        if not isinstance(content, str) or not content.strip():
            raise RuntimeError(f'Azure {operation} returned no text')
        return content.strip()

    def _text_event(self, session, plan, done):
        metrics = {'delivery_method': None, 'atspi_seconds': None,
                   'ydotool_seconds': None, 'paste_seconds': None}
        if self.session is not session:
            return
        message = plan['message']
        cue = plan['cue']
        if cue == 'hold' and not message:
            done(metrics)
            return
        if not message:
            self.live.set_text('')
            self.status.set_text('No text to insert · audio saved in History')
            self.delivery_error = True
            done(metrics)
            return
        self.live.set_text(message[-300:])
        if plan['format_error']:
            self.delivery_error = True
            self.status.set_text('Formatting failed · using original text')
        if plan['grammar_error']:
            self.delivery_error = True
            self.status.set_text('Grammar failed · using original text')
        if plan.get('join_uncertain'):
            self.delivery_error = True
            self.status.set_text('Please review this dictation')
        send_after = should_press_enter(session.enter_mode, cue,
                                        plan['format_requested'], plan.get('join_uncertain'))
        if getattr(session, 'meeting_mode', False) or self.mode == 'buffer':
            buffer = self.text.get_buffer()
            buffer.insert(buffer.get_end_iter(), message)
            metrics['delivery_method'] = 'buffer'
        else:
            if not self._target_focused():
                self.delivery_error = True
                buffer = self.text.get_buffer()
                buffer.insert(buffer.get_end_iter(), message)
                metrics['delivery_method'] = 'buffer'
                self.buffer_button.set_active(True)
                self.status.set_text('Caret focus changed · transcript kept in Buffer')
                done(metrics)
                return
            if self.caret_insertion == 'paste':
                self._paste_target(
                    session, message,
                    lambda sent, seconds, attempted: self._paste_completed(
                        session, message, send_after, metrics, done,
                        sent, seconds, attempted))
                return
            typed, method, atspi_seconds, ydotool_seconds = self._type_target(message)
            metrics['atspi_seconds'] = atspi_seconds
            metrics['ydotool_seconds'] = ydotool_seconds
            if not typed:
                self.delivery_error = True
                buffer = self.text.get_buffer()
                buffer.insert(buffer.get_end_iter(), message)
                metrics['delivery_method'] = 'buffer'
                self.buffer_button.set_active(True)
                self.status.set_text('Could not type at caret · transcript kept in Buffer')
            else:
                metrics['delivery_method'] = method
            if typed and send_after and not self._press_enter():
                self.delivery_error = True
                self.status.set_text('Text inserted · Enter could not be pressed')
        done(metrics)

    def _paste_completed(self, session, message, send_after, metrics, done,
                         sent, seconds, attempted):
        if self.session is not session:
            return
        metrics['paste_seconds'] = seconds
        try:
            if sent is True:
                metrics['delivery_method'] = ('paste-chunked' if
                                              len(message) > PASTE_SPLIT_TRIGGER_CHARS else 'paste')
                if send_after and not self._press_enter():
                    self.delivery_error = True
                    self.status.set_text('Text pasted · Enter could not be pressed')
            elif sent is None:
                self.delivery_error = True
                metrics['delivery_method'] = 'paste-uncertain'
                self.status.set_text('Paste result uncertain · transcript saved in History')
            elif not attempted:
                self.delivery_error = True
                buffer = self.text.get_buffer()
                buffer.insert(buffer.get_end_iter(), message)
                metrics['delivery_method'] = 'buffer'
                self.buffer_button.set_active(True)
                self.status.set_text('Clipboard was not ready · transcript kept in Buffer')
            else:
                self.delivery_error = True
                buffer = self.text.get_buffer()
                buffer.insert(buffer.get_end_iter(), message)
                metrics['delivery_method'] = 'buffer'
                self.buffer_button.set_active(True)
                self.status.set_text('Paste shortcut failed · transcript kept in Buffer')
        except Exception as error:
            self.delivery_error = True
            self.status.set_text(f'Could not finish paste: {error}')
        finally:
            done(metrics)

    def _finished(self, result, recording_seconds, processing_seconds):
        self._dismiss_mic_warning()
        self._resume_music()
        if self.timing_timer is not None:
            GLib.source_remove(self.timing_timer)
            self.timing_timer = None
        self.record_seconds = recording_seconds
        self.record_started = None
        self.processing_seconds = processing_seconds
        self._update_timing()
        self.stop_event = None
        self.cancel_event = None
        self.session = None
        self.worker = None
        self.recording_dot.get_style_context().remove_class('ld-dot-active')
        self._set_wave_processing(False)
        self._set_wave_active(False)
        self.toggle_button.set_label('Start · F4')
        self.toggle_button.set_sensitive(True)
        self.meeting_button.set_sensitive(True)
        self.history_button.set_sensitive(True)
        self._set_cancel_visible(False)
        if result == 'complete':
            if not self.delivery_error:
                self.status.set_text('Meeting saved · copy from Buffer or History' if
                                     self.last_meeting else 'Saved · F4 to start again')
            if self.mode == 'cursor' and not self.delivery_error and not self.last_meeting:
                self.close_timer = GLib.timeout_add(3000, self._hide_completed)
        elif result == 'cancelled':
            self.status.set_text('Meeting · F4 to start' if self.meeting_button.get_active()
                                 else 'Ready · F4 to start')
        self._schedule_audio_cleanup()
        return False

    def _schedule_audio_cleanup(self):
        if self.audio_cleanup_running or self.audio_cleanup_timer is not None:
            return
        now = time.monotonic()
        if (self.audio_cleanup_last is not None and
                now - self.audio_cleanup_last < AUDIO_CLEANUP_INTERVAL_SECONDS):
            return
        self.audio_cleanup_timer = GLib.timeout_add_seconds(5, self._start_audio_cleanup)

    def _start_audio_cleanup(self):
        if self.stop_event is not None:
            return True  # Wait until the next dictation has finished too.
        self.audio_cleanup_timer = None
        self.audio_cleanup_running = True
        try:
            threading.Thread(target=self._clean_audio_history, daemon=True).start()
        except RuntimeError as error:
            self.audio_cleanup_running = False
            print(f'Could not start audio cleanup: {error}', file=sys.stderr)
        return False

    def _clean_audio_history(self):
        active = self.session.path if self.session is not None else None
        try:
            result = prune_old_audio(HISTORY, protected_session=active)
        except Exception as error:
            print(f'Audio cleanup failed: {error}', file=sys.stderr)
            result = (0, 0, 1)
        GLib.idle_add(self._audio_cleanup_finished, *result)

    def _audio_cleanup_finished(self, removed, bytes_removed, errors):
        self.audio_cleanup_last = time.monotonic()
        self.audio_cleanup_running = False
        if removed or errors:
            print(f'Audio cleanup: removed {removed} files ({bytes_removed} bytes); '
                  f'{errors} errors', file=sys.stderr)
        return False

    @staticmethod
    def _prepare_gemini_export(session_path):
        try:
            meeting_gemini.prepare(session_path)
            try:
                key = gemini_api.api_key()
            except RuntimeError:
                return  # Manual upload remains available without an API key.
            meeting_gemini.prepare(
                session_path, part_seconds=meeting_gemini.API_PART_SECONDS,
                overlap_seconds=meeting_gemini.API_OVERLAP_SECONDS,
                export_name='gemini/api')
            gemini_api.transcribe_parts(session_path, key)
            meeting_gemini.merge(session_path, export_name='gemini/api')
        except Exception as error:
            print(f'Could not prepare Gemini meeting files: {error}', file=sys.stderr)


if __name__ == '__main__':
    app = Dictation()
    Gtk.main()

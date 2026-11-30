"""Source-separated meeting audio turns and transcript rendering."""
import audioop
import datetime as dt
import json
import os
import pathlib
import subprocess
import sys
import threading
import time
import wave


RATE = 24000
BYTES_PER_SECOND = RATE * 2
FRAME_BYTES = BYTES_PER_SECOND // 10
CHECKPOINT_SECONDS = 10
MEETING_MIN_CHUNK_SECONDS = 60
MEETING_MAX_CHUNK_SECONDS = 90
MEETING_IDLE_FLUSH_SECONDS = 15


def speaker_monitor():
    """Find the monitor of the sink currently used for playback."""
    sink = subprocess.check_output(['pactl', 'get-default-sink'], text=True,
                                   timeout=3).strip()
    if not sink:
        raise RuntimeError('No default speaker output found')
    monitor = sink + '.monitor'
    sources = subprocess.check_output(['pactl', 'list', 'short', 'sources'],
                                      text=True, timeout=3)
    if monitor not in (line.split('\t')[1] for line in sources.splitlines()
                       if len(line.split('\t')) > 1):
        raise RuntimeError('The current speaker output has no monitor source')
    return monitor


def microphone_source(configured=None):
    """Pin a physical/virtual microphone, never the speaker monitor."""
    source = (configured or subprocess.check_output(
        ['pactl', 'get-default-source'], text=True, timeout=3)).strip()
    sources = subprocess.check_output(['pactl', 'list', 'short', 'sources'],
                                      text=True, timeout=3)
    names = {line.split('\t')[1] for line in sources.splitlines()
             if len(line.split('\t')) > 1}
    if source not in names or source.endswith('.monitor'):
        raise RuntimeError('Select a microphone source rather than a speaker monitor')
    return source


def capture_routes(pids):
    """Return source-output index and actual source name for our recorder PIDs."""
    sources = json.loads(subprocess.check_output(
        ['pactl', '--format=json', 'list', 'sources'], text=True, timeout=3))
    names = {item['index']: item['name'] for item in sources}
    outputs = json.loads(subprocess.check_output(
        ['pactl', '--format=json', 'list', 'source-outputs'], text=True, timeout=3))
    wanted = {str(pid) for pid in pids}
    return {int(item['properties']['application.process.id']):
            (item['index'], names.get(item['source']))
            for item in outputs
            if item.get('properties', {}).get('application.process.id') in wanted}


def move_capture(index, source):
    subprocess.run(['pactl', 'move-source-output', str(index), source],
                   check=True, timeout=3, stdout=subprocess.DEVNULL,
                   stderr=subprocess.PIPE)


class RequestPacer:
    """Share spacing and server-requested backoff across meeting STT workers."""
    def __init__(self, spacing=2.0):
        self.spacing = spacing
        self.lock = threading.Lock()
        self.next_start = 0.0

    def wait(self):
        while True:
            with self.lock:
                now = time.monotonic()
                delay = self.next_start - now
                if delay <= 0:
                    self.next_start = now + self.spacing
                    return
            time.sleep(min(delay, 1.0))

    def backoff(self, seconds):
        with self.lock:
            self.next_start = max(self.next_start, time.monotonic() + seconds)


def speech_turns(pcm, threshold, offset=0.0):
    """Return padded speech intervals, bounded for the transcription file API."""
    levels = [audioop.rms(pcm[pos:pos + FRAME_BYTES], 2)
              for pos in range(0, len(pcm) - FRAME_BYTES + 1, FRAME_BYTES)]
    turns = []
    start = last_voice = None
    for frame, level in enumerate(levels):
        if level >= threshold:
            if start is None:
                start = max(0, frame - 3)
            last_voice = frame
        if start is not None and (frame - start >= 280 or
                                  (last_voice is not None and frame - last_voice >= 7)):
            if last_voice - start >= 2:
                end = min(len(levels), last_voice + 4)
                turns.append((offset + start / 10, offset + end / 10,
                              pcm[start * FRAME_BYTES:end * FRAME_BYTES]))
            start = last_voice = None
    if start is not None and last_voice is not None and last_voice - start >= 2:
        end = len(levels)
        turns.append((offset + start / 10, offset + end / 10,
                      pcm[start * FRAME_BYTES:end * FRAME_BYTES]))
    return turns


def write_wav(path, pcm):
    path = pathlib.Path(path)
    with wave.open(str(path), 'wb') as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(RATE)
        audio.writeframes(pcm)


def durable_wav(path, pcm):
    """Publish only complete WAV files and sync their contents to disk."""
    path = pathlib.Path(path)
    temporary = path.with_suffix(path.suffix + '.tmp')
    write_wav(temporary, pcm)
    os.chmod(temporary, 0o600)
    with temporary.open('rb') as source:
        os.fsync(source.fileno())
    temporary.replace(path)
    directory = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def durable_text(path, contents):
    path = pathlib.Path(path)
    temporary = path.with_suffix(path.suffix + '.tmp')
    with temporary.open('w', encoding='utf-8') as output:
        os.chmod(temporary, 0o600)
        output.write(contents)
        output.flush()
        os.fsync(output.fileno())
    temporary.replace(path)
    directory = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


class SpeechCollector:
    """Save non-overlapping speech sections, optionally waiting for larger chunks."""
    def __init__(self, threshold, offset=0.0, min_seconds=0,
                 max_seconds=28, idle_flush_seconds=None):
        self.threshold = threshold
        self.offset = offset
        self.min_frames = round(min_seconds * 10)
        self.max_frames = round(max_seconds * 10)
        self.idle_flush_frames = (None if idle_flush_seconds is None else
                                  round(idle_flush_seconds * 10))
        self.pending = bytearray()
        self.remainder = bytearray()
        self.base_frame = 0
        self.next_frame = 0
        self.start = None
        self.last_voice = None

    def feed(self, chunk):
        self.remainder.extend(chunk)
        turns = []
        while len(self.remainder) >= FRAME_BYTES:
            frame = bytes(self.remainder[:FRAME_BYTES])
            del self.remainder[:FRAME_BYTES]
            index = self.next_frame
            self.next_frame += 1
            self.pending.extend(frame)
            if audioop.rms(frame, 2) >= self.threshold:
                if self.start is None:
                    self.start = max(self.base_frame, index - 3)
                self.last_voice = index
            if self.start is not None and (
                    index - self.start >= self.max_frames or
                    (index - self.last_voice >= 7 and
                     index - self.start >= self.min_frames) or
                    (self.idle_flush_frames is not None and
                     index - self.last_voice >= self.idle_flush_frames)):
                end = (min(self.next_frame, self.last_voice + 4)
                       if index - self.last_voice >= 7 else self.next_frame)
                if self.last_voice - self.start >= 2:
                    audio = bytes(self.pending[(self.start - self.base_frame) * FRAME_BYTES:
                                               (end - self.base_frame) * FRAME_BYTES])
                    turns.append((self.offset + self.start / 10,
                                  self.offset + end / 10, audio))
                self._trim(end)
                self.start = self.last_voice = None
            elif self.start is None and self.next_frame - self.base_frame > 3:
                self._trim(self.next_frame - 3)
        return turns

    def finish(self):
        """Return the unfinished final turn after the recorder stops."""
        if self.start is None or self.last_voice - self.start < 2:
            return []
        audio = bytes(self.pending[(self.start - self.base_frame) * FRAME_BYTES:]) + bytes(
            self.remainder)
        return [(self.offset + self.start / 10,
                 self.offset + self.start / 10 + len(audio) / BYTES_PER_SECOND, audio)]

    def _trim(self, end_frame):
        del self.pending[:(end_frame - self.base_frame) * FRAME_BYTES]
        self.base_frame = end_frame


def recover_interrupted_meetings(sessions):
    """Expose saved partial text in History without making any API requests."""
    recovered = 0
    for path in sessions:
        try:
            metadata_path = path / 'metadata.json'
            metadata = json.loads(metadata_path.read_text(encoding='utf-8'))
            if not isinstance(metadata, dict):
                continue
            if metadata.get('meeting_mode') is not True or metadata.get('status') != 'recording':
                continue
            restored = []
            for label, name in (('you', 'audio.recovered.wav'),
                                ('others', 'speaker.recovered.wav')):
                try:
                    if restore_checkpoint_audio(path, label, path / name):
                        restored.append(name)
                except (OSError, ValueError, wave.Error) as error:
                    print(f'Could not rebuild {name} in {path.name}: {error}', file=sys.stderr)
            parts = []
            for manifest in (path / 'segments').glob('turn-*.json'):
                try:
                    turn = json.loads(manifest.read_text(encoding='utf-8'))
                    text_path = manifest.with_suffix('.txt')
                    if text_path.is_file():
                        text = text_path.read_text(encoding='utf-8').strip()
                    else:
                        text = '[audio saved; transcription incomplete]'
                    parts.append((float(turn['start']), turn['label'], text))
                except (OSError, ValueError, KeyError, TypeError) as error:
                    print(f'Could not read meeting turn {manifest.name}: {error}', file=sys.stderr)
            partial = render_transcript(parts)
            note = '[Meeting interrupted; saved audio may contain additional speech]'
            transcript_path = path / 'transcript.txt'
            if not transcript_path.is_file() or transcript_path.stat().st_size <= 1:
                durable_text(transcript_path, (partial + '\n' if partial else '') + note + '\n')
            metadata['status'] = 'interrupted'
            metadata['recovered_audio'] = restored
            metadata['recovered_at'] = dt.datetime.now().astimezone().isoformat()
            durable_text(metadata_path, json.dumps(metadata, indent=2) + '\n')
            recovered += 1
        except (OSError, ValueError, KeyError, TypeError) as error:
            print(f'Could not recover meeting {path.name}: {error}', file=sys.stderr)
    return recovered


def restore_checkpoint_audio(session_path, label, target):
    """Rebuild a playable track from complete local checkpoints, without Azure."""
    session_path = pathlib.Path(session_path)
    checkpoints = sorted((session_path / 'segments').glob(f'checkpoint-{label}-*.wav'))
    checkpoints = [path for path in checkpoints if path.is_file() and not path.is_symlink()]
    if not checkpoints:
        return False
    temporary = target.with_suffix(target.suffix + '.tmp')
    with wave.open(str(temporary), 'wb') as output:
        output.setnchannels(1)
        output.setsampwidth(2)
        output.setframerate(RATE)
        for checkpoint in checkpoints:
            with wave.open(str(checkpoint), 'rb') as source:
                if (source.getnchannels(), source.getsampwidth(), source.getframerate()) != (1, 2, RATE):
                    raise ValueError(f'Unexpected audio format in {checkpoint.name}')
                while True:
                    frames = source.readframes(RATE * 10)
                    if not frames:
                        break
                    output.writeframesraw(frames)
    os.chmod(temporary, 0o600)
    with temporary.open('rb') as source:
        os.fsync(source.fileno())
    temporary.replace(target)
    directory = os.open(target.parent, os.O_RDONLY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)
    return True


def remove_checkpoints(session_path):
    """Drop duplicate audio only after the original WAVs were closed cleanly."""
    folder = pathlib.Path(session_path) / 'segments'
    for checkpoint in folder.glob('checkpoint-*.wav'):
        try:
            if checkpoint.is_file() and not checkpoint.is_symlink():
                checkpoint.unlink()
        except OSError as error:
            print(f'Could not remove checkpoint {checkpoint.name}: {error}', file=sys.stderr)


def digital_duplicate_ranges(microphone_path, speaker_path):
    """Find long, exactly identical source intervals despite capture-start offset."""
    with wave.open(str(microphone_path), 'rb') as mic, wave.open(str(speaker_path), 'rb') as speaker:
        if (mic.getframerate(), speaker.getframerate(), mic.getsampwidth(),
                speaker.getsampwidth()) != (RATE, RATE, 2, 2):
            return []
        frames = min(mic.getnframes(), speaker.getnframes())
        lag = None
        for fraction in (.1, .25, .5, .75, .9):
            position = int(frames * fraction)
            if position + RATE * 2 >= frames:
                continue
            speaker.setpos(position)
            reference = speaker.readframes(RATE // 5)
            if audioop.rms(reference, 2) < 100:
                continue
            left = max(0, position - RATE)
            mic.setpos(left)
            window = mic.readframes(RATE * 2 + RATE // 5)
            found = window.find(reference)
            if found < 0 or found % 2:
                continue
            candidate = left + found // 2 - position
            if position + candidate < 0 or position + candidate + RATE * 2 > mic.getnframes():
                continue
            mic.setpos(position + candidate)
            speaker.setpos(position)
            if mic.readframes(RATE * 2) == speaker.readframes(RATE * 2):
                lag = candidate
                break
        if lag is None:
            return []

        speaker_start = max(0, -lag)
        microphone_start = max(0, lag)
        count = min(speaker.getnframes() - speaker_start,
                    mic.getnframes() - microphone_start)
        mic.setpos(microphone_start)
        speaker.setpos(speaker_start)
        ranges = []
        run_start = None
        elapsed = 0
        while elapsed < count:
            block = min(RATE, count - elapsed)
            same = mic.readframes(block) == speaker.readframes(block)
            if same and run_start is None:
                run_start = elapsed
            elif not same and run_start is not None:
                if elapsed - run_start >= RATE * 3:
                    ranges.append(((speaker_start + run_start) / RATE,
                                   (speaker_start + elapsed) / RATE))
                run_start = None
            elapsed += block
        if run_start is not None and elapsed - run_start >= RATE * 3:
            ranges.append(((speaker_start + run_start) / RATE,
                           (speaker_start + elapsed) / RATE))
        return ranges


def render_transcript(turns):
    lines = []
    for start, label, text in sorted(turns, key=lambda item: (item[0], item[1])):
        if text.strip():
            minutes, seconds = divmod(int(start), 60)
            lines.append(f'[{minutes:02d}:{seconds:02d}] {label}: {text.strip()}')
    return '\n'.join(lines)

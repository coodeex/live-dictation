"""Source-separated meeting audio turns and transcript rendering."""
import audioop
import datetime as dt
import json
import os
import pathlib
import subprocess
import sys
import wave


RATE = 24000
BYTES_PER_SECOND = RATE * 2
FRAME_BYTES = BYTES_PER_SECOND // 10
CHECKPOINT_SECONDS = 10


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
    """Detect the same short speech turns incrementally without resending audio."""
    def __init__(self, threshold, offset=0.0):
        self.threshold = threshold
        self.offset = offset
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
                    index - self.start >= 280 or
                    index - self.last_voice >= 7):
                end = (self.next_frame if index - self.start >= 280 else
                       min(self.next_frame, self.last_voice + 4))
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


def render_transcript(turns):
    lines = []
    for start, label, text in sorted(turns, key=lambda item: (item[0], item[1])):
        if text.strip():
            minutes, seconds = divmod(int(start), 60)
            lines.append(f'[{minutes:02d}:{seconds:02d}] {label}: {text.strip()}')
    return '\n'.join(lines)

"""Source-separated meeting audio turns and transcript rendering."""
import audioop
import pathlib
import subprocess
import wave


RATE = 24000
BYTES_PER_SECOND = RATE * 2
FRAME_BYTES = BYTES_PER_SECOND // 10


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


def render_transcript(turns):
    lines = []
    for start, label, text in sorted(turns, key=lambda item: (item[0], item[1])):
        if text.strip():
            minutes, seconds = divmod(int(start), 60)
            lines.append(f'[{minutes:02d}:{seconds:02d}] {label}: {text.strip()}')
    return '\n'.join(lines)

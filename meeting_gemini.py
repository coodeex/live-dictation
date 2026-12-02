"""Private, resumable Gemini exports and timestamped meeting assembly."""
import json
import os
import pathlib
import re
import subprocess
import wave

import meeting


PART_SECONDS = 20 * 60
OVERLAP_SECONDS = 30
MAX_PART_SECONDS = 40 * 60
API_PART_SECONDS = 5 * 60
API_OVERLAP_SECONDS = 15


def clock(seconds):
    seconds = int(round(seconds))
    hours, rest = divmod(seconds, 3600)
    minutes, seconds = divmod(rest, 60)
    return f'{hours:02d}:{minutes:02d}:{seconds:02d}'


def seconds_from_clock(value):
    pieces = [int(piece) for piece in value.split(':')]
    if len(pieces) == 2:
        return pieces[0] * 60 + pieces[1]
    return pieces[0] * 3600 + pieces[1] * 60 + pieces[2]


def part_plan(duration, part_seconds=PART_SECONDS, overlap_seconds=OVERLAP_SECONDS):
    if not 0 < part_seconds <= MAX_PART_SECONDS or not 0 <= overlap_seconds < part_seconds / 2:
        raise ValueError('Choose a part of at most 40 minutes with a shorter overlap')
    result = []
    start = 0.0
    while start < duration:
        end = min(start + part_seconds, duration)
        result.append({'number': len(result) + 1, 'start_seconds': start,
                       'end_seconds': end, 'duration_seconds': end - start})
        if end >= duration:
            break
        start = end - overlap_seconds
    for index, part in enumerate(result):
        part['keep_start_seconds'] = (part['start_seconds'] + overlap_seconds / 2
                                      if index else 0.0)
        part['keep_end_seconds'] = (part['end_seconds'] - overlap_seconds / 2
                                    if index < len(result) - 1 else duration)
    return result


def part_prompt(part):
    return (
        'Transcribe the ENTIRE attached meeting audio, from beginning to end. '
        'This recording contains Finnish and English. Preserve every utterance in its '
        'spoken language; do not translate, summarize, or skip brief replies. '
        'Separate the distinct voices as Speaker 1, Speaker 2, and so on, keeping '
        'each voice ID consistent WITHIN THIS FILE. Do not infer a person\'s name '
        'from the conversation. The LEFT channel is the laptop microphone and the '
        'RIGHT channel is computer output. Laptop speakers can echo into the '
        'microphone; count each spoken phrase only once. Add an approximate timestamp '
        'at the beginning of every speaker turn, relative to THIS FILE starting at '
        '00:00. Use the format [MM:SS] Speaker 1: spoken words. If audio is unclear, '
        'write [unclear] at that spot; do not invent words. Transcribe the overlap at '
        'the beginning and end too, since adjoining files share 30 seconds. Output '
        'only the transcript, with no introduction or summary.\n\n'
        f'This is part {part["number"]} of the meeting. Its global start is '
        f'{clock(part["start_seconds"])}; keep timestamps local to this file.\n'
    )


def _audio_duration(path):
    with wave.open(str(path), 'rb') as audio:
        if (audio.getnchannels(), audio.getsampwidth(), audio.getframerate()) != (1, 2, meeting.RATE):
            raise ValueError(f'Unexpected meeting audio format: {path.name}')
        return audio.getnframes() / audio.getframerate()


def prepare(session_path, *, part_seconds=PART_SECONDS, overlap_seconds=OVERLAP_SECONDS,
            export_name='gemini'):
    """Create stereo MP3 parts; left is mic and right is computer audio."""
    session_path = pathlib.Path(session_path)
    metadata = json.loads((session_path / 'metadata.json').read_text(encoding='utf-8'))
    if metadata.get('meeting_mode') is not True or metadata.get('status') != 'complete':
        raise ValueError('Select a completed meeting')
    microphone = session_path / 'audio.wav'
    speaker = session_path / 'speaker.wav'
    duration = min(_audio_duration(microphone), _audio_duration(speaker))
    parts = part_plan(duration, part_seconds, overlap_seconds)
    if export_name not in ('gemini', 'gemini/api'):
        raise ValueError('Unknown Gemini export directory')
    export = session_path / export_name
    if export.is_symlink():
        raise ValueError('Refusing a linked export directory')
    export.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(export, 0o700)
    sources = {name: {'size': (session_path / name).stat().st_size,
                      'mtime_ns': (session_path / name).stat().st_mtime_ns}
               for name in ('audio.wav', 'speaker.wav')}
    manifest_path = export / 'manifest.json'
    if manifest_path.is_file():
        existing = json.loads(manifest_path.read_text(encoding='utf-8'))
        if (existing.get('sources') != sources or existing.get('parts') != parts):
            raise RuntimeError('Existing Gemini export differs from this audio or part plan')
    for part in parts:
        stem = f'part-{part["number"]:02d}'
        destination = export / f'{stem}.mp3'
        if not destination.is_file() or destination.stat().st_size == 0:
            temporary = export / f'{stem}.mp3.tmp'
            command = [
                'ffmpeg', '-hide_banner', '-loglevel', 'error', '-y',
                '-ss', str(part['start_seconds']), '-t', str(part['duration_seconds']),
                '-i', str(microphone),
                '-ss', str(part['start_seconds']), '-t', str(part['duration_seconds']),
                '-i', str(speaker),
                '-filter_complex', '[0:a][1:a]amerge=inputs=2[a]',
                '-map', '[a]', '-ar', str(meeting.RATE), '-c:a', 'libmp3lame',
                '-b:a', '96k', '-f', 'mp3', str(temporary)]
            try:
                subprocess.run(command, check=True, timeout=180,
                               stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
                os.chmod(temporary, 0o600)
                temporary.replace(destination)
            finally:
                temporary.unlink(missing_ok=True)
        prompt = export / f'{stem}-prompt.txt'
        meeting.durable_text(prompt, part_prompt(part))
    manifest = {'session': session_path.name, 'duration_seconds': duration,
                'part_seconds': part_seconds, 'overlap_seconds': overlap_seconds,
                'sources': sources, 'parts': parts,
                'channel_layout': 'left=microphone; right=computer output'}
    meeting.durable_text(manifest_path, json.dumps(manifest, indent=2) + '\n')
    mapping = export / 'speaker-map.json'
    if not mapping.exists():
        meeting.durable_text(mapping, '{}\n')
    instructions = (
        'For each numbered MP3, upload it to Gemini and paste its matching prompt.\n'
        'Save Gemini\'s complete response as part-01.txt, part-02.txt, and so on.\n'
        'Speaker numbers may change between parts. Edit speaker-map.json after\n'
        'reviewing the voices, then run: scripts/gemini-meeting merge SESSION\n'
        'A transcript from the Gemini API can fill these text files automatically.\n'
        'The WAV originals and the older raw/clean transcripts remain untouched.\n')
    meeting.durable_text(export / 'READ-ME.txt', instructions)
    return manifest


LINE = re.compile(
    r'^\s*(?:[-*]\s*)?\[?(\d{1,2}:\d{2}(?::\d{2})?)\]?\s*'
    r'((?:[Ss]peaker|[Pp]uhuja)\s*\d+|You|Others|Unattributed|'
    r'[A-ZÅÄÖ][a-zåäö]+)\s*:\s*(.*)$')
STAMP = re.compile(r'^\[(\d{1,2}:\d{2}(?::\d{2})?)\]\s*(.*)$')
INLINE_STAMP = re.compile(r'(?<!\n)(\[\d{1,2}:\d{2}(?::\d{2})?\]\s*)')


def parse_part(text):
    turns = []
    # Gemini sometimes puts every timestamp on a single physical line.
    for raw in INLINE_STAMP.sub(r'\n\1', text).splitlines():
        line = raw.strip().replace('**', '')
        match = LINE.match(line)
        if match:
            local = seconds_from_clock(match.group(1))
            speaker = match.group(2).strip()
            spoken = match.group(3).strip()
            if spoken:
                turns.append({'local_seconds': local, 'speaker': speaker, 'text': spoken})
        elif (stamp := STAMP.match(line)) and stamp.group(2).strip():
            turns.append({'local_seconds': seconds_from_clock(stamp.group(1)),
                          'speaker': turns[-1]['speaker'] if turns else 'Unattributed',
                          'text': stamp.group(2).strip()})
        elif line and turns and not line.startswith(('```', '#')):
            turns[-1]['text'] += ' ' + line
    if not turns:
        raise ValueError('No [MM:SS] Speaker: lines found in this Gemini response')
    return turns


def merge(session_path, *, export_name='gemini'):
    session_path = pathlib.Path(session_path)
    if export_name not in ('gemini', 'gemini/api'):
        raise ValueError('Unknown Gemini export directory')
    export = session_path / export_name
    manifest = json.loads((export / 'manifest.json').read_text(encoding='utf-8'))
    mapping = json.loads((export / 'speaker-map.json').read_text(encoding='utf-8'))
    combined = []
    speaker_samples = {}
    for part in manifest['parts']:
        stem = f'part-{part["number"]:02d}'
        path = export / f'{stem}.txt'
        if not path.is_file():
            raise FileNotFoundError(f'Gemini transcript missing: {path}')
        local_turns = parse_part(path.read_text(encoding='utf-8'))
        for turn in local_turns:
            global_seconds = part['start_seconds'] + turn['local_seconds']
            if turn['local_seconds'] > part['duration_seconds'] + 10:
                raise ValueError(f'Timestamp beyond {stem} duration: {turn["local_seconds"]}')
            speaker_samples.setdefault((stem, turn['speaker']), []).append(
                (global_seconds, turn['text']))
            if (part['keep_start_seconds'] <= global_seconds < part['keep_end_seconds'] or
                    (part['number'] == len(manifest['parts']) and
                     part['keep_start_seconds'] <= global_seconds == part['keep_end_seconds'])):
                name = mapping.get(stem, {}).get(turn['speaker']) or (
                    f'{stem} {turn["speaker"]}')
                combined.append((global_seconds, name, turn['text']))
    combined.sort(key=lambda item: item[0])
    if not combined:
        raise RuntimeError('No Gemini transcript lines remained after merging')
    transcript = '\n'.join(f'[{clock(at)}] {speaker}: {text}'
                           for at, speaker, text in combined) + '\n'
    meeting.durable_text(session_path / 'meeting-gemini.txt', transcript)
    review = ['Speaker IDs are local to each part. Fill speaker-map.json to name them.\n']
    for (stem, speaker), samples in sorted(speaker_samples.items()):
        review.append(f'{stem} / {speaker}:')
        for at, spoken in sorted(samples, key=lambda item: len(item[1]),
                                 reverse=True)[:3]:
            review.append(f'  [{clock(at)}] {spoken[:160]}')
    meeting.durable_text(export / 'speaker-review.txt', '\n'.join(review) + '\n')
    return transcript

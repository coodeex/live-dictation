"""Build a readable meeting transcript without changing its raw evidence."""
import hashlib
import json
import pathlib
import re
import time

import meeting


WINDOW_SECONDS = 150
CLEAN_PROMPT = (
    'Create a faithful, readable meeting transcript from the two timestamped ASR drafts. '
    'They may contain the same speech twice because laptop speakers leak into the microphone. '
    'Include every substantive statement once, in spoken order. Never summarize, add facts, '
    'or invent missing speech. Preserve names, numbers, language, and the speakers\' wording; '
    'correct only clear transcription, grammar, and punctuation errors. Use concise paragraphs '
    'with approximate [mm:ss] timestamps and a speaker label on each paragraph. '
    'Where the two tracks are known to contain identical digital audio, they are alternate '
    'transcriptions of ONE source: merge their wording, never treat them as two speakers, '
    'and label EVERY paragraph "Unattributed", regardless of either draft\'s heading. '
    'In other ranges, speaker output is "Others"; '
    'label microphone-only speech "You" and remove its echoes of speaker output. '
    'Use exactly [mm:ss] Label: as the first text on each paragraph, never a time range. '
    'Follow the timestamps in chronological order; each ASR turn may extend beyond its '
    'start time, so do not repeat overlapping wording from a neighboring turn. '
    'When attribution is uncertain, use "Unattributed". A marker saying audio could not '
    'be transcribed is a real gap: retain a short [inaudible] marker only if neither draft '
    'covers it. Output only the finished transcript, with no heading or explanation.'
)


def clock(seconds):
    minutes, rem = divmod(int(seconds), 60)
    return f'{minutes:02d}:{rem:02d}'


def load_turns(session_path):
    turns = []
    for manifest in (pathlib.Path(session_path) / 'segments').glob('turn-*.json'):
        try:
            data = json.loads(manifest.read_text(encoding='utf-8'))
            transcript = manifest.with_suffix('.txt').read_text(encoding='utf-8').strip()
            if transcript:
                turns.append((float(data['start']), float(data['end']),
                              data['label'], transcript))
        except (OSError, ValueError, KeyError, TypeError):
            continue
    supplement = pathlib.Path(session_path) / 'meeting-supplements.json'
    if supplement.is_file():
        for item in json.loads(supplement.read_text(encoding='utf-8')):
            turns.append((float(item['start']), float(item['end']),
                          item['label'], item['text']))
    return sorted(turns, key=lambda item: (item[0], item[2]))


def windows(turns, duplicate_ranges, seconds=WINDOW_SECONDS):
    if not turns:
        return []
    duration = max(end for _start, end, _label, _text in turns)
    cuts = [0.0, duration]
    for start, end in duplicate_ranges:
        cuts.extend((max(0.0, start), min(duration, end)))
    boundaries = sorted(set(point for point in cuts if 0 <= point <= duration))
    result = []
    for left, right in zip(boundaries, boundaries[1:]):
        cursor = left
        while cursor < right:
            end = min(cursor + seconds, right)
            selected = [turn for turn in turns
                        if cursor <= (turn[0] + turn[1]) / 2 < end]
            if selected:
                duplicate = any(a <= cursor and end <= b for a, b in duplicate_ranges)
                result.append((cursor, end, duplicate, selected))
            cursor = end
    return result


def window_input(start, end, duplicate, turns):
    label = ('These are alternate ASR drafts of the same identical digital audio. '
             'Speaker identity is unknown: every output paragraph must say Unattributed.'
             if duplicate else
             'Microphone and speaker output are distinct sources, but mic echo is possible.')
    lines = [f'Window {clock(start)}–{clock(end)}. {label}',
             'Keep all spoken content once. Preserve the language in each turn.']
    for begin, finish, source, text in turns:
        name = ('ASR draft A' if source == 'Others' else 'ASR draft B') if duplicate else (
            'Speaker output' if source == 'Others' else 'Microphone')
        lines.append(f'[{clock(begin)}–{clock(finish)}] {name}: {text}')
    return '\n'.join(lines)


def clean_session(session_path, rewrite, progress=None, force=False):
    """Call rewrite(system, user) once per window; cache every successful part."""
    session_path = pathlib.Path(session_path)
    turns = load_turns(session_path)
    if not turns:
        raise RuntimeError('No meeting turns to clean')
    duplicates = meeting.digital_duplicate_ranges(
        session_path / 'audio.wav', session_path / 'speaker.wav')
    parts = windows(turns, duplicates)
    folder = session_path / 'clean-parts'
    folder.mkdir(mode=0o700, exist_ok=True)
    output = []
    for index, (start, end, duplicate, selected) in enumerate(parts, 1):
        source = window_input(start, end, duplicate, selected)
        digest = hashlib.sha256((CLEAN_PROMPT + source).encode('utf-8')).hexdigest()[:12]
        path = folder / f'{index:03d}-{digest}.txt'
        if path.is_file() and not force:
            result = path.read_text(encoding='utf-8').strip()
        else:
            for attempt in range(4):
                try:
                    result = rewrite(CLEAN_PROMPT, source).strip()
                    break
                except Exception as error:
                    delay = getattr(error, 'retry_after', None)
                    if delay is None or attempt == 3:
                        raise
                    time.sleep(delay)
            result = re.sub(r'^```(?:text)?\s*|\s*```$', '', result).strip()
            result = re.sub(r'\[(\d{2,3}:\d{2})\s*[–-]\s*\d{2,3}:\d{2}\]',
                            r'[\1]', result)
            if duplicate:
                result = re.sub(r'(?m)^(\[\d{2,3}:\d{2}\])\s*[^:\n]+:',
                                r'\1 Unattributed:', result)
            if not result or not re.search(r'\[\d{2,3}:\d{2}\]', result):
                raise RuntimeError(f'Cleanup returned invalid text for {clock(start)}')
            primary_length = max(
                sum(len(text) for _a, _b, label, text in selected if label == 'You'),
                sum(len(text) for _a, _b, label, text in selected if label == 'Others'))
            if len(result) < primary_length * .32:
                raise RuntimeError(f'Cleanup shortened the {clock(start)} window too much')
            meeting.durable_text(path, result + '\n')
        output.append(result)
        if progress is not None:
            progress(index, len(parts))
    cleaned = '\n\n'.join(output).strip() + '\n'
    meeting.durable_text(session_path / 'meeting-clean.txt', cleaned)
    meeting.durable_text(session_path / 'meeting-clean-metadata.json', json.dumps({
        'windows': len(parts), 'digital_duplicate_ranges': duplicates,
        'source': 'text-only meeting cleanup'}, indent=2) + '\n')
    return cleaned

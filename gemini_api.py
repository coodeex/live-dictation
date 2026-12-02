"""Small dependency-free Gemini Files and transcription client for meeting exports."""
import json
import os
import pathlib
import re
import time
import urllib.error
import urllib.parse
import urllib.request

import meeting
import meeting_gemini


API = 'https://generativelanguage.googleapis.com/v1beta'
UPLOAD = 'https://generativelanguage.googleapis.com/upload/v1beta/files'
MODEL = 'gemini-3.5-transcribe'


def api_key(key_file=None):
    value = os.environ.get('GEMINI_API_KEY') or os.environ.get('GOOGLE_API_KEY')
    if value:
        return value.strip()
    path = pathlib.Path(key_file or '~/.config/live-dictation/gemini.env').expanduser()
    try:
        lines = path.read_text(encoding='utf-8').splitlines()
    except FileNotFoundError as error:
        raise RuntimeError(f'Set GEMINI_API_KEY or add it to {path}') from error
    for line in reversed(lines):
        if line.strip().startswith('#') or '=' not in line:
            continue
        name, value = line.split('=', 1)
        if name.strip() in ('GEMINI_API_KEY', 'GOOGLE_API_KEY') and value.strip():
            return value.strip().strip('"\'')
    raise RuntimeError(f'No GEMINI_API_KEY in {path}')


def _json_request(url, key, *, method='GET', payload=None, headers=None, timeout=120):
    data = None if payload is None else json.dumps(payload).encode('utf-8')
    request = urllib.request.Request(url, data=data, method=method, headers={
        'x-goog-api-key': key, **({'Content-Type': 'application/json'} if data is not None else {}),
        **(headers or {})})
    for attempt in range(4):
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                body = response.read()
                return (json.loads(body) if body else {}), response.headers
        except urllib.error.HTTPError as error:
            detail = error.read(2048).decode('utf-8', errors='replace')
            if error.code in (429, 500, 502, 503, 504) and attempt < 3:
                indicated = error.headers.get('Retry-After') if error.headers else None
                wait = int(indicated) if indicated and indicated.isdigit() else 2 ** attempt * 3
                time.sleep(min(wait, 60))
                continue
            raise RuntimeError(f'Gemini API {error.code}: {detail[:500]}') from error


def upload_audio(path, key):
    path = pathlib.Path(path)
    size = path.stat().st_size
    metadata, headers = _json_request(UPLOAD, key, method='POST', payload={
        'file': {'display_name': path.name}}, headers={
            'X-Goog-Upload-Protocol': 'resumable',
            'X-Goog-Upload-Command': 'start',
            'X-Goog-Upload-Header-Content-Length': str(size),
            'X-Goog-Upload-Header-Content-Type': 'audio/mpeg'}, timeout=60)
    upload_url = headers.get('X-Goog-Upload-URL')
    parsed = urllib.parse.urlparse(upload_url or '')
    if parsed.scheme != 'https' or parsed.hostname != 'generativelanguage.googleapis.com':
        raise RuntimeError('Gemini did not return a trusted upload URL')
    request = urllib.request.Request(upload_url, data=path.read_bytes(), method='POST', headers={
        'x-goog-api-key': key,
        'Content-Length': str(size),
        'X-Goog-Upload-Offset': '0',
        'X-Goog-Upload-Command': 'upload, finalize'})
    with urllib.request.urlopen(request, timeout=300) as response:
        file_info = json.load(response)['file']
    name = file_info['name']
    for _ in range(30):
        if file_info.get('state') in (None, 'ACTIVE'):
            return file_info
        if file_info['state'] == 'FAILED':
            raise RuntimeError(f'Gemini could not process {path.name}')
        time.sleep(2)
        file_info, _headers = _json_request(f'{API}/{name}', key)
    raise RuntimeError(f'Gemini file processing timed out for {path.name}')


def delete_file(name, key):
    if re.fullmatch(r'files/[A-Za-z0-9_-]+', name or ''):
        _json_request(f'{API}/{name}', key, method='DELETE', timeout=30)


def transcribe_file(file_info, key):
    payload = {
        'model': f'models/{MODEL}',
        'input': [{'type': 'file', 'file_uri': file_info['uri']}],
        'generation_config': {'transcription_config': {
            'language_codes': [],
            'mode': {'type': 'verbatim', 'diarization_mode': 'speaker',
                     'timestamp_granularities': ['word']}}}}
    result, _headers = _json_request(f'{API}/interactions', key, method='POST',
                                     payload=payload, timeout=600)
    for _ in range(60):
        status = result.get('status', 'completed')
        if status == 'completed':
            return result
        if status in ('failed', 'cancelled'):
            raise RuntimeError(f'Gemini transcription {status}')
        identifier = result.get('id')
        if not identifier or not identifier.startswith('interactions/'):
            raise RuntimeError('Gemini returned an unpollable transcription response')
        time.sleep(5)
        result, _headers = _json_request(f'{API}/{identifier}', key, timeout=60)
    raise RuntimeError('Gemini transcription did not finish within five minutes')


def word_annotations(response):
    words = []
    for step in response.get('steps', []):
        for content in step.get('content', []):
            for item in content.get('annotations', []):
                if item.get('type') == 'word_info' and item.get('text'):
                    words.append(item)
    return words


def _seconds(offset):
    match = re.fullmatch(r'(\d+(?:\.\d+)?)s', offset or '')
    if match is None:
        raise ValueError(f'Unexpected Gemini timestamp: {offset!r}')
    return float(match.group(1))


def transcript_from_response(response):
    words = word_annotations(response)
    if not words:
        raise RuntimeError('Gemini returned no timestamped speaker words')
    turns = []
    for word in words:
        at = _seconds(word.get('start_offset'))
        speaker = word.get('speaker') or 'Unattributed'
        speaker = re.sub(r'^spk_(\d+)$', r'Speaker \1', speaker)
        value = word['text'].strip()
        if not value:
            continue
        if not turns or speaker != turns[-1]['speaker'] or at - turns[-1]['last'] > 2.5 or (
                at - turns[-1]['start'] >= 25):
            turns.append({'start': at, 'last': at, 'speaker': speaker, 'words': []})
        turns[-1]['words'].append(value)
        turns[-1]['last'] = at
    lines = []
    for turn in turns:
        text = ' '.join(turn['words'])
        text = re.sub(r'\s+([,.!?;:])', r'\1', text)
        lines.append(f'[{meeting_gemini.clock(turn["start"])}] {turn["speaker"]}: {text}')
    return '\n'.join(lines) + '\n', max(_seconds(word.get('end_offset') or
                                                word.get('start_offset')) for word in words)


def transcribe_parts(session_path, key, *, force=False, progress=None):
    session_path = pathlib.Path(session_path)
    export = session_path / 'gemini'
    manifest = json.loads((export / 'manifest.json').read_text(encoding='utf-8'))
    for part in manifest['parts']:
        stem = f'part-{part["number"]:02d}'
        transcript_path = export / f'{stem}.txt'
        if transcript_path.is_file() and not force:
            if progress:
                progress(part['number'], len(manifest['parts']), 'already saved')
            continue
        file_info = upload_audio(export / f'{stem}.mp3', key)
        try:
            response = transcribe_file(file_info, key)
            meeting.durable_text(export / f'{stem}-api.json',
                                 json.dumps(response, ensure_ascii=False) + '\n')
            transcript, last_word = transcript_from_response(response)
            if last_word > part['duration_seconds'] + 10:
                raise RuntimeError(f'{stem} has timestamps beyond its audio duration')
            # A completed API response can still stop early. Compare its last
            # word with the saved Azure turn boundaries as a warning gate.
            last_reference = max((json.loads(path.read_text())['end']
                                  for path in (session_path / 'segments').glob('turn-*.json')
                                  if part['start_seconds'] <=
                                  json.loads(path.read_text())['start'] <
                                  part['end_seconds']), default=None)
            if last_reference is not None and (
                    last_reference - part['start_seconds'] - last_word > 120):
                raise RuntimeError(f'{stem} may be truncated: final word at '
                                   f'{meeting_gemini.clock(last_word)}')
            meeting.durable_text(transcript_path, transcript)
        finally:
            try:
                delete_file(file_info.get('name'), key)
            except Exception:
                pass
        if progress:
            progress(part['number'], len(manifest['parts']), 'saved')

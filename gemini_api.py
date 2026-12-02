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
MODEL = 'gemini-3.8-flash'
FALLBACK_MODEL = 'gemini-3.5-transcribe'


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
            return value.split(' #', 1)[0].strip().strip('"\'')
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


def transcribe_file(file_info, key, part):
    """Ask multimodal Gemini for the same complete transcript as the manual flow."""
    payload = {'contents': [{'role': 'user', 'parts': [
        {'text': meeting_gemini.part_prompt(part)},
        {'file_data': {'mime_type': file_info.get('mimeType') or 'audio/mpeg',
                       'file_uri': file_info['uri']}}]}],
        'generationConfig': {'temperature': 0}}
    result, _headers = _json_request(f'{API}/models/{MODEL}:generateContent', key,
                                     method='POST', payload=payload, timeout=600)
    return result


def transcribe_dedicated(file_info, key):
    payload = {'model': FALLBACK_MODEL,
        'input': [{'type': 'audio', 'uri': file_info['uri'],
                   'mime_type': file_info.get('mimeType') or 'audio/mpeg'}],
        'generation_config': {'transcription_config': {
            'language_codes': [],
            'mode': {'type': 'verbatim', 'diarization_mode': 'speaker',
                     'timestamp_granularities': ['word']}}}}
    response, _headers = _json_request(f'{API}/interactions', key, method='POST',
                                       payload=payload, timeout=600)
    for _ in range(60):
        if response.get('status', 'completed') == 'completed':
            return response
        if response.get('status') in ('failed', 'cancelled'):
            raise RuntimeError(f'Dedicated Gemini {response["status"]}')
        identifier = response.get('id')
        if not identifier or not identifier.startswith('interactions/'):
            raise RuntimeError('Dedicated Gemini response cannot be polled')
        time.sleep(5)
        response, _headers = _json_request(f'{API}/{identifier}', key, timeout=60)
    raise RuntimeError('Dedicated Gemini transcription timed out')


def transcript_from_dedicated(response):
    words = [item for step in response.get('steps', [])
             for content in step.get('content', [])
             for item in content.get('annotations', [])
             if item.get('type') == 'word_info' and item.get('text')]
    if not words:
        raise RuntimeError('Dedicated Gemini returned no timestamped words')
    turns = []
    last_offset = 0.0
    for word in words:
        start = float(word['start_offset'].removesuffix('s'))
        end = float(word.get('end_offset', word['start_offset']).removesuffix('s'))
        last_offset = max(last_offset, end)
        raw_speaker = word.get('speaker') or ''
        index = re.fullmatch(r'spk:(\d+)', raw_speaker)
        numbered = re.fullmatch(r'spk_(\d+)', raw_speaker)
        speaker = (f'Speaker {int(index.group(1)) + 1}' if index else
                   f'Speaker {numbered.group(1)}' if numbered else 'Unattributed')
        if (not turns or turns[-1]['speaker'] != speaker or
                start - turns[-1]['last'] > 2.5 or
                start - turns[-1]['start'] >= 25):
            turns.append({'start': start, 'last': end, 'speaker': speaker, 'words': []})
        turns[-1]['words'].append(word['text'].strip())
        turns[-1]['last'] = end
    lines = []
    for turn in turns:
        spoken = re.sub(r'\s+([,.!?;:])', r'\1', ' '.join(turn['words']))
        lines.append(f'[{meeting_gemini.clock(turn["start"])}] '
                     f'{turn["speaker"]}: {spoken}')
    return '\n'.join(lines) + '\n', last_offset


def transcript_from_response(response):
    candidates = response.get('candidates') or []
    if not candidates:
        raise RuntimeError('Gemini returned no meeting transcript')
    first = candidates[0]
    if first.get('finishReason') not in (None, 'STOP'):
        raise RuntimeError(f'Gemini stopped early: {first["finishReason"]}')
    raw = '\n'.join(part.get('text', '') for part in
                    first.get('content', {}).get('parts', []) if part.get('text'))
    turns = meeting_gemini.parse_part(raw)
    transcript = '\n'.join(f'[{meeting_gemini.clock(turn["local_seconds"])}] '
                           f'{turn["speaker"]}: {turn["text"]}' for turn in turns) + '\n'
    return transcript, turns[-1]['local_seconds']


def validate_coverage(session_path, part, last_turn):
    if last_turn > part['duration_seconds'] + 10:
        raise RuntimeError('Gemini timestamps exceed the audio duration')
    reference = []
    for path in (session_path / 'segments').glob('turn-*.json'):
        turn = json.loads(path.read_text(encoding='utf-8'))
        if part['start_seconds'] <= turn['start'] < part['end_seconds']:
            reference.append(min(turn['end'], part['end_seconds']))
    if reference and max(reference) - part['start_seconds'] - last_turn > 25:
        raise RuntimeError('Gemini response stopped before the saved audio turns')


def transcribe_parts(session_path, key, *, export_name='gemini/api', force=False,
                     progress=None):
    session_path = pathlib.Path(session_path)
    export = session_path / export_name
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
            response = None
            try:
                response = transcribe_file(file_info, key, part)
                transcript, last_turn = transcript_from_response(response)
                validate_coverage(session_path, part, last_turn)
                meeting.durable_text(export / f'{stem}-api.json',
                                     json.dumps(response, ensure_ascii=False) + '\n')
            except (RuntimeError, ValueError) as first_error:
                if response is not None:
                    meeting.durable_text(export / f'{stem}-flash-incomplete.json',
                                         json.dumps(response, ensure_ascii=False) + '\n')
                fallback = transcribe_dedicated(file_info, key)
                meeting.durable_text(export / f'{stem}-dedicated-api.json',
                                     json.dumps(fallback, ensure_ascii=False) + '\n')
                try:
                    transcript, last_turn = transcript_from_dedicated(fallback)
                    validate_coverage(session_path, part, last_turn)
                except (RuntimeError, ValueError) as second_error:
                    raise RuntimeError(f'{stem}: both Gemini models returned incomplete '
                                       f'results ({first_error}; {second_error})') from second_error
            meeting.durable_text(transcript_path, transcript)
        finally:
            try:
                delete_file(file_info.get('name'), key)
            except Exception:
                pass
        if progress:
            progress(part['number'], len(manifest['parts']), 'saved')

"""Meeting capture helpers and source-separated transcription without network/audio devices."""
import os
import asyncio
import io
import json
import pathlib
import random
import sys
import tempfile
import threading
import unittest
import urllib.error
import wave
from types import SimpleNamespace
from unittest.mock import patch

os.environ['LIVE_DICTATION_INSTANCE'] = 'dev'
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

import app
import meeting


def signal(seconds, amplitude):
    sample = int(amplitude).to_bytes(2, 'little', signed=True)
    return sample * int(seconds * meeting.RATE)


class MeetingTests(unittest.TestCase):
    def test_meeting_never_pastes_or_presses_enter(self):
        written = []
        class Buffer:
            def get_end_iter(self):
                return None

            def insert(self, _position, value):
                written.append(value)

        dictation = app.Dictation.__new__(app.Dictation)
        dictation.session = SimpleNamespace(meeting_mode=True, enter_mode='on')
        dictation.mode = 'cursor'
        dictation.live = SimpleNamespace(set_text=lambda _value: None)
        dictation.text = SimpleNamespace(get_buffer=lambda: Buffer())
        dictation._paste_target = lambda *_args: self.fail('meeting pasted to caret')
        dictation._press_enter = lambda: self.fail('meeting pressed Enter')
        completed = []
        dictation._text_event(dictation.session, {
            'message': '[00:01] You: hello', 'cue': None,
            'format_requested': False, 'format_error': None,
            'grammar_error': None}, completed.append)
        self.assertEqual(written, ['[00:01] You: hello'])
        self.assertEqual(completed[0]['delivery_method'], 'buffer')

    def test_monitor_follows_default_output(self):
        with patch('meeting.subprocess.check_output', side_effect=[
                'main.sink\n', '2\tmain.sink.monitor\tpipewire\n']):
            self.assertEqual(meeting.speaker_monitor(), 'main.sink.monitor')

    def test_meeting_microphone_is_explicit_and_not_a_monitor(self):
        sources = ('1\tmain.sink.monitor\tmodule\n'
                   '2\tbuiltin.mic\tmodule\n')
        with patch('meeting.subprocess.check_output', side_effect=[
                'builtin.mic\n', sources]):
            self.assertEqual(meeting.microphone_source(), 'builtin.mic')
        with patch('meeting.subprocess.check_output', return_value=sources):
            with self.assertRaises(RuntimeError):
                meeting.microphone_source('main.sink.monitor')

    def test_capture_routes_identifies_actual_source_by_recorder_pid(self):
        sources = json.dumps([{'index': 3, 'name': 'speaker.monitor'},
                              {'index': 6, 'name': 'builtin.mic'}])
        outputs = json.dumps([
            {'index': 8, 'source': 6,
             'properties': {'application.process.id': '123'}},
            {'index': 9, 'source': 3,
             'properties': {'application.process.id': '456'}}])
        with patch('meeting.subprocess.check_output', side_effect=[sources, outputs]):
            self.assertEqual(meeting.capture_routes((123, 456)),
                             {123: (8, 'builtin.mic'), 456: (9, 'speaker.monitor')})

    def test_azure_rate_limit_preserves_server_retry_delay(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = pathlib.Path(temporary) / 'short.wav'
            with wave.open(str(path), 'wb') as audio:
                audio.setnchannels(1)
                audio.setsampwidth(2)
                audio.setframerate(meeting.RATE)
                audio.writeframes(signal(.1, 100))
            body = io.BytesIO(json.dumps({'error': {
                'message': 'Please retry after 29 seconds.'}}).encode())
            error = urllib.error.HTTPError('https://example.test', 429,
                                           'Too Many Requests', {}, body)
            dictation = app.Dictation.__new__(app.Dictation)
            with patch('app.urllib.request.urlopen', side_effect=error):
                with self.assertRaises(app.AzureRateLimitError) as caught:
                    dictation._transcribe_audio_path('test-key', path)
            self.assertEqual(caught.exception.retry_after, 29.0)

    def test_silent_and_spoken_sources_are_separated(self):
        pcm = signal(1, 0) + signal(1, 500) + signal(1, 0)
        turns = meeting.speech_turns(pcm, 65, offset=2)
        self.assertEqual(len(turns), 1)
        self.assertGreaterEqual(turns[0][0], 2.6)
        self.assertLess(turns[0][0], 3.1)
        self.assertGreater(turns[0][1], 3.9)
        self.assertEqual(meeting.speech_turns(signal(3, 0), 45), [])

    def test_incremental_turns_match_finished_audio_without_overlap(self):
        pcm = (signal(.9, 0) + signal(.8, 500) + signal(1, 0) +
               signal(.6, 500) + signal(.8, 0))
        collector = meeting.SpeechCollector(65, offset=2)
        turns = []
        for position in range(0, len(pcm), 1200):
            turns.extend(collector.feed(pcm[position:position + 1200]))
        turns.extend(collector.finish())
        expected = meeting.speech_turns(pcm, 65, offset=2)
        self.assertEqual(turns, expected)
        self.assertLessEqual(sum(len(part[2]) for part in turns), len(pcm))

    def test_long_continuous_speech_is_sent_once_without_overlap(self):
        pcm = signal(65, 500)
        collector = meeting.SpeechCollector(65)
        turns = []
        for position in range(0, len(pcm), meeting.FRAME_BYTES):
            turns.extend(collector.feed(pcm[position:position + meeting.FRAME_BYTES]))
        turns.extend(collector.finish())
        self.assertEqual(len(turns), 3)
        self.assertEqual(sum(len(part[2]) for part in turns), len(pcm))
        self.assertEqual(turns[0][1], turns[1][0])
        self.assertEqual(turns[1][1], turns[2][0])

    def test_meeting_collector_groups_short_pauses_into_minute_sections(self):
        pcm = (signal(3, 500) + signal(1, 0)) * 17
        collector = meeting.SpeechCollector(
            65, min_seconds=meeting.MEETING_MIN_CHUNK_SECONDS,
            max_seconds=meeting.MEETING_MAX_CHUNK_SECONDS,
            idle_flush_seconds=meeting.MEETING_IDLE_FLUSH_SECONDS)
        turns = []
        for position in range(0, len(pcm), meeting.FRAME_BYTES * 10):
            turns.extend(collector.feed(pcm[position:position + meeting.FRAME_BYTES * 10]))
        turns.extend(collector.finish())
        self.assertEqual(len(turns), 2)
        self.assertGreaterEqual(turns[0][1] - turns[0][0], 60)
        self.assertLessEqual(turns[0][1] - turns[0][0], 90)
        self.assertLessEqual(turns[0][1], turns[1][0])

    def test_meeting_collector_caps_continuous_speech_and_flushes_long_quiet(self):
        settings = {'min_seconds': meeting.MEETING_MIN_CHUNK_SECONDS,
                    'max_seconds': meeting.MEETING_MAX_CHUNK_SECONDS,
                    'idle_flush_seconds': meeting.MEETING_IDLE_FLUSH_SECONDS}
        collector = meeting.SpeechCollector(65, **settings)
        audio = signal(105, 500)
        turns = []
        for position in range(0, len(audio), meeting.FRAME_BYTES * 10):
            turns.extend(collector.feed(audio[position:position + meeting.FRAME_BYTES * 10]))
        turns.extend(collector.finish())
        self.assertEqual(len(turns), 2)
        self.assertLessEqual(turns[0][1] - turns[0][0], 91)
        self.assertEqual(sum(len(part[2]) for part in turns), len(audio))

        collector = meeting.SpeechCollector(65, **settings)
        turns = collector.feed(signal(5, 500) + signal(16, 0))
        self.assertEqual(len(turns), 1)
        self.assertLess(turns[0][1] - turns[0][0], 6)

    def test_exact_duplicate_audio_is_distinguished_from_acoustic_bleed(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = pathlib.Path(temporary)
            noise = random.Random(7)
            shared = b''.join(noise.randint(-5000, 5000).to_bytes(
                2, 'little', signed=True) for _ in range(meeting.RATE * 6))
            speaker = signal(1, 100) + shared
            mic = signal(.04, 0) + signal(1, 250) + shared
            meeting.write_wav(root / 'mic.wav', mic)
            meeting.write_wav(root / 'speaker.wav', speaker)
            ranges = meeting.digital_duplicate_ranges(root / 'mic.wav',
                                                       root / 'speaker.wav')
            self.assertEqual(len(ranges), 1)
            self.assertGreaterEqual(ranges[0][0], 1)
            self.assertGreater(ranges[0][1] - ranges[0][0], 5)
            meeting.write_wav(root / 'mic.wav', signal(7, 300))
            self.assertEqual(meeting.digital_duplicate_ranges(
                root / 'mic.wav', root / 'speaker.wav'), [])

    def test_recovery_lists_partial_text_and_missing_audio_without_api_calls(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = pathlib.Path(temporary)
            folder = root / 'segments'
            folder.mkdir()
            (root / 'metadata.json').write_text(json.dumps({
                'meeting_mode': True, 'status': 'recording', 'started': '2026-11-30T10:00:00+02:00'}))
            for number, label, start in ((1, 'Others', 1.0), (2, 'You', 2.0)):
                stem = folder / f'turn-{number:05d}-{label.lower()}-{start:08.1f}'
                meeting.durable_wav(stem.with_suffix('.wav'), signal(.5, 500))
                meeting.durable_text(stem.with_suffix('.json'), json.dumps({
                    'number': number, 'label': label, 'start': start, 'end': start + .5}))
                if number == 1:
                    meeting.durable_text(stem.with_suffix('.txt'), 'remote words\n')
            meeting.durable_wav(folder / 'checkpoint-you-00001.wav', signal(1, 500))
            self.assertEqual(meeting.recover_interrupted_meetings([root]), 1)
            transcript = (root / 'transcript.txt').read_text()
            self.assertIn('Others: remote words', transcript)
            self.assertIn('You: [audio saved; transcription incomplete]', transcript)
            self.assertIn('Meeting interrupted', transcript)
            self.assertEqual(json.loads((root / 'metadata.json').read_text())['status'],
                             'interrupted')
            with wave.open(str(root / 'audio.recovered.wav')) as audio:
                self.assertEqual(audio.getnframes(), meeting.RATE)
            self.assertEqual(json.loads((root / 'metadata.json').read_text())[
                'recovered_audio'], ['audio.recovered.wav'])
            self.assertEqual(meeting.recover_interrupted_meetings([root]), 0)

    def test_dual_capture_keeps_independent_audio(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = pathlib.Path(temporary)
            stop = threading.Event()
            cancel = threading.Event()
            seen = []
            commands = []
            class Stream:
                def __init__(self, index):
                    self.index = index
                    self.reads = 0

                async def read(self, _size):
                    await asyncio.sleep(.01)
                    self.reads += 1
                    if self.reads == 1:
                        seen.append(self.index)
                        if len(seen) == 2:
                            stop.set()
                        return signal(1, 100 + self.index)
                    return b''

            class Process:
                returncode = 0
                def __init__(self, index):
                    self.pid = 100 + index
                    self.stdout = Stream(index)

                async def wait(self):
                    return 0

            async def start(*args, **_kwargs):
                commands.append(args)
                return Process(len(commands))

            session = SimpleNamespace(speaker_monitor='main.sink.monitor',
                                      microphone_source='builtin.mic', path=root,
                                      meeting_turn_count=0,
                                      meeting_pacer=meeting.RequestPacer(0),
                                      event=lambda *_args, **_kwargs: None,
                                      save_meeting_progress=lambda *_args: None)
            session.audio = wave.open(str(root / 'mic.wav'), 'wb')
            session.speaker_audio = wave.open(str(root / 'speaker.wav'), 'wb')
            for audio in (session.audio, session.speaker_audio):
                audio.setnchannels(1)
                audio.setsampwidth(2)
                audio.setframerate(meeting.RATE)
            dictation = app.Dictation.__new__(app.Dictation)
            dictation.audio_proc = dictation.speaker_proc = None
            calls = []
            def transcribe(_key, path, timeout):
                calls.append(path)
                return ('mic words' if '-you-' in path.name else 'remote words', .1)
            dictation._transcribe_audio_path = transcribe
            with patch('app.asyncio.create_subprocess_exec', side_effect=start), \
                 patch('app.GLib.idle_add'), \
                 app.concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
                jobs = asyncio.run(dictation._capture_meeting(
                    'fake', session, stop, cancel, pool))
                transcript, seconds = dictation._transcribe_meeting(session, jobs)
            session.audio.close()
            session.speaker_audio.close()
            self.assertIn('You: mic words', transcript)
            self.assertIn('Others: remote words', transcript)
            self.assertEqual(len(calls), 2)
            self.assertEqual(seconds, .2)
            self.assertTrue(any('--device=main.sink.monitor' in args for args in commands))
            self.assertTrue(any('--device=builtin.mic' in args for args in commands))
            with wave.open(str(root / 'speaker.wav')) as audio:
                self.assertEqual(audio.getnframes(), meeting.RATE)
            checkpoints = list((root / 'segments').glob('checkpoint-*.wav'))
            self.assertEqual(len(checkpoints), 2)
            with wave.open(str(checkpoints[0])) as audio:
                self.assertEqual(audio.getnframes(), meeting.RATE)

    def test_partial_transcript_is_saved_before_stop(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = pathlib.Path(temporary)
            stop = threading.Event()
            cancel = threading.Event()
            class Stream:
                def __init__(self):
                    self.chunks = [signal(61, 500) + signal(1, 0)]

                async def read(self, _size):
                    await asyncio.sleep(.01)
                    return self.chunks.pop(0) if self.chunks else signal(.1, 0)

            class Process:
                returncode = 0
                def __init__(self):
                    self.pid = id(self)
                    self.stdout = Stream()

                async def wait(self):
                    return 0

            async def start(*_args, **_kwargs):
                return Process()

            with patch.object(app, 'HISTORY', root):
                session = app.Session('buffer', meeting_mode=True)
            session.speaker_monitor = 'test.monitor'
            session.microphone_source = 'test.mic'
            session.meeting_pacer = meeting.RequestPacer(0)
            dictation = app.Dictation.__new__(app.Dictation)
            dictation.audio_proc = dictation.speaker_proc = None
            dictation._transcribe_audio_path = lambda _key, _path, timeout: ('saved early', .1)

            async def scenario(pool):
                task = asyncio.create_task(dictation._capture_meeting(
                    'fake', session, stop, cancel, pool))
                for _ in range(100):
                    await asyncio.sleep(.01)
                    if (session.path / 'transcript.partial.txt').is_file():
                        break
                self.assertFalse(stop.is_set())
                self.assertIn('saved early', (session.path / 'transcript.partial.txt').read_text())
                stop.set()
                return await task

            with patch('app.asyncio.create_subprocess_exec', side_effect=start), \
                 patch('app.GLib.idle_add'), \
                 app.concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
                jobs = asyncio.run(scenario(pool))
                transcript, _seconds = dictation._transcribe_meeting(session, jobs)
            self.assertEqual(transcript.count('saved early'), 2)
            session.set_transcript(transcript)
            session.finish('complete')


if __name__ == '__main__':
    unittest.main()

"""Meeting capture helpers and source-separated transcription without network/audio devices."""
import os
import asyncio
import pathlib
import sys
import tempfile
import threading
import unittest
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

    def test_silent_and_spoken_sources_are_separated(self):
        pcm = signal(1, 0) + signal(1, 500) + signal(1, 0)
        turns = meeting.speech_turns(pcm, 65, offset=2)
        self.assertEqual(len(turns), 1)
        self.assertGreaterEqual(turns[0][0], 2.6)
        self.assertLess(turns[0][0], 3.1)
        self.assertGreater(turns[0][1], 3.9)
        self.assertEqual(meeting.speech_turns(signal(3, 0), 45), [])

    def test_transcribe_preserves_labels_and_chronology(self):
        with tempfile.TemporaryDirectory() as temporary:
            events = []
            session = SimpleNamespace(path=pathlib.Path(temporary),
                                      meeting_offsets=[0, 0],
                                      event=lambda *args, **kwargs: events.append((args, kwargs)))
            dictation = app.Dictation.__new__(app.Dictation)
            def transcribe(_key, path, timeout):
                return ('mic words' if '-you-' in path.name else 'remote words', .1)
            dictation._transcribe_audio_path = transcribe
            mic = signal(2, 0) + signal(1, 500) + signal(2, 0)
            speaker = signal(1, 0) + signal(.8, 500) + signal(3.2, 0)
            result, seconds = dictation._transcribe_meeting('fake', session,
                                                              (mic, speaker))
            self.assertIn('Others: remote words', result.splitlines()[0])
            self.assertIn('You: mic words', result.splitlines()[1])
            self.assertEqual(seconds, .2)
            self.assertEqual(len(list((session.path / 'segments').glob('*.wav'))), 2)
            self.assertEqual(len(list((session.path / 'segments').glob('*.txt'))), 2)

    def test_dual_capture_keeps_independent_audio(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = pathlib.Path(temporary)
            stop = threading.Event()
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
                        return signal(.1, 100 + self.index)
                    return b''

            class Process:
                returncode = 0
                def __init__(self, index):
                    self.stdout = Stream(index)

                async def wait(self):
                    return 0

            async def start(*args, **_kwargs):
                commands.append(args)
                return Process(len(commands))

            session = SimpleNamespace(speaker_monitor='main.sink.monitor')
            session.audio = wave.open(str(root / 'mic.wav'), 'wb')
            session.speaker_audio = wave.open(str(root / 'speaker.wav'), 'wb')
            for audio in (session.audio, session.speaker_audio):
                audio.setnchannels(1)
                audio.setsampwidth(2)
                audio.setframerate(meeting.RATE)
            dictation = app.Dictation.__new__(app.Dictation)
            dictation.audio_proc = dictation.speaker_proc = None
            with patch('app.asyncio.create_subprocess_exec', side_effect=start), \
                 patch('app.GLib.idle_add'):
                mic, speaker = asyncio.run(dictation._capture_meeting(session, stop))
            session.audio.close()
            session.speaker_audio.close()
            self.assertNotEqual(mic, speaker)
            self.assertEqual(len(mic), len(speaker))
            self.assertTrue(any('--device=main.sink.monitor' in args for args in commands))
            with wave.open(str(root / 'speaker.wav')) as audio:
                self.assertEqual(audio.getnframes(), meeting.RATE // 10)


if __name__ == '__main__':
    unittest.main()

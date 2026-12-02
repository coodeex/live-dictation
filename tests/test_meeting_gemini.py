import json
import pathlib
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import gemini_api
import meeting
import meeting_gemini


class MeetingGeminiTest(unittest.TestCase):
    def test_part_plan_has_bounded_files_and_contiguous_keep_windows(self):
        parts = meeting_gemini.part_plan(94 * 60 + 5)
        self.assertEqual(len(parts), 5)
        self.assertLessEqual(max(part['duration_seconds'] for part in parts), 1200)
        self.assertEqual(parts[0]['keep_start_seconds'], 0)
        self.assertEqual(parts[-1]['keep_end_seconds'], 94 * 60 + 5)
        for current, next_part in zip(parts, parts[1:]):
            self.assertEqual(current['keep_end_seconds'], next_part['keep_start_seconds'])
        api_parts = meeting_gemini.part_plan(
            94 * 60 + 5, meeting_gemini.API_PART_SECONDS,
            meeting_gemini.API_OVERLAP_SECONDS)
        self.assertEqual(len(api_parts), 20)
        self.assertLessEqual(max(part['duration_seconds'] for part in api_parts), 300)

    def test_merge_offsets_times_and_requires_explicit_speaker_mapping(self):
        with tempfile.TemporaryDirectory() as temp:
            session = pathlib.Path(temp)
            export = session / 'gemini'
            export.mkdir()
            manifest = {'parts': meeting_gemini.part_plan(90, part_seconds=60,
                                                            overlap_seconds=10)}
            (export / 'manifest.json').write_text(json.dumps(manifest))
            (export / 'speaker-map.json').write_text(json.dumps({
                'part-01': {'Speaker 1': 'Juha'},
                'part-02': {'Speaker 2': 'Juha'}}))
            (export / 'part-01.txt').write_text(
                '[00:03] Speaker 1: Hei.\n[00:54] Speaker 2: overlap.\n')
            (export / 'part-02.txt').write_text(
                '[00:02] Speaker 1: overlap.\n[00:08] Speaker 2: Hello.\n'
                '[00:34] Speaker 1: Done.\n')
            output = meeting_gemini.merge(session)
            self.assertIn('[00:00:03] Juha: Hei.', output)
            self.assertIn('[00:00:58] Juha: Hello.', output)
            self.assertIn('part-02 Speaker 1: Done.', output)
            self.assertEqual(output.count('overlap.'), 1)

    def test_api_prompt_output_becomes_timestamped_turns(self):
        response = {'candidates': [{'finishReason': 'STOP', 'content': {'parts': [
            {'text': '[00:03] Speaker 1: Moi kaikki.\n'
                     '[04:58] Speaker 2: Hello.\n'}]}}]}
        output, last = gemini_api.transcript_from_response(response)
        self.assertEqual(output, '[00:00:03] Speaker 1: Moi kaikki.\n'
                         '[00:04:58] Speaker 2: Hello.\n')
        self.assertEqual(last, 298)

    def test_inline_timestamps_keep_the_current_speaker(self):
        turns = meeting_gemini.parse_part(
            '[00:03] Speaker 1: Hello. [00:04] and then: more. '
            '[00:05] Speaker 2: Hi.\n')
        self.assertEqual([turn['local_seconds'] for turn in turns], [3, 4, 5])
        self.assertEqual([turn['speaker'] for turn in turns],
                         ['Speaker 1', 'Speaker 1', 'Speaker 2'])
        self.assertEqual(turns[1]['text'], 'and then: more.')

    def test_api_request_uses_audio_and_meeting_prompt(self):
        response = {'candidates': []}
        part = meeting_gemini.part_plan(90)[0]
        with patch.object(gemini_api, '_json_request', return_value=(response, {})) as request:
            self.assertIs(gemini_api.transcribe_file({
                'uri': 'https://example.test/file', 'mimeType': 'audio/mpeg'}, 'test', part),
                response)
        payload = request.call_args.kwargs['payload']
        self.assertIn('gemini-3.8-flash:generateContent', request.call_args.args[0])
        self.assertIn('Finnish and English', payload['contents'][0]['parts'][0]['text'])
        self.assertEqual(payload['contents'][0]['parts'][1]['file_data'], {
            'file_uri': 'https://example.test/file', 'mime_type': 'audio/mpeg'})

    def test_dedicated_fallback_preserves_speakers_and_time(self):
        response = {'steps': [{'content': [{'annotations': [
            {'type': 'word_info', 'text': 'Moi', 'speaker': 'spk:0',
             'start_offset': '2.0s', 'end_offset': '2.2s'},
            {'type': 'word_info', 'text': 'Hello.', 'speaker': 'spk:1',
             'start_offset': '4.0s', 'end_offset': '4.3s'},
        ]}]}]}
        text, last = gemini_api.transcript_from_dedicated(response)
        self.assertEqual(text, '[00:00:02] Speaker 1: Moi\n'
                         '[00:00:04] Speaker 2: Hello.\n')
        self.assertEqual(last, 4.3)

    def test_incomplete_prompted_response_uses_dedicated_fallback(self):
        with tempfile.TemporaryDirectory() as temp:
            session = pathlib.Path(temp)
            export = session / 'gemini'
            export.mkdir()
            segments = session / 'segments'
            segments.mkdir()
            (export / 'manifest.json').write_text(json.dumps({
                'parts': meeting_gemini.part_plan(300)}))
            (segments / 'turn-1.json').write_text(json.dumps({
                'start': 240, 'end': 252}))
            prompted = {'candidates': [{'finishReason': 'STOP', 'content': {
                'parts': [{'text': '[00:00] Speaker 1: Early words.'}]}}]}
            dedicated = {'steps': [{'content': [{'annotations': [{
                'type': 'word_info', 'text': 'Later.', 'speaker': 'spk:1',
                'start_offset': '250.0s', 'end_offset': '251.0s'}]}]}]}
            with patch.object(gemini_api, 'upload_audio', return_value={
                    'name': 'files/test', 'uri': 'https://example.test/audio'}), \
                 patch.object(gemini_api, 'transcribe_file', return_value=prompted), \
                 patch.object(gemini_api, 'transcribe_dedicated', return_value=dedicated), \
                 patch.object(gemini_api, 'delete_file') as delete:
                gemini_api.transcribe_parts(session, 'test-key', export_name='gemini')
            self.assertIn('Speaker 2: Later.', (export / 'part-01.txt').read_text())
            self.assertTrue((export / 'part-01-flash-incomplete.json').is_file())
            delete.assert_called_once_with('files/test', 'test-key')


if __name__ == '__main__':
    unittest.main()

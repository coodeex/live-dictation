import json
import pathlib
import sys
import tempfile
import unittest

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

    def test_api_word_annotations_become_timestamped_turns(self):
        response = {'steps': [{'content': [{'annotations': [
            {'type': 'word_info', 'text': 'Moi', 'speaker': 'spk_1',
             'start_offset': '0.5s', 'end_offset': '0.7s'},
            {'type': 'word_info', 'text': 'kaikki.', 'speaker': 'spk_1',
             'start_offset': '0.8s', 'end_offset': '1.1s'},
            {'type': 'word_info', 'text': 'Hello.', 'speaker': 'spk_2',
             'start_offset': '3.0s', 'end_offset': '3.5s'},
        ]}]}]}
        output, last = gemini_api.transcript_from_response(response)
        self.assertEqual(output, '[00:00:00] Speaker 1: Moi kaikki.\n'
                         '[00:00:03] Speaker 2: Hello.\n')
        self.assertEqual(last, 3.5)


if __name__ == '__main__':
    unittest.main()

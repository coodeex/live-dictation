"""Text cleanup retains raw evidence and can resume without repeat API calls."""
import json
import os
import pathlib
import sys
import tempfile
import unittest
from unittest.mock import patch

os.environ['LIVE_DICTATION_INSTANCE'] = 'dev'
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

import meeting_cleanup


class MeetingCleanupTests(unittest.TestCase):
    def test_boundary_turn_goes_to_window_containing_its_midpoint(self):
        turns = [(70, 100, 'Others', 'late speech'),
                 (10, 20, 'You', 'early speech')]
        parts = meeting_cleanup.windows(turns, [(77, 180)])
        self.assertEqual([item[3][0][3] for item in parts],
                         ['early speech', 'late speech'])
        self.assertTrue(parts[1][2])

    def test_clean_result_is_cached_and_raw_transcript_is_untouched(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = pathlib.Path(temporary)
            folder = root / 'segments'
            folder.mkdir()
            (root / 'transcript.txt').write_text('RAW TRANSCRIPT\n')
            for number, label, text in ((1, 'You', 'Hello there the meeting starts now.'),
                                        (2, 'Others', 'Hello, the meeting starts now.')):
                stem = folder / f'turn-{number:05d}-{label.lower()}-000001.0'
                stem.with_suffix('.json').write_text(json.dumps({
                    'start': 1.0, 'end': 5.0, 'label': label}))
                stem.with_suffix('.txt').write_text(text)
            calls = []
            def rewrite(prompt, source):
                calls.append(source)
                self.assertIn('identical digital audio', source)
                return '[00:01–00:05] Others: Hello there, the meeting starts now.'
            with patch('meeting_cleanup.meeting.digital_duplicate_ranges',
                       return_value=[(0, 5)]):
                first = meeting_cleanup.clean_session(root, rewrite)
                second = meeting_cleanup.clean_session(root, rewrite)
            self.assertEqual(first, second)
            self.assertEqual(len(calls), 1)
            self.assertEqual((root / 'transcript.txt').read_text(), 'RAW TRANSCRIPT\n')
            self.assertTrue((root / 'meeting-clean.txt').is_file())
            self.assertIn('[00:01] Unattributed:', first)


if __name__ == '__main__':
    unittest.main()

import os
import unittest
from unittest import mock

from subtitle_manager import (
    _build_translated_subtitles_from_batch_job,
    build_batch_media_url,
    find_active_batch_job_for_target,
    media_url_is_supported_for_batch_asr,
)


class BatchHelperTests(unittest.TestCase):
    def test_build_batch_media_url_uses_template(self):
        with mock.patch.dict(
            os.environ,
            {"GROQ_BATCH_MEDIA_URL_TEMPLATE": "https://media.example.com{path}"},
            clear=False,
        ):
            url = build_batch_media_url("/mnt/user/data/media/tv/Show Name/Episode 1.mp4")

        self.assertEqual(
            url,
            "https://media.example.com/mnt/user/data/media/tv/Show%20Name/Episode%201.mp4",
        )

    def test_media_url_extension_validation(self):
        self.assertTrue(media_url_is_supported_for_batch_asr("https://example.com/audio/file.m4a"))
        self.assertFalse(media_url_is_supported_for_batch_asr("https://example.com/video/file.mkv"))

    def test_find_active_batch_job_for_target(self):
        batch_state = {
            "jobs": [
                {"state": "failed", "target_nl_srt": "/media/a.nl.srt", "job_id": "old"},
                {"state": "submitted", "target_nl_srt": "/media/a.nl.srt", "job_id": "new"},
            ]
        }
        active = find_active_batch_job_for_target(batch_state, "//media//a.nl.srt")
        self.assertIsNotNone(active)
        self.assertEqual(active["job_id"], "new")

    def test_build_translated_subtitles_from_batch_job_applies_translations(self):
        job = {
            "job_id": "translation_1",
            "source_subtitles": [
                {"index": 1, "start": "00:00:00,000", "end": "00:00:01,000", "text": "Hello"},
                {"index": 2, "start": "00:00:01,100", "end": "00:00:02,000", "text": "World"},
            ],
            "request_ids": ["translation_1:0"],
            "ranges": [[0, 2]],
            "add_sign_off": False,
        }
        translated = _build_translated_subtitles_from_batch_job(
            job,
            {"translation_1:0": ["Hallo", "Wereld"]},
        )
        self.assertEqual(translated[0]["text"], "Hallo")
        self.assertEqual(translated[1]["text"], "Wereld")

    def test_build_translated_subtitles_from_batch_job_falls_back_to_source(self):
        job = {
            "job_id": "translation_2",
            "source_subtitles": [
                {"index": 1, "start": "00:00:00,000", "end": "00:00:01,000", "text": "Hello"},
                {"index": 2, "start": "00:00:01,100", "end": "00:00:02,000", "text": "World"},
            ],
            "request_ids": ["translation_2:0"],
            "ranges": [[0, 2]],
            "add_sign_off": False,
        }
        translated = _build_translated_subtitles_from_batch_job(
            job,
            {"translation_2:0": ["Only one item"]},
        )
        self.assertEqual(translated[0]["text"], "Hello")
        self.assertEqual(translated[1]["text"], "World")

    def test_build_translated_subtitles_preserves_timestamps_with_out_of_order_batch_rows(self):
        job = {
            "job_id": "translation_3",
            "source_subtitles": [
                {"index": 1, "start": "00:00:00,000", "end": "00:00:01,000", "text": "A"},
                {"index": 2, "start": "00:00:01,050", "end": "00:00:02,000", "text": "B"},
                {"index": 3, "start": "00:00:02,050", "end": "00:00:03,000", "text": "C"},
                {"index": 4, "start": "00:00:03,050", "end": "00:00:04,000", "text": "D"},
            ],
            "request_ids": ["translation_3:0", "translation_3:1"],
            "ranges": [[0, 2], [2, 4]],
            "add_sign_off": False,
        }
        # Simulates batch output returned in arbitrary order.
        translated = _build_translated_subtitles_from_batch_job(
            job,
            {
                "translation_3:1": ["C_nl", "D_nl"],
                "translation_3:0": ["A_nl", "B_nl"],
            },
        )

        self.assertEqual(
            [entry["start"] for entry in translated],
            ["00:00:00,000", "00:00:01,050", "00:00:02,050", "00:00:03,050"],
        )
        self.assertEqual(
            [entry["end"] for entry in translated],
            ["00:00:01,000", "00:00:02,000", "00:00:03,000", "00:00:04,000"],
        )
        self.assertEqual(
            [entry["text"] for entry in translated],
            ["A_nl", "B_nl", "C_nl", "D_nl"],
        )


if __name__ == "__main__":
    unittest.main()

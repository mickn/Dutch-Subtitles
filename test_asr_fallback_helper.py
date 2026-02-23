import unittest

from subtitle_manager import (
    _build_ffmpeg_audio_args,
    _get_ffmpeg_audio_codec,
    assess_transcript_density,
    groq_segments_to_srt,
    normalize_language_code,
)


class AsrHelperTests(unittest.TestCase):
    def test_normalize_language_code_aliases(self):
        self.assertEqual(normalize_language_code("eng"), "en")
        self.assertEqual(normalize_language_code("kor"), "ko")
        self.assertEqual(normalize_language_code(" dutch "), "nl")

    def test_assess_transcript_density_fails_on_low_count(self):
        subtitles = [{"index": 1}, {"index": 2}, {"index": 3}]
        ok, reason = assess_transcript_density(
            subtitles,
            duration_seconds=1800,
            min_entries=25,
            min_entries_per_minute=0.5,
        )
        self.assertFalse(ok)
        self.assertIn("only 3 entries", reason)

    def test_assess_transcript_density_fails_on_low_density(self):
        subtitles = [{"index": i} for i in range(1, 21)]
        ok, reason = assess_transcript_density(
            subtitles,
            duration_seconds=3600,
            min_entries=5,
            min_entries_per_minute=0.5,
        )
        self.assertFalse(ok)
        self.assertIn("density", reason)

    def test_assess_transcript_density_passes_when_healthy(self):
        subtitles = [{"index": i} for i in range(1, 301)]
        ok, reason = assess_transcript_density(
            subtitles,
            duration_seconds=3600,
            min_entries=25,
            min_entries_per_minute=0.5,
        )
        self.assertTrue(ok)
        self.assertIn("healthy", reason)

    def test_codec_mapping_defaults_to_aac(self):
        self.assertEqual(_get_ffmpeg_audio_codec("m4a"), "aac")
        self.assertEqual(_get_ffmpeg_audio_codec("mp3"), "libmp3lame")
        self.assertEqual(_get_ffmpeg_audio_codec("wav"), "pcm_s16le")
        self.assertEqual(_get_ffmpeg_audio_codec("unknown-format"), "aac")

    def test_audio_args_add_bitrate_for_lossy_codecs(self):
        self.assertIn("-b:a", _build_ffmpeg_audio_args("m4a", 48))
        self.assertNotIn("-b:a", _build_ffmpeg_audio_args("wav", 48))

    def test_groq_segments_to_srt_formats_output(self):
        srt = groq_segments_to_srt(
            [
                {"start": 0.0, "end": 1.2, "text": "Hello"},
                {"start": 1.3, "end": 2.0, "text": "World"},
            ]
        )
        self.assertIn("00:00:00,000 --> 00:00:01,200", srt)
        self.assertIn("Hello", srt)
        self.assertIn("World", srt)


if __name__ == "__main__":
    unittest.main()

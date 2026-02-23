import os
import subprocess
import tempfile
import unittest
from unittest import mock

from subtitle_manager import maybe_sync_subtitle_with_ffsubsync


class FfsubsyncHelperTests(unittest.TestCase):
    def setUp(self):
        self.env_patcher = mock.patch.dict(os.environ, {}, clear=False)
        self.env_patcher.start()

    def tearDown(self):
        self.env_patcher.stop()

    def test_returns_original_when_disabled(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            video_path = os.path.join(temp_dir, "video.mkv")
            subtitle_path = os.path.join(temp_dir, "source.srt")

            with open(video_path, "wb") as handle:
                handle.write(b"fake")
            with open(subtitle_path, "w", encoding="utf-8") as handle:
                handle.write("1\n00:00:00,000 --> 00:00:01,000\nHello\n")

            os.environ["ENABLE_FFSUBSYNC"] = "false"

            with mock.patch("subtitle_manager.subprocess.run") as run_mock:
                result_path = maybe_sync_subtitle_with_ffsubsync(video_path, subtitle_path)

            self.assertEqual(result_path, subtitle_path)
            run_mock.assert_not_called()

    def test_replaces_subtitle_content_when_sync_succeeds(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            video_path = os.path.join(temp_dir, "video.mkv")
            subtitle_path = os.path.join(temp_dir, "source.srt")

            with open(video_path, "wb") as handle:
                handle.write(b"fake")
            with open(subtitle_path, "w", encoding="utf-8") as handle:
                handle.write("1\n00:00:00,000 --> 00:00:01,000\nOriginal\n")

            os.environ["ENABLE_FFSUBSYNC"] = "true"
            os.environ["FFSUBSYNC_EXECUTABLE"] = "ffsubsync"

            def fake_run(cmd, check, capture_output, text):
                output_path = cmd[cmd.index("-o") + 1]
                with open(output_path, "w", encoding="utf-8") as handle:
                    handle.write("1\n00:00:00,000 --> 00:00:01,000\nSynced\n")
                return subprocess.CompletedProcess(cmd, 0, "", "")

            with mock.patch("subtitle_manager.subprocess.run", side_effect=fake_run):
                result_path = maybe_sync_subtitle_with_ffsubsync(video_path, subtitle_path)

            with open(subtitle_path, "r", encoding="utf-8") as handle:
                content = handle.read()

            self.assertEqual(result_path, subtitle_path)
            self.assertIn("Synced", content)

    def test_keeps_original_when_sync_command_fails(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            video_path = os.path.join(temp_dir, "video.mkv")
            subtitle_path = os.path.join(temp_dir, "source.srt")

            with open(video_path, "wb") as handle:
                handle.write(b"fake")
            with open(subtitle_path, "w", encoding="utf-8") as handle:
                handle.write("1\n00:00:00,000 --> 00:00:01,000\nOriginal\n")

            os.environ["ENABLE_FFSUBSYNC"] = "true"

            with mock.patch(
                "subtitle_manager.subprocess.run",
                side_effect=subprocess.CalledProcessError(
                    returncode=1,
                    cmd=["ffsubsync"],
                    stderr="sync failed",
                ),
            ):
                result_path = maybe_sync_subtitle_with_ffsubsync(video_path, subtitle_path)

            with open(subtitle_path, "r", encoding="utf-8") as handle:
                content = handle.read()

            self.assertEqual(result_path, subtitle_path)
            self.assertIn("Original", content)


if __name__ == "__main__":
    unittest.main()

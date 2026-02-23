#!/usr/bin/env python3
"""
Direct test of Parakeet transcription on a single FTP file.
This downloads a file, transcribes it with Parakeet, translates to Dutch, and uploads the result.
"""
import os
import sys
import tempfile
from ftplib import FTP
from dotenv import load_dotenv
import logging

# Import functions from subtitle_manager
from subtitle_manager import (
    process_with_parakeet_and_upload,
    download_video_file,
    str_to_bool,
    file_exists
)

# Set up logging
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(levelname)s - %(message)s',
    handlers=[logging.StreamHandler()]
)
logger = logging.getLogger(__name__)

def main():
    # Load environment variables
    load_dotenv()

    ftp_host = os.getenv("FTP_HOST")
    ftp_user = os.getenv("FTP_USER")
    ftp_pass = os.getenv("FTP_PASS")
    openai_api_key = os.getenv("OPENAI_API_KEY")
    chunk_minutes = int(os.getenv("WHISPER_CHUNK_MINUTES", "15"))

    parakeet_config = {
        "model_id": os.getenv("PARAKEET_MLX_MODEL", "mlx-community/parakeet-tdt-0.6b-v3"),
        "cache_dir": os.getenv("PARAKEET_CACHE_DIR") or None,
        "overlap_seconds": float(os.getenv("PARAKEET_OVERLAP_SECONDS", "15")),
        "highlight_words": str_to_bool(os.getenv("PARAKEET_HIGHLIGHT_WORDS"), False),
        "add_sign_off": str_to_bool(os.getenv("PARAKEET_ADD_SIGN_OFF"), True),
    }

    # Test file from tracking database (one without embedded subtitles)
    test_video_path = "/mnt/user/data/media/tv/A Bit of Fry & Laurie/A Bit of Fry & Laurie - S01E02 - Episode 2 Bluray-576p.MKV"
    base_path = os.path.splitext(test_video_path)[0]
    nl_srt_path = f"{base_path}.nl.srt"

    logger.info("=" * 80)
    logger.info("TESTING PARAKEET TRANSCRIPTION ON FTP FILE")
    logger.info("=" * 80)
    logger.info(f"File: {os.path.basename(test_video_path)}")
    logger.info(f"Model: {parakeet_config['model_id']}")
    logger.info("")

    # Connect to FTP
    logger.info("Connecting to FTP server...")
    ftp = FTP(ftp_host)
    ftp.login(ftp_user, ftp_pass)
    logger.info(f"Connected to {ftp_host}")
    logger.info("")

    # Check if Dutch subtitle already exists
    if file_exists(ftp, nl_srt_path):
        logger.info(f"Dutch subtitle already exists: {nl_srt_path}")
        logger.info("Skipping to avoid overwriting existing subtitles.")
        logger.info("(Delete the .nl.srt file on FTP if you want to regenerate)")
        ftp.quit()
        return

    # Download the video
    with tempfile.NamedTemporaryFile(delete=False, suffix=".mkv") as temp_video:
        temp_video_path = temp_video.name
        temp_video.close()

    logger.info("Downloading video file from FTP...")
    logger.info(f"This may take a while depending on file size...")
    if not download_video_file(ftp, test_video_path, temp_video_path):
        logger.error("Failed to download video file")
        ftp.quit()
        return

    logger.info(f"Downloaded to: {temp_video_path}")
    file_size_mb = os.path.getsize(temp_video_path) / (1024 * 1024)
    logger.info(f"File size: {file_size_mb:.1f} MB")
    logger.info("")

    # Process with Parakeet
    logger.info("Starting Parakeet transcription and translation pipeline...")
    logger.info("-" * 80)
    success = process_with_parakeet_and_upload(
        temp_video_path,
        ftp,
        nl_srt_path,
        chunk_minutes,
        openai_api_key,
        parakeet_config,
    )

    # Clean up
    os.unlink(temp_video_path)
    ftp.quit()

    if success:
        logger.info("")
        logger.info("=" * 80)
        logger.info("✅ TEST SUCCESSFUL!")
        logger.info("=" * 80)
        logger.info(f"Dutch subtitle uploaded to: {nl_srt_path}")
        logger.info("")
        logger.info("The Parakeet transcription and translation pipeline is working correctly!")
    else:
        logger.error("")
        logger.error("=" * 80)
        logger.error("❌ TEST FAILED")
        logger.error("=" * 80)
        logger.error("Check the logs above for details")

if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""
Test script for Parakeet transcription and Dutch translation pipeline.
This script tests the core functionality without requiring FTP.
"""
import os
import sys
import tempfile
import logging
from dotenv import load_dotenv

# Import functions from subtitle_manager
from subtitle_manager import (
    generate_subtitles_with_parakeet_mlx,
    parse_srt,
    translate_with_gpt4o,
    format_srt,
    str_to_bool
)

# Set up logging
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(levelname)s - %(message)s',
    handlers=[logging.StreamHandler()]
)
logger = logging.getLogger(__name__)

def test_parakeet_pipeline(test_file_path):
    """Test the complete Parakeet transcription and translation pipeline."""

    # Load environment variables
    load_dotenv()

    openai_api_key = os.getenv("OPENAI_API_KEY")
    if not openai_api_key:
        logger.error("OPENAI_API_KEY not found in .env file")
        return False

    # Parakeet configuration from environment or defaults
    parakeet_config = {
        "model_id": os.getenv("PARAKEET_MLX_MODEL", "mlx-community/parakeet-tdt-0.6b-v3"),
        "cache_dir": os.getenv("PARAKEET_CACHE_DIR") or None,
        "overlap_seconds": float(os.getenv("PARAKEET_OVERLAP_SECONDS", "15")),
        "highlight_words": str_to_bool(os.getenv("PARAKEET_HIGHLIGHT_WORDS"), False),
        "add_sign_off": str_to_bool(os.getenv("PARAKEET_ADD_SIGN_OFF"), True),
    }
    chunk_minutes = int(os.getenv("WHISPER_CHUNK_MINUTES", "15"))

    logger.info("=" * 80)
    logger.info("TESTING PARAKEET TRANSCRIPTION PIPELINE")
    logger.info("=" * 80)
    logger.info(f"Test file: {test_file_path}")
    logger.info(f"Model: {parakeet_config['model_id']}")
    logger.info("")

    # Step 1: Transcribe with Parakeet
    logger.info("STEP 1: Transcribing audio with Parakeet...")
    logger.info("-" * 80)

    srt_content = generate_subtitles_with_parakeet_mlx(
        test_file_path,
        model_id=parakeet_config["model_id"],
        cache_dir=parakeet_config["cache_dir"],
        chunk_minutes=chunk_minutes,
        overlap_seconds=parakeet_config["overlap_seconds"],
        highlight_words=parakeet_config["highlight_words"],
    )

    if not srt_content:
        logger.error("❌ Transcription failed - no content returned")
        return False

    logger.info("✓ Transcription successful!")
    logger.info("")

    # Step 2: Parse the SRT
    logger.info("STEP 2: Parsing SRT content...")
    logger.info("-" * 80)

    subtitles = parse_srt(srt_content)
    if not subtitles:
        logger.error("❌ Failed to parse SRT content")
        logger.debug(f"Raw SRT content:\n{srt_content[:500]}...")
        return False

    logger.info(f"✓ Parsed {len(subtitles)} subtitle entries")
    logger.info("")

    # Display sample of English transcription
    logger.info("ENGLISH TRANSCRIPTION SAMPLE (first 3 entries):")
    logger.info("-" * 80)
    for i, sub in enumerate(subtitles[:3], 1):
        logger.info(f"{i}. [{sub['start']} --> {sub['end']}]")
        logger.info(f"   {sub['text']}")
        logger.info("")

    # Step 3: Translate to Dutch
    logger.info("STEP 3: Translating to Dutch with GPT-4o-mini...")
    logger.info("-" * 80)

    translated_subtitles = translate_with_gpt4o(subtitles, openai_api_key)

    if not translated_subtitles:
        logger.error("❌ Translation failed")
        return False

    logger.info(f"✓ Translation successful! Got {len(translated_subtitles)} translated entries")
    logger.info("")

    # Display sample of Dutch translation
    logger.info("DUTCH TRANSLATION SAMPLE (first 3 entries):")
    logger.info("-" * 80)
    for i, sub in enumerate(translated_subtitles[:3], 1):
        logger.info(f"{i}. [{sub['start']} --> {sub['end']}]")
        logger.info(f"   {sub['text']}")
        logger.info("")

    # Step 4: Format and save
    logger.info("STEP 4: Formatting final SRT...")
    logger.info("-" * 80)

    final_srt = format_srt(translated_subtitles)

    # Save to file
    output_path = test_file_path.rsplit('.', 1)[0] + '.nl.srt'
    with open(output_path, 'w', encoding='utf-8') as f:
        f.write(final_srt)

    logger.info(f"✓ Saved Dutch subtitles to: {output_path}")
    logger.info("")

    # Summary
    logger.info("=" * 80)
    logger.info("TEST SUMMARY")
    logger.info("=" * 80)
    logger.info(f"✓ Transcription: SUCCESS ({len(subtitles)} entries)")
    logger.info(f"✓ Translation: SUCCESS ({len(translated_subtitles)} entries)")
    logger.info(f"✓ Output file: {output_path}")
    logger.info("")
    logger.info("COMPARISON (English vs Dutch):")
    logger.info("-" * 80)
    for i in range(min(3, len(subtitles))):
        logger.info(f"Entry {i+1}:")
        logger.info(f"  EN: {subtitles[i]['text']}")
        logger.info(f"  NL: {translated_subtitles[i]['text']}")
        logger.info("")

    logger.info("=" * 80)
    logger.info("✅ ALL TESTS PASSED!")
    logger.info("=" * 80)

    return True

if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("Usage: python test_parakeet.py <path_to_media_file>")
        print("\nExample:")
        print("  python test_parakeet.py /path/to/video.mp4")
        print("  python test_parakeet.py /path/to/audio.wav")
        sys.exit(1)

    test_file = sys.argv[1]

    if not os.path.exists(test_file):
        logger.error(f"File not found: {test_file}")
        sys.exit(1)

    success = test_parakeet_pipeline(test_file)
    sys.exit(0 if success else 1)

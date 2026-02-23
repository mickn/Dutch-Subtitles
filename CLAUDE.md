# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

Automated Dutch subtitle generation system that processes media files from an FTP server. The system prioritizes existing subtitles, translates English subtitles when available, or generates new Dutch subtitles by transcribing audio with Groq Whisper and then translating with a Groq chat model.

## Commands

```bash
# Setup Python environment
python3 -m venv .venv
source .venv/bin/activate
pip install python-dotenv groq ffsubsync

# Run the subtitle manager
python subtitle_manager.py                     # Default run
python subtitle_manager.py --env custom.env    # Custom env file
python subtitle_manager.py --disable-asr       # Translation only mode (no ASR)
```

## Architecture

The system (`subtitle_manager.py`) follows a three-tier processing hierarchy:

1. **Subtitle Detection** - Checks for existing Dutch subtitles (`.nl.srt`)
2. **Translation Pipeline** - Translates embedded/external English subtitles with Groq chat
3. **ASR Pipeline** - Extracts audio with `ffmpeg`, chunks it, transcribes with Groq Whisper, then translates to Dutch

Key architectural decisions:
- **Groq-only inference**: Both ASR and translation run on Groq APIs.
- **Batch-first scheduler flow**: Pending Groq Batch jobs are polled first on every run.
- **Idempotent async jobs**: `subgen-data/groq_batch_state.json` prevents duplicate batch submission for the same target `.nl.srt`.
- **Chunked audio upload fallback**: When Batch ASR URL mode is unavailable, local audio is chunked and transcribed synchronously.
- **Network resilience**: FTP operations auto-reconnect and retry on broken pipes.
- **State tracking**: `no_subtitle_videos.json` tracks videos without embedded subtitles to avoid repeated checks.

## Environment Configuration

Required variables:

```bash
# FTP Server Connection
FTP_HOST=your_ftp_host
FTP_USER=your_ftp_username
FTP_PASS=your_ftp_password

# Groq API
GROQ_API_KEY=your_groq_api_key
```

Common optional variables:

```bash
MEDIA_DIRS=/mnt/user/data/media/tv/,/mnt/user/data/media/movies/

# Translation model
GROQ_TRANSLATION_MODEL=openai/gpt-oss-120b

# Batch controls
GROQ_USE_BATCH=true
GROQ_USE_BATCH_TRANSLATION=true
GROQ_USE_BATCH_TRANSCRIPTION=true
GROQ_BATCH_COMPLETION_WINDOW=24h
GROQ_BATCH_STATE_PATH=/Users/mick/Projects/dutch-subtitles/subgen-data/groq_batch_state.json
GROQ_BATCH_FALLBACK_TO_SYNC=true
GROQ_BATCH_MEDIA_URL_TEMPLATE=        # optional; required for Batch ASR URL mode

# ASR model
GROQ_TRANSCRIPTION_MODEL=whisper-large-v3-turbo
GROQ_TRANSCRIPTION_LANGUAGE=        # optional language hint (en, ko, etc.)

# Audio extraction/chunking
GROQ_AUDIO_FORMAT=m4a               # flac, mp3, mp4, mpeg, mpga, m4a, ogg, wav, webm
GROQ_AUDIO_MAX_UPLOAD_MB=19.5
GROQ_AUDIO_CHUNK_SECONDS=600
GROQ_AUDIO_CHUNK_OVERLAP_SECONDS=0
GROQ_AUDIO_SAMPLE_RATE_HZ=16000
GROQ_AUDIO_CHANNELS=1
GROQ_AUDIO_BITRATE_KBPS=48

# Subtitle quality/sign-off
ASR_ADD_SIGN_OFF=true
ASR_MIN_SUBTITLE_ENTRIES=25
ASR_MIN_ENTRIES_PER_MINUTE=0.5

# Optional subtitle timing correction
ENABLE_FFSUBSYNC=true
FFSUBSYNC_EXECUTABLE=ffsubsync
```

## Processing Flow

1. Scan configured FTP directories for video files.
2. Skip files that already have `.nl.srt`.
3. Prefer existing subtitles:
   - Embedded Dutch subtitle track
   - Embedded English subtitle track (then translate)
   - External English subtitle files (then translate)
4. If no subtitles exist:
   - Download video
   - Extract audio with `ffmpeg`
   - Chunk audio and transcribe each chunk with Groq Whisper (`response_format=verbose_json`)
   - Merge chunk segments and create SRT
   - Translate to Dutch with Groq chat
   - Upload `.nl.srt` back to FTP

When Batch mode is enabled:
- Translation is submitted via Groq Batch API and finalized asynchronously in later runs.
- ASR uses Batch API only if `GROQ_BATCH_MEDIA_URL_TEMPLATE` yields a Groq-retrievable URL (Batch ASR requires `url`).
- If Batch ASR URL mode is unavailable, the script falls back to synchronous ASR (configurable via `GROQ_BATCH_FALLBACK_TO_SYNC`).

## Dependencies

- **System**: `ffmpeg`, `ffprobe`
- **Python**: `python-dotenv`, `groq`, `ffsubsync` (optional)
- **External APIs**: Groq audio transcription + Groq chat completions

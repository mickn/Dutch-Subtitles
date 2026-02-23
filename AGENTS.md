# Dutch Subtitles Operational Notes

## Translation model default
- Default translation model is `openai/gpt-oss-120b` via Groq.
- Code fallback is set in `subtitle_manager.py`.
- Environment override is set in `.env` via:
  - `GROQ_TRANSLATION_MODEL="openai/gpt-oss-120b"`
- Translation output is enforced as JSON-array format per batch with automatic retries on parse/count mismatch.
- Controls:
  - `GROQ_TRANSLATION_BATCH_SIZE=25`
  - `GROQ_TRANSLATION_MAX_WORKERS=6`
  - `GROQ_TRANSLATION_MAX_RETRIES=3`
  - `GROQ_REASONING_EFFORT=low`

## Groq Batch pipeline (async + idempotent)
- Batch mode is enabled by default for scheduled runs.
- Controls:
  - `GROQ_USE_BATCH=true`
  - `GROQ_USE_BATCH_TRANSLATION=true`
  - `GROQ_USE_BATCH_TRANSCRIPTION=true`
  - `GROQ_BATCH_COMPLETION_WINDOW=24h`
  - `GROQ_BATCH_STATE_PATH=/Users/mick/Projects/dutch-subtitles/subgen-data/groq_batch_state.json`
  - `GROQ_BATCH_FALLBACK_TO_SYNC=true`
- Behavior:
  - Every run first polls pending batch jobs and applies completed results.
  - Each target `.nl.srt` is de-duplicated via batch-state tracking.
  - If a pending batch exists for a target subtitle file, the video is skipped to avoid duplicate submissions.
- Batch ASR requirement:
  - Groq Batch ASR needs a retrievable media URL (`url` field). Local file upload (`file`) is not supported in Batch.
  - Set `GROQ_BATCH_MEDIA_URL_TEMPLATE` to map FTP paths to reachable URLs.
  - If no valid URL template is configured (or extension unsupported), ASR falls back to synchronous Groq ASR.

## ffsubsync timing correction
- `ffsubsync` is used before translation when source subtitles are English and a local video file is available.
- This syncs source subtitle timing to the original audio before text is translated to Dutch.
- Controls:
  - `ENABLE_FFSUBSYNC=true|false` (default behavior is enabled)
  - `FFSUBSYNC_EXECUTABLE` (set to an absolute path in launchd contexts)
- If `ffsubsync` is missing or fails, the pipeline falls back to original timings.

## ASR backend (Groq Whisper)
- Parakeet and faster-whisper have been removed from the production transcription pipeline.
- Default ASR model is `whisper-large-v3-turbo` via Groq.
- Controls:
  - `GROQ_TRANSCRIPTION_MODEL=whisper-large-v3-turbo`
  - `GROQ_TRANSCRIPTION_LANGUAGE=` (optional language hint, e.g. `en`, `ko`)
  - `GROQ_AUDIO_FORMAT=m4a` (supported: `flac`, `mp3`, `mp4`, `mpeg`, `mpga`, `m4a`, `ogg`, `wav`, `webm`)
  - `GROQ_AUDIO_CHUNK_SECONDS=600`
  - `GROQ_AUDIO_CHUNK_OVERLAP_SECONDS=0`
  - `GROQ_AUDIO_MAX_UPLOAD_MB=19.5` (conservative ceiling to stay under Groq upload limits)
  - `GROQ_AUDIO_SAMPLE_RATE_HZ=16000`
  - `GROQ_AUDIO_CHANNELS=1`
  - `GROQ_AUDIO_BITRATE_KBPS=48`
  - `ASR_ADD_SIGN_OFF=true`
  - `ASR_MIN_SUBTITLE_ENTRIES=25`
  - `ASR_MIN_ENTRIES_PER_MINUTE=0.5`

## Throughput note
- The largest latency is usually FTP transfer of multi-GB source video files.
- Groq inference is fast, but end-to-end time is still often dominated by remote download + occasional FTP reconnects + chunk upload time.

## Python environment for ASR
- Use `.venv`, not `venv`, for production runs.
- `groq` is installed in `.venv`.

## Launchd scheduler
- LaunchAgent label: `com.mick.subtitle_scheduler`
- Installed plist path: `~/Library/LaunchAgents/com.mick.subtitle_scheduler.plist`
- Repo plist path: `launchd/com.mick.subtitle_scheduler.plist`
- Python path in plist should be:
  - `/Users/mick/Projects/dutch-subtitles/.venv/bin/python3`

## Quick scheduler commands
- Disable now (persistent across login/reboot):
  - `launchctl disable gui/$(id -u)/com.mick.subtitle_scheduler`
  - `launchctl bootout gui/$(id -u) ~/Library/LaunchAgents/com.mick.subtitle_scheduler.plist`
- Enable quickly:
  - `launchctl enable gui/$(id -u)/com.mick.subtitle_scheduler`
  - `launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.mick.subtitle_scheduler.plist`
  - `launchctl kickstart -k gui/$(id -u)/com.mick.subtitle_scheduler`
- Check status:
  - `launchctl list | rg com.mick.subtitle_scheduler`

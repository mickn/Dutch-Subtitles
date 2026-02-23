#!/usr/bin/env python3
import argparse
import logging
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

DEFAULT_INTERVAL_SECONDS = 300  # 5 minutes
SCRIPT_DIR = Path(__file__).resolve().parent
SUBTITLE_SCRIPT = SCRIPT_DIR / "subtitle_manager.py"


def parse_args():
    parser = argparse.ArgumentParser(
        description=(
            "Run subtitle_manager.py on a fixed interval while preventing overlapping executions. "
            "Forward additional arguments to subtitle_manager.py after '--'."
        )
    )
    parser.add_argument(
        "--interval-seconds",
        type=int,
        default=int(os.getenv("SUBTITLE_MANAGER_INTERVAL_SECONDS", DEFAULT_INTERVAL_SECONDS)),
        help="Seconds between run start attempts (default: 300).",
    )
    parser.add_argument(
        "--log-file",
        default=str(SCRIPT_DIR / "subtitle_scheduler.log"),
        help="Optional log file path (default: subtitle_scheduler.log next to this script).",
    )
    parser.add_argument(
        "subtitle_args",
        nargs=argparse.REMAINDER,
        help="Arguments forwarded to subtitle_manager.py. Prefix with '--' to separate them.",
    )
    return parser.parse_args()


def configure_logging(log_file_path: str):
    handlers = [logging.StreamHandler()]
    if log_file_path:
        handlers.append(logging.FileHandler(log_file_path))

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s - %(levelname)s - %(message)s",
        handlers=handlers,
    )


def run_subtitle_manager(forward_args):
    cmd = [sys.executable, str(SUBTITLE_SCRIPT)]
    if forward_args and forward_args[0] == "--":
        forward_args = forward_args[1:]
    cmd.extend(forward_args)
    logging.info("Launching subtitle_manager: %s", " ".join(cmd))
    result = subprocess.run(cmd, check=False)
    if result.returncode == 0:
        logging.info("subtitle_manager completed successfully.")
    else:
        logging.error("subtitle_manager exited with code %s.", result.returncode)


def sleep_with_interrupts(seconds, stop_flag):
    end_time = time.monotonic() + seconds
    while not stop_flag["stop"]:
        remaining = end_time - time.monotonic()
        if remaining <= 0:
            return
        time.sleep(min(1.0, remaining))


def main():
    args = parse_args()
    if not SUBTITLE_SCRIPT.exists():
        raise SystemExit(f"subtitle_manager.py not found at {SUBTITLE_SCRIPT}")

    configure_logging(args.log_file)
    logging.info("Starting subtitle scheduler with %s-second interval.", args.interval_seconds)

    stop_flag = {"stop": False}

    def _handle_signal(signum, _frame):
        logging.info("Received signal %s, shutting down after current run.", signum)
        stop_flag["stop"] = True

    signal.signal(signal.SIGINT, _handle_signal)
    signal.signal(signal.SIGTERM, _handle_signal)

    try:
        while not stop_flag["stop"]:
            start_time = time.monotonic()
            run_subtitle_manager(args.subtitle_args)
            if stop_flag["stop"]:
                break
            elapsed = time.monotonic() - start_time
            wait_seconds = max(0, args.interval_seconds - elapsed)
            if wait_seconds:
                logging.info("Sleeping %.1f seconds before the next run.", wait_seconds)
                sleep_with_interrupts(wait_seconds, stop_flag)
    finally:
        logging.info("Subtitle scheduler stopped.")


if __name__ == "__main__":
    main()

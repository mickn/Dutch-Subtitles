#!/usr/bin/env python3
"""Quick script to list FTP directory contents."""
import os
from ftplib import FTP
from dotenv import load_dotenv

load_dotenv()

ftp_host = os.getenv("FTP_HOST")
ftp_user = os.getenv("FTP_USER")
ftp_pass = os.getenv("FTP_PASS")
media_dir = os.getenv("MEDIA_DIRS", "").split(",")[0]

ftp = FTP(ftp_host)
ftp.login(ftp_user, ftp_pass)

print(f"\nListing contents of: {media_dir}")
print("=" * 80)
try:
    files = []
    ftp.dir(media_dir, files.append)
    for f in files:
        print(f)
    print(f"\nTotal items: {len(files)}")
except Exception as e:
    print(f"Error: {e}")

ftp.quit()

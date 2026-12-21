import os
# Legacy suites simulate "reply due" by calling process-due right
# after sending; zero first-letter delay keeps that meaning. The
# production 1-hour slow-letter delay is covered explicitly in
# test_slow_reply.py, which overrides this per-test.
os.environ.setdefault("PENPAL_FIRST_REPLY_DELAY_SECONDS", "0")
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

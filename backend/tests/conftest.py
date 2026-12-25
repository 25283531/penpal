import os
# Legacy suites simulate "reply due" by calling process-due right
# after sending; zero first-letter delay keeps that meaning. The
# production 1-hour slow-letter delay is covered explicitly in
# test_slow_reply.py, which overrides this per-test.
os.environ.setdefault("PENPAL_FIRST_REPLY_DELAY_SECONDS", "0")
# Legacy suites also call process-due several times in a row for
# one account (simulating days passing by backdating rows); the
# production per-account 60s manual-trigger cooldown would 429
# those simulated later calls. Disable it by default here; the
# cooldown itself is covered explicitly in
# test_prelaunch_b_ops.py, which re-enables it per-test.
os.environ.setdefault("PENPAL_PROCESS_DUE_COOLDOWN_SECONDS", "0")
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

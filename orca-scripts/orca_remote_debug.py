"""The legacy plugin's debug log, shared by its modules."""

import os
import time

LOG_PATH = os.path.expanduser("~/.local/share/orca/orca-remote-debug.log")
MAX_BYTES = 1024 * 1024


def dbg(msg):
    """Append a line. A full log becomes ".old", so at most two are kept.

    Never pass keys, spoken text or the channel key.
    """
    try:
        if os.path.exists(LOG_PATH) and os.path.getsize(LOG_PATH) > MAX_BYTES:
            os.replace(LOG_PATH, LOG_PATH + ".old")
        fd = os.open(LOG_PATH, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(fd, "a") as f:
            f.write("[%.3f] %s\n" % (time.time(), msg))
    except Exception:
        pass

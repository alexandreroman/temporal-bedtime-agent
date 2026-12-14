from __future__ import annotations

import os
from datetime import timedelta

from dotenv import load_dotenv

load_dotenv()

WEBUI_HOST: str = os.environ.get("WEBUI_HOST", "0.0.0.0")
WEBUI_PORT: int = int(os.environ.get("WEBUI_PORT", "8000"))

# Server-side execution timeout of every story session: the Temporal server
# closes the workflow (status TIMED_OUT) once it elapses, even if the user
# abandoned the conversation, so sessions never linger on the server.
SESSION_TIMEOUT: timedelta = timedelta(
    minutes=float(os.environ.get("SESSION_TIMEOUT_MINUTES", "30"))
)
if SESSION_TIMEOUT <= timedelta(0):
    # A zero timeout would mean no timeout at all to Temporal.
    raise ValueError("SESSION_TIMEOUT_MINUTES must be a positive number of minutes")

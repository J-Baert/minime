"""Append-only log of every call that sends data to a service outside the machine."""

from __future__ import annotations

import json
from datetime import datetime

from minime.paths import DataLayout, append_text_inside


def log_external_call(layout: DataLayout, *, service: str, subject: str, at: datetime) -> None:
    """Record one external call as a JSON line in ``state/external-calls.log``.

    Args:
        layout: The data folder.
        service: The ``external_services`` switch that allowed the call.
        subject: What was sent, e.g. the absolute path of the source file.
        at: When the call was made (aware).
    """
    line = json.dumps(
        {"time": at.isoformat(timespec="seconds"), "service": service, "subject": subject},
        ensure_ascii=False,
    )
    append_text_inside(layout.external_calls_log, line + "\n", root=layout.state)

"""
LLM outage alerts for Maintainers, driven by provider_health events.

The first "down" event emails the Maintainers with each provider's reason; an
outage still open after REMIND_AFTER_S sends a reminder on its next failure;
the "up" event closes it with a recovery email.

State is per process. A restart during an outage forgets it, so the next
failure alerts again.
"""
import threading
import time
from datetime import datetime
from typing import Dict, Optional

from core import config
from api.services import provider_health

logger = config.get_logger("api.services.llm_health")

REMIND_AFTER_S = 6 * 3600

_lock = threading.Lock()
_outage: Optional[Dict] = None   # {"since", "last_alert", "failures"}


def _send(subject: str, lines: list[str]) -> None:
    from core.email_service import send_maintainer_alert
    threading.Thread(target=send_maintainer_alert, args=(subject, lines), daemon=True,
                     name="llm-outage-alert").start()


def _stamp(ts: float) -> str:
    return datetime.fromtimestamp(ts, config.CAMPUS_TZ).strftime("%d %b %Y %H:%M:%S")


def on_provider_event(event: str, detail) -> None:
    global _outage
    now = time.time()
    if event == "down":
        with _lock:
            if _outage is None:
                _outage = {"since": now, "last_alert": now, "failures": 1}
                subject, intro = ("Chat LLMs unavailable: answering from the keyword fallback",
                                  "Every configured language model is failing.")
            else:
                _outage["failures"] += 1
                if now - _outage["last_alert"] < REMIND_AFTER_S:
                    return
                _outage["last_alert"] = now
                subject, intro = "Chat LLMs still unavailable", f"The outage that began {_stamp(_outage['since'])} is still open."
            failures = _outage["failures"]
        logger.error(f"LLM outage alert: {detail}")
        _send(subject, [intro, f"Failed calls so far: {failures}.",
                        *[f"{provider}: {reason}" for provider, reason in detail.items()]])
    elif event == "up":
        with _lock:
            if _outage is None:
                return
            outage, _outage = _outage, None
        minutes = int((now - outage["since"]) // 60)
        logger.info(f"LLM outage closed by {detail} after {minutes} min")
        _send("Chat LLMs recovered", [
            f"{detail} answered again at {_stamp(now)}.",
            f"The outage began {_stamp(outage['since'])} and lasted {minutes} min.",
            f"Failed calls during it: {outage['failures']}.",
        ])


def install() -> None:
    provider_health.subscribe(on_provider_event)


def reset() -> None:
    global _outage
    with _lock:
        _outage = None

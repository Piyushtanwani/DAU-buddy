"""
Health of the chat LLM providers, shared by every provider module.

Each provider registers itself with a check of whether it is configured. A
failure puts it in a COOLDOWN_S cooldown, during which chat skips it; after
the cooldown it gets one retry. A provider is up again only once a call
succeeds.

Listeners hear two events:
    ("down", reasons) — a failure left every configured provider failing;
                        sent again on each failure while that lasts
    ("up", provider)  — a provider answered after such an outage
`reasons` maps every registered provider to its last failure, or to
"not configured".
"""
import functools
import threading
import time
from typing import Callable, Dict, List, Optional

from core import config

logger = config.get_logger("api.services.provider_health")

COOLDOWN_S = 60.0

_lock = threading.Lock()
_providers: Dict[str, Dict] = {}   # name -> {"configured", "ok", "failed_at", "reason"}
_listeners: List[Callable[[str, object], None]] = []
_outage = False


def register(name: str, configured: Callable[[], bool]) -> None:
    with _lock:
        _providers.setdefault(name, {"ok": True, "failed_at": 0.0, "reason": ""})["configured"] = configured


def subscribe(listener: Callable[[str, object], None]) -> None:
    if listener not in _listeners:
        _listeners.append(listener)


def available(name: str) -> bool:
    """False only inside the cooldown that follows a failure."""
    with _lock:
        state = _providers[name]
        return state["ok"] or time.time() - state["failed_at"] >= COOLDOWN_S


def _reasons() -> Dict[str, str]:
    return {name: (s["reason"] if s["configured"]() else "not configured") for name, s in _providers.items()}


def failed(name: str, reason: str, started_at: Optional[float] = None) -> None:
    """Record a failure. For a call begun at `started_at`: a call that outlived
    a failure recorded for it, such as a timeout, says nothing about health now."""
    global _outage
    with _lock:
        state = _providers[name]
        if started_at is not None and state["failed_at"] > started_at:
            return
        state.update(ok=False, failed_at=time.time(), reason=reason)
        configured = [s for s in _providers.values() if s["configured"]()]
        outage = bool(configured) and not any(s["ok"] for s in configured)
        if outage:
            _outage = True
            reasons = _reasons()
    logger.warning(f"{name} failed ({reason}). Activating {COOLDOWN_S:.0f}s bypass cooldown.")
    if outage:
        _notify("down", reasons)


def succeeded(name: str, started_at: float) -> None:
    """A call begun at `started_at` returned. A call that outlived a failure
    recorded for it, such as a timeout, says nothing about health now."""
    global _outage
    with _lock:
        state = _providers[name]
        if state["failed_at"] > started_at:
            return
        state.update(ok=True, reason="")
        recovered, _outage = _outage, False
    if recovered:
        _notify("up", name)


def tracked(name: str):
    """Record each call's outcome: an exception is a failure, a return a success."""
    def wrap(fn):
        @functools.wraps(fn)
        def call(*args, **kwargs):
            started_at = time.time()
            try:
                result = fn(*args, **kwargs)
            except Exception as e:
                failed(name, f"{type(e).__name__}: {str(e)[:300]}", started_at)
                raise
            succeeded(name, started_at)
            return result
        return call
    return wrap


def _notify(event: str, detail) -> None:
    for listener in list(_listeners):
        try:
            listener(event, detail)
        except Exception:
            logger.exception(f"provider health listener failed on {event}")


def reset() -> None:
    global _outage
    with _lock:
        for state in _providers.values():
            state.update(ok=True, failed_at=0.0, reason="")
        _outage = False

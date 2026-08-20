"""letterapp - official Python client for letter.app.

Two modes, mirroring @letterapp/node:

- Long-running server (default): ``identify`` / ``group`` / ``track`` enqueue
  calls that a background daemon thread auto-batches and flushes every 100ms or
  50 events, retrying with exponential backoff. Call ``close()`` (or use the
  client as a context manager) before the process exits so nothing is lost.
- Serverless (Lambda, Cloud Functions): pass ``flush_at=1`` and call
  ``flush()`` at the end of each invocation, since there is no background time.

``send`` (transactional email) sits outside that machinery: it always performs
the request and returns the result. Batching a password reset would be a bug,
not an optimization.
"""

from __future__ import annotations

import atexit
import json
import random
import threading
import time
import urllib.error
import urllib.request
import uuid
from datetime import date, datetime
from typing import Any, Callable, Dict, List, Optional, Union

__all__ = ["Letter", "LetterError"]

__version__ = "0.2.0"

DEFAULT_BASE_URL = "https://api.letter.app"

Traits = Dict[str, Any]
Timestamp = Union[datetime, date, str]


class LetterError(Exception):
    """Raised for client misconfiguration and non-retryable API errors.

    ``code`` is the API's machine-readable error code (``bad_request``,
    ``forbidden``, ...). ``reason`` is the finer-grained cause when a send was
    refused (``suppressed``, ``account_suspended``, ``email_quota_exceeded``,
    ``daily_cap``, ``billing_required``, ``provider_rejected``), which is what
    tells "this one recipient is unreachable" apart from "our account is
    blocked".
    """

    def __init__(
        self,
        message: str,
        status: Optional[int] = None,
        body: Optional[str] = None,
        payload: Optional[Dict[str, Any]] = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.body = body
        error = (payload or {}).get("error") or {}
        self.code: Optional[str] = error.get("code")
        self.reason: Optional[str] = error.get("reason")


class Letter:
    """A Letter ingestion client.

    Args:
        api_key: API key from Dashboard -> Settings -> API keys.
        base_url: API origin. Defaults to https://api.letter.app.
        flush_at: Flush after this many queued events. Default 50; set 1 for
            serverless.
        flush_interval: Seconds between background flushes. Default 0.1.
        max_retries: Max retry attempts per request. Default 3.
        timeout: Per-request socket timeout in seconds. Default 10.
        on_error: Callback invoked with transport-level errors raised in the
            background thread (where they cannot be raised to the caller).
    """

    def __init__(
        self,
        api_key: str,
        base_url: str = DEFAULT_BASE_URL,
        flush_at: int = 50,
        flush_interval: float = 0.1,
        max_retries: int = 3,
        timeout: float = 10.0,
        on_error: Optional[Callable[[Exception], None]] = None,
    ) -> None:
        if not api_key:
            raise LetterError("api_key is required")
        self.api_key = api_key
        self.base_url = (base_url or DEFAULT_BASE_URL).rstrip("/")
        self.flush_at = max(1, int(flush_at))
        self.flush_interval = float(flush_interval)
        self.max_retries = int(max_retries)
        self.timeout = float(timeout)
        self.on_error = on_error or (lambda err: print(f"[letter] {err}"))

        self._queue: List[Dict[str, Any]] = []
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._send_lock = threading.Lock()
        self._closed = False

        self._thread = threading.Thread(
            target=self._loop, name="letter-flusher", daemon=True
        )
        self._thread.start()
        atexit.register(self.close)

    # -- public API ---------------------------------------------------------

    def identify(
        self,
        user_id: str,
        email: Optional[str] = None,
        traits: Optional[Traits] = None,
        timezone: Optional[str] = None,
        timestamp: Optional[Timestamp] = None,
        message_id: Optional[str] = None,
    ) -> None:
        """Queue an identify call (creates or updates a contact)."""
        self._enqueue(
            _serialize_identify(
                user_id, email, traits, timezone, timestamp, message_id
            )
        )

    def group(
        self,
        user_id: str,
        account_id: str,
        name: Optional[str] = None,
        traits: Optional[Traits] = None,
        timestamp: Optional[Timestamp] = None,
        message_id: Optional[str] = None,
    ) -> None:
        """Queue a group call (associates a contact with an account)."""
        self._enqueue(
            _serialize_group(
                user_id, account_id, name, traits, timestamp, message_id
            )
        )

    def track(
        self,
        user_id: str,
        event: str,
        properties: Optional[Traits] = None,
        timestamp: Optional[Timestamp] = None,
        message_id: Optional[str] = None,
    ) -> None:
        """Queue a track call (records an event)."""
        self._enqueue(
            _serialize_track(user_id, event, properties, timestamp, message_id)
        )

    def send(
        self,
        to: str,
        subject: str,
        html: Optional[str] = None,
        text: Optional[str] = None,
        from_email: Optional[str] = None,
        from_name: Optional[str] = None,
        reply_to: Optional[str] = None,
        headers: Optional[Dict[str, str]] = None,
        tag: Optional[str] = None,
        metadata: Optional[Dict[str, str]] = None,
        idempotency_key: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Send one transactional email and return the result.

        Never queued: the call performs the request and returns once the
        provider has accepted the message. The returned dict carries ``id``,
        ``messageId``, ``status`` and ``replayed``.

        Supply ``idempotency_key`` whenever the call can be retried (a queue
        worker, a webhook handler): a replay returns the original send rather
        than mailing the recipient twice, and it is what makes retrying a 5xx
        safe. Without one, this method does not retry, because a duplicate
        email is worse than a failed one.

        ``from_email`` is named for the ``from`` keyword; it maps to the API's
        ``from`` field and must be on a verified sending domain.
        """
        if not to:
            raise LetterError("send: to is required")
        if not subject:
            raise LetterError("send: subject is required")
        if not html and not text:
            raise LetterError("send: provide html, text, or both")

        body: Dict[str, Any] = {"to": to, "subject": subject}
        for key, value in (
            ("html", html),
            ("text", text),
            ("from", from_email),
            ("fromName", from_name),
            ("replyTo", reply_to),
            ("headers", headers),
            ("tag", tag),
            ("metadata", metadata),
            ("idempotencyKey", idempotency_key),
        ):
            if value is not None:
                body[key] = value

        result = self._request(
            "/v1/send",
            body,
            max_retries=self.max_retries if idempotency_key else 0,
        )
        return result or {}

    def flush(self) -> None:
        """Send everything currently queued and wait for it to complete."""
        while True:
            batch = self._take_batch()
            if not batch:
                break
            with self._send_lock:
                self._send_batch(batch)

    def close(self) -> None:
        """Flush, stop the background thread, and block until drained."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._cond.notify_all()
        self._thread.join(timeout=self.timeout * (self.max_retries + 2))
        # Final safety drain in case anything slipped in during shutdown.
        self.flush()

    def __enter__(self) -> "Letter":
        return self

    def __exit__(self, *_exc: Any) -> None:
        self.close()

    # -- internals ----------------------------------------------------------

    def _enqueue(self, item: Dict[str, Any]) -> None:
        with self._lock:
            if self._closed:
                self.on_error(LetterError("Letter client is closed."))
                return
            self._queue.append(item)
            self._cond.notify()

    def _take_batch(self) -> Optional[List[Dict[str, Any]]]:
        with self._lock:
            if not self._queue:
                return None
            batch = self._queue[:100]
            del self._queue[: len(batch)]
            return batch

    def _loop(self) -> None:
        while True:
            with self._cond:
                while not self._queue and not self._closed:
                    self._cond.wait()
                if self._closed and not self._queue:
                    return
                # Below the size threshold: wait briefly to batch more before
                # sending (the interval flush). Skip the wait on shutdown.
                if len(self._queue) < self.flush_at and not self._closed:
                    self._cond.wait(timeout=self.flush_interval)
            self.flush()

    def _send_batch(self, batch: List[Dict[str, Any]]) -> None:
        try:
            self._request("/v1/batch", {"batch": batch})
        except Exception as err:  # noqa: BLE001 - surfaced via on_error
            self.on_error(err)

    def _request(
        self,
        path: str,
        body: Dict[str, Any],
        max_retries: Optional[int] = None,
    ) -> Optional[Dict[str, Any]]:
        """POST ``body`` to ``path``, returning the decoded JSON response.

        ``max_retries`` defaults to the client setting. Callers pass 0 for
        requests that are not replay-safe (see ``send``).
        """
        retries = self.max_retries if max_retries is None else max_retries
        data = json.dumps(body).encode("utf-8")
        url = f"{self.base_url}{path}"
        last_err: Optional[Exception] = None

        for attempt in range(retries + 1):
            try:
                req = urllib.request.Request(url, data=data, method="POST")
                req.add_header("Content-Type", "application/json")
                req.add_header("Authorization", f"Bearer {self.api_key}")
                req.add_header("User-Agent", f"letterapp-python/{__version__}")
                with urllib.request.urlopen(req, timeout=self.timeout) as res:
                    return _decode_json(res.read())
            except urllib.error.HTTPError as err:
                status = err.code
                if status == 429 and attempt < retries:
                    retry_after = _retry_after(err)
                    time.sleep(retry_after)
                    continue
                if status >= 500 and attempt < retries:
                    time.sleep(_backoff(attempt))
                    continue
                text = ""
                try:
                    text = err.read().decode("utf-8")
                except Exception:  # noqa: BLE001
                    pass
                payload = _decode_json(text)
                message = ((payload or {}).get("error") or {}).get("message")
                raise LetterError(
                    f"Request failed with {status}: {message or text or err.reason}",
                    status,
                    text,
                    payload,
                )
            except urllib.error.URLError as err:
                last_err = LetterError(f"Network error: {err.reason}")
                if attempt >= retries:
                    break
                time.sleep(_backoff(attempt))

        raise last_err or LetterError("Request failed for unknown reason")


# -- serialization ----------------------------------------------------------


def _serialize_identify(
    user_id: str,
    email: Optional[str],
    traits: Optional[Traits],
    timezone: Optional[str],
    timestamp: Optional[Timestamp],
    message_id: Optional[str],
) -> Dict[str, Any]:
    if not user_id:
        raise LetterError("identify: user_id is required")
    item: Dict[str, Any] = {
        "type": "identify",
        "userId": user_id,
        "traits": traits or {},
        "messageId": message_id or _new_message_id(),
    }
    if email is not None:
        item["email"] = email
    if timezone is not None:
        item["timezone"] = timezone
    iso = _to_iso(timestamp)
    if iso is not None:
        item["timestamp"] = iso
    return item


def _serialize_group(
    user_id: str,
    account_id: str,
    name: Optional[str],
    traits: Optional[Traits],
    timestamp: Optional[Timestamp],
    message_id: Optional[str],
) -> Dict[str, Any]:
    if not user_id:
        raise LetterError("group: user_id is required")
    if not account_id:
        raise LetterError("group: account_id is required")
    item: Dict[str, Any] = {
        "type": "group",
        "userId": user_id,
        "accountId": account_id,
        "traits": traits or {},
        "messageId": message_id or _new_message_id(),
    }
    if name is not None:
        item["name"] = name
    iso = _to_iso(timestamp)
    if iso is not None:
        item["timestamp"] = iso
    return item


def _serialize_track(
    user_id: str,
    event: str,
    properties: Optional[Traits],
    timestamp: Optional[Timestamp],
    message_id: Optional[str],
) -> Dict[str, Any]:
    if not user_id:
        raise LetterError("track: user_id is required")
    if not event:
        raise LetterError("track: event is required")
    item: Dict[str, Any] = {
        "type": "track",
        "userId": user_id,
        "event": event,
        "properties": properties or {},
        "messageId": message_id or _new_message_id(),
    }
    iso = _to_iso(timestamp)
    if iso is not None:
        item["timestamp"] = iso
    return item


def _to_iso(value: Optional[Timestamp]) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    return str(value)


def _decode_json(raw: Union[bytes, str, None]) -> Optional[Dict[str, Any]]:
    if not raw:
        return None
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8", errors="replace")
    try:
        parsed = json.loads(raw)
    except ValueError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _new_message_id() -> str:
    return str(uuid.uuid4())


def _retry_after(err: "urllib.error.HTTPError") -> float:
    raw = err.headers.get("retry-after") if err.headers else None
    try:
        return float(raw) if raw else 1.0
    except (TypeError, ValueError):
        return 1.0


def _backoff(attempt: int) -> float:
    base = 0.25 * (2 ** attempt)
    jitter = random.random() * 0.1
    return base + jitter

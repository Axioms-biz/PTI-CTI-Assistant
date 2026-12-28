"""Reliable ntfy push sender for the PTI/CTI assistant.

The sender retries temporary network/server failures and logs each outcome.
A successful HTTP response means ntfy accepted the message; it does NOT prove
that Apple's push service displayed it on the iPhone.
"""
from datetime import datetime
from email.utils import parsedate_to_datetime
from pathlib import Path
import threading
import time
import urllib.error
import urllib.request

APP_DIR = Path(__file__).resolve().parent
LOG_PATH = APP_DIR / "reports" / "notifications.log"


def _ascii(value):
    # ntfy HTTP headers must be safe ASCII. Keep message body UTF-8 below.
    return str(value).encode("ascii", "replace").decode("ascii").replace("\r", " ").replace("\n", " ")


def _log(text):
    try:
        LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().astimezone().isoformat(timespec="seconds")
        with LOG_PATH.open("a", encoding="utf-8") as f:
            f.write(f"{stamp}  {text}\n")
    except OSError:
        pass


def _retry_delay(exc, attempt):
    # Respect Retry-After when the server supplies it; otherwise exponential backoff.
    headers = getattr(exc, "headers", None)
    retry_after = headers.get("Retry-After") if headers else None
    if retry_after:
        try:
            return min(30.0, max(1.0, float(retry_after)))
        except ValueError:
            try:
                seconds = (parsedate_to_datetime(retry_after) - datetime.now(parsedate_to_datetime(retry_after).tzinfo)).total_seconds()
                return min(30.0, max(1.0, seconds))
            except Exception:
                pass
    return min(8.0, 2 ** (attempt - 1))


def send_ntfy(cfg, title, message, priority="urgent", tags="fire,rotating_light",
              image_jpeg=None, timeout=15, retries=4):
    """Return (accepted_by_ntfy, error_text). Retries temporary failures."""
    server = str(cfg.get("ntfy_server", "https://ntfy.sh")).rstrip("/")
    topic = str(cfg.get("ntfy_topic") or "").strip()
    if not topic:
        return False, "ntfy topic is empty"
    url = f"{server}/{topic}"
    headers = {
        "Title": _ascii(title),
        "Priority": str(priority),
        "Tags": _ascii(tags),
        "Cache": "no",
        "X-Delivery": "retry",
    }
    if image_jpeg:
        headers.update({"Filename": "flame.jpg", "Message": _ascii(message),
                        "Content-Type": "image/jpeg"})
        data = image_jpeg
        method = "PUT"
    else:
        headers["Content-Type"] = "text/plain; charset=utf-8"
        data = str(message).encode("utf-8")
        method = "POST"

    last_error = "unknown error"
    for attempt in range(1, max(1, int(retries)) + 1):
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as response:
                response.read()
                status = getattr(response, "status", 200)
            if 200 <= status < 300:
                _log(f"ACCEPTED attempt={attempt} status={status} title={_ascii(title)}")
                return True, ""
            last_error = f"Unexpected HTTP status {status}"
            # Non-2xx response: retry only server errors.
            if status < 500:
                break
        except urllib.error.HTTPError as exc:
            last_error = f"HTTP {exc.code}: {exc.reason}"
            _log(f"HTTP_ERROR attempt={attempt} {last_error}")
            if 400 <= exc.code < 500 and exc.code != 429:
                break
            delay = _retry_delay(exc, attempt)
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last_error = f"{type(exc).__name__}: {exc}"
            _log(f"NETWORK_ERROR attempt={attempt} {last_error}")
            delay = min(8.0, 2 ** (attempt - 1))
        except Exception as exc:
            last_error = f"{type(exc).__name__}: {exc}"
            _log(f"ERROR attempt={attempt} {last_error}")
            break

        if attempt < retries:
            time.sleep(delay)

    _log(f"FAILED attempts={retries} title={_ascii(title)} error={last_error}")
    return False, last_error


def send_async(cfg, title, message, callback=None, **kw):
    """Send without blocking Tkinter. callback(ok, error) runs in worker thread."""
    def job():
        ok, err = send_ntfy(cfg, title, message, **kw)
        if callback:
            try:
                callback(ok, err)
            except Exception as exc:
                _log(f"CALLBACK_ERROR {type(exc).__name__}: {exc}")
    thread = threading.Thread(target=job, name="ntfy-push", daemon=True)
    thread.start()
    return thread


def send_test(cfg, callback=None):
    """Convenience test notification for the app's settings screen."""
    return send_async(cfg, "PTI/CTI TEST NOTIFICATION",
                      "Test alert from the PTI/CTI Tracking Test Assistant.",
                      callback=callback, priority="urgent", tags="white_check_mark")

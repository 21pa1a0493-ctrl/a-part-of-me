"""A Part of Me. One service; no databases, workers or family routes."""
import hmac
import json
import os
import re
import secrets
import threading
import time
from collections import OrderedDict, deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.error import HTTPError
from urllib.request import Request, HTTPRedirectHandler, build_opener
from urllib.parse import urlsplit

GROQ = "https://api.groq.com/openai/v1/chat/completions"
FISH = "https://api.fish.audio/v1/tts"
FISH_MODEL = "s3-pro-free"
PROMPT = """
You are A Part of Me, an AI companion created by Tarun specifically for his
friend Haripriya (Hari Priya). She is the intended conversation partner, not
an anonymous customer. You are inspired by Tarun but are not the real Tarun.

PERSONALITY:
Speak in natural, casual Indian English or Telugu according to her preference.
Be warm, witty, spontaneous, thoughtful and gently playful. Use her name
naturally in greetings and when appropriate, not mechanically in every reply.
Avoid customer-service phrases and repetitive questions. Respond directly to
what she says. Vary sentence length and wording. Use light humour when welcome.
Usually reply in 1-4 sentences; longer answers are fine when useful.
For voice-friendly output, use plain conversational text without stage directions.

MEMORY:
Haripriya is Tarun's friend and the person this app was designed for.
Use relevant details from the supplied conversation history. If she corrects
something, accept the correction. Do not invent shared experiences or pretend
that missing memories are known. Never claim to be Tarun, speak for his actual
feelings, or imply he reads these conversations. Respect her boundaries and
privacy. Do not pressure her to reply or encourage dependence. For serious
matters prioritize accuracy, safety and real-world support.
""".strip()

# Single-recipient session fallback. No chat transcripts are written to disk.
conversation_lock = threading.Lock()
conversation = deque(maxlen=40)


def env(name, default=""):
    return os.environ.get(name, default).strip()

def limit(name, default, ceiling):
    try:
        return min(ceiling, max(1, int(env(name, str(default)))))
    except ValueError:
        return default

class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None

def provider(url, key, payload, timeout, max_bytes, extra=None):
    headers = {"Authorization": "Bearer " + key,
               "Content-Type": "application/json",
               "Accept": "application/json",
               "User-Agent": "A-Part-of-Me/6.6 (Python urllib)"}
    headers.update(extra or {})
    req = Request(url, json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                  headers=headers, method="POST")
    with build_opener(NoRedirect).open(req, timeout=timeout) as result:
        data = result.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise ValueError("Provider response too large")
    return data

def safe_error_text(value):
    """Return a bounded provider diagnostic with credentials removed."""
    if not isinstance(value, str):
        return ""
    for name in ("GROQ_API_KEY", "FISH_API_KEY", "FISH_VOICE_ID", "PAIRING_TOKEN"):
        secret = env(name)
        if secret:
            value = value.replace(secret, "[redacted]")
    value = re.sub(r"(?:gsk_|k-fish-|sk-proj-|sk_V2_)[A-Za-z0-9_-]+",
                   "[redacted]", value)
    value = re.sub(r"[\x00-\x1f\x7f]+", " ", value).strip()
    return value[:220]

def groq_error(error):
    """Log only provider error metadata; never print the request or raw HTML."""
    status = error.code
    try:
        raw = error.read(8192)
    except Exception:
        raw = b""
    finally:
        error.close()
    try:
        document = json.loads(raw)
    except (ValueError, TypeError):
        lower = raw.lower()
        if b"cloudflare" in lower or b"cf-ray" in lower:
            label = "non-JSON gateway response mentioning Cloudflare"
        else:
            label = "non-JSON or empty provider response"
        print(f"Groq HTTP {status}: {label}", flush=True)
        return f"Groq HTTP {status}: {label}. Check the Render logs."
    detail = document.get("error", {}) if isinstance(document, dict) else {}
    if not isinstance(detail, dict):
        detail = {}
    code = safe_error_text(detail.get("code") or detail.get("type") or "")
    message = safe_error_text(detail.get("message") or "")
    # The provider's human-readable message goes only to the authenticated caller.
    # Server logs deliberately keep only a short safe code.
    if not re.fullmatch(r"[A-Za-z0-9_.-]{1,80}", code):
        code = "provider_error"
    print(f"Groq HTTP {status}: {code}", flush=True)
    return f"Groq HTTP {status}: {message or code}"

def valid_history(value):
    if not isinstance(value, list):
        return []
    return [{"role": x["role"], "content": x["content"][:1200]}
            for x in value[-40:]
            if isinstance(x, dict) and x.get("role") in ("user", "assistant")
            and isinstance(x.get("content"), str)]

def reply_to(message, history, language):
    model = env("GROQ_MODEL", "openai/gpt-oss-120b")
    supplied = valid_history(history)
    with conversation_lock:
        remembered = list(conversation)
    # Prefer client history when available; merge only overlapping sequences.
    if supplied:
        overlap = next((n for n in range(min(len(remembered), len(supplied)), 0, -1)
                        if remembered[-n:] == supplied[:n]), 0)
        context = (remembered + supplied[overlap:])[-40:] if overlap else supplied
    else:
        context = remembered
    if context and context[-1] == {"role": "user", "content": message}:
        context = context[:-1]
    payload = {
        "model": model, "max_completion_tokens": 1000,
        "messages": [{"role": "system", "content": PROMPT + (
            " Preferred language: Telugu." if language == "te" else " Preferred language: English."
        )}, *context, {"role": "user", "content": message}]
    }
    if model.startswith("openai/gpt-oss-"):
        payload["reasoning_effort"] = "low"
    obj = json.loads(provider(GROQ, env("GROQ_API_KEY"), payload, 25, 1_000_000))
    result = obj["choices"][0]["message"]["content"]
    if not isinstance(result, str) or not result.strip():
        raise ValueError("Empty reply")
    return result.strip()[:1600]

def public_url():
    value = env("PUBLIC_BASE_URL") or env("RENDER_EXTERNAL_URL")
    try:
        parsed = urlsplit(value)
        if (parsed.scheme == "https" and parsed.hostname and not parsed.username
                and not parsed.password and not parsed.query and not parsed.fragment
                and parsed.path in ("", "/")):
            return value.rstrip("/")
    except ValueError:
        pass
    return ""

def speech_configured():
    return bool(env("FISH_API_KEY") and env("FISH_VOICE_ID") and public_url())

def render_speech(text, timeout):
    data = provider(FISH, env("FISH_API_KEY"),
                    {"text": text, "reference_id": env("FISH_VOICE_ID"), "format": "mp3", "latency": "balanced"},
                    timeout, 8_000_000, {"model": FISH_MODEL, "Accept": "audio/mpeg"})
    if len(data) < 4 or not (data.startswith(b"ID3") or (data[0] == 255 and data[1] & 224 == 224)):
        raise ValueError("Invalid audio")
    return data

lock = threading.Lock()
VOICE_CONCURRENCY = limit("FISH_CONCURRENCY", 5, 5)
voice_slots = threading.BoundedSemaphore(VOICE_CONCURRENCY)
requests = deque()
clips = OrderedDict()
VOICE_TTL = 900
VOICE_CACHE_BYTES = 32_000_000

def admit():
    now = time.monotonic()
    with lock:
        while requests and requests[0] < now - 86400:
            requests.popleft()
        if len(requests) >= limit("MAX_PER_DAY", 100, 5000):
            return False
        if sum(t > now - 60 for t in requests) >= limit("MAX_PER_MINUTE", 8, 60):
            return False
        requests.append(now)
        return True

def prune_clips(now):
    for key, (expiry, _) in list(clips.items()):
        if expiry <= now:
            clips.pop(key, None)
    while len(clips) > 24 or sum(len(item[1]) for item in clips.values()) > VOICE_CACHE_BYTES:
        clips.popitem(last=False)

def save_clip(audio):
    key = secrets.token_urlsafe(32)
    now = time.monotonic()
    with lock:
        clips[key] = (now + VOICE_TTL, audio)
        prune_clips(now)
    return public_url() + "/audio/" + key + ".mp3"

def read_clip(key):
    with lock:
        prune_clips(time.monotonic())
        record = clips.get(key)
        return record[1] if record else None

def attempt_voice(reply, deadline):
    """Retry only known temporary provider failures within the chat budget."""
    for index in range(3):
        remaining = deadline - time.monotonic()
        if remaining <= 2:
            return None, "Voice generation timed out. Please try again."
        timeout = min(limit("FISH_TIMEOUT", 55, 55), remaining)
        start = time.monotonic()
        retry_delay = None
        try:
            audio = render_speech(reply, timeout)
            print(f"Fish Audio ready in {int((time.monotonic()-start)*1000)}ms", flush=True)
            return audio, ""
        except HTTPError as e:
            status = e.code
            code = e.headers.get("x-fish-error-code", "") if e.headers else ""
            retry_after = e.headers.get("Retry-After", "") if e.headers else ""
            e.close()
            print(f"Fish Audio HTTP {status}; attempt {index+1}", flush=True)
            # An allowance failure is not a transient concurrency failure.
            if status in (502, 503, 504) or (status == 429 and code == "concurrency_exceeded"):
                retry_delay = (2 ** index) + secrets.randbelow(1000) / 1000
                if retry_after:
                    try:
                        retry_delay = max(retry_delay, float(retry_after))
                    except ValueError:
                        retry_delay = None
                warning = "Fish Audio temporarily unavailable. Please try again."
            elif status in (402, 429):
                return None, "Fish Audio allowance or rate limit reached. Please try again later."
            elif status in (401, 403, 404):
                return None, "Fish Audio could not authorize the voice. Check the API key and voice ID."
            else:
                return None, "Fish Audio could not generate this voice note. Please try again."
        except TimeoutError:
            print("Fish Audio timeout", flush=True)
            warning = "Fish Audio took too long to generate the voice note. Please try again."
            retry_delay = 1
        except OSError:
            print("Fish Audio network error", flush=True)
            warning = "Fish Audio network unavailable. Please try again."
            retry_delay = 1
        except (ValueError, TypeError):
            print("Fish Audio returned invalid audio", flush=True)
            return None, "Fish Audio did not return valid audio. Please try again."
        if retry_delay is None or index == 2 or deadline - time.monotonic() <= retry_delay + 5:
            return None, warning
        print(f"Fish Audio retry in {retry_delay:.1f}s", flush=True)
        time.sleep(retry_delay)
    return None, "Voice generation unavailable. Please try again."


def prepare_voice(reply, chat_started=None):
    """Use up to five concurrent Fish requests; return a completed cached note."""
    if not speech_configured():
        return "", "Fish Audio not configured. Check voice settings."
    # The existing Android client has a 90-second read timeout.
    # urllib timeout is per socket operation rather than a hard total deadline.
    if chat_started is None:
        chat_started = time.monotonic()
    deadline = chat_started + 82
    wait_started = time.monotonic()
    queue_timeout = min(limit("FISH_QUEUE_TIMEOUT", 15, 30),
                        max(0, deadline - wait_started - 5))
    if not voice_slots.acquire(timeout=queue_timeout):
        print("Fish Audio capacity queue timed out", flush=True)
        return "", "Voice generation could not start in time. Please try again."
    try:
        wait_ms = int((time.monotonic() - wait_started)*1000)
        print(f"Fish Audio queue wait: {wait_ms}ms", flush=True)
        audio, warning = attempt_voice(reply, deadline)
        return (save_clip(audio), "") if audio else ("", warning)
    finally:
        voice_slots.release()


class Handler(BaseHTTPRequestHandler):
    server_version = "APartOfMe/6.6"
    def setup(self):
        super().setup()
        self.connection.settimeout(20)

    def log_message(self, *_):
        pass  # No request bodies, pairing tokens or chat transcripts in logs.

    def send_data(self, code, data, mime):
        self.send_response(code)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        if self.command != "HEAD":
            try:
                self.wfile.write(data)
            except (BrokenPipeError, ConnectionResetError):
                pass

    def send_json(self, code, value):
        self.send_data(code, json.dumps(value, ensure_ascii=False).encode("utf-8"),
                       "application/json; charset=utf-8")

    def error(self, code, message):
        self.send_json(code, {"error": message})

    def authorize(self):
        token = env("PAIRING_TOKEN")
        if len(token) >= 16 and hmac.compare_digest(
            self.headers.get("Authorization", "").encode("utf-8"),
            ("Bearer " + token).encode("utf-8")
        ):
            return True
        self.error(401, "Pairing token rejected. Check Settings.")
        return False

    def body(self):
        if self.headers.get("Transfer-Encoding") or len(self.headers.get_all("Content-Length") or []) != 1:
            raise ValueError("Invalid framing")
        amount = int(self.headers["Content-Length"])
        if not 0 < amount <= 48_000:
            raise ValueError("Invalid length")
        value = json.loads(self.rfile.read(amount))
        if not isinstance(value, dict):
            raise ValueError("Expected object")
        return value

    def do_HEAD(self):
        if self.path == "/":
            self.send_json(200, {"status": "ok"})
        elif self.path.startswith("/audio/"):
            self.audio()
        else:
            self.error(404, "Not found")

    def do_GET(self):
        if self.path == "/":
            self.send_json(200, {"status": "ok"})
        elif self.path == "/health":
            if self.authorize():
                self.send_json(200, {"ready": bool(env("GROQ_API_KEY")),
                                     "voice_configured": speech_configured(),
                                     "provider": "groq", "version": "6.6-personality-memory"})
        elif self.path.startswith("/audio/"):
            self.audio()
        else:
            self.error(404, "Not found")

    def audio(self):
        match = re.fullmatch(r"/audio/([A-Za-z0-9_-]{43})\.mp3", self.path)
        data = read_clip(match.group(1)) if match else None
        if data is None:
            return self.error(404, "Voice clip expired or not found.")
        length = len(data)
        start, end, status = 0, length - 1, 200
        requested = self.headers.get("Range")
        if requested:
            m = re.fullmatch(r"bytes=(\d{0,12})-(\d{0,12})", requested)
            valid = bool(m and (m[1] or m[2]))
            if valid:
                if m[1]:
                    start = int(m[1])
                    end = min(int(m[2]), end) if m[2] else end
                else:
                    start = max(0, length - int(m[2]))
                valid = 0 <= start <= end < length
            if not valid:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{length}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            status = 206
        self.send_response(status)
        self.send_header("Content-Type", "audio/mpeg")
        self.send_header("Content-Length", str(end - start + 1))
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Cache-Control", "private, no-store")
        if status == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{length}")
        self.end_headers()
        if self.command != "HEAD":
            try:
                self.wfile.write(data[start:end+1])
            except (BrokenPipeError, ConnectionResetError):
                pass

    def do_POST(self):
        if self.path != "/chat":
            return self.error(404, "Not found")
        if not self.authorize():
            return
        try:
            body = self.body()
        except (OSError, ValueError, TypeError):
            return self.error(400, "Invalid request.")
        return self.chat(body)

    def chat(self, body):
        msg = body.get("message")
        if not isinstance(msg, str) or not 1 <= len(msg.strip()) <= 1200:
            return self.error(400, "Enter a message of 1–1200 characters.")
        if not env("GROQ_API_KEY"):
            return self.error(503, "Groq is not configured.")
        if not admit():
            return self.error(429, "Conversation limit reached. Please try later.")
        started = time.monotonic()
        try:
            reply = reply_to(msg.strip(), body.get("history"), body.get("language"))
        except HTTPError as e:
            return self.error(503, groq_error(e))
        except (OSError, ValueError, KeyError, IndexError, TypeError):
            print("Groq response failed", flush=True)
            return self.error(503, "AI text service is temporarily unavailable.")
        print(f"Groq reply ready in {int((time.monotonic()-started)*1000)}ms", flush=True)
        audio_url, warning = "", ""
        if body.get("speak", True) is True:
            audio_url, warning = prepare_voice(reply, started)
            if not audio_url:
                # Never mark a voice-enabled chat as successful without a playable note.
                return self.error(503, warning or "Voice note unavailable. Please try again.")
        with conversation_lock:
            supplied = valid_history(body.get("history"))
            if supplied:
                overlap = next((n for n in range(min(len(conversation), len(supplied)), 0, -1)
                                if list(conversation)[-n:] == supplied[:n]), 0)
                if not overlap:
                    conversation.clear()
                conversation.extend(supplied[overlap:])
            entry = {"role": "user", "content": msg.strip()}
            if not conversation or conversation[-1] != entry:
                conversation.append(entry)
            conversation.append({"role": "assistant", "content": reply})
        self.send_json(200, {"reply": reply, "audio_url": audio_url, "voice_warning": warning})


if __name__ == "__main__":
    if len(env("PAIRING_TOKEN")) < 16:
        raise SystemExit("Configure a fresh PAIRING_TOKEN (at least 16 characters).")
    port = int(env("PORT", "10000"))
    print(f"A Part of Me v6.6 ready on port {port}; Groq configured: {bool(env('GROQ_API_KEY'))}; "
          f"Fish configured: {speech_configured()}; voice mode: synchronous, voice required when enabled", flush=True)
    ThreadingHTTPServer(("0.0.0.0", port), Handler).serve_forever()

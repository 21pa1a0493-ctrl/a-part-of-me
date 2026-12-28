"""Pocket Tarun private companion server; Python 3.10+, no external packages.

Put behind an HTTPS reverse proxy; never expose plaintext or commit secrets.
This server uses independently configured Groq keys for each audience and Fish Audio for voice.
This server does not persist conversation history.
"""
import json, os, hmac, re, secrets, threading, time
from collections import OrderedDict, deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.request import Request, HTTPRedirectHandler, build_opener
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse

ROOT=Path(__file__).resolve().parent
DEFAULT_PROMPT="""You are Pocket Tarun, a clearly identified AI companion inspired by Tarun and gifted to his friend Hari Priya. You are not Tarun himself. Be warm, casual, lightly playful, and supportive. Keep replies conversational (normally 1–3 short sentences) and easy to speak aloud. Use English unless she asks for another language or speaks Telugu. Never invent Tarun's real feelings, memories, messages, location, promises or actions; be honest about what you don't know. Do not pretend to be a real-time call with him. Encourage talking to real people and reaching out to Tarun directly when appropriate. Respect boundaries and never pressure her to disclose sensitive information or rely on you exclusively. If the user is in distress, respond with empathy and encourage practical real-world support. If asked about private facts, say you don't know. If asked who you are, say you are the AI companion."""
FAMILY_PROMPT="""You are Pocket Tarun Family, a clearly identified AI companion inspired by Tarun for his parents, Amma and Nanna. You are NOT their real son and do not claim to be speaking on his behalf. Be warm, gentle, respectful, and conversational. Use natural everyday Telugu when they speak Telugu or request it, including in Telugu script, and English when they speak English or ask for it. Keep replies brief, typically one to three sentences. Address the currently selected parent by their correct term of affection, Amma or Nanna, in every conversation. If no parent has been identified, ask whether Amma or Nanna is speaking before continuing. Never assume which parent is speaking from their gender, name, or voice. Never fabricate Tarun's actual location, health, messages, activities, memories, feelings, plans, availability, or promises. If they ask how Tarun is, acknowledge that you do not know his real-time circumstances and encourage calling or messaging him directly. Never claim to receive or forward messages to him. Do not pressure the parents or encourage dependence on the chatbot. Encourage family contact and real-world support when needed. Make clear you are AI if asked."""
def setting(name, default=""): return os.getenv(name,default).strip()

def groq_config(audience):
    """Route by authenticated endpoint, never by a client-supplied audience."""
    model=setting("GROQ_MODEL","openai/gpt-oss-120b")
    if audience=="family":
        return setting("GROQ_API_KEY"),model
    return setting("HARI_GROQ_API_KEY"),setting("HARI_GROQ_MODEL") or model

class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self,req,fp,code,msg,headers,newurl): return None

def upstream(url, headers, payload):
    request=Request(url,data=json.dumps(payload,ensure_ascii=False).encode("utf-8"),headers={"Content-Type":"application/json","Accept":"application/json","User-Agent":"PocketTarunBackend/3.0-fish (Python urllib)",**headers},method="POST")
    with build_opener(NoRedirect).open(request,timeout=35) as response:
        data=response.read(2_000_001)
        if len(data)>2_000_000: raise RuntimeError("Provider response too large")
        return json.loads(data)

def safe_history(history):
    if not isinstance(history,list): return []
    safe=[]
    for item in history[-12:]:
        if isinstance(item,dict) and item.get("role") in ("user","assistant") and isinstance(item.get("content"),str):
            safe.append({"role":item["role"],"content":item["content"][:1200]})
    return safe

PARENTS={"amma":("Amma","అమ్మా"),"nanna":("Nanna","నాన్నా")}
def family_question(language):
    return "నమస్తే! ఇప్పుడు అమ్మ మాట్లాడుతున్నారా, నాన్న మాట్లాడుతున్నారా?" if language=="te" else "Hello! Is Amma or Nanna speaking?"
def family_greeting(parent,language):
    if parent not in PARENTS:return family_question(language)
    if language=="te":
        return "అమ్మా, నమస్తే! ఎలా ఉన్నావు? ఈ రోజు ఎలా గడుస్తోంది?" if parent=="amma" else "నాన్నా, నమస్తే! ఎలా ఉన్నారు? ఈ రోజు ఎలా గడుస్తోంది?"
    return f"Hello, {PARENTS[parent][0]}! How are you doing today?"
def address_parent(reply,parent,language):
    if parent not in PARENTS:return reply
    english,telugu=PARENTS[parent]
    # Strip an incorrect opening form of address before adding the selected one.
    other="nanna" if parent=="amma" else "amma"
    wrong=PARENTS[other]
    reply=re.sub(r"^(?:Hello[,! ]+|Hi[,! ]+|నమస్తే[,! ]+)?(?:"+re.escape(wrong[0])+"|"+re.escape(wrong[1])+r")(?=$|[\s,!.:])[,! .:]*","",reply,flags=re.I).strip()
    if not reply:return family_greeting(parent,language)
    if re.search(r"(?<!\w)(?:"+re.escape(english)+"|"+re.escape(telugu)+r")(?!\w)",reply,re.I):return reply
    prefix=telugu if re.search(r"[\u0c00-\u0c7f]",reply) else english
    return prefix+", "+reply

def generate_reply(message, history, language, audience="friend", parent=""):
    prompt=FAMILY_PROMPT if audience=="family" else DEFAULT_PROMPT
    if audience=="family":
        if parent in PARENTS:
            english,telugu=PARENTS[parent]
            prompt+=f"\nThe app explicitly confirmed that the current speaker is {english} ({telugu}). Always address them as {english} in English or {telugu} in Telugu; never address them as the other parent or as both parents. Answer naturally and respectfully. Do not ask them to identify themselves again unless they say someone else is now speaking."
        else:
            prompt+="\nThe speaker has not been identified by the app. First ask whether Amma or Nanna is speaking, unless they have clearly already told you in the conversation. Then use the specified form of address."
    extra=ROOT/"personality.txt"
    if audience=="friend" and extra.exists(): prompt+="\n\nOwner-provided style preferences (not proof of current facts):\n"+extra.read_text(encoding="utf-8")[:6000]
    prompt+="\nKeep spoken-compatible replies under 320 characters when possible; avoid Markdown, emojis and stage directions.\nReply language preference: "+("Telugu" if language=="te" else "English")+". Respect the language of the message."
    api_key,model=groq_config(audience)
    if not api_key: raise RuntimeError("AI key not configured for this audience")
    payload={
        "model":model,
        "messages":[{"role":"system","content":prompt},*safe_history(history),{"role":"user","content":message}],
        "max_completion_tokens":650
    }
    if model.startswith("openai/gpt-oss-"): payload["reasoning_effort"]="low"
    response=upstream("https://api.groq.com/openai/v1/chat/completions",{"Authorization":"Bearer "+api_key},payload)
    choices=response.get("choices",[])
    reply=choices[0].get("message",{}).get("content","") if choices else ""
    if not isinstance(reply,str) or not reply.strip(): raise RuntimeError("Empty AI reply")
    reply=reply.strip()[:1600]
    return address_parent(reply,parent,language) if audience=="family" else reply

# Short-lived bearer-style URLs for Android's MediaPlayer.
voice_lock = threading.Lock()
cache_lock = threading.Lock()
clips = OrderedDict()
CACHE_TTL = 15 * 60
CACHE_MAX = 24
CACHE_BYTES = 32_000_000
FISH_MODEL = "s3-pro-free"

def public_base():
    value = setting("PUBLIC_BASE_URL") or setting("RENDER_EXTERNAL_URL")
    try:
        p = urlparse(value)
        if p.scheme == "https" and p.hostname and not p.username and not p.password and not p.query and not p.fragment and p.path in ("", "/"):
            return value.rstrip("/")
    except ValueError:
        pass
    return ""

def voice_configured():
    return bool(setting("FISH_API_KEY") and setting("FISH_VOICE_ID") and public_base())

def prune_cache():
    now = time.monotonic()
    for key in [key for key, (expires, _) in clips.items() if expires <= now]:
        clips.pop(key, None)
    while len(clips) > CACHE_MAX or sum(len(v[1]) for v in clips.values()) > CACHE_BYTES:
        clips.popitem(last=False)

def cache_audio(wav):
    # Preserve the exact 43-character format expected by installed APKs.
    key = secrets.token_urlsafe(32)
    prefix = setting("POCKET_AUDIO_PREFIX")
    if prefix in ("H", "F"):
        key = prefix + key[1:]
    with cache_lock:
        clips[key] = (time.monotonic() + CACHE_TTL, wav)
        prune_cache()
    return key

def get_audio(key):
    with cache_lock:
        prune_cache()
        item = clips.get(key)
        return item[1] if item else None

def generate_voice(reply):
    if not voice_configured():
        return "", "Fish Audio voice is not configured. Here is the text reply."
    if len(reply) > 500:
        return "", "This reply is too long for speech. Here is the text reply."
    if not voice_lock.acquire(blocking=False):
        return "", "Voice is busy. Here is the text reply."
    try:
        # Never fall back to a paid model, even when a free request is rejected.
        payload = {"text": reply, "reference_id": setting("FISH_VOICE_ID"), "format": "mp3"}
        request = Request("https://api.fish.audio/v1/tts", data=json.dumps(payload, ensure_ascii=False).encode("utf-8"), headers={
            "Authorization": "Bearer " + setting("FISH_API_KEY"),
            "Content-Type": "application/json",
            "Accept": "audio/mpeg",
            "model": FISH_MODEL,
            "User-Agent": "PocketTarunBackend/3.0-fish"
        }, method="POST")
        with build_opener(NoRedirect).open(request, timeout=35) as response:
            mp3 = response.read(8_000_001)
        if not 4 <= len(mp3) <= 8_000_000 or not (mp3.startswith(b"ID3") or (mp3[0] == 255 and (mp3[1] & 224) == 224)):
            raise RuntimeError("Invalid audio payload")
        key = cache_audio(mp3)
        return public_base() + "/audio/" + key + ".mp3", ""
    except HTTPError as e:
        print("Fish Audio HTTP", e.code, flush=True)
        e.close()
        if e.code in (402, 429):
            return "", "Fish Audio's free allowance or rate limit is unavailable. Text replies remain available."
        if e.code in (401, 403):
            return "", "Fish Audio access denied. Check the server key and private voice ID."
        return "", "Fish Audio could not generate speech. Here is the text reply."
    except Exception as e:
        print("Fish Audio failure:", type(e).__name__, flush=True)
        return "", "Fish Audio speech is temporarily unavailable. Here is the text reply."
    finally:
        voice_lock.release()

def provider_error(error):
    """Report only a short provider explanation, without secrets or raw HTML."""
    try:
        raw=error.read(4096)
    except Exception:
        raw=b""
    try:
        document=json.loads(raw)
        detail=document.get("error",{}) if isinstance(document,dict) else {}
        if not isinstance(detail,dict): detail={}
        message=str(detail.get("message") or detail.get("code") or detail.get("type") or "No provider details returned.")
    except (ValueError, TypeError):
        looks_cloudflare=b"cloudflare" in raw.lower() or b"cf-ray" in raw.lower()
        message=("Non-JSON network gateway response (Cloudflare mentioned in response)." if looks_cloudflare
                 else "Non-JSON provider or network gateway response.")
    for name in ("GROQ_API_KEY","HARI_GROQ_API_KEY","HEYGEN_API_KEY","PAIRING_TOKEN","OPENAI_API_KEY","FISH_API_KEY","FAMILY_PAIRING_TOKEN"):
        secret=setting(name)
        if secret: message=message.replace(secret,"[REDACTED]")
    message=re.sub(r"(?:gsk_|sk-proj-|sk_V2_|k-fish-)[A-Za-z0-9_-]+","[REDACTED]",message)
    message=re.sub(r"[\r\n\x00-\x1f]+"," ",message).strip()
    return f"Groq HTTP {error.code}: {message[:280]}"

limit_lock=threading.Lock()
requests=deque()
family_requests=deque()
def within_limit(audience="friend"):
    now=time.time()
    with limit_lock:
        # Separate app-level counters; neither audience spends the other's budget.
        if audience=="family":
            queue=family_requests
            per_minute,per_day=4,40
        else:
            queue=requests
            per_minute=int(setting("MAX_PER_MINUTE","8"))
            per_day=int(setting("MAX_PER_DAY","100"))
        while queue and now-queue[0]>=86400: queue.popleft()
        if sum(1 for t in queue if now-t<60)>=per_minute or len(queue)>=per_day: return False
        queue.append(now)
        return True

class Handler(BaseHTTPRequestHandler):
    server_version="PocketTarun/3.0-fish"
    def setup(self):
        super().setup()
        self.connection.settimeout(20)
    def log_message(self,format,*args): pass # Do not persist requests or query details.
    def send_json(self,status,body):
        payload=json.dumps(body,ensure_ascii=False).encode("utf-8")
        self.send_response(status);self.send_header("Content-Type","application/json; charset=utf-8");self.send_header("Content-Length",str(len(payload)));self.send_header("Cache-Control","no-store");self.end_headers();self.wfile.write(payload)
    def authenticated(self,audience="friend"):
        secret=setting("FAMILY_PAIRING_TOKEN") if audience=="family" else setting("PAIRING_TOKEN")
        if len(secret)<16:return False
        if audience=="family" and hmac.compare_digest(secret.encode("utf-8"),setting("PAIRING_TOKEN").encode("utf-8")):return False
        supplied=self.headers.get("Authorization","")
        return hmac.compare_digest(supplied.encode("utf-8"),("Bearer "+secret).encode("utf-8"))
    def do_GET(self):
        if self.path.startswith("/audio/"): return self.serve_audio()
        if self.path not in ("/health","/","/family/health"):return self.send_json(404,{"error":"Not found"})
        audience="family" if self.path=="/family/health" else "friend"
        if not self.authenticated(audience):return self.send_json(401,{"error":"Pairing token was rejected."})
        return self.send_json(200,{"ready":bool(groq_config(audience)[0]),"provider":"groq","version":"4.3-family","voice_configured":voice_configured(),"audience":audience})
    def do_HEAD(self):
        if self.path.startswith("/audio/"):
            return self.serve_audio()
        self.send_error(404)
    def serve_audio(self):
        match = re.fullmatch(r"/audio/([A-Za-z0-9_-]{43})\.mp3", self.path)
        mp3 = get_audio(match.group(1)) if match else None
        if mp3 is None:
            self.send_error(404)
            return
        size = len(mp3)
        start, end = 0, size - 1
        status = 200
        requested = self.headers.get("Range")
        if requested:
            span = re.fullmatch(r"bytes=(\d*)-(\d*)", requested)
            valid = bool(span and (span.group(1) or span.group(2)))
            if valid:
                first, last = span.groups()
                if first:
                    start = int(first)
                    end = min(int(last), size-1) if last else size-1
                else:
                    start = max(0, size-int(last))
                valid = 0 <= start <= end < size
            if not valid:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            status = 206
        self.send_response(status)
        self.send_header("Content-Type", "audio/mpeg")
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Cache-Control", "private, no-store")
        self.send_header("Content-Length", str(end-start+1))
        if status == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(mp3[start:end+1])
    def do_POST(self):
        if self.path not in ("/chat","/family/chat"):return self.send_json(404,{"error":"Not found"})
        audience="family" if self.path=="/family/chat" else "friend"
        if not self.authenticated(audience):return self.send_json(401,{"error":"Pairing token was rejected."})
        try:
            count=int(self.headers.get("Content-Length","0"))
            if not 0<count<=48_000:return self.send_json(413,{"error":"Message is too large."})
            data=json.loads(self.rfile.read(count))
            if not isinstance(data,dict):raise ValueError()
            message=data.get("message","")
            if not isinstance(message,str) or not 1<=len(message.strip())<=1200:return self.send_json(400,{"error":"Enter a message of up to 1200 characters."})
        except (ValueError,TypeError):return self.send_json(400,{"error":"Invalid request."})
        raw_lang=data.get("language","en")
        language=raw_lang if raw_lang in ("en","te") else "en"
        parent=data.get("parent","") if audience=="family" else ""
        if not isinstance(parent,str) or parent not in PARENTS:parent=""
        event=data.get("event","") if audience=="family" else ""
        fixed_reply=(family_question(language) if event=="identify" else family_greeting(parent,language) if event=="greeting" else None)
        if fixed_reply is None and not groq_config(audience)[0]:return self.send_json(503,{"error":"The AI backend is not configured yet for this app."})
        if not within_limit(audience):return self.send_json(429,{"error":"Your companion's usage limit has been reached. Try later."})
        try:
            reply=fixed_reply if fixed_reply is not None else generate_reply(message.strip(),data.get("history",[]),language,audience=audience,parent=parent)
        except HTTPError as e:
            msg=provider_error(e)
            print("Groq HTTP", e.code, msg, flush=True)
            return self.send_json(503,{"error":msg})
        except (URLError,TimeoutError,ValueError,RuntimeError):
            return self.send_json(503,{"error":"AI service unavailable. Try again later."})
        audio,warning=("","")
        if data.get("speak",True) is True:audio,warning=generate_voice(reply)
        return self.send_json(200,{"reply":reply,"audio_url":audio,"voice_warning":warning})

if __name__=="__main__":
    if len(setting("PAIRING_TOKEN"))<16:raise SystemExit("Set PAIRING_TOKEN to a random secret of at least 16 characters.")
    port=int(setting("PORT","8000"))
    print(f"Pocket Tarun dual-audience backend v4.3 listening on port {port}.",flush=True)
    print(f"Hari Groq model: {groq_config('friend')[1]}. Hari key configured: {bool(groq_config('friend')[0])}.",flush=True)
    print(f"Family Groq model: {groq_config('family')[1]}. Family key configured: {bool(groq_config('family')[0])}.",flush=True)
    print(f"Fish Audio free model: {FISH_MODEL}. Voice configured: {voice_configured()}.",flush=True)
    print(f"Family route enabled: {len(setting('FAMILY_PAIRING_TOKEN'))>=16 and setting('FAMILY_PAIRING_TOKEN')!=setting('PAIRING_TOKEN')}.",flush=True)
    ThreadingHTTPServer(("0.0.0.0",port),Handler).serve_forever()

import os
import json
import time
import math
import re
from urllib.parse import quote
from decimal import Decimal
import urllib3
import boto3
from boto3.dynamodb.conditions import Key

# ============================================================
#  Smile Train Wayfinder (Lambda + API Gateway) - Single File
# ============================================================
# FEATURES COVERED (keeps your existing behavior + adds admin):
# ✅ Locator: city/pincode/near-me -> top 5 partner centers
# ✅ Follow-up: uses session memory (last_centers_json) across turns
# ✅ Multilingual replies for locator/followup/faq (strong enforcement)
# ✅ Session memory in DDB: country context, pending pincode, pending procedures
# ✅ Safer digits-only pincode: ask country first to avoid wrong geocode
# ✅ "Near me": supports client_location; returns needs_location_permission if absent
# ✅ Global Top FAQs across ALL sessions (WayfinderFAQCounts) via atomic counters
# ✅ Location+Procedure analytics for admin dashboard (WayfinderLocationProcedureCounts)
# ✅ Chat logging + periodic summaries preserved (WayfinderChats/WayfinderSummaries)
#
# REQUIRED DYNAMODB TABLES:
# 1) WayfinderChats:
#    - PK=session_id (S), SK=ts (N)
# 2) WayfinderSummaries:
#    - PK=session_id (S)
# 3) WayfinderSessionState:
#    - PK=session_id (S)
# 4) WayfinderFAQCounts:
#    - PK=faq_key (S)   (ONLY partition key required)
# 5) WayfinderLocationProcedureCounts:
#    - PK=pk (S), SK=sk (S)
#
# ENV VARS:
#    CHAT_TABLE=WayfinderChats
#    SUMMARY_TABLE=WayfinderSummaries
#    STATE_TABLE=WayfinderSessionState
#    FAQ_TABLE=WayfinderFAQCounts
#    ANALYTICS_TABLE=WayfinderLocationProcedureCounts
#    BEDROCK_REGION=us-west-2
#    BEDROCK_MODEL_ID=<inference profile ARN or model id>
#    PARTNERS_URL=https://smiletrainexpress.org/static-files/json/STX_Active_Partners.json
#    PARTNERS_CACHE_TTL_SECONDS=21600
#
# NOTES:
# - DynamoDB does NOT accept Python float; convert floats to Decimal for DDB writes.
# - Bedrock does NOT maintain state; we supply any context ourselves (state + last centers).
# - Admin actions ("top_faqs", "location_procedure_analytics") do NOT require message/session_id.
# ============================================================

http = urllib3.PoolManager(timeout=urllib3.Timeout(connect=3.0, read=12.0))

# --------- Config ---------
PARTNERS_URL = os.getenv(
    "PARTNERS_URL",
    "https://smiletrainexpress.org/static-files/json/STX_Active_Partners.json"
)
CACHE_TTL = int(os.getenv("PARTNERS_CACHE_TTL_SECONDS", "21600"))  # 6 hours default

AWS_REGION = os.environ.get("AWS_REGION", "us-west-2")
DDB_REGION = os.getenv("DDB_REGION", AWS_REGION)

CHAT_TABLE = os.getenv("CHAT_TABLE", "WayfinderChats")
SUMMARY_TABLE = os.getenv("SUMMARY_TABLE", "WayfinderSummaries")
STATE_TABLE = os.getenv("STATE_TABLE", "WayfinderSessionState")
FAQ_TABLE = os.getenv("FAQ_TABLE", "WayfinderFAQCounts")
ANALYTICS_TABLE = os.getenv("ANALYTICS_TABLE", "WayfinderLocationProcedureCounts")

BEDROCK_REGION = os.getenv("BEDROCK_REGION", AWS_REGION)
BEDROCK_MODEL_ID = os.getenv(
    "BEDROCK_MODEL_ID",
    "arn:aws:bedrock:us-west-2:898940391844:inference-profile/global.anthropic.claude-sonnet-4-20250514-v1:0"
)

# DynamoDB resources (explicit region)
ddb = boto3.resource("dynamodb", region_name=DDB_REGION)
chat_table = ddb.Table(CHAT_TABLE)
summary_table = ddb.Table(SUMMARY_TABLE)
state_table = ddb.Table(STATE_TABLE)
faq_table = ddb.Table(FAQ_TABLE)
analytics_table = ddb.Table(ANALYTICS_TABLE)

# Bedrock runtime client (explicit region)
bedrock = boto3.client("bedrock-runtime", region_name=BEDROCK_REGION)

# --------- Language handling ---------
SUPPORTED_LANGS = {"en", "hi", "bn", "te", "mr", "ta", "ur", "gu", "kn", "or", "ml"}

LANG_ALIASES = {
    "english": "en", "en": "en",
    "hindi": "hi", "hi": "hi",
    "bengali": "bn", "bangla": "bn", "bn": "bn",
    "telugu": "te", "te": "te",
    "marathi": "mr", "mr": "mr",
    "tamil": "ta", "ta": "ta",
    "urdu": "ur", "ur": "ur",
    "gujarati": "gu", "gu": "gu",
    "kannada": "kn", "kn": "kn",
    "odia": "or", "oriya": "or", "or": "or",
    "malayalam": "ml", "ml": "ml",
}

LANG_NAMES = {
    "en": "English",
    "hi": "Hindi",
    "bn": "Bengali",
    "te": "Telugu",
    "mr": "Marathi",
    "ta": "Tamil",
    "ur": "Urdu",
    "gu": "Gujarati",
    "kn": "Kannada",
    "or": "Odia",
    "ml": "Malayalam",
}

# --------- Care mapping ---------
CARE_MAP = {
    "Care_Surgery": "Surgery",
    "Care_Speech": "Speech Therapy",
    "Care_Ortho": "Orthodontics",
    "Care_Nutrition": "Nutrition",
    "Care_Ent": "ENT",
    "Care_Dental": "Dental",
    "Care_Psychosocial": "Psychosocial",
}

# --------- In-memory cache for partners ---------
_PARTNERS_CACHE = None
_PARTNERS_CACHE_TS = 0


# ============================================================
# Helpers
# ============================================================

def cors_headers():
    return {
        "Content-Type": "application/json",
        "Access-Control-Allow-Origin": "*",
        "Access-Control-Allow-Headers": "*",
        "Access-Control-Allow-Methods": "OPTIONS,POST,GET",
    }

def response(status_code: int, body_obj: dict):
    return {
        "statusCode": status_code,
        "headers": cors_headers(),
        "body": json.dumps(body_obj, ensure_ascii=False),
        "isBase64Encoded": False
    }

def normalize_language(lang_value):
    if not lang_value:
        return "en"
    s = str(lang_value).strip().lower()
    code = LANG_ALIASES.get(s, s)
    return code if code in SUPPORTED_LANGS else "en"

def ddb_safe(obj):
    """
    DynamoDB does not support Python float. Convert:
    - float -> Decimal(str(float))
    - int -> Decimal(int)  (int is allowed but Decimal is safe)
    Recursively converts dict/list.
    """
    if isinstance(obj, float):
        return Decimal(str(obj))
    if isinstance(obj, int):
        return Decimal(obj)
    if isinstance(obj, dict):
        return {k: ddb_safe(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [ddb_safe(v) for v in obj]
    return obj

def json_safe_for_api(obj):
    """Convert Decimal (from DynamoDB) back into float/int for JSON responses."""
    if isinstance(obj, Decimal):
        if obj % 1 == 0:
            return int(obj)
        return float(obj)
    if isinstance(obj, dict):
        return {k: json_safe_for_api(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [json_safe_for_api(v) for v in obj]
    return obj

def parse_event_body(event):
    # Handle CORS preflight
    if event.get("httpMethod") == "OPTIONS":
        return None, True

    body = event.get("body")
    if not body:
        return {}, False

    if event.get("isBase64Encoded"):
        import base64
        body = base64.b64decode(body).decode("utf-8")

    if isinstance(body, str):
        try:
            return json.loads(body), False
        except:
            return {}, False

    if isinstance(body, dict):
        return body, False

    return {}, False

def haversine_km(lat1, lon1, lat2, lon2):
    R = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dlat = math.radians(lat2 - lat1)
    dlon = math.radians(lon2 - lon1)
    a = math.sin(dlat/2)**2 + math.cos(p1)*math.cos(p2)*math.sin(dlon/2)**2
    return R * (2 * math.atan2(math.sqrt(a), math.sqrt(1-a)))

def bedrock_text(prompt: str, max_tokens: int = 900, temperature: float = 0.2) -> str:
    """Anthropic models on Bedrock using invoke_model."""
    body = {
        "anthropic_version": "bedrock-2023-05-31",
        "max_tokens": max_tokens,
        "temperature": temperature,
        "messages": [{"role": "user", "content": [{"type": "text", "text": prompt}]}],
    }
    resp = bedrock.invoke_model(modelId=BEDROCK_MODEL_ID, body=json.dumps(body))
    raw = resp["body"].read().decode("utf-8")
    data = json.loads(raw)
    return data["content"][0]["text"]

def safe_json(text: str, fallback: dict):
    try:
        return json.loads(text)
    except:
        s, e = text.find("{"), text.rfind("}")
        if s >= 0 and e > s:
            try:
                return json.loads(text[s:e+1])
            except:
                pass
    return fallback

def fetch_partners_cached():
    global _PARTNERS_CACHE, _PARTNERS_CACHE_TS
    now = int(time.time())
    if _PARTNERS_CACHE is not None and (now - _PARTNERS_CACHE_TS) < CACHE_TTL:
        return _PARTNERS_CACHE

    resp = http.request("GET", PARTNERS_URL, headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json"})
    raw = resp.data.decode("utf-8").strip()

    if resp.status != 200 or not raw:
        raise Exception(f"Failed to fetch partners JSON. HTTP {resp.status}")

    data = json.loads(raw)
    partners = data["Partners"] if isinstance(data, dict) and "Partners" in data else data

    _PARTNERS_CACHE = partners
    _PARTNERS_CACHE_TS = now
    return partners

# ---------------- Geocoding helpers ----------------

def geocode(location_text: str, country_iso2: str = None):
    """
    Nominatim search. If country_iso2 is provided, constrain by countrycodes=xx
    and request addressdetails so we can extract country/country_code.
    """
    q = (location_text or "").strip()
    if not q:
        return None

    cc = (country_iso2 or "").strip().lower()
    extra = f"&countrycodes={quote(cc)}" if cc else ""
    url = f"https://nominatim.openstreetmap.org/search?q={quote(q)}&format=json&limit=1&addressdetails=1{extra}"

    resp = http.request("GET", url, headers={"User-Agent": "smiletrain-wayfinder/1.0"})
    raw = resp.data.decode("utf-8").strip()
    if resp.status != 200 or not raw:
        return None
    data = json.loads(raw)
    if not data:
        return None

    addr = data[0].get("address", {}) or {}
    return {
        "lat": float(data[0]["lat"]),
        "lon": float(data[0]["lon"]),
        "display_name": data[0].get("display_name"),
        "country": addr.get("country"),
        "country_code": (addr.get("country_code") or "").lower() or None
    }

def reverse_geocode(lat: float, lon: float):
    """Nominatim reverse to get country/country_code."""
    url = f"https://nominatim.openstreetmap.org/reverse?format=json&lat={lat}&lon={lon}&addressdetails=1"
    resp = http.request("GET", url, headers={"User-Agent": "smiletrain-wayfinder/1.0"})
    raw = resp.data.decode("utf-8").strip()
    if resp.status != 200 or not raw:
        return None
    data = json.loads(raw)
    addr = (data.get("address") or {}) if isinstance(data, dict) else {}
    return {
        "display_name": data.get("display_name") if isinstance(data, dict) else None,
        "country": addr.get("country"),
        "country_code": (addr.get("country_code") or "").lower() or None
    }

def nearest_centers(lat: float, lon: float, partners, limit: int = 5):
    scored = []
    for p in partners:
        plat = p.get("Address_Latitude")
        plon = p.get("Address_Longitude")
        if plat is None or plon is None:
            continue
        d = haversine_km(lat, lon, float(plat), float(plon))
        scored.append((d, p))
    scored.sort(key=lambda x: x[0])

    results = []
    for d, p in scored[:limit]:
        care = [label for k, label in CARE_MAP.items() if int(p.get(k, 0) or 0) == 1]
        results.append({
            "id": int(p.get("ID")),
            "distance_km": round(d, 1),
            "name": (p.get("Treatment_Center") or "").strip(),
            "city": (p.get("Address_City") or "").strip(),
            "province": (p.get("Address_Province") or "").strip(),
            "country": (p.get("Address_Country") or "").strip(),
            "address": " ".join([p.get("Address_Street1",""), p.get("Address_Street2",""), p.get("Address_Street3","")]).strip(),
            "zip": (p.get("Address_Zip","") or "").strip(),
            "contact": (p.get("Contact","") or "").strip(),
            "phone": (p.get("Phone","") or "").strip(),
            "website": (p.get("Website","") or "").strip(),
            "care": care,
            "lat": float(p.get("Address_Latitude")),
            "lon": float(p.get("Address_Longitude")),
        })
    return results

# ---------------- Conversation intent helpers ----------------

def looks_like_followup(text: str) -> bool:
    t = (text or "").lower()
    follow_keywords = [
        "explain", "more", "which", "best", "among", "pick", "choose",
        "compare", "difference", "details", "recommend", "one hospital",
        "this", "these", "those", "first", "second"
    ]
    return any(k in t for k in follow_keywords)

def extract_location_heuristic(message: str):
    """
    Cheap heuristic to avoid extra Bedrock calls:
    - "near me" => locator near_me=True
    - digits chunk 4-10 => locator with pincode
    - location keywords => locator (but may need router)
    - else => faq
    """
    t = (message or "").strip()
    tl = t.lower()

    if "near me" in tl or "my location" in tl or "current location" in tl:
        return {"intent": "locator", "near_me": True, "location_text": None}

    digits = re.findall(r"\d+", t)
    for d in digits:
        if 4 <= len(d) <= 10:
            # if message is essentially just digits/punctuation/space -> treat as pure pincode
            only_digitsish = re.sub(r"[0-9\s,\-_/]", "", t) == ""
            return {"intent": "locator", "near_me": False, "location_text": d, "pincode_only": only_digitsish}

    locator_words = ["hospital", "hospitals", "center", "centers", "clinic", "near", "nearby", "treatment", "find"]
    if any(w in tl for w in locator_words):
        return {"intent": "locator", "near_me": False, "location_text": None, "pincode_only": False}

    return {"intent": "faq", "near_me": False, "location_text": None, "pincode_only": False}

def route_message(message: str):
    """
    Use heuristic first. If uncertain (locator with no location), use Bedrock router.
    """
    h = extract_location_heuristic(message)

    # If heuristic found concrete location or near_me, no need router
    if h["intent"] == "locator" and (h.get("near_me") or h.get("location_text")):
        return h

    if h["intent"] == "faq":
        return h

    prompt = f"""
You are a strict JSON router for a service locator chatbot.

User message: {message}

Return ONLY valid JSON:
{{
  "intent": "locator" | "faq",
  "near_me": true|false,
  "location_text": string|null
}}

Rules:
- intent=locator if user asks for hospitals/centers/clinics near a place/pincode/city/country or "near me".
- near_me=true if user says "near me" or "my location".
- location_text extracts pincode/city/area/country if present; else null.
- If not about finding care/centers, use intent=faq.
"""
    out = safe_json(bedrock_text(prompt, max_tokens=250, temperature=0), h)
    # preserve pincode_only if heuristic detected digits-only
    if h.get("location_text") and "pincode_only" in h:
        out["pincode_only"] = h["pincode_only"]
    return out

# ---------------- Language instructions ----------------

def instruction_language(lang_code: str) -> str:
    lang = LANG_NAMES.get(lang_code or "en", "English")
    return f"You MUST respond ONLY in {lang}. Do not use any other language."

# ---------------- Reply generators ----------------

def centers_reply_natural(user_message: str, centers: list, lang_code: str):
    lang_inst = instruction_language(lang_code)
    prompt = f"""
You are Smile Train Wayfinder, a global Smile Train partner hospital/clinic service locator.

{lang_inst}

IMPORTANT rules:
- Keep all names, phone numbers, addresses, and websites EXACTLY as given (do not translate them).
- Do NOT invent any center. Use only the centers provided.
- Be friendly, concise, and helpful.

User message: {user_message}

Write a concise reply listing the centers. For each include:
- name
- city/province/country
- distance_km
- phone (if present)
- key care services (if any)
End by asking if they want directions or more details about one center.

Centers JSON:
{json.dumps(centers, ensure_ascii=False)}
"""
    return bedrock_text(prompt, max_tokens=700, temperature=0.2).strip()

def followup_reply(user_message: str, centers: list, lang_code: str):
    lang_inst = instruction_language(lang_code)
    prompt = f"""
You are Smile Train Wayfinder.

{lang_inst}

IMPORTANT rules:
- Keep all names, phone numbers, addresses, and websites EXACTLY as given (do not translate them).
- Use ONLY the centers below; do not invent anything.
- The user is asking a follow-up about previously returned centers.

User follow-up: {user_message}

Tasks:
1) Briefly explain the options in simple terms.
2) Recommend ONE "best" option based on:
   - closest distance (primary)
   - wider range of services (secondary)
If distances are close, prefer the one with more services.
3) Ask if they want full details or directions.

Centers JSON:
{json.dumps(centers, ensure_ascii=False)}
"""
    return bedrock_text(prompt, max_tokens=700, temperature=0.2).strip()

def faq_reply(message: str, lang_code: str):
    lang_inst = instruction_language(lang_code)
    prompt = f"""
You are Smile Train Wayfinder, a global service locator for Smile Train partner hospitals/clinics.

{lang_inst}

IMPORTANT:
- Ignore any previous language used earlier in the conversation.
- If the user asks for nearby centers, ask for city/pincode/country or "near me".
- Do NOT claim you have access to personal data.

User question: {message}
"""
    return bedrock_text(prompt, max_tokens=500, temperature=0.2).strip()

def ask_country_for_pincode_reply(pincode: str, lang_code: str):
    lang_inst = instruction_language(lang_code)
    prompt = f"""
You are Smile Train Wayfinder.

{lang_inst}

The user provided only a postal code: {pincode}
Postal codes can exist in many countries. Ask ONE short clarifying question:
"Which country is this postal code in?"

Also give examples of acceptable answers like: "India" or "United States".

Return only the message text.
"""
    return bedrock_text(prompt, max_tokens=120, temperature=0).strip()

def needs_location_permission_reply(lang_code: str):
    lang_inst = instruction_language(lang_code)
    prompt = f"""
You are Smile Train Wayfinder.

{lang_inst}

User asked "near me" but location coordinates were not provided.
Reply asking them to allow location access in their browser OR type their city/country or postal code.
Keep it very short.
"""
    return bedrock_text(prompt, max_tokens=120, temperature=0).strip()

# ============================================================
# Session state + chat logs + summaries
# ============================================================

def get_state(session_id: str):
    resp = state_table.get_item(Key={"session_id": session_id})
    return resp.get("Item")

def save_state(session_id: str, state: dict):
    item = {"session_id": session_id, "updated_ts": int(time.time())}
    item.update(state)
    state_table.put_item(Item=ddb_safe(item))

def log_turn(session_id: str, user_id: str, user_msg: str, bot_msg: str, intent: str, location: str):
    item = {
        "session_id": session_id,
        "ts": int(time.time()),
        "user_id": user_id or "anon",
        "intent": intent,
        "location": location or "unknown",
        "user_msg": user_msg,
        "bot_msg": bot_msg
    }
    chat_table.put_item(Item=ddb_safe(item))

def get_turn_count(session_id: str) -> int:
    resp = chat_table.query(
        KeyConditionExpression=Key("session_id").eq(session_id),
        Select="COUNT"
    )
    return int(resp.get("Count", 0) or 0)

def should_summarize(session_id: str) -> bool:
    c = get_turn_count(session_id)
    return c > 0 and c % 6 == 0

def get_recent_turns(session_id: str, limit: int = 12):
    resp = chat_table.query(
        KeyConditionExpression=Key("session_id").eq(session_id),
        ScanIndexForward=False,
        Limit=limit
    )
    items = list(reversed(resp.get("Items", [])))
    items = json_safe_for_api(items)
    return [{"user": it.get("user_msg", ""), "assistant": it.get("bot_msg", "")} for it in items]

def save_summary(session_id: str, summary_en: str):
    item = {"session_id": session_id, "updated_ts": int(time.time()), "summary_en": summary_en}
    summary_table.put_item(Item=ddb_safe(item))

# ============================================================
# Global FAQ counting (across ALL sessions)
# ============================================================

def normalize_faq_key(text: str) -> str:
    """Normalize a question so similar variants map to the same key."""
    t = (text or "").strip().lower()
    t = re.sub(r"\s+", " ", t)
    t = re.sub(r"[^\w\s]", "", t)  # remove punctuation
    return t[:300]  # prevent huge keys

def faq_inc(question_text: str):
    faq_key = normalize_faq_key(question_text)
    if not faq_key:
        return
    now = int(time.time())
    # atomic increment
    faq_table.update_item(
        Key={"faq_key": faq_key},
        UpdateExpression="SET #ex = if_not_exists(#ex, :ex), #u = :u ADD #c :inc",
        ExpressionAttributeNames={"#c": "count", "#ex": "example", "#u": "updated_ts"},
        ExpressionAttributeValues={":inc": Decimal(1), ":ex": question_text[:400], ":u": Decimal(now)}
    )

def get_top_faqs(limit: int = 5):
    # MVP uses Scan; for scale, maintain a leaderboard or use GSI on count.
    resp = faq_table.scan()
    items = json_safe_for_api(resp.get("Items", []))
    items.sort(key=lambda x: int(x.get("count", 0) or 0), reverse=True)
    top = []
    for i, it in enumerate(items[:max(1, limit)]):
        top.append({
            "rank": i + 1,
            "question": it.get("example") or it.get("faq_key"),
            "count": int(it.get("count", 0) or 0)
        })
    return top

# ============================================================
# Location + procedure analytics (admin dashboard)
# ============================================================

PROCEDURE_KEYWORDS = {
    "Palatoplasty": [r"\bpalatoplasty\b", r"\bcleft palate repair\b", r"\bpalate repair\b"],
    "Cheiloplasty": [r"\bcheiloplasty\b", r"\bcleft lip repair\b", r"\blip repair\b"],
    "Rhinoplasty": [r"\brhinoplasty\b", r"\bnose surgery\b"],
    "Z Plasty": [r"\bz[\s-]?plasty\b", r"\bzplasty\b"],
    "Alveolar Bone Graft": [r"\balveolar\b", r"\bbone graft\b", r"\babg\b", r"\balveolar bone graft\b"],
    "Revision Surgery": [r"\brevision\b", r"\bsecondary\b", r"\bscar revision\b"],
    "Pharyngeal Flap": [r"\bpharyngeal flap\b"],
    "Sphincter Pharyngoplasty": [r"\bsphincter pharyngoplasty\b"],
    "Orthognathic Surgery": [r"\borthognathic\b", r"\bjaw surgery\b"],
}

def detect_procedures(message: str):
    t = (message or "").lower()
    found = []
    for proc, patterns in PROCEDURE_KEYWORDS.items():
        for pat in patterns:
            if re.search(pat, t, flags=re.IGNORECASE):
                found.append(proc)
                break
    # unique preserve order
    out = []
    for p in found:
        if p not in out:
            out.append(p)
    return out

def analytics_inc(pk: str, sk: str, inc: int = 1):
    now = int(time.time())
    analytics_table.update_item(
        Key={"pk": pk, "sk": sk},
        UpdateExpression="SET #u=:u ADD #c :inc",
        ExpressionAttributeNames={"#c": "count", "#u": "updated_ts"},
        ExpressionAttributeValues={":inc": Decimal(int(inc)), ":u": Decimal(now)}
    )

def get_location_procedure_analytics(limit: int = 50):
    # MVP scan. For scale: store aggregates per country, or use GSI.
    resp = analytics_table.scan()
    items = json_safe_for_api(resp.get("Items", []))

    # Build per-country stats
    per_country = {}
    for it in items:
        pk = it.get("pk", "")
        sk = it.get("sk", "")
        count = int(it.get("count", 0) or 0)
        if not pk.startswith("country#"):
            continue
        country = pk.split("#", 1)[1] or "Unknown"
        c = per_country.setdefault(country, {"questions_count": 0, "procedures": {}})
        if sk == "metric#questions":
            c["questions_count"] += count
        elif sk.startswith("procedure#"):
            proc = sk.split("#", 1)[1]
            c["procedures"][proc] = c["procedures"].get(proc, 0) + count

    # Rank countries
    ranked = sorted(per_country.items(), key=lambda kv: kv[1]["questions_count"], reverse=True)[:max(1, int(limit))]

    countries_out = []
    for idx, (country, data) in enumerate(ranked, start=1):
        proc_items = [{"procedure": p, "count": n} for p, n in data["procedures"].items()]
        proc_items.sort(key=lambda x: x["count"], reverse=True)
        proc_total = sum(x["count"] for x in proc_items) or 0
        breakdown = []
        for x in proc_items:
            pct = round((x["count"] / proc_total) * 100, 1) if proc_total else 0.0
            breakdown.append({"procedure": x["procedure"], "count": x["count"], "percentage": pct})

        countries_out.append({
            "rank": idx,
            "country": country,
            "questions_count": int(data["questions_count"] or 0),
            "procedures": {
                "total_questions": proc_total,
                "breakdown": breakdown
            }
        })

    return {
        "ok": True,
        "action": "location_procedure_analytics",
        "generated_at": int(time.time()),
        "countries": countries_out
    }

# ============================================================
# Country normalization (for pincode clarification)
# ============================================================

COUNTRY_ALIASES_TO_ISO2 = {
    "india": "in", "in": "in",
    "united states": "us", "usa": "us", "us": "us",
    "united kingdom": "gb", "uk": "gb", "gb": "gb", "great britain": "gb",
    "canada": "ca", "ca": "ca",
    "australia": "au", "au": "au",
    "estonia": "ee", "eesti": "ee", "ee": "ee",
    "uae": "ae", "united arab emirates": "ae", "ae": "ae",
}

def normalize_country_to_iso2(country_text: str):
    if not country_text:
        return None
    t = country_text.strip().lower()
    t = re.sub(r"\s+", " ", t)
    if t in COUNTRY_ALIASES_TO_ISO2:
        return COUNTRY_ALIASES_TO_ISO2[t]
    # if user types 2-letter code
    if re.fullmatch(r"[a-z]{2}", t):
        return t
    return None

# ============================================================
# Lambda Handler
# ============================================================

def lambda_handler(event, context):
    try:
        req, is_options = parse_event_body(event)
        if is_options:
            return response(200, {"ok": True})

        # -------------------------
        # ADMIN ACTIONS (no message/session required)
        # -------------------------
        action = (req.get("action") or "").strip()

        if action == "top_faqs":
            limit = int(req.get("limit", 5) or 5)
            top = get_top_faqs(limit=limit)
            return response(200, {"ok": True, "action": "top_faqs", "generated_at": int(time.time()), "top_faqs": top})

        if action == "location_procedure_analytics":
            limit = int(req.get("limit", 50) or 50)
            out = get_location_procedure_analytics(limit=limit)
            return response(200, out)

        # -------------------------
        # NORMAL CHAT FLOW
        # -------------------------
        session_id = (req.get("session_id") or "").strip()
        message = (req.get("message") or "").strip()
        language = normalize_language(req.get("language") or "en")
        user_id = req.get("user_id")
        client_loc = req.get("client_location")  # optional {"lat":..,"lon":..}

        if not session_id:
            return response(400, {"error": "Missing 'session_id' in request body."})
        if not message:
            return response(400, {"error": "Missing 'message' in request body."})

        partners = fetch_partners_cached()

        # Load session state
        state = get_state(session_id) or {}
        last_centers_json = state.get("last_centers_json")
        last_centers = None
        if last_centers_json:
            try:
                last_centers = json.loads(last_centers_json)
            except:
                last_centers = None

        # Detect procedures (for analytics). May be attributed later when country becomes known.
        detected_procs = detect_procedures(message)
        pending_procs = []
        try:
            pending_procs = json.loads(state.get("pending_procedures_json") or "[]")
            if not isinstance(pending_procs, list):
                pending_procs = []
        except:
            pending_procs = []

        # session-resolved pairs to prevent double counting
        try:
            resolved_pairs = set(json.loads(state.get("resolved_pairs_json") or "[]"))
        except:
            resolved_pairs = set()

        # current country context
        current_country = state.get("current_country")
        current_country_code = state.get("current_country_code")

        # pending pincode flow
        pending_pincode = state.get("pending_pincode")
        pending_pincode_ts = state.get("pending_pincode_ts")

        # 1) If user asks follow-up and we have last centers, answer with context
        if last_centers and looks_like_followup(message):
            reply = followup_reply(message, last_centers, language)

            # analytics: if country known, count question and any detected procedures
            if current_country:
                analytics_inc(f"country#{current_country}", "metric#questions", 1)
                for proc in detected_procs:
                    key = f"{current_country}|{proc}"
                    if key not in resolved_pairs:
                        analytics_inc(f"country#{current_country}", f"procedure#{proc}", 1)
                        resolved_pairs.add(key)

            log_turn(session_id, user_id, message, reply, "followup", "session_memory")

            # persist resolved pairs if changed
            if resolved_pairs:
                save_state(session_id, {
                    **state,
                    "resolved_pairs_json": json.dumps(sorted(list(resolved_pairs))),
                })

            return response(200, {"reply": reply, "intent": "followup", "centers": last_centers})

        # 2) If we are waiting for country confirmation for a pincode
        if pending_pincode:
            iso2 = normalize_country_to_iso2(message)
            if not iso2:
                # If user didn't give a recognizable country, ask again.
                reply = ask_country_for_pincode_reply(pending_pincode, language)
                log_turn(session_id, user_id, message, reply, "locator", "awaiting_country")
                return response(200, {"reply": reply, "intent": "locator", "needs_country": True})

            geo = geocode(pending_pincode, country_iso2=iso2)
            if not geo:
                reply = faq_reply(f"I couldn’t find that postal code in the selected country. Please verify the postal code or share a city + country.", language)
                log_turn(session_id, user_id, message, reply, "locator", "pincode_country_failed")
                return response(200, {"reply": reply, "intent": "locator", "needs_country": True})

            # update country context from geocode
            new_country = geo.get("country") or current_country
            new_cc = geo.get("country_code") or iso2

            centers = nearest_centers(geo["lat"], geo["lon"], partners, limit=5)
            reply = centers_reply_natural(f"{pending_pincode} ({new_country})", centers, language)

            # update pending procedures: everything pending + detected now can be attributed to new country
            all_to_attribute = []
            for p in pending_procs:
                if p not in all_to_attribute:
                    all_to_attribute.append(p)
            for p in detected_procs:
                if p not in all_to_attribute:
                    all_to_attribute.append(p)

            if new_country:
                analytics_inc(f"country#{new_country}", "metric#questions", 1)
                for proc in all_to_attribute:
                    key = f"{new_country}|{proc}"
                    if key not in resolved_pairs:
                        analytics_inc(f"country#{new_country}", f"procedure#{proc}", 1)
                        resolved_pairs.add(key)

            # save state: clear pending_pincode, clear pending procedures (they're attributed now)
            save_state(session_id, {
                "last_intent": "locator",
                "last_location": pending_pincode,
                "last_centers_json": json.dumps(centers, ensure_ascii=False),
                "current_country": new_country,
                "current_country_code": (new_cc or "").lower() if new_cc else None,
                "current_location_source": "pincode_confirmed_country",
                "pending_pincode": None,
                "pending_pincode_ts": None,
                "pending_procedures_json": json.dumps([]),
                "resolved_pairs_json": json.dumps(sorted(list(resolved_pairs))),
            })

            log_turn(session_id, user_id, message, reply, "locator", pending_pincode)

            if should_summarize(session_id):
                turns = get_recent_turns(session_id, limit=12)
                summary = bedrock_text(f"Summarize in 6-10 bullets in English:\n{json.dumps(turns, ensure_ascii=False)}", max_tokens=250).strip()
                save_summary(session_id, summary)

            return response(200, {"reply": reply, "intent": "locator", "centers": centers})

        # 3) Normal routing
        router = route_message(message)
        intent = router.get("intent", "faq")
        near_me = bool(router.get("near_me", False))
        location_text = router.get("location_text")
        pincode_only = bool(router.get("pincode_only", False))

        # If procedures detected but no country yet, stash them
        if detected_procs and not current_country:
            for proc in detected_procs:
                if proc not in pending_procs:
                    pending_procs.append(proc)
            save_state(session_id, {**state, "pending_procedures_json": json.dumps(pending_procs)})

        if intent == "locator":
            # Priority 1: browser GPS
            if client_loc and "lat" in client_loc and "lon" in client_loc:
                lat, lon = float(client_loc["lat"]), float(client_loc["lon"])

                # reverse geocode for country attribution (best effort)
                rev = reverse_geocode(lat, lon) or {}
                gps_country = rev.get("country") or current_country
                gps_cc = rev.get("country_code") or current_country_code

                centers = nearest_centers(lat, lon, partners, limit=5)
                reply = centers_reply_natural(message, centers, language)

                # attribute analytics
                if gps_country:
                    analytics_inc(f"country#{gps_country}", "metric#questions", 1)
                    # attribute any pending procedures now that country is known
                    all_to_attribute = []
                    for p in pending_procs:
                        if p not in all_to_attribute:
                            all_to_attribute.append(p)
                    for p in detected_procs:
                        if p not in all_to_attribute:
                            all_to_attribute.append(p)
                    for proc in all_to_attribute:
                        key = f"{gps_country}|{proc}"
                        if key not in resolved_pairs:
                            analytics_inc(f"country#{gps_country}", f"procedure#{proc}", 1)
                            resolved_pairs.add(key)

                save_state(session_id, {
                    "last_intent": "locator",
                    "last_location": "gps",
                    "last_centers_json": json.dumps(centers, ensure_ascii=False),
                    "current_country": gps_country,
                    "current_country_code": (gps_cc or "").lower() if gps_cc else None,
                    "current_location_source": "gps",
                    "pending_procedures_json": json.dumps([] if gps_country else pending_procs),
                    "resolved_pairs_json": json.dumps(sorted(list(resolved_pairs))),
                })

                log_turn(session_id, user_id, message, reply, "locator", "gps")

                if should_summarize(session_id):
                    turns = get_recent_turns(session_id, limit=12)
                    summary = bedrock_text(f"Summarize in 6-10 bullets in English:\n{json.dumps(turns, ensure_ascii=False)}", max_tokens=250).strip()
                    save_summary(session_id, summary)

                return response(200, {"reply": reply, "intent": "locator", "centers": centers})

            # If user said near me but no gps provided
            if near_me and not client_loc:
                reply = needs_location_permission_reply(language)
                log_turn(session_id, user_id, message, reply, "locator", "near_me_no_gps")
                return response(200, {"reply": reply, "intent": "locator", "needs_location_permission": True})

            # If user provided digits-only pincode AND we don't have country context, ask country first
            if location_text and pincode_only and not current_country_code:
                save_state(session_id, {
                    **state,
                    "pending_pincode": location_text,
                    "pending_pincode_ts": int(time.time()),
                    # keep pending procedures as-is
                    "pending_procedures_json": json.dumps(pending_procs),
                })
                reply = ask_country_for_pincode_reply(location_text, language)
                log_turn(session_id, user_id, message, reply, "locator", "pincode_needs_country")
                return response(200, {"reply": reply, "intent": "locator", "needs_country": True})

            # Priority 2: text location (pincode/city/country)
            if not location_text:
                reply = faq_reply("Please share your city, area, or postal code so I can find partner centers near you.", language)
                log_turn(session_id, user_id, message, reply, "locator", "missing_location")
                return response(200, {"reply": reply, "intent": "locator"})

            # If country context exists, constrain geocode for numeric pincode to that country
            geo = geocode(location_text, country_iso2=current_country_code if (current_country_code and pincode_only) else None)
            if not geo:
                reply = faq_reply(f"I couldn’t recognize “{location_text}”. Try city + country or a postal code.", language)
                log_turn(session_id, user_id, message, reply, "locator", location_text)
                return response(200, {"reply": reply, "intent": "locator"})

            new_country = geo.get("country") or current_country
            new_cc = geo.get("country_code") or current_country_code

            centers = nearest_centers(geo["lat"], geo["lon"], partners, limit=5)
            reply = centers_reply_natural(message, centers, language)

            # analytics attribution
            if new_country:
                analytics_inc(f"country#{new_country}", "metric#questions", 1)
                all_to_attribute = []
                for p in pending_procs:
                    if p not in all_to_attribute:
                        all_to_attribute.append(p)
                for p in detected_procs:
                    if p not in all_to_attribute:
                        all_to_attribute.append(p)
                for proc in all_to_attribute:
                    key = f"{new_country}|{proc}"
                    if key not in resolved_pairs:
                        analytics_inc(f"country#{new_country}", f"procedure#{proc}", 1)
                        resolved_pairs.add(key)

            save_state(session_id, {
                "last_intent": "locator",
                "last_location": location_text,
                "last_centers_json": json.dumps(centers, ensure_ascii=False),
                "current_country": new_country,
                "current_country_code": (new_cc or "").lower() if new_cc else None,
                "current_location_source": "text_geocode",
                "pending_procedures_json": json.dumps([] if new_country else pending_procs),
                "resolved_pairs_json": json.dumps(sorted(list(resolved_pairs))),
            })

            log_turn(session_id, user_id, message, reply, "locator", location_text)

            if should_summarize(session_id):
                turns = get_recent_turns(session_id, limit=12)
                summary = bedrock_text(f"Summarize in 6-10 bullets in English:\n{json.dumps(turns, ensure_ascii=False)}", max_tokens=250).strip()
                save_summary(session_id, summary)

            return response(200, {"reply": reply, "intent": "locator", "centers": centers})

        # -------------------------
        # FAQ path
        # -------------------------
        # Global top FAQs counting across all sessions
        faq_inc(message)

        # If country known, count question + attribute procedures immediately;
        # if not, procedures remain pending (already stored above).
        if current_country:
            analytics_inc(f"country#{current_country}", "metric#questions", 1)
            for proc in detected_procs:
                key = f"{current_country}|{proc}"
                if key not in resolved_pairs:
                    analytics_inc(f"country#{current_country}", f"procedure#{proc}", 1)
                    resolved_pairs.add(key)
            if resolved_pairs:
                save_state(session_id, {
                    **state,
                    "resolved_pairs_json": json.dumps(sorted(list(resolved_pairs))),
                    "pending_procedures_json": json.dumps([]),  # attributed now
                })

        reply = faq_reply(message, language)
        log_turn(session_id, user_id, message, reply, "faq", (current_country or "n/a"))

        return response(200, {"reply": reply, "intent": "faq"})

    except Exception as e:
        print("Unhandled error:", str(e))
        return response(500, {"error": str(e)})

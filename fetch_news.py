"""ledggit news fetcher. Free, standard library only.

1. Reads public news RSS (Google News) and the weekly economic calendar.
2. Makes ONE request per run to the Gemini API (free key) that summarises every
   instrument at once. One request instead of six keeps you inside the small
   free daily quota.
3. Writes news.json for the app. If the AI step fails, the reason is written
   on the cards so you can see what is wrong without opening the logs.
"""
import json, os, time, datetime as dt, urllib.request, urllib.parse, urllib.error
import xml.etree.ElementTree as ET

UA = {"User-Agent": "Mozilla/5.0 (ledggit news bot)"}
KEY = os.environ.get("GEMINI_API_KEY", "").strip()      # strip(): pasted keys often carry a hidden space or newline
ENV_MODEL = os.environ.get("GEMINI_MODEL", "").strip()
CAL = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"  # check its terms before going public
START = time.time()
BUDGET = 480  # seconds we allow ourselves to spend on the AI

INSTR = {
 "gold": {"short": "Gold", "name": "XAUUSD", "q": "gold price XAUUSD", "ccy": ["USD"]},
 "eur": {"short": "EUR/USD", "name": "EURUSD", "q": "EURUSD euro dollar", "ccy": ["USD", "EUR"]},
 "gbp": {"short": "GBP/USD", "name": "GBPUSD", "q": "GBPUSD pound sterling", "ccy": ["USD", "GBP"]},
 "jpy": {"short": "USD/JPY", "name": "USDJPY", "q": "USDJPY yen dollar", "ccy": ["USD", "JPY"]},
 "oil": {"short": "Oil", "name": "USOIL", "q": "crude oil prices Brent WTI", "ccy": ["USD"]},
 "nifty": {"short": "Nifty", "name": "NIFTY", "q": "Nifty 50 Sensex market", "ccy": ["INR"]},
}

def http(url, data=None, headers=None, timeout=40):
    """Returns (status_code, body_text). Status 0 means we could not connect."""
    try:
        req = urllib.request.Request(url, data=data, headers=headers or UA)
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read().decode("utf-8", "ignore")
    except urllib.error.HTTPError as e:
        try: body = e.read().decode("utf-8", "ignore")
        except Exception: body = ""
        return e.code, body
    except Exception as e:
        return 0, str(e)

def headlines(q):
    url = "https://news.google.com/rss/search?q=" + urllib.parse.quote(q + " when:2d") + "&hl=en-US&gl=US&ceid=US:en"
    code, txt = http(url)
    out = []
    if code == 200:
        try:
            for it in ET.fromstring(txt).iter("item"):
                src = it.find("source")
                out.append({"t": (it.findtext("title") or "").strip(),
                            "src": (src.text if src is not None else "News"),
                            "link": (it.findtext("link") or "")})
                if len(out) >= 8: break
        except Exception as e:
            print("rss parse failed", e)
    else:
        print("news fetch failed", code, q)
    return out

def calendar():
    code, txt = http(CAL)
    try: return json.loads(txt) if code == 200 else []
    except Exception: return []

def events_for(cal, ccy):
    res = []
    for e in cal:
        if e.get("country") in ccy and e.get("impact") in ("High", "Medium"):
            res.append(f'{str(e.get("date",""))[:16].replace("T"," ")} {e.get("country")} {e.get("title")} ({e.get("impact")}; forecast {e.get("forecast") or "n/a"}, previous {e.get("previous") or "n/a"})')
    return res[:8]

def srcs(heads):
    seen, out = set(), []
    for h in heads:
        if h["src"] not in seen and h["link"]:
            seen.add(h["src"]); out.append([h["src"], h["link"]])
    return out[:4]

def friendly(code, body):
    b = (body or "").lower()
    if code == 429 or "resource_exhausted" in b or "quota" in b:
        return "Google's free AI quota is used up for now (it resets daily)."
    if code in (400, 401, 403) and ("api key" in b or "api_key" in b or "permission" in b or "credential" in b):
        return "Google rejected the API key. Create a new key and replace the GEMINI_API_KEY secret."
    if code == 404:
        return "Google could not find the AI model."
    if code in (500, 502, 503) or "unavailable" in b or "overloaded" in b:
        return "Google's AI service is busy right now."
    if code == 0:
        return "Could not reach Google's AI service."
    return f"Google's AI service returned an error ({code})."

def model_list():
    """Ask Google which models this key may use. Flash-Lite first (largest free quota), then Flash."""
    names = []
    code, txt = http("https://generativelanguage.googleapis.com/v1beta/models?pageSize=200", headers={"x-goog-api-key": KEY})
    if code == 200:
        try:
            for m in json.loads(txt).get("models", []):
                n = m["name"].split("/")[-1]
                if ("generateContent" in m.get("supportedGenerationMethods", []) and n.startswith("gemini")
                        and not any(x in n for x in ("image", "tts", "live", "audio", "embed", "vision", "robotics", "computer", "thinking", "pro"))):
                    names.append(n)
        except Exception as e:
            print("could not read model list", e)
    else:
        print("model list failed:", code, txt[:200].replace(KEY, "***"))
    names.sort(reverse=True)
    names.sort(key=lambda n: (0 if "lite" in n else 1, 1 if ("preview" in n or "exp" in n) else 0))
    out = [m for m in [ENV_MODEL] if m] + names[:5]
    for m in ("gemini-3.8-flash", "gemini-flash-lite-latest", "gemini-flash-latest"):
        if m not in out: out.append(m)
    return out

def extract_json(txt):
    txt = txt.strip().removeprefix("```json").removeprefix("```").removesuffix("```").strip()
    a, b = txt.find("{"), txt.rfind("}")
    return json.loads(txt[a:b + 1])

def ask_all(batch):
    """One Gemini request for every instrument. Returns (cards_dict, model, error_text)."""
    if not KEY:
        return None, "", "AI summaries are switched off (no GEMINI_API_KEY secret found)."
    prompt = ("You brief retail traders in plain, friendly English. Use ONLY the headlines and calendar events given. "
              "Never invent prices or numbers. This is education, not advice.\n"
              "For EACH instrument key below write one card. Reply with ONE JSON object only, keyed by the same keys, each value shaped like:\n"
              '{"head":"one short headline","plain":"2 simple sentences on what is happening and why it matters",'
              '"bias":number from -1 (bearish) to 1 (bullish),"tag":"2-3 word label such as Leaning cautious",'
              '"pts":[["emoji","short title","one sentence"],["emoji","short title","one sentence"],["emoji","short title","one sentence"]],'
              '"watch":"the next key event to watch","plan":"one sentence on how to approach the day",'
              '"explain":"3 or 4 very simple sentences explaining this to a complete beginner"}\n'
              "DATA: " + json.dumps(batch))
    body = json.dumps({"contents": [{"parts": [{"text": prompt}]}], "generationConfig": {"responseMimeType": "application/json"}}).encode()
    hdr = {"Content-Type": "application/json", "x-goog-api-key": KEY}
    models = model_list()
    print("Models to try:", models)
    last = "Google's AI service did not answer."
    for m in models:
        for attempt in range(2):
            if time.time() - START > BUDGET:
                return None, "", last
            code, txt = http(f"https://generativelanguage.googleapis.com/v1beta/models/{m}:generateContent", body, hdr, timeout=90)
            if code == 200:
                try:
                    parts = json.loads(txt)["candidates"][0]["content"]["parts"]
                    cards = extract_json("".join(p.get("text", "") for p in parts if not p.get("thought")))
                    if isinstance(cards, dict) and cards:
                        print("Using AI model:", m)
                        return cards, m, ""
                    last = "The AI reply was empty."
                except Exception as e:
                    last = "The AI reply could not be read."
                    print("AI reply unreadable from", m, e)
                break  # try the next model
            last = friendly(code, txt)
            print("AI call failed:", m, code, txt[:240].replace(KEY, "***"))
            if code in (500, 502, 503, 0) and attempt == 0:
                time.sleep(8); continue
            break  # 404 / 429 / key problems: try the next model (each model has its own quota)
    return None, "", last

def valid(c):
    return isinstance(c, dict) and all(k in c for k in ("head", "plain", "bias", "tag", "pts", "watch", "plan")) and isinstance(c["pts"], list) and len(c["pts"]) >= 1

def fallback(heads, events, reason):
    return {"head": heads[0]["t"] if heads else "No fresh headlines",
            "plain": f"{reason} Showing the latest headlines instead.",
            "bias": 0, "tag": "Headlines only",
            "pts": [["\U0001F4F0", h["src"], h["t"]] for h in heads[:3]],
            "watch": events[0] if events else "Check the economic calendar for today.",
            "plan": "Keep size small until you have formed your own view."}

def main():
    print("AI key found" if KEY else "NO GEMINI_API_KEY found - headlines only")
    try:
        old = json.load(open("news.json", encoding="utf-8")).get("items", {})
    except Exception:
        old = {}
    cal = calendar()
    data, heads_by, ev_by = {}, {}, {}
    for k, info in INSTR.items():
        h = headlines(info["q"])
        if not h: continue
        heads_by[k] = h
        ev_by[k] = events_for(cal, info["ccy"])
        data[k] = {"instrument": info["name"], "headlines": [x["t"] for x in h], "calendar": ev_by[k]}
    if not data:
        print("Nothing fetched; keeping the old news.json"); return
    cards, model, err = ask_all(data) if KEY else (None, "", "AI summaries are switched off (no GEMINI_API_KEY secret found).")
    now = dt.datetime.now(dt.timezone.utc)
    items = {}
    for k, info in INSTR.items():
        if k not in data: continue
        c = cards.get(k) if cards else None
        if valid(c):
            c["bias"] = max(-1, min(1, float(c["bias"])))
            c["pts"] = [p[:3] for p in c["pts"][:3]]
            c["ai_at"] = now.isoformat()
        else:
            o = old.get(k)
            fresh = False
            if o and o.get("ai_at"):
                try: fresh = (now - dt.datetime.fromisoformat(o["ai_at"])).total_seconds() < 24 * 3600
                except Exception: pass
            if fresh:  # keep yesterday's AI summary rather than dropping to bare headlines
                c = dict(o); c["plain"] = (o.get("plain", "") + " (AI summary from earlier today.)").strip()
            else:
                c = fallback(heads_by[k], ev_by[k], err or "The AI did not return a summary for this item.")
        c.update({"short": info["short"], "name": info["name"], "src": srcs(heads_by[k])})
        items[k] = c
    stamp = now.strftime("%d %b %Y %H:%M UTC")
    out = {"updated": stamp, "ai": {"ok": bool(cards), "model": model, "note": err}, "items": items}
    with open("news.json", "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=1)
    print("Wrote news.json with", len(items), "instruments. AI ok:", bool(cards), "|", err)

main()

from http.server import BaseHTTPRequestHandler
import json, os, time, urllib.request, urllib.error

APIFY_TOKEN = os.environ.get("APIFY_API_TOKEN", "")
GEMINI_KEY  = os.environ.get("GEMINI_API_KEY", "")

def apify_run(direct_urls):
    body = json.dumps({
        "directUrls": direct_urls,
        "resultsType": "posts",
        "resultsLimit": 20,
        "proxy": {"useApifyProxy": True},
    }).encode()
    req = urllib.request.Request(
        f"https://api.apify.com/v2/acts/apify~instagram-scraper/runs?token={APIFY_TOKEN}",
        data=body, headers={"Content-Type": "application/json"}, method="POST"
    )
    with urllib.request.urlopen(req, timeout=30) as r:
        run = json.loads(r.read())["data"]
    run_id = run["id"]
    for _ in range(90):
        time.sleep(3)
        with urllib.request.urlopen(
            f"https://api.apify.com/v2/actor-runs/{run_id}?token={APIFY_TOKEN}", timeout=15
        ) as r:
            status = json.loads(r.read())["data"]["status"]
        if status in ("SUCCEEDED", "FAILED", "TIMED-OUT", "ABORTED"):
            break
    with urllib.request.urlopen(
        f"https://api.apify.com/v2/actor-runs/{run_id}/dataset/items?token={APIFY_TOKEN}&limit=200",
        timeout=15
    ) as r:
        return json.loads(r.read())

def extract_username(item):
    for k in ("ownerUsername","username","authorUsername"):
        if item.get(k): return str(item[k])
    owner = item.get("owner") or {}
    if owner.get("username"): return str(owner["username"])
    url = str(item.get("profileUrl") or item.get("url") or item.get("inputUrl") or "")
    import re
    m = re.search(r"instagram\.com/([^/?#]+)", url)
    return m.group(1) if m else "unknown"

def time_ago(ts_ms):
    h = int((time.time()*1000 - ts_ms) / 3600000)
    if h < 1: return "Just now"
    if h < 24: return f"{h}h ago"
    return f"{h//24}d ago"

def parse_ts(p):
    raw = p.get("timestamp") or p.get("takenAt") or p.get("taken_at")
    if not raw: return 0
    try:
        v = int(raw) * 1000 if isinstance(raw, (int,float)) and raw < 1e11 else int(raw)
        return v
    except:
        import datetime
        try:
            dt = datetime.datetime.fromisoformat(str(raw).replace("Z","+00:00"))
            return int(dt.timestamp()*1000)
        except:
            return 0

def classify_with_gemini(username, posts):
    import re
    now_ms = time.time() * 1000
    today_count = sum(1 for p in posts if (now_ms - parse_ts(p)) < 86400000 and parse_ts(p) > 0)
    samples = []
    for i, p in enumerate(posts[:15]):
        samples.append({
            "index": i+1,
            "caption": str(p.get("caption") or p.get("description") or "")[:400],
            "type": str(p.get("type") or ("Video" if p.get("isVideo") or p.get("videoUrl") else "Image")),
            "likes": int(p.get("likesCount") or p.get("likes") or 0),
            "comments": int(p.get("commentsCount") or p.get("comments") or 0),
        })
    prompt = f"""You are a social media content intelligence analyst. Analyze these {len(posts)} recent Instagram posts from @{username} ({today_count} posted in the last 24 hours).

Posts:
{json.dumps(samples, indent=2)}

First figure out what niche/industry this account is in. Then classify into SPECIFIC content categories.

DO NOT use generic labels. Use actual topics from captions.

Return ONLY valid JSON (no markdown, no code fences):
{{
  "detectedNiche": "e.g. Clinical Dietitian / Hospital / Fashion Brand",
  "topics": ["specific topic 1", "specific topic 2", "specific topic 3"],
  "contentCategories": [
    {{"category": "exact category name", "count": 2, "description": "what these posts covered"}},
    {{"category": "another category", "count": 1, "description": "what these posts covered"}}
  ],
  "aiSummary": "Today @{username} (a [detected niche]) posted [X] times focusing on [specific topics]. [One observation about their strategy]."
}}"""

    for model in ["gemini-1.5-flash", "gemini-1.5-flash-latest", "gemini-pro"]:
        try:
            body = json.dumps({"contents":[{"parts":[{"text": prompt}]}]}).encode()
            req = urllib.request.Request(
                f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={GEMINI_KEY}",
                data=body, headers={"Content-Type":"application/json"}, method="POST"
            )
            with urllib.request.urlopen(req, timeout=30) as r:
                resp = json.loads(r.read())
            text = resp["candidates"][0]["content"]["parts"][0]["text"]
            text = re.sub(r"```json\n?","",text); text = re.sub(r"```\n?","",text).strip()
            m = re.search(r"\{[\s\S]*\}", text)
            if m:
                parsed = json.loads(m.group())
                if parsed.get("aiSummary") and parsed.get("contentCategories"):
                    return parsed
        except Exception as e:
            print(f"Gemini {model} failed: {e}")

    all_words = []
    for p in posts:
        for w in str(p.get("caption") or "").split():
            if len(w) > 4 and not w.startswith("#"): all_words.append(w.lower())
    from collections import Counter
    top = [w for w,_ in Counter(all_words).most_common(5)]
    return {
        "detectedNiche": "Unknown",
        "topics": top or ["General Content"],
        "contentCategories": [{"category":"Mixed Content","count":len(posts),"description":f"{len(posts)} recent posts"}],
        "aiSummary": f"@{username} posted {today_count} time{'s' if today_count!=1 else ''} in the last 24 hours.",
    }

class handler(BaseHTTPRequestHandler):
    def do_POST(self):
        length = int(self.headers.get("Content-Length",0))
        body = json.loads(self.rfile.read(length))
        urls = body.get("urls",[])
        if not urls:
            self._json({"error":"No URLs provided"},400); return
        if not APIFY_TOKEN:
            self._json({"error":"APIFY_API_TOKEN not configured"},500); return

        import re
        direct_urls = []
        for u in urls:
            u = u.strip().lstrip("@")
            direct_urls.append(u if u.startswith("http") else f"https://www.instagram.com/{u}/")

        allowed = set()
        for u in direct_urls:
            m = re.search(r"instagram\.com/([^/?#]+)", u)
            if m: allowed.add(m.group(1).lower())

        try:
            items = apify_run(direct_urls)
        except Exception as e:
            self._json({"error": str(e)}, 500); return

        profile_data = {n: [] for n in allowed}
        for item in items:
            owner = extract_username(item).lower()
            if owner not in allowed:
                inp = str(item.get("inputUrl") or item.get("searchTerm") or "")
                m = re.search(r"instagram\.com/([^/?#]+)", inp)
                if m and m.group(1).lower() in allowed: owner = m.group(1).lower()
            if owner in allowed: profile_data[owner].append(item)

        now_ms = time.time() * 1000
        digests = []
        for username, posts in profile_data.items():
            if not posts: continue
            with_ts = [(p, parse_ts(p)) for p in posts]
            today = [p for p,ts in with_ts if ts > 0 and now_ms - ts < 86400000]
            week  = [p for p,ts in with_ts if ts > 0 and now_ms - ts < 604800000]

            type_counts = {}
            for p in posts:
                t = str(p.get("type") or "")
                if not t or t == "undefined": t = "Video" if p.get("isVideo") or p.get("videoUrl") else "Image"
                if t in ("Sidecar","GraphSidecar"): t = "Carousel"
                if t == "GraphImage": t = "Image"
                if t == "GraphVideo": t = "Video"
                type_counts[t] = type_counts.get(t,0) + 1
            content_types = sorted([{"type":k,"count":v} for k,v in type_counts.items()], key=lambda x:-x["count"])

            eng_today = sum(int(p.get("likesCount") or p.get("likes") or 0) + int(p.get("commentsCount") or p.get("comments") or 0) for p in today)

            sorted_posts = sorted(with_ts, key=lambda x: int(x[0].get("likesCount") or x[0].get("likes") or 0) + int(x[0].get("commentsCount") or x[0].get("comments") or 0), reverse=True)
            top_p, top_ts = (sorted_posts[0] if sorted_posts else (None, 0))
            short = str(top_p.get("shortCode") or top_p.get("shortcode") or top_p.get("id") or "") if top_p else ""

            to_analyze = today if today else posts[:10]
            gemini = classify_with_gemini(username, to_analyze)
            latest_ts = max((ts for _,ts in with_ts if ts > 0), default=0)

            digests.append({
                "username": username,
                "profileUrl": f"https://www.instagram.com/{username}/",
                "totalPostsToday": len(today),
                "totalPostsWeek": len(week),
                "contentTypes": content_types,
                "topics": gemini.get("topics",[]),
                "contentCategories": gemini.get("contentCategories",[]),
                "aiSummary": gemini.get("aiSummary",""),
                "detectedNiche": gemini.get("detectedNiche",""),
                "engagementToday": eng_today,
                "topPost": {
                    "caption": str(top_p.get("caption") or top_p.get("description") or "")[:200],
                    "likes": int(top_p.get("likesCount") or top_p.get("likes") or 0),
                    "comments": int(top_p.get("commentsCount") or top_p.get("comments") or 0),
                    "postedAt": time_ago(top_ts) if top_ts else "",
                    "url": str(top_p.get("url") or (f"https://www.instagram.com/p/{short}/" if short else f"https://www.instagram.com/{username}/")),
                } if top_p else None,
                "lastPostedAt": time_ago(latest_ts) if latest_ts else "Unknown",
            })

        digests.sort(key=lambda x: -x["totalPostsToday"])
        import datetime
        self._json({"digests": digests, "fetchedAt": datetime.datetime.utcnow().isoformat()+"Z"})

    def _json(self, data, status=200):
        body = json.dumps(data).encode()
        self.send_response(status)
        self.send_header("Content-Type","application/json")
        self.send_header("Access-Control-Allow-Origin","*")
        self.send_header("Content-Length",str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self):
        self.send_response(200)
        self.send_header("Access-Control-Allow-Origin","*")
        self.send_header("Access-Control-Allow-Methods","POST,OPTIONS")
        self.send_header("Access-Control-Allow-Headers","Content-Type")
        self.end_headers()

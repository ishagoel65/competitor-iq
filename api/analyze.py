from http.server import BaseHTTPRequestHandler
import json, os, time, urllib.request, re
from collections import Counter

APIFY_TOKEN = os.environ.get("APIFY_API_TOKEN", "")
GEMINI_KEY  = os.environ.get("GEMINI_API_KEY", "")

def apify_run(direct_urls):
    body = json.dumps({
        "directUrls": direct_urls,
        "resultsType": "posts",
        "resultsLimit": 15,
        "proxy": {"useApifyProxy": True},
    }).encode()
    req = urllib.request.Request(
        f"https://api.apify.com/v2/acts/apify~instagram-scraper/runs?token={APIFY_TOKEN}",
        data=body, headers={"Content-Type":"application/json"}, method="POST"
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
        if status in ("SUCCEEDED","FAILED","TIMED-OUT","ABORTED"): break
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
    m = re.search(r"instagram\.com/([^/?#]+)", url)
    return m.group(1) if m else "unknown"

def parse_ts(p):
    raw = p.get("timestamp") or p.get("takenAt") or p.get("taken_at") or p.get("date")
    if not raw: return 0
    try:
        v = int(raw)*1000 if isinstance(raw,(int,float)) and raw < 1e11 else int(raw)
        return v
    except:
        import datetime
        try:
            dt = datetime.datetime.fromisoformat(str(raw).replace("Z","+00:00"))
            return int(dt.timestamp()*1000)
        except: return 0

def basic_stats(posts):
    type_counts = {}
    for p in posts:
        t = str(p.get("type") or "")
        if not t or t=="undefined": t = "Video" if p.get("isVideo") or p.get("videoUrl") else "Image"
        if t in ("Sidecar","GraphSidecar"): t = "Carousel"
        if t == "GraphImage": t = "Image"
        if t == "GraphVideo": t = "Video"
        type_counts[t] = type_counts.get(t,0)+1
    total = len(posts) or 1
    top_types = sorted([{"type":k,"percentage":round(v/total*100)} for k,v in type_counts.items()], key=lambda x:-x["percentage"])

    hashtag_counts = Counter()
    for p in posts:
        tags = list(p.get("hashtags") or [])
        cap_tags = re.findall(r"#\w+", str(p.get("caption") or p.get("description") or ""))
        for tag in tags + cap_tags:
            hashtag_counts[tag.lower()] += 1
    top_hashtags = [t for t,_ in hashtag_counts.most_common(6)]

    engs = [int(p.get("likesCount") or p.get("likes") or 0) + int(p.get("commentsCount") or p.get("comments") or 0) for p in posts]
    avg_eng = sum(engs)/(len(engs) or 1)
    avg_label = "high" if avg_eng > 5000 else "medium" if avg_eng > 500 else "low"

    timestamps = sorted([ts for ts in [parse_ts(p) for p in posts] if ts > 0], reverse=True)
    freq = "Not enough data"
    if len(timestamps) >= 2:
        span = (timestamps[0]-timestamps[-1])/(1000*60*60*24)
        per_week = f"{(len(timestamps)/span*7):.1f}" if span > 0 else "?"
        freq = f"~{per_week} posts/week"
    elif len(timestamps)==1:
        freq = "1 post found (limited data)"

    return {"topContentTypes":top_types,"topHashtags":top_hashtags,"avgEngagement":avg_label,"avgEng":round(avg_eng),"postingFrequency":freq,"total":total}

def gemini_analysis(username, posts, stats):
    samples = []
    for p in posts[:12]:
        samples.append({
            "caption": str(p.get("caption") or p.get("description") or "")[:300],
            "likes": int(p.get("likesCount") or p.get("likes") or 0),
            "comments": int(p.get("commentsCount") or p.get("comments") or 0),
            "type": str(p.get("type") or ("Video" if p.get("isVideo") else "Image")),
            "hashtags": (list(p.get("hashtags") or []))[:5],
        })

    content_mix = ", ".join(f"{c['percentage']}% {c['type']}" for c in stats["topContentTypes"])
    prompt = f"""You are a social media competitor intelligence analyst. First detect what industry/niche this account is in, then analyze accordingly.

Analyze these {len(posts)} recent Instagram posts from @{username}.

Stats:
- Average engagement per post: {stats['avgEng']} (likes + comments)
- Posting frequency: {stats['postingFrequency']}
- Content mix: {content_mix}
- Top hashtags: {', '.join(stats['topHashtags']) or 'none'}

Post samples:
{json.dumps(samples, indent=2)}

Return ONLY valid JSON (no markdown, no code fences):
{{
  "contentThemes": ["specific theme 1", "specific theme 2", "specific theme 3"],
  "contentStrategy": "2-3 sentences describing exactly what this account posts, their tone, and target audience",
  "recommendations": [
    "Specific recommendation based on actual content",
    "Specific recommendation based on engagement patterns",
    "Specific recommendation about hashtags or posting strategy"
  ]
}}"""

    for model in ["gemini-1.5-flash","gemini-1.5-flash-latest","gemini-pro"]:
        try:
            body = json.dumps({"contents":[{"parts":[{"text":prompt}]}]}).encode()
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
                if parsed.get("recommendations") and parsed.get("contentThemes"):
                    return parsed
        except Exception as e:
            print(f"Gemini {model} failed: {e}")

    top_type = stats["topContentTypes"][0] if stats["topContentTypes"] else {"type":"images","percentage":100}
    return {
        "contentThemes": ["Content Strategy","Audience Engagement","Brand Awareness"],
        "contentStrategy": f"@{username} posts {stats['postingFrequency'].lower()} with {top_type['percentage']}% {top_type['type']}. Average engagement is {stats['avgEng']} interactions per post.",
        "recommendations": [
            f"With {stats['avgEng']} avg interactions, {'focus on more interactive content like polls and Q&As' if stats['avgEngagement']=='low' else 'maintain consistency and double down on best-performing formats'}.",
            f"{'Your video-first approach is strong — add captions to Reels for accessibility' if top_type['type']=='Video' else 'Add more Reels — video content gets 2-3x more reach than static images'}.",
            f"{'Your top hashtags (' + ', '.join(stats['topHashtags'][:3]) + ') are a good start — also target niche-specific hashtags' if stats['topHashtags'] else 'No hashtag strategy detected — add 5-10 niche hashtags per post to improve discoverability'}.",
        ],
    }

class handler(BaseHTTPRequestHandler):
    def do_POST(self):
        length = int(self.headers.get("Content-Length",0))
        body = json.loads(self.rfile.read(length))
        urls = body.get("urls",[])
        if not urls: self._json({"error":"No URLs provided"},400); return
        if not APIFY_TOKEN: self._json({"error":"APIFY_API_TOKEN not configured"},500); return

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

        profile_data = {n:[] for n in allowed}
        for item in items:
            owner = extract_username(item).lower()
            if owner not in allowed:
                inp = str(item.get("inputUrl") or item.get("searchTerm") or "")
                m = re.search(r"instagram\.com/([^/?#]+)", inp)
                if m and m.group(1).lower() in allowed: owner = m.group(1).lower()
            if owner in allowed: profile_data[owner].append(item)

        profiles = []
        for username, posts in profile_data.items():
            if not posts: continue
            stats = basic_stats(posts)
            ai = gemini_analysis(username, posts, stats)
            profiles.append({
                "username": username,
                "postCount": len(posts),
                "latestPost": str(posts[0].get("timestamp") or posts[0].get("takenAt") or ""),
                "analysis": {
                    "contentThemes": ai["contentThemes"],
                    "postingFrequency": stats["postingFrequency"],
                    "topContentTypes": stats["topContentTypes"],
                    "avgEngagement": stats["avgEngagement"],
                    "topHashtags": stats["topHashtags"],
                    "contentStrategy": ai["contentStrategy"],
                    "recommendations": ai["recommendations"],
                },
            })

        import datetime
        self._json({"profiles": profiles, "scrapedAt": datetime.datetime.utcnow().isoformat()+"Z"})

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

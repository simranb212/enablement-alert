#!/usr/bin/env python3
"""Daily alert of new GTM Enablement roles across a fixed list of AI companies.

Usage: python3 -I enablement_alert.py <data_dir>

Keeps state in <data_dir>/state.json and writes an HTML report to
<data_dir>/reports/<date>.html (plus latest.html). Prints a markdown summary.
"""
import concurrent.futures as cf
import fcntl
import datetime as dt
import html
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

UA = {"User-Agent": "Mozilla/5.0 (Macintosh) enablement-alert"}

ASHBY = {
    "OpenAI": "openai", "Sarvam": "sarvam", "Lovable": "lovable", "Cognition": "cognition",
    "TypeSafe AI": "typesafe-ai", "OpenRouter": "openrouter",
    "Synthesia": "synthesia", "Cohere": "cohere", "Notion": "notion", "Midjourney": "midjourney",
    "ElevenLabs": "elevenlabs", "Perplexity": "perplexity", "Harvey": "harvey",
    "Fireworks AI": "fireworks", "Legora": "legora", "Mistral": "mistral.ai",
    "Higgsfield AI": "higgsfieldai", "Sierra": "sierra", "Ode with Anthropic": "odewithanthropic",
    "Replit": "replit", "n8n": "n8n", "Reflection AI": "reflectionai",
}
GREENHOUSE = {
    "Figma": "figma", "Anthropic": "anthropic", "Scale AI": "scaleai",
    "Glean": "gleanwork", "bolt.new (StackBlitz)": "stackblitz", "HeyGen": "heygen",
}

# GTM enablement: title mentions enablement, but not engineering / IT / recruiting roles.
INCLUDE = re.compile(r"enablement", re.I)
EXCLUDE = re.compile(
    r"\b(engineer|engineering|software|developer|architect|IT|SaaS|workload|infrastructure|"
    r"recruit\w*|sourcing|data platform|security engineer|product manager|manufacturing|risk)\b", re.I)


def is_gtm_enablement(title):
    return bool(INCLUDE.search(title)) and not EXCLUDE.search(title)


def fetch(url, as_json=True, tries=4):
    err = None
    for i in range(tries):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=30) as r:
                body = r.read()
            return json.loads(body) if as_json else body.decode("utf-8", "replace")
        except Exception as e:  # noqa: BLE001
            err = e
            time.sleep(2 * (i + 1))
    raise err


def job(company, jid, title, location, url):
    return {"key": f"{company}::{jid}", "company": company, "title": " ".join(title.split()),
            "location": location or "", "url": url}


def src_ashby(company, slug):
    d = fetch(f"https://api.ashbyhq.com/posting-api/job-board/{urllib.parse.quote(slug)}")
    return [job(company, j["id"], j["title"], j.get("location"), j.get("jobUrl"))
            for j in d["jobs"]]


def src_greenhouse(company, slug):
    d = fetch(f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs")
    return [job(company, j["id"], j["title"], (j.get("location") or {}).get("name"),
                j.get("absolute_url")) for j in d["jobs"]]


def src_greenhouse_program(company, slug, program):
    """Greenhouse board shared by several programs; keep only jobs tagged with `program`.
    xAI (Grok) now hires through SpaceX's board under the "SpaceXSI" program."""
    d = fetch(f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs")
    out = []
    for j in d["jobs"]:
        progs = [v for m in (j.get("metadata") or []) if m.get("name") == "Program"
                 for v in (m["value"] if isinstance(m["value"], list) else [m["value"]])]
        if program in progs:
            out.append(job(company, j["id"], j["title"], (j.get("location") or {}).get("name"),
                           j.get("absolute_url")))
    return out


def src_gem(company, slug):
    """Gem job boards (Groq)."""
    d = fetch(f"https://api.gem.com/job_board/v0/{slug}/job_posts/")
    return [job(company, j["id"], j["title"], (j.get("location") or {}).get("name"), j["absolute_url"])
            for j in d]


def src_workable(company, slug):
    """Workable job boards (Hugging Face); POST search, paginated by token."""
    out, token = [], None
    for _ in range(20):
        body = {"query": "", "location": [], "department": [], "worktype": [], "remote": []}
        if token:
            body["token"] = token
        req = urllib.request.Request(
            f"https://apply.workable.com/api/v3/accounts/{slug}/jobs", data=json.dumps(body).encode(),
            headers={**UA, "Content-Type": "application/json"})
        d = None
        for i in range(3):
            try:
                d = json.load(urllib.request.urlopen(req, timeout=30))
                break
            except Exception as e:  # noqa: BLE001
                err = e
                time.sleep(2 * (i + 1))
        if d is None:
            raise err
        for j in d["results"]:
            loc = j.get("location") or {}
            place = ", ".join(x for x in (loc.get("city"), loc.get("region"), loc.get("country")) if x)
            if j.get("remote") and place:
                place = f"Remote, {place}"
            out.append(job(company, j["shortcode"], j["title"], place or ("Remote" if j.get("remote") else ""),
                           f"https://apply.workable.com/{slug}/j/{j['shortcode']}/"))
        token = d.get("nextPage")
        if not token or not d["results"]:
            break
    return out


def _workday_place(text, path):
    """Workday gives 'US, CA, Santa Clara' or '3 Locations'; fall back to the URL path's first place."""
    m = re.fullmatch(r"([A-Z]{2}), ([A-Z]{2}), (.+)", text or "")
    if m:
        return f"{m.group(3)}, {m.group(2)}"
    m = re.fullmatch(r"([A-Z]{2}), (.+)", text or "")
    if m:
        return f"{m.group(2)}, {m.group(1)}"
    if text and not re.fullmatch(r"\d+ Locations?", text):
        return text
    seg = path.split("/")[2] if path.count("/") >= 2 else ""
    parts = seg.split("-")
    if len(parts) >= 3 and len(parts[0]) == 2 and len(parts[1]) == 2:  # US-CA-Santa-Clara
        return f"{' '.join(parts[2:])}, {parts[1]}"
    return seg.replace("-", " ")


def src_workday(company, host, tenant, site, cache, search="enablement", budget=300, ttl_hours=6):
    """Workday career sites (NVIDIA). Their job list is huge, so only postings matching `search`
    (full text) are fetched; titles are filtered afterwards like everywhere else.

    The first page reports the total; the remaining pages are fetched 4 at a time. If the whole
    read can't finish within `budget` seconds it raises, so the source is reported as unreadable
    (and its roles are never treated as removed) instead of returning a partial list."""
    base = f"https://{host}/wday/cxs/{tenant}/{site}/jobs"
    deadline = time.time() + budget
    # Workday rate-limits (HTTP 429) because a full read is ~40 requests, and the 9 AM job, the Claude
    # task, manual runs and the "Run now" button can all happen in one day. So reuse the last good
    # read for `ttl_hours`; only the matching postings are kept.
    c = cache.get(company)
    if c and time.time() - c["time"] < ttl_hours * 3600:
        return c["jobs"]

    def page(offset):
        err = None
        for i in range(6):
            if time.time() > deadline:
                raise TimeoutError(f"{company}: not finished within {budget}s")
            try:
                req = urllib.request.Request(base, data=json.dumps(
                    {"appliedFacets": {}, "limit": 20, "offset": offset, "searchText": search}).encode(),
                    headers={**UA, "Content-Type": "application/json"})
                return json.load(urllib.request.urlopen(req, timeout=20))
            except urllib.error.HTTPError as e:
                err = e
                if e.code == 429:  # rate limited: wait as long as the server asks, else back off
                    wait = e.headers.get("Retry-After", "")
                    time.sleep(min(int(wait), 60) if wait.isdigit() else 5 * (i + 1))
                else:
                    time.sleep(2 * (i + 1))
            except Exception as e:  # noqa: BLE001
                err = e
                time.sleep(2 * (i + 1))
        raise err

    first = page(0)
    pages = [first]
    total = min(first.get("total") or 0, 1500)
    if total > 20:
        with cf.ThreadPoolExecutor(2) as ex:  # gentle: Workday rate-limits bursts
            pages += list(ex.map(page, range(20, total, 20)))
    jobs = [job(company, j["externalPath"], j["title"],
                _workday_place(j.get("locationsText"), j["externalPath"]),
                f"https://{host}/en-US/{site}{j['externalPath']}")
            for d in pages for j in (d.get("jobPostings") or [])
            if j.get("externalPath") and j.get("title")]  # Workday sometimes lists a bare job id
    cache[company] = {"time": time.time(), "jobs": [j for j in jobs if INCLUDE.search(j["title"])]}
    return jobs


def src_canva(company):
    out, offset = [], 0
    while True:
        d = fetch(f"https://api.smartrecruiters.com/v1/companies/Canva/postings?limit=100&offset={offset}")
        for j in d["content"]:
            loc = j.get("location") or {}
            out.append(job(company, j["id"], j["name"],
                           ", ".join(x for x in (loc.get("city"), loc.get("country", "").upper()) if x),
                           f"https://jobs.smartrecruiters.com/Canva/{j['id']}"))
        offset += 100
        if offset >= d.get("totalFound", 0) or not d["content"]:
            return out


def src_deepmind(company):
    # Google Careers search is full-text; we filter titles client-side afterwards.
    out, seen = [], set()
    base = "https://www.google.com/about/careers/applications/jobs/results"
    for page in range(1, 6):
        h = fetch(f"{base}?company=DeepMind&q=enablement&page={page}", as_json=False)
        ids = list(dict.fromkeys(re.findall(r"jobs/results/(\d+)-[a-z0-9-]+", h)))
        cards = list(re.finditer(r'<h3 class="QJPWVe">([^<]+)</h3>', h))
        found = []
        for n, m in enumerate(cards):
            end = cards[n + 1].start() if n + 1 < len(cards) else len(h)
            loc = re.search(r'<span class="r0wTof[^"]*">([^<]+)</span>', h[m.end():end])
            found.append((html.unescape(m.group(1)), html.unescape(loc.group(1)) if loc else ""))
        new = [(i, t, l) for i, (t, l) in zip(ids, found) if i not in seen]
        if not new:
            break
        for i, t, l in new:
            seen.add(i)
            out.append(job(company, i, t, l, f"{base}/{i}"))
    return out


def src_meta(company, cache):
    """Meta's site is JS-rendered; diff its sitemap and read each unseen job page once.

    cache maps job id -> {"t": title, "l": location}. Older entries are bare title
    strings; matching ones are refetched to pick up their location.
    """
    xml = fetch("https://www.metacareers.com/jobs/sitemap.xml", as_json=False)
    ids = list(dict.fromkeys(re.findall(r"/profile/job_details/(\d+)/", xml)))
    todo = [i for i in ids if i not in cache
            or (isinstance(cache[i], str) and is_gtm_enablement(cache[i]))]

    def details(i):
        try:
            h = fetch(f"https://www.metacareers.com/profile/job_details/{i}/", as_json=False, tries=2)
            m = re.search(r'<meta property="og:title" content="([^"]*)"', h)
            if not m:
                return i, None
            locs = []
            ld = re.search(r'<script type="application/ld\+json"[^>]*>(.*?)</script>', h, re.S)
            if ld:
                try:
                    places = json.loads(ld.group(1)).get("jobLocation") or []
                    locs = [p.get("name", "") for p in (places if isinstance(places, list) else [places])]
                except ValueError:
                    pass
            return i, {"t": html.unescape(m.group(1)), "l": "; ".join(x for x in locs if x)}
        except Exception:  # noqa: BLE001
            return i, None

    with cf.ThreadPoolExecutor(8) as ex:
        for i, d in ex.map(details, todo):
            if d:
                cache[i] = d
    # Drop cached entries for jobs no longer listed.
    live = set(ids)
    for i in list(cache):
        if i not in live:
            del cache[i]
    norm = {i: (c if isinstance(c, dict) else {"t": c, "l": ""}) for i, c in cache.items()}
    return [job(company, i, norm[i]["t"], norm[i]["l"],
                f"https://www.metacareers.com/profile/job_details/{i}/") for i in ids if i in norm]


UNRESOLVED = {}  # company -> note, for companies with no readable job board

# Sources switched off on purpose: not fetched, shown under "Source issues" as paused, and their
# known roles are kept (never reported as removed). Delete an entry to resume checking it.
PAUSED = {"NVIDIA": "paused at your request (NVIDIA was rate-limiting requests)"}

REGIONS = {
    "Remote": r"remote|anywhere",
    "Americas": r"\b(us|usa|u\.s\.|united states|americas?|north america|latam|canada|toronto|vancouver|"
                r"mexico|brazil|s[aã]o paulo|san francisco|sf|new york|nyc|ny|washington|dc|seattle|austin|"
                r"boston|chicago|nashville|mountain view|palo alto|menlo park|los angeles|atlanta|denver|"
                r"miami|ca|tx|wa|ma|il|tn|ga|co)\b",
    "EMEA": r"\b(emea|europe|uk|united kingdom|england|london|ireland|dublin|paris|france|berlin|munich|"
            r"germany|dach|stockholm|sweden|amsterdam|netherlands|zurich|switzerland|madrid|barcelona|"
            r"spain|lisbon|portugal|milan|italy|warsaw|poland|copenhagen|denmark|oslo|helsinki|"
            r"tel aviv|israel|dubai|uae|saudi|riyadh)\b",
    "APAC": r"\b(apac|asia|japan|tokyo|korea|seoul|australia|sydney|melbourne|singapore|india|"
            r"bengaluru|bangalore|mumbai|delhi|gurgaon|hyderabad|philippines|makati|manila|vietnam|"
            r"ho chi minh|hong kong|taipei|taiwan|jakarta|indonesia|new zealand|auckland)\b",
}


def regions_of(location):
    if not location.strip():
        return ["Not listed"]
    found = [r for r, rx in REGIONS.items() if re.search(rx, location, re.I)]
    return found or ["Other"]


# --- Location normalisation: every board formats places differently ("New York City",
# "New York, NY", "San Francisco, CA | New York City, NY"), so reduce each to "City, Country".
US = "United States"
US_STATES = {
    "AL", "AK", "AZ", "AR", "CA", "CO", "CT", "DE", "FL", "GA", "HI", "ID", "IL", "IN", "IA", "KS", "KY",
    "LA", "ME", "MD", "MA", "MI", "MN", "MS", "MO", "MT", "NE", "NV", "NH", "NJ", "NM", "NY", "NC", "ND",
    "OH", "OK", "OR", "PA", "RI", "SC", "SD", "TN", "TX", "UT", "VT", "VA", "WA", "WV", "WI", "WY", "DC",
    "ALABAMA", "ALASKA", "ARIZONA", "CALIFORNIA", "COLORADO", "CONNECTICUT", "FLORIDA", "GEORGIA",
    "ILLINOIS", "MASSACHUSETTS", "MICHIGAN", "MINNESOTA", "NEW JERSEY", "NORTH CAROLINA", "OHIO",
    "OREGON", "PENNSYLVANIA", "TENNESSEE", "TEXAS", "UTAH", "VIRGINIA", "WASHINGTON", "NEW YORK",
}
COUNTRY_ALIASES = {
    "us": US, "usa": US, "u.s.": US, "u.s.a.": US, "united states": US, "united states of america": US,
    "uk": "United Kingdom", "u.k.": "United Kingdom", "united kingdom": "United Kingdom",
    "england": "United Kingdom", "scotland": "United Kingdom", "great britain": "United Kingdom",
    "korea": "South Korea", "south korea": "South Korea", "republic of korea": "South Korea",
    "uae": "United Arab Emirates", "united arab emirates": "United Arab Emirates",
    "the netherlands": "Netherlands", "deutschland": "Germany",
}
COUNTRIES = {
    "Australia", "Brazil", "Canada", "China", "Denmark", "Finland", "France", "Germany", "Hong Kong",
    "India", "Indonesia", "Ireland", "Israel", "Italy", "Japan", "Mexico", "Netherlands", "New Zealand",
    "Norway", "Philippines", "Poland", "Portugal", "Saudi Arabia", "Singapore", "South Korea", "Spain",
    "Sweden", "Switzerland", "Taiwan", "United Arab Emirates", "United Kingdom", US, "Vietnam",
}
CITY_ALIASES = {
    "new york city": "New York", "nyc": "New York", "ny": "New York", "sf": "San Francisco",
    "bangalore": "Bengaluru", "ho chi minh": "Ho Chi Minh City", "saigon": "Ho Chi Minh City",
    "sao paulo": "São Paulo", "munchen": "Munich", "münchen": "Munich", "washington dc": "Washington DC",
    "washington d.c.": "Washington DC", "makati city": "Makati", "gurugram": "Gurgaon",
}
CITY_COUNTRY = {
    **dict.fromkeys(["San Francisco", "New York", "Seattle", "Austin", "Boston", "Chicago", "Washington DC",
                     "Menlo Park", "Mountain View", "Palo Alto", "Burlingame", "Sunnyvale", "San Jose",
                     "Nashville", "Los Angeles", "Denver", "Atlanta", "Miami", "Bellevue", "Redmond",
                     "Dallas", "Houston", "San Diego", "Portland", "Philadelphia", "Pittsburgh"], US),
    "London": "United Kingdom", "Edinburgh": "United Kingdom", "Dublin": "Ireland", "Paris": "France",
    "Berlin": "Germany", "Munich": "Germany", "Hamburg": "Germany", "Stockholm": "Sweden",
    "Amsterdam": "Netherlands", "Zurich": "Switzerland", "Madrid": "Spain", "Barcelona": "Spain",
    "Lisbon": "Portugal", "Milan": "Italy", "Warsaw": "Poland", "Copenhagen": "Denmark", "Oslo": "Norway",
    "Helsinki": "Finland", "Tel Aviv": "Israel", "Dubai": "United Arab Emirates", "Riyadh": "Saudi Arabia",
    "Toronto": "Canada", "Vancouver": "Canada", "Montreal": "Canada", "Mexico City": "Mexico",
    "São Paulo": "Brazil", "Tokyo": "Japan", "Seoul": "South Korea", "Sydney": "Australia",
    "Melbourne": "Australia", "Singapore": "Singapore", "Bengaluru": "India", "Mumbai": "India",
    "Delhi": "India", "New Delhi": "India", "Gurgaon": "India", "Hyderabad": "India",
    "Makati": "Philippines", "Manila": "Philippines", "Ho Chi Minh City": "Vietnam", "Hanoi": "Vietnam",
    "Hong Kong": "Hong Kong", "Taipei": "Taiwan", "Jakarta": "Indonesia", "Auckland": "New Zealand",
    "Beijing": "China", "Shanghai": "China",
}
AREAS = {"europe": "Europe", "emea": "EMEA", "apac": "APAC", "asia": "Asia", "north america": "North America",
         "latam": "LATAM", "americas": "Americas", "worldwide": "Worldwide", "global": "Worldwide"}


def _country(part):
    p = part.strip().lower()
    if p in COUNTRY_ALIASES:
        return COUNTRY_ALIASES[p]
    return next((c for c in COUNTRIES if c.lower() == p), None)


def normalize_location(location):
    """Raw location text -> list of {"label", "country"}; label is "City, Country" where known."""
    places = []
    for piece in re.split(r"\s*[|;/•]\s*|\s+or\s+", location or ""):
        piece = re.sub(r"\b(?:HQ|Office|Hybrid|On-?site|In-?office)\b", "", piece, flags=re.I)
        piece = re.sub(r"\s+[-–]\s+|\(", ",", piece).replace(")", "")  # "Remote - EMEA", "Remote (US)"
        parts = [p.strip(" -–") for p in piece.split(",") if p.strip(" -–")]
        if not parts:
            continue
        remote = any(re.fullmatch(r"remote|anywhere", p, re.I) for p in parts)
        parts = [p for p in parts if not re.fullmatch(r"remote|anywhere", p, re.I)]
        country = city = area = None
        for p in parts:
            if _country(p):
                country = country or _country(p)
            elif p.upper() in US_STATES and p is not parts[0]:
                country = country or US
                if p.upper() == "DC" and parts[0].lower() == "washington":
                    city = "Washington DC"
            elif p.lower() in AREAS:
                area = AREAS[p.lower()]
            elif city is None:
                city = CITY_ALIASES.get(p.lower(), p)
        if city:
            city = CITY_ALIASES.get(city.lower(), city)
            country = country or CITY_COUNTRY.get(city)
        if remote:
            label = f"Remote, {country}" if country else (f"Remote, {area}" if area else "Remote")
        elif city:
            label = f"{city}, {country}" if country else city
        else:
            label = f"Any city, {country}" if country else area
        if label and label not in [x["label"] for x in places]:
            places.append({"label": label, "country": country or ("Remote" if remote and not area else area or "Other")})
    return places


RUN_JS = """
// "Run now" works when the report is opened from the local server (http://localhost:8765);
// on GitHub Pages the button opens the GitHub "Run workflow" page instead.
if (location.protocol.startsWith('http')) {
  const btn = document.getElementById('run-now'), msg = document.getElementById('run-msg');
  btn.hidden = false;
  if (location.hostname.endsWith('.github.io')) {
    // Published on GitHub Pages: refreshing means running the workflow on GitHub.
    const owner = location.hostname.split('.')[0], repo = location.pathname.split('/')[1];
    btn.textContent = '↻ Run on GitHub';
    btn.title = 'Opens GitHub: tap "Run workflow", wait about a minute, then reload this page';
    btn.addEventListener('click', () => window.open(
      'https://github.com/' + owner + '/' + repo + '/actions/workflows/daily.yml', '_blank'));
  } else btn.addEventListener('click', async () => {
    btn.disabled = true; msg.textContent = 'Checking all job boards… about 30 seconds';
    try {
      const r = await fetch('/run', {method: 'POST', headers: {'X-Run-Now': '1'}});
      if (!r.ok) throw new Error((await r.text()) || r.status);
      location.reload();
    } catch (e) { btn.disabled = false; msg.textContent = 'Run failed: ' + e.message; }
  });
}
"""

FILTER_JS = """
const $ = s => document.querySelector(s), $$ = s => [...document.querySelectorAll(s)];
const locBoxes = () => $$('#f-loc input[data-place]');
const selectedLocs = () => locBoxes().filter(b => b.checked).map(b => b.dataset.place);
function syncLocUI() {
  // Country boxes: ticked when all their places are, half-ticked when some are.
  $$('#f-loc input[data-country]').forEach(cb => {
    const kids = $$('#f-loc input[data-place][data-in="' + CSS.escape(cb.dataset.country) + '"]');
    const n = kids.filter(k => k.checked).length;
    cb.checked = n > 0 && n === kids.length; cb.indeterminate = n > 0 && n < kids.length;
  });
  const sel = selectedLocs();
  $('#f-loc .ms-btn span').textContent = !sel.length ? 'All locations'
    : sel.length === 1 ? sel[0] : sel.length + ' locations';
}
function applyFilters() {
  const co = $('#f-company').value, rg = $('#f-region').value, locs = new Set(selectedLocs());
  $$('table.roles').forEach(t => {
    let shown = 0;
    t.querySelectorAll('tr.role').forEach(r => {
      const ok = (!co || r.dataset.company === co) &&
                 (!rg || r.dataset.regions.split('|').includes(rg)) &&
                 (!locs.size || r.dataset.places.split('|').some(p => locs.has(p)));
      r.hidden = !ok; if (ok) shown++;
    });
    const total = t.querySelectorAll('tr.role').length;
    t.querySelector('tr.nomatch').hidden = shown > 0 || total === 0;
    const c = document.getElementById(t.dataset.count);
    if (c) c.textContent = (co || rg || locs.size) ? shown + ' of ' + total : total;
  });
  syncLocUI();
  const p = new URLSearchParams(); if (co) p.set('company', co); if (rg) p.set('region', rg);
  locs.forEach(l => p.append('loc', l));
  history.replaceState(null, '', p.toString() ? '#' + p : location.pathname);
}
// Location multi-select dropdown.
const panel = $('#f-loc .ms-panel');
$('#f-loc .ms-btn').addEventListener('click', e => { e.stopPropagation(); panel.hidden = !panel.hidden; });
document.addEventListener('click', e => { if (!$('#f-loc').contains(e.target)) panel.hidden = true; });
document.addEventListener('keydown', e => { if (e.key === 'Escape') panel.hidden = true; });
$$('#f-loc input[data-country]').forEach(cb => cb.addEventListener('change', () => {
  $$('#f-loc input[data-place][data-in="' + CSS.escape(cb.dataset.country) + '"]').forEach(k => k.checked = cb.checked);
  applyFilters();
}));
locBoxes().forEach(b => b.addEventListener('change', applyFilters));
$('#f-loc .ms-none').addEventListener('click', () => { locBoxes().forEach(b => b.checked = false); applyFilters(); });

const init = new URLSearchParams(location.hash.slice(1));
$('#f-company').value = init.get('company') || ''; $('#f-region').value = init.get('region') || '';
const initLocs = new Set(init.getAll('loc'));
locBoxes().forEach(b => b.checked = initLocs.has(b.dataset.place));
['#f-company', '#f-region'].forEach(s => $(s).addEventListener('change', applyFilters));
$('#f-clear').addEventListener('click', () => {
  $('#f-company').value = ''; $('#f-region').value = ''; locBoxes().forEach(b => b.checked = false); applyFilters();
});
applyFilters();
"""


def main():
    data_dir = os.path.expanduser(sys.argv[1] if len(sys.argv) > 1 else ".")
    os.makedirs(os.path.join(data_dir, "reports"), exist_ok=True)
    # One run at a time (9 AM job, "Run now" button, Claude task): later runs wait their turn.
    lock = open(os.path.join(data_dir, ".run.lock"), "w")
    fcntl.flock(lock, fcntl.LOCK_EX)
    state_path = os.path.join(data_dir, "state.json")
    state = json.load(open(state_path)) if os.path.exists(state_path) else {}
    seen = state.get("seen", {})            # key -> first-seen date, for GTM matches
    meta_cache = state.get("meta_titles", {})
    workday_cache = state.get("workday_cache", {})
    first_run = not state
    today = dt.date.today().isoformat()
    now = dt.datetime.now().astimezone()
    refreshed = now.strftime("%-I:%M %p ") + (now.tzname() or now.strftime("UTC%z"))

    tasks = {c: (src_ashby, (c, s)) for c, s in ASHBY.items()}
    tasks.update({c: (src_greenhouse, (c, s)) for c, s in GREENHOUSE.items()})
    tasks["Canva"] = (src_canva, ("Canva",))
    tasks["Groq"] = (src_gem, ("Groq", "groq"))
    tasks["SpaceX (SpaceXSI)"] = (src_greenhouse_program, ("SpaceX (SpaceXSI)", "spacex", "SpaceXSI"))
    tasks["Hugging Face"] = (src_workable, ("Hugging Face", "huggingface"))
    if "NVIDIA" not in PAUSED:
        tasks["NVIDIA"] = (src_workday, ("NVIDIA", "nvidia.wd5.myworkdayjobs.com", "nvidia", "NVIDIAExternalCareerSite", workday_cache))
    tasks["Google DeepMind"] = (src_deepmind, ("Google DeepMind",))
    tasks["Meta"] = (src_meta, ("Meta", meta_cache))

    results, errors, counts = [], {}, {}
    with cf.ThreadPoolExecutor(8) as ex:
        futs = {ex.submit(fn, *args): c for c, (fn, args) in tasks.items()}
        for f in cf.as_completed(futs):
            c = futs[f]
            try:
                jobs = f.result()
                counts[c] = len(jobs)
                results += [j for j in jobs if is_gtm_enablement(j["title"])]
            except urllib.error.HTTPError as e:
                errors[c] = (f"job board not found (HTTP 404). The company has probably moved or closed its "
                             f"board; find its current careers page and update the source" if e.code == 404
                             else f"HTTP {e.code}: {e.reason}")
            except Exception as e:  # noqa: BLE001
                errors[c] = f"{type(e).__name__}: {e}"

    current = {j["key"]: j for j in results}
    # open_roles: key -> job details of roles open at the last check (older state only kept dates).
    open_roles = state.get("open", {})
    # closed: key -> job details + "closed" date, kept 30 days for the "Removed earlier" table and
    # to recognise a role that comes back (a relisted role is reported as new again).
    closed = state.get("closed", {})
    failed = set(errors) | set(PAUSED)

    baselined = set(state.get("baselined", []))
    # Anything not seen before is new, including every role of a company read for the first time
    # (so adding a company lists its open roles under "New today" on that day). A role that came back
    # after being removed is also new again; its first_seen date is kept from the earlier sighting.
    new = [j for k, j in current.items() if k not in seen]
    relisted_now = {j["key"] for j in new if j["key"] in closed}
    for k in current:
        seen.setdefault(k, closed.get(k, {}).get("first_seen", today))
        closed.pop(k, None)
    baselined |= set(counts)

    # Roles open at the last check that are gone now. Skip sources that failed today: we can't
    # tell whether their roles closed.
    removed = [dict(j, first_seen=seen.get(k, j.get("first_seen", "")), closed=today)
               for k, j in open_roles.items()
               if k not in current and j["company"] not in failed]
    for j in removed:
        closed[j["key"]] = j
    cutoff = (dt.date.today() - dt.timedelta(days=30)).isoformat()
    closed = {k: j for k, j in closed.items() if j["closed"] >= cutoff}

    # "New today" / "Removed today" accumulate over every run on the same calendar date and
    # only reset when the date changes, so manual refreshes don't push entries down.
    fresh_new, fresh_removed = len(new), len(removed)
    prev = state.get("new_today")
    if prev and prev["date"] == today:
        new_keys = set(prev["keys"])
        relisted = set(prev.get("relisted", []))
    elif prev is None and state.get("last_run") == today:  # state from before this was tracked
        new_keys = {k for k, v in seen.items() if v == today}
        relisted = set()
    else:
        new_keys = set()
        relisted = set()
    new_keys = (new_keys | {j["key"] for j in new}) & set(current)  # gone again → "Removed today"
    relisted = (relisted | relisted_now) & new_keys
    removed_today = [j for j in closed.values() if j["closed"] == today]
    removed_earlier = sorted((j for j in closed.values() if j["closed"] != today),
                             key=lambda j: j["closed"], reverse=True)

    # Forget closed roles, but keep failed sources' roles so they don't re-alert later.
    seen = {k: v for k, v in seen.items() if k in current or k.split("::")[0] in failed}
    open_roles = {k: dict(j, first_seen=seen[k]) for k, j in current.items()}
    open_roles.update({k: j for k, j in state.get("open", {}).items() if j["company"] in failed})

    state = {"seen": seen, "open": open_roles, "closed": closed, "meta_titles": meta_cache,
             "workday_cache": workday_cache,
             "baselined": sorted(baselined), "new_today": {"date": today, "keys": sorted(new_keys), "relisted": sorted(relisted)},
             "last_run": today}
    json.dump(state, open(state_path, "w"), indent=1)

    by_co = lambda js: sorted(js, key=lambda j: (j["company"].lower(), j["title"].lower()))
    new, allopen = by_co(current[k] for k in new_keys), by_co(current.values())
    removed = by_co(removed_today)

    def places(j):
        return normalize_location(j["location"])

    RELIST_TAG = ' <span class="pill" title="Was removed earlier and has been posted again">↻ relisted</span>'
    def rows(js, count_id, removed_table=False):
        head = ("<tr><th>Company</th><th>Role</th><th>Location</th><th>First seen</th>"
                + ("<th>Removed</th>" if removed_table else "") + "</tr>")
        cols = 5 if removed_table else 4
        body = "\n".join(
            f'<tr class="role{" gone" if removed_table else ""}" data-company="{html.escape(j["company"])}" '
            f'data-regions="{html.escape("|".join(regions_of(j["location"])))}" '
            f'data-places="{html.escape("|".join(x["label"] for x in places(j)))}" '
            f'data-countries="{html.escape("|".join(dict.fromkeys(x["country"] for x in places(j))))}">'
            f'<td>{html.escape(j["company"])}</td><td><a href="{html.escape(j["url"] or "")}">'
            f'{html.escape(j["title"])}</a>{RELIST_TAG if j["key"] in relisted and not removed_table else ""}</td><td title="{html.escape(j["location"])}">'
            f'{" · ".join(html.escape(x["label"]) for x in places(j)) or "<span class=muted>—</span>"}</td>'
            f'<td>{j.get("first_seen") or seen.get(j["key"], "")}</td>'
            + (f'<td>{j["closed"]}</td>' if removed_table else "") + '</tr>' for j in js)
        empty = "" if js else f'<tr><td colspan="{cols}" class="muted">None</td></tr>'
        return (f'<table class="roles" data-count="{count_id}">{head}{body}{empty}'
                f'<tr class="nomatch" hidden><td colspan="{cols}" class="muted">No roles match these filters.</td></tr></table>')

    status = "".join(
        f'<li class="err"><b>{html.escape(c)}</b>: could not read — {html.escape(e)}</li>'
        for c, e in sorted(errors.items())) + "".join(
        f'<li class="err"><b>{html.escape(c)}</b>: {html.escape(m)}</li>' for c, m in UNRESOLVED.items()) + "".join(
        f'<li class="muted"><b>{html.escape(c)}</b>: {html.escape(m)}</li>' for c, m in PAUSED.items())
    if first_run:
        new = sorted(current.values(), key=lambda j: (j["company"].lower(), j["title"].lower()))
    new_title = ("Baseline: all currently open GTM Enablement roles" if first_run
                 else "New GTM Enablement roles today")
    open_by_co = {}
    for j in allopen:
        open_by_co[j["company"]] = open_by_co.get(j["company"], 0) + 1
    co_opts = "".join(f'<option value="{html.escape(c)}">{html.escape(c)} ({open_by_co.get(c, 0)})</option>'
                      for c in sorted(tasks, key=str.lower))
    # Location dropdown: one entry per normalised place, grouped by country, with open-role counts.
    by_country = {}
    for j in [*allopen, *new, *removed, *removed_earlier]:
        for x in places(j):
            by_country.setdefault(x["country"], {}).setdefault(x["label"], set())
            if j["key"] in current:
                by_country[x["country"]][x["label"]].add(j["key"])
    last = {"Remote", "Other", "Europe", "EMEA", "APAC", "Asia", "North America", "LATAM", "Americas", "Worldwide"}
    loc_groups = ""
    for c in sorted(by_country, key=lambda c: (c in last, c.lower())):
        labels = by_country[c]
        n = len(set().union(*labels.values()))
        ce = html.escape(c)
        loc_groups += (f'<div class="ms-group"><label class="ms-country"><input type="checkbox" data-country="{ce}">'
                       f'<b>{ce}</b> <span class="muted">({n})</span></label>')
        loc_groups += "".join(
            f'<label class="ms-place"><input type="checkbox" data-place="{html.escape(l)}" data-in="{ce}">'
            f'{html.escape(l)} <span class="muted">({len(k)})</span></label>'
            for l, k in sorted(labels.items(), key=lambda kv: kv[0].lower())) + '</div>'
    rg_opts = "".join(f'<option value="{r}">{r}</option>' for r in [*REGIONS, "Other", "Not listed"])
    filters = f"""<div class="filters">
<label>Company <select id="f-company"><option value="">All companies</option>{co_opts}</select></label>
<label>Region <select id="f-region"><option value="">All regions</option>{rg_opts}</select></label>
<div class="flt">Location <div class="ms" id="f-loc"><button type="button" class="ms-btn"><span>All locations</span> ▾</button>
<div class="ms-panel" hidden><div class="ms-head"><span class="muted">Tick any number of locations</span><button type="button" class="ms-none">Clear</button></div>{loc_groups}</div></div></div>
<button id="f-clear" type="button">Clear</button></div>"""
    page = f"""<!doctype html><meta charset="utf-8"><title>Enablement roles — {today}, {refreshed}</title>
<style>
body{{font:14px/1.45 -apple-system,system-ui,sans-serif;max-width:1100px;margin:32px auto;padding:0 20px;color:#1a1a1a}}
h1{{font-size:22px;margin:0 0 4px}} h2{{font-size:17px;margin:28px 0 8px}}
.muted{{color:#777}} table{{border-collapse:collapse;width:100%}}
th,td{{text-align:left;padding:7px 10px;border-bottom:1px solid #e6e6e6;vertical-align:top}}
th{{background:#f6f6f6;font-weight:600}} a{{color:#0b5cd5;text-decoration:none}} a:hover{{text-decoration:underline}}
#run-now{{font:inherit;font-size:13px;margin-left:10px;padding:4px 12px;border:1px solid #0b5cd5;border-radius:6px;background:#0b5cd5;color:#fff;cursor:pointer;vertical-align:middle}}
#run-now:disabled{{opacity:.6;cursor:wait}} #run-msg{{font-size:13px;font-weight:400}}
.err{{color:#a33}} tr.gone td{{color:#888}} tr.gone a{{color:inherit;text-decoration:line-through}} .pill{{display:inline-block;background:#eef3ff;border-radius:10px;padding:1px 9px;margin-left:6px;font-size:12px}}
.filters{{position:sticky;top:0;z-index:1;display:flex;flex-wrap:wrap;gap:10px 18px;align-items:end;margin:18px 0 0;padding:12px 14px;background:#f6f6f6;border-radius:8px}}
.filters>label,.filters>.flt{{display:flex;flex-direction:column;font-size:12px;color:#555;gap:3px}}
.filters select,.filters button{{font:inherit;padding:5px 8px;border:1px solid #ccc;border-radius:6px;background:#fff;color:inherit}}
.filters button{{cursor:pointer}}
.ms{{position:relative;font-size:14px;color:#1a1a1a}} .ms-btn{{min-width:220px;text-align:left}}
.ms-panel{{position:absolute;top:calc(100% + 4px);left:0;z-index:5;width:320px;max-height:60vh;overflow:auto;background:#fff;border:1px solid #ccc;border-radius:8px;box-shadow:0 6px 24px rgba(0,0,0,.15);padding:6px 0}}
.ms-head{{display:flex;justify-content:space-between;align-items:center;padding:4px 12px 8px;border-bottom:1px solid #eee;font-size:12px}}
.ms-head button{{padding:2px 8px;font-size:12px}}
.ms-group{{padding:4px 0;border-bottom:1px solid #f0f0f0}} .ms-group:last-child{{border-bottom:0}}
.ms-panel label{{display:flex;gap:8px;align-items:center;padding:3px 12px;cursor:pointer}} .ms-panel label:hover{{background:#f3f6fd}}
.ms-place{{padding-left:32px!important}}
@media (prefers-color-scheme:dark){{body{{background:#161616;color:#e8e8e8}} th{{background:#222}} td,th{{border-color:#333}} a{{color:#7aa7ff}} .pill{{background:#24304a}}
 .filters{{background:#222}} .filters>label,.filters>.flt{{color:#aaa}} .filters select,.filters button{{background:#161616;border-color:#444}}
 .ms{{color:#e8e8e8}} .ms-panel{{background:#1d1d1d;border-color:#444}} .ms-head,.ms-group{{border-color:#333}} .ms-panel label:hover{{background:#2a2f3a}}}}
</style>
<h1>GTM Enablement roles <span class="pill">{today}</span> <span class="pill" title="When this report was last refreshed">Refreshed {refreshed}</span>
<button id="run-now" type="button" hidden title="Check all job boards now (about 30 seconds)">↻ Run now</button> <span id="run-msg" class="muted"></span></h1>
<div class="muted">{len(counts)} of {len(tasks) + len(UNRESOLVED)} companies read · {sum(counts.values())} total jobs scanned · {len(allopen)} GTM Enablement roles open</div>
{filters}
<h2>{new_title} (<span id="c-new">{len(new)}</span>)</h2>{rows(new, "c-new")}
<div class="muted">Found on any refresh today. These move to the tables below when the date changes.</div>
<h2>Removed today (<span id="c-gone">{len(removed)}</span>)</h2>
<div class="muted">No longer listed on the company's job board: filled, paused or withdrawn. Links may no longer work.</div>{rows(removed, "c-gone", removed_table=True)}
<h2>All open GTM Enablement roles (<span id="c-all">{len(allopen)}</span>)</h2>{rows(allopen, "c-all")}
<h2>Removed earlier — last 30 days (<span id="c-gone-old">{len(removed_earlier)}</span>)</h2>{rows(removed_earlier, "c-gone-old", removed_table=True)}
<h2>Source issues</h2><ul>{status or '<li class="muted">All sources read successfully.</li>'}</ul>
<script>{FILTER_JS}</script>
<script>{RUN_JS}</script>
"""
    for name in (f"{today}.html", "latest.html"):
        open(os.path.join(data_dir, "reports", name), "w").write(page)

    print(f"# {new_title} ({len(new)})\n")
    for j in new:
        loc = " — " + " · ".join(x["label"] for x in places(j)) if j["location"] else ""
        tag = " ↻ relisted (was removed earlier)" if j["key"] in relisted else ""
        print(f"- **{j['company']}**: [{j['title']}]({j['url']}){loc}{tag}")
    if not new:
        print("_No new roles today._")
    print(f"\n# Removed today ({len(removed)})\n")
    for j in removed:
        loc = " — " + " · ".join(x["label"] for x in places(j)) if j["location"] else ""
        print(f"- **{j['company']}**: {j['title']}{loc} (first seen {j['first_seen']})")
    if not removed:
        print("_No roles removed today._")
    print(f"\nSources read: {len(counts)}/{len(tasks)} · {len(new)} new today · {len(removed)} removed today"
          f" · open GTM Enablement roles: {len(allopen)}")
    print(f"This refresh: {fresh_new} newly found · {fresh_removed} newly removed")
    for c, e in sorted(errors.items()):
        print(f"- ⚠️ {c}: could not read ({e})")
    for c, m in PAUSED.items():
        print(f"- ⏸ {c}: {m}")
    print(f"Refreshed: {today} {refreshed}")
    print(f"\nREPORT: {os.path.join(data_dir, 'reports', today + '.html')}")


if __name__ == "__main__":
    main()

# -*- coding: utf-8 -*-
"""Iraq Stars League and Iraqi Premier Division League for SimplySports (v7.5).

ESPN has no Iraqi league, so this module reads the official league site and
returns ESPN-shaped scoreboard data; the plugin then treats the matches like any
ESPN league (lists, mini bars, goal alerts, favourites, predictions).

Source: https://iraqstarsleague.com (checked 8 Dec 2026)
  /en/matches?league_id=<1|2>[&round=N]   server-rendered matchday page
      a.mx-row  data-match-id, data-initial-status, data-initial-clock
        span.mx-name x2 (home, away)        img.mx-logo x2 (home, away)
        [data-utc-timestamp] (kick-off, scheduled rows)
        .mx-score-h / .mx-score-a (played)   span.mx-sub ("Ended", "Postponed")
      neighbouring matchdays: links "matches?league_id=N&round=R"
  /en/match/<id>/live-data   JSON: status, status_label, clock_status,
      clock_elapsed_seconds, home_score, away_score (the site polls it every 12 s)
      (clock_elapsed_seconds counts from kick-off: 45+ in the 2nd half)
  /en/standings?league_id=<1|2>   table.standings-table: # Team P W D L GF GA GD Pts
  Arabic: the same paths without "/en" (the site's default language).
  Statuses seen over the 2026-27 season: scheduled, finished, postponed; anything
  else is a match in progress (clock_status first_half / second_half / ...).
  Logos: /img/128/teams/<hash>.png.webp is WebP; the PNG is /storage/teams/<hash>.png.

league_id 1 = Iraq Stars League (isl.1), 2 = Iraqi Premier Division League (isl.2).
No enigma2 imports: everything here can be tested on a PC.
"""
from __future__ import absolute_import, division, print_function

import calendar
import datetime
import json
import os
import re
import threading
import time

try:
    from html import unescape as _unescape
except ImportError:                                  # Python 2
    from HTMLParser import HTMLParser as _HP
    _unescape = _HP().unescape

try:
    from urllib.request import Request, urlopen
except ImportError:                                  # Python 2
    from urllib2 import Request, urlopen

SITE = "https://iraqstarsleague.com"
SCHEME = "isl://"
LEAGUES = {
    "isl.1": {"id": 1, "name": "Iraq Stars League",
              "logo": SITE + "/storage/leagues/P62UA4TMEYMyXLfaZ90pvCafpcU5EwdNWtxEDeCg.png"},
    "isl.2": {"id": 2, "name": "Iraqi Premier Division League",
              "logo": SITE + "/storage/leagues/1sDTB7HuhCFonlMppJHhgk0Oua0Powm65VRGAzZt.png"},
}
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")
KICKOFF_CACHE_FILE = "/tmp/simplysports/isl_kickoffs.json"
LIVE_WINDOW_S = 3 * 3600          # a scheduled match is checked from kick-off for this long
PAGE_TTL_LIVE, PAGE_TTL_IDLE, LIVE_TTL = 40, 300, 15
MAX_LIVE_LOOKUPS = 10

_ROW = re.compile(r'<a\s([^>]*\bclass="mx-row\b[^"]*"[^>]*)>(.*?)</a>', re.S)
_ATTR = re.compile(r'([\w:-]+)="([^"]*)"')
_NAME = re.compile(r'<span class="mx-name[^"]*">\s*(.*?)\s*</span>', re.S)
_IMG = re.compile(r'<img\s([^>]*)>', re.S)
_TS = re.compile(r'data-utc-timestamp="(\d+)"')
_SH = re.compile(r'class="[^"]*\bmx-score-h\b[^"]*">\s*([^<]*?)\s*<')
_SA = re.compile(r'class="[^"]*\bmx-score-a\b[^"]*">\s*([^<]*?)\s*<')
_SUB = re.compile(r'<span class="mx-sub[^"]*">\s*(.*?)\s*</span>', re.S)
_ROUND = re.compile(r'matches\?league_id=(\d+)&(?:amp;)?round=(\d+)')
_DATE = re.compile(r'(\d{4})-(\d{2})-(\d{2})')
_LOGO_HASH = re.compile(r'/teams/([A-Za-z0-9]+)\.png')
# standings
_ST_TABLE = re.compile(r'<table class="[^"]*\bstandings-table\b[^"]*"[^>]*>(.*?)</table>', re.S)
_ST_ROW = re.compile(r'<tr\b[^>]*>(.*?)</tr>', re.S)
_ST_POS = re.compile(r'<span class="pos-number">\s*(\d+)\s*</span>')
_ST_CELL = re.compile(r'<td class="team-cell">(.*?)</td>', re.S)
_ST_TEAM = re.compile(r'<img\s([^>]*)>\s*<span>\s*(.*?)\s*</span>', re.S)
_ST_NOTE = re.compile(r'<span class="sp-tip">\s*(.*?)\s*</span>\s*</span>', re.S)
_ST_NUM = re.compile(r'<td>\s*(-?\d+)\s*</td>')
_ST_GD = re.compile(r'class="sx-gd"[^>]*>\s*([^<]*?)\s*<')
_ST_PTS = re.compile(r'class="points-value">\s*(-?\d+)\s*<')
_TAGS = re.compile(r'<[^>]+>')
# live-data commentary (newest first): one div.ctl2-row per event
_CM_ROW = '<div class="ctl2-row">'
_CM_AWAY = '<div class="ctl2-side side-away">'
_CM_MIN = re.compile(r'<div class="ctl2-minute">\s*(.*?)\s*</div>', re.S)
_CM_ART = re.compile(r'<img class="ctl2-art" src="[^"]*/match-events/([A-Za-z_\-]+)\.svg')
_CM_NAME = re.compile(r'<span class="ctl2-name[^"]*">\s*(.*?)\s*</span>', re.S)
_CM_CLOCK = re.compile(r'(\d+)(?:\s*\+\s*(\d+))?')

_cache = {}                       # url -> (fetched_at, text)
_cache_lock = threading.Lock()
_kickoffs = None                  # match id -> utc timestamp, remembered across polls
_kick_dirty = [False]


# ---------------------------------------------------------------- small helpers
def is_isl_url(url):
    return str(url or "").startswith(SCHEME)


def slug_from_url(url):
    """'isl://sports/soccer/isl.1/scoreboard' -> 'isl.1'."""
    m = re.search(r'/(isl\.\d+)(?:/|$)', str(url or ""))
    return m.group(1) if m else "isl.1"


def league_id(slug):
    return (LEAGUES.get(slug) or LEAGUES["isl.1"])["id"]


def matches_url(lid, rnd=None, lang="en"):
    base = SITE + ("/en" if lang != "ar" else "") + "/matches?league_id=%d" % int(lid)
    return base + ("&round=%d" % int(rnd) if rnd else "")


def standings_url(lid, lang="en"):
    return SITE + ("/en" if lang != "ar" else "") + "/standings?league_id=%d" % int(lid)


def live_url(match_id):
    return SITE + "/en/match/%s/live-data?_=%d" % (match_id, int(time.time()))


def png_logo(url):
    """The site's resized logos are WebP; enigma2 needs the PNG original."""
    url = url or ""
    m = _LOGO_HASH.search(url)
    if m and url.endswith(".webp"):
        return SITE + "/storage/teams/%s.png" % m.group(1)
    return url


def team_id(logo_url, name):
    m = _LOGO_HASH.search(logo_url or "")
    if m:
        return "isl-" + m.group(1)[:12]
    return "isl-" + re.sub(r'\W+', '-', (name or "team").lower()).strip('-')


def abbreviation(name):
    """Three-letter code for the English mini bar: 'Al-Zawraa' ZAW, 'Naft Maysan' NMA,
    'Al-Quwa Al-Jawiya' QJA. (The Arabic mini bar shows full names.)"""
    words = [w for w in re.split(r'[\s\-]+', name or "") if w]
    words = [w for w in words if w.lower() not in ("al", "sc", "fc", "club")] or words
    if not words:
        return ""
    if not re.match(r'[A-Za-z]', words[0]):                 # Arabic / Kurdish name
        w = words[0]
        return (w[2:] if w.startswith(u"\u0627\u0644") and len(w) > 4 else w)[:3]
    if len(words) == 1:
        return words[0][:3].upper()
    return (words[0][0] + words[1][:2]).upper()


def _iso(ts):
    return time.strftime("%Y-%m-%dT%H:%MZ", time.gmtime(int(ts)))


def _local_date(ts):
    return datetime.datetime.fromtimestamp(int(ts)).date()


# ---------------------------------------------------------------- parsing
def parse_matches_page(html):
    """Rows and neighbouring matchdays of one matches page.
    Row: id, status, clock, home, away, home_logo, away_logo (PNG), ts (int or None),
    home_score/away_score (str or None), sub, date ('YYYY-MM-DD' from the link)."""
    rows = []
    for m in _ROW.finditer(html or ""):
        a = dict(_ATTR.findall(m.group(1)))
        inner = m.group(2)
        names = [_unescape(n).strip() for n in _NAME.findall(inner)]
        logos = []
        for img in _IMG.findall(inner):
            ia = dict(_ATTR.findall(img))
            if "mx-logo" in ia.get("class", ""):
                logos.append(png_logo(ia.get("src", "")))
        ts = _TS.search(inner)
        sh, sa = _SH.search(inner), _SA.search(inner)
        sub = _SUB.search(inner)
        d = _DATE.findall(_unescape(a.get("href", "")))
        rows.append({
            "id": a.get("data-match-id", ""),
            "status": (a.get("data-initial-status") or "").lower(),
            "clock": (a.get("data-initial-clock") or "").lower(),
            "home": names[0] if names else "", "away": names[1] if len(names) > 1 else "",
            "home_logo": logos[0] if logos else "", "away_logo": logos[1] if len(logos) > 1 else "",
            "ts": int(ts.group(1)) if ts else None,
            "home_score": sh.group(1) if sh else None, "away_score": sa.group(1) if sa else None,
            "sub": re.sub(r'\s+', ' ', _unescape(sub.group(1))).strip() if sub else "",
            "date": "%s-%s-%s" % d[-1] if d else "",
            "href": _unescape(a.get("href", "")),
        })
    rounds = {}
    for lid, rnd in _ROUND.findall(html or ""):
        rounds.setdefault(int(lid), set()).add(int(rnd))
    return rows, rounds


def parse_live(text):
    try:
        j = json.loads(text)
        return j if isinstance(j, dict) and "status" in j else None
    except Exception:
        return None


def _event_kind(icon):
    """Event icon name -> goal | penalty_goal | own_goal | red_card | yellow_card, or
    None. Icons seen in 2026-27: goal, penalty_goal, second_yellow_red, red_card,
    yellow_card, substitution, var_review, penalty_awarded(_var), penalty_saved,
    penalty_missed, woodwork, goal_disallowed_offside. Only a name ENDING in 'goal'
    is a goal ('goal_disallowed_offside' is not)."""
    name = (icon or "").lower().replace("-", "_")
    if "miss" in name or "saved" in name or "disallow" in name or "cancel" in name:
        return None
    if name.endswith("goal"):
        if "own" in name:
            return "own_goal"
        return "penalty_goal" if "pen" in name else "goal"
    if name.startswith("second_yellow") or name in ("red_card", "red", "yellow_red", "yellow_red_card"):
        return "red_card"
    if name in ("yellow_card", "yellow"):
        return "yellow_card"
    return None


def parse_commentary(html):
    """Goals and cards from live-data's commentary_html, oldest first:
    {'kind': goal|penalty_goal|own_goal|red_card|yellow_card, 'side': home|away,
     'minute': "72'", 'sec': 4320, 'player': name}. Substitutions etc. are skipped."""
    out = []
    for chunk in (html or "").split(_CM_ROW)[1:]:
        k = chunk.find(_CM_AWAY)
        parts = (("home", chunk[:k]), ("away", chunk[k:])) if k >= 0 else (("home", chunk),)
        for side, part in parts:
            art = _CM_ART.search(part)
            if not art:
                continue
            kind = _event_kind(art.group(1))
            if not kind:
                break
            mm = _CM_MIN.search(chunk)
            minute = _unescape(_TAGS.sub("", mm.group(1))).strip() if mm else ""
            cm = _CM_CLOCK.search(minute)
            nm = _CM_NAME.search(part)
            out.append({"kind": kind, "side": side, "minute": minute,
                        "sec": (int(cm.group(1)) + int(cm.group(2) or 0)) * 60 if cm else 0,
                        "player": _unescape(_TAGS.sub("", nm.group(1))).strip() if nm else ""})
            break
    out.reverse()
    return out


_DETAIL_TEXT = {"goal": "Goal", "penalty_goal": "Penalty - Scored", "own_goal": "Own Goal",
                "red_card": "Red Card", "yellow_card": "Yellow Card"}


def make_details(items, home_id, away_id):
    """ESPN scoreboard 'details' (scorers in goal alerts, red cards, key moments)."""
    out = []
    for it in items:
        scoring = it["kind"] in ("goal", "penalty_goal", "own_goal")
        d = {"type": {"text": _DETAIL_TEXT[it["kind"]]},
             "clock": {"value": it["sec"], "displayValue": it["minute"]},
             "team": {"id": home_id if it["side"] == "home" else away_id},
             "scoringPlay": scoring, "scoreValue": 1 if scoring else 0,
             "redCard": it["kind"] == "red_card", "yellowCard": it["kind"] == "yellow_card",
             "penaltyKick": it["kind"] == "penalty_goal", "ownGoal": it["kind"] == "own_goal",
             "athletesInvolved": []}
        if it["player"]:
            d["athletesInvolved"] = [{"displayName": it["player"], "shortName": it["player"]}]
        out.append(d)
    return out


def parse_standings(html):
    """Table rows: pos, team, logo (PNG), team_id, p, w, d, l, gf, ga, gd, pts (str),
    note (an admin decision shown next to the team, or '')."""
    out = []
    t = _ST_TABLE.search(html or "")
    for m in _ST_ROW.finditer(t.group(1) if t else ""):
        tr = m.group(1)
        pos, cell = _ST_POS.search(tr), _ST_CELL.search(tr)
        team = _ST_TEAM.search(cell.group(1)) if cell else None
        if not (pos and team):
            continue                               # header / hidden "team matches" rows
        rest = tr[:cell.start()] + tr[cell.end():]
        nums = _ST_NUM.findall(rest)
        gd, pts = _ST_GD.search(rest), _ST_PTS.search(rest)
        if len(nums) < 6 or not pts:
            continue
        logo = png_logo(dict(_ATTR.findall(team.group(1))).get("src", ""))
        name = _unescape(_TAGS.sub("", team.group(2))).strip()
        note = _ST_NOTE.search(cell.group(1))
        out.append({
            "pos": pos.group(1), "team": name, "logo": logo, "team_id": team_id(logo, name),
            "p": nums[0], "w": nums[1], "d": nums[2], "l": nums[3], "gf": nums[4], "ga": nums[5],
            "gd": (gd.group(1) if gd else str(int(nums[4]) - int(nums[5]))).replace(u"\u2212", "-"),
            "pts": pts.group(1),
            "note": re.sub(r'\s+', ' ', _unescape(_TAGS.sub(" ", note.group(1)))).strip() if note else "",
        })
    return out


# ---------------------------------------------------------------- status
def _minute(elapsed, cap):
    m = int(elapsed or 0) // 60 + 1
    return "%d'" % m if m <= cap else "%d+%d'" % (cap, m - cap)


def make_status(row, live=None, ko=None):
    """ESPN 'status' object for a row (and its live-data, if fetched)."""
    st = ((live or {}).get("status") or row.get("status") or "").lower()
    clock = ((live or {}).get("clock_status") or row.get("clock") or "").lower()
    label = (live or {}).get("status_label") or row.get("sub") or ""
    try:
        elapsed = int((live or {}).get("clock_elapsed_seconds") or 0)
    except (TypeError, ValueError):
        elapsed = 0
    # The site counts from kick-off (2nd half starts at 45:00); be safe if a
    # half is ever counted from its own start.
    if "extra" in clock:
        base = 6300 if "second" in clock else 5400
        if elapsed < base:
            elapsed += base
    elif "second" in clock and elapsed < 2700:
        elapsed += 2700

    def s(state, completed, desc, short, period=0, detail="", name="STATUS_SCHEDULED", sid="1"):
        return {"clock": elapsed, "displayClock": short, "period": period,
                "type": {"id": sid, "name": name, "state": state, "completed": completed,
                         "description": desc, "detail": detail or short, "shortDetail": short}}

    if st == "scheduled":
        when = datetime.datetime.fromtimestamp(int(ko)).strftime("%a %d/%m %H:%M") if ko else ""
        return s("pre", False, "Scheduled", "SCH", detail=when or "Scheduled")
    if st == "finished":
        desc = "Full Time" + (" (%s)" % label.split(u"\u00b7", 1)[1].strip() if u"\u00b7" in label else "")
        return s("post", True, desc, "FT", period=2, name="STATUS_FULL_TIME", sid="28")
    if st == "postponed":
        return s("post", False, "Postponed", "Postponed", name="STATUS_POSTPONED", sid="6")
    if st in ("cancelled", "canceled", "abandoned"):
        return s("post", False, "Canceled", "Canceled", name="STATUS_CANCELED", sid="5")
    # in progress
    if "pen" in clock:
        return s("in", False, "Penalties", "Penalties", period=5, name="STATUS_SHOOTOUT", sid="13")
    if "half_time" in clock or "halftime" in clock or "break" in clock or clock == "ht":
        return s("in", False, "Halftime", "HT", period=1, name="STATUS_HALFTIME", sid="23")
    if "extra" in clock:
        second = "second" in clock or elapsed >= 105 * 60
        return s("in", False, "Extra Time", _minute(elapsed, 120 if second else 105),
                 period=4 if second else 3, name="STATUS_EXTRA_TIME", sid="24")
    if "second" in clock or elapsed >= 45 * 60 + 60 and "first" not in clock:
        return s("in", False, "Second Half", _minute(elapsed, 90), period=2,
                 name="STATUS_SECOND_HALF", sid="22")
    if "first" in clock or elapsed:
        return s("in", False, "First Half", _minute(elapsed, 45), period=1,
                 name="STATUS_FIRST_HALF", sid="22")
    return s("in", False, label or "Live", "LIVE", period=1, name="STATUS_IN_PROGRESS", sid="2")


# ---------------------------------------------------------------- events
def _kickoff(row):
    """UTC timestamp: the row's own, else one remembered from an earlier poll (a
    played match no longer shows its time), else 15:00 Baghdad (12:00 UTC) on the
    date in the match link."""
    global _kickoffs
    with _cache_lock:
        if _kickoffs is None:
            _kickoffs = {}
            try:
                with open(KICKOFF_CACHE_FILE) as f:
                    _kickoffs = dict((str(k), int(v)) for k, v in json.load(f).items())
            except Exception:
                pass
        if row.get("ts"):
            if _kickoffs.get(row["id"]) != row["ts"]:
                _kickoffs[row["id"]] = row["ts"]
                _kick_dirty[0] = True
            return row["ts"]
        if row.get("id") in _kickoffs:
            return _kickoffs[row["id"]]
    if row.get("date"):
        y, m, d = (int(x) for x in row["date"].split("-"))
        return calendar.timegm((y, m, d, 12, 0, 0))
    return None


def _save_kickoffs():
    with _cache_lock:
        if not _kick_dirty[0] or not _kickoffs:
            return
        keep = dict(sorted(_kickoffs.items(), key=lambda kv: -kv[1])[:600])
        _kick_dirty[0] = False
    try:
        folder = os.path.dirname(KICKOFF_CACHE_FILE)
        if not os.path.isdir(folder):
            os.makedirs(folder)
        with open(KICKOFF_CACHE_FILE, "w") as f:
            json.dump(keep, f)
    except Exception:
        pass


def row_to_event(row, slug, league_name, sentinel, live=None):
    lid = league_id(slug)
    eid = "isl%d-%s" % (lid, row["id"])
    ko = _kickoff(row) or time.time()
    iso = _iso(ko)
    status = make_status(row, live, ko)
    state = status["type"]["state"]
    hs, as_ = row.get("home_score"), row.get("away_score")
    if live is not None and state != "pre":
        hs, as_ = live.get("home_score"), live.get("away_score")
    if state == "pre" or hs is None or as_ is None:
        hs = as_ = "0"
    hs, as_ = str(hs), str(as_)

    def comp(side, name, logo, score, other):
        tid = team_id(logo, name)
        c = {"id": tid, "uid": "s:600~t:" + tid, "type": "team", "order": 0 if side == "home" else 1,
             "homeAway": side, "score": score,
             "team": {"id": tid, "uid": "s:600~t:" + tid, "location": name, "name": name,
                      "displayName": name, "shortDisplayName": name,
                      "abbreviation": abbreviation(name), "logo": logo,
                      "logos": [{"href": logo}] if logo else []}}
        if status["type"]["completed"]:
            try:
                c["winner"] = int(score) > int(other)
            except ValueError:
                pass
        return c

    home = comp("home", row["home"], row["home_logo"], hs, as_)
    away = comp("away", row["away"], row["away_logo"], as_, hs)
    details = []
    if live is not None and state != "pre":
        details = make_details(parse_commentary(live.get("commentary_html")), home["id"], away["id"])
    name = u"%s vs %s" % (row["home"], row["away"])
    return {
        "id": eid, "uid": "s:600~l:%s~e:%s" % (slug, eid), "date": iso,
        "name": name, "shortName": u"%s v %s" % (home["team"]["abbreviation"], away["team"]["abbreviation"]),
        "league_name": league_name, "league_url": sentinel,
        "isl_match_id": row["id"],
        "links": [{"rel": ["desktop", "event"], "href": row.get("href") or SITE}],
        "competitions": [{"id": eid, "uid": "s:600~l:%s~e:%s" % (slug, eid), "date": iso,
                          "venue": {"fullName": "", "address": {"city": ""}},
                          "competitors": [home, away], "status": status, "broadcasts": [],
                          "details": details}],
        "status": status,
    }


# ---------------------------------------------------------------- network
def fetch_text(url, lang="en", timeout=12):
    req = Request(url, headers={"User-Agent": UA, "Accept-Language": "ar" if lang == "ar" else "en",
                                "Accept": "application/json" if "live-data" in url else
                                "text/html,application/xhtml+xml"})
    try:                     # some boxes have no CA bundle (as in the plugin's EPL fetcher)
        import ssl
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        raw = urlopen(req, timeout=timeout, context=ctx).read()
    except TypeError:        # very old urllib without context=
        raw = urlopen(req, timeout=timeout).read()
    return raw.decode("utf-8", "ignore") if isinstance(raw, bytes) else raw


def _get(url, lang, ttl, fetcher):
    key = (url.split("?_=")[0], lang)
    now = time.time()
    with _cache_lock:
        hit = _cache.get(key)
        if hit and now - hit[0] < ttl:
            return hit[1]
    text = fetcher(url, lang)
    with _cache_lock:
        _cache[key] = (now, text)
        if len(_cache) > 80:
            for k in sorted(_cache, key=lambda k: _cache[k][0])[:20]:
                _cache.pop(k, None)
    return text


def _date_range(rows):
    ds = [_local_date(k) for k in (_kickoff(r) for r in rows) if k]
    return (min(ds), max(ds)) if ds else (None, None)


def _rows_for_date(rows, links, lid, target_date, lang, fetcher):
    """The matches on target_date: the current matchday's, or up to two matchdays
    before/after it (the page links its neighbours)."""
    rows = list(rows)
    seen = set(r["id"] for r in rows)
    lo, hi = _date_range(rows)
    if lo and (target_date < lo or target_date > hi):
        back = target_date < lo
        links = sorted(links)
        for _ in range(2):
            if not links:
                break
            rnd = links[0] if back else links[-1]
            try:
                more, more_rounds = parse_matches_page(
                    _get(matches_url(lid, rnd, lang), lang, PAGE_TTL_IDLE, fetcher))
            except Exception:
                break
            mlo, mhi = _date_range(more)
            if mlo and ((back and mlo > lo) or (not back and mhi < hi)):
                break                    # the only link points the other way (season start/end)
            rows += [r for r in more if r["id"] not in seen]
            seen.update(r["id"] for r in more)
            if mlo:
                lo, hi = min(lo, mlo), max(hi, mhi)
            if lo <= target_date <= hi:
                break
            links = sorted(n for n in more_rounds.get(lid, ()) if (n < rnd if back else n > rnd))
    return [r for r in rows if _kickoff(r) and _local_date(_kickoff(r)) == target_date]


def _is_live_candidate(row, now):
    if row["status"] in ("finished", "postponed", "cancelled", "canceled", "abandoned"):
        return False
    if row["status"] != "scheduled":
        return True                                   # the page already says it is on
    ko = row.get("ts")
    return bool(ko and ko - 600 <= now <= ko + LIVE_WINDOW_S)


def scoreboard(slug, league_name, sentinel, target_date=None, whole_round=True, lang="en",
               fetcher=None, now=None):
    """ESPN-shaped scoreboard dict {'leagues': [...], 'events': [...]}.
    whole_round: the current matchday (like ESPN's undated scoreboard); otherwise
    only matches whose local kick-off date is target_date (datetime.date), with up
    to two neighbouring matchdays fetched to find it."""
    fetcher = fetcher or fetch_text
    now = now or time.time()
    lid = league_id(slug)
    page = _get(matches_url(lid, lang=lang), lang, PAGE_TTL_LIVE, fetcher)
    rows, rounds = parse_matches_page(page)
    if not whole_round and target_date is not None:
        rows = _rows_for_date(rows, rounds.get(lid, ()), lid, target_date, lang, fetcher)
    lives = {}
    for r in [r for r in rows if _is_live_candidate(r, now)][:MAX_LIVE_LOOKUPS]:
        try:
            lives[r["id"]] = parse_live(_get(live_url(r["id"]), "en", LIVE_TTL, fetcher))
        except Exception:
            pass
    events = [row_to_event(r, slug, league_name, sentinel, lives.get(r["id"])) for r in rows]
    events.sort(key=lambda e: (e["date"], e["id"]))
    _save_kickoffs()
    info = LEAGUES.get(slug, {})
    return {"leagues": [{"id": slug, "uid": "s:600~l:" + slug, "name": league_name,
                         "abbreviation": info.get("name", league_name), "slug": slug,
                         "logos": [{"href": info.get("logo", "")}]}],
            "events": events}


def standings(slug, lang="en", fetcher=None):
    """League table rows (see parse_standings), best first."""
    html = _get(standings_url(league_id(slug), lang), lang, PAGE_TTL_IDLE, fetcher or fetch_text)
    return parse_standings(html)


def teams(slug, lang="en", fetcher=None):
    """Favourite-team list for the league as {'id', 'name', 'short', 'logo_url'}: the
    clubs in the league table (every club, even one without a match this round),
    else the clubs on the current matchday. Ids match the match events'."""
    fetcher = fetcher or fetch_text
    out, seen = [], set()
    try:
        for r in standings(slug, lang, fetcher):
            if r["team_id"] not in seen:
                seen.add(r["team_id"])
                out.append({"id": r["team_id"], "name": r["team"], "short": r["team"], "logo_url": r["logo"]})
    except Exception:
        pass
    if not out:
        rows, _ = parse_matches_page(_get(matches_url(league_id(slug), lang=lang), lang,
                                          PAGE_TTL_IDLE, fetcher))
        for r in rows:
            for side in ("home", "away"):
                tid = team_id(r[side + "_logo"], r[side])
                if r[side] and tid not in seen:
                    seen.add(tid)
                    out.append({"id": tid, "name": r[side], "short": r[side], "logo_url": r[side + "_logo"]})
    return sorted(out, key=lambda t: t["name"])


def team_fixtures(slug, tid, lang="en", fetcher=None):
    """ESPN-shaped events of team `tid` on the current matchday and the next one,
    for the favourite-team 'tomorrow' / '6 hours' alerts."""
    fetcher = fetcher or fetch_text
    lid = league_id(slug)
    rows, rounds = parse_matches_page(_get(matches_url(lid, lang=lang), lang, PAGE_TTL_IDLE, fetcher))
    links = sorted(rounds.get(lid, ()))
    if links:                                   # the current page links prev and next
        try:
            more, _ = parse_matches_page(_get(matches_url(lid, links[-1], lang), lang, PAGE_TTL_IDLE, fetcher))
            seen = set(r["id"] for r in rows)
            rows += [r for r in more if r["id"] not in seen]
        except Exception:
            pass
    name = LEAGUES.get(slug, {}).get("name", "")
    sentinel = "isl://sports/soccer/%s/scoreboard" % slug
    out = [row_to_event(r, slug, name, sentinel) for r in rows
           if str(tid) in (team_id(r["home_logo"], r["home"]), team_id(r["away_logo"], r["away"]))]
    _save_kickoffs()
    return out


def result_event(eid, fetcher=None):
    """Minimal ESPN-shaped event with the final state of match `eid` ('isl1-258'),
    from its live-data, for settling predictions. None if unavailable."""
    m = re.match(r'isl(\d+)-(\d+)$', str(eid))
    if not m:
        return None
    live = parse_live(_get(live_url(m.group(2)), "en", LIVE_TTL, fetcher or fetch_text))
    if not live:
        return None
    row = {"id": m.group(2), "status": live.get("status", ""), "clock": live.get("clock_status", ""),
           "home": "Home", "away": "Away", "home_logo": "", "away_logo": "", "ts": None,
           "home_score": live.get("home_score"), "away_score": live.get("away_score"),
           "sub": live.get("status_label", ""), "date": "", "href": ""}
    slug = "isl.%s" % m.group(1)
    return row_to_event(row, slug, LEAGUES.get(slug, {}).get("name", ""), SCHEME, live)

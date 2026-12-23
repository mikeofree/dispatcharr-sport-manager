"""
ESPN Sports Channel Toggle
--------------------------
Compares auto-synced sports channels against ESPN's public scoreboard
schedule and turns channels on/off based on whether their matched game
is happening today and hasn't finished yet. Can run on a schedule.

Uses ESPN's public, undocumented site.api.espn.com endpoints (with a
site.web.api.espn.com fallback, since that host has helped other users
when the primary one hiccups). These endpoints can change or rate-limit
without notice -- this plugin logs and skips rather than crashing when
a fetch fails.
"""

import os
import re
import sys
import json
import signal
import threading
import subprocess
import difflib
from datetime import datetime, timedelta, timezone as dt_timezone

try:
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover
    ZoneInfo = None

import requests


# league_code -> ESPN sport/league path
# Extra ESPN query params per league (each dict = one additional request per date).
# college-football: 80 = FBS, 81 = FCS. college basketball: 50 = Division I.
LEAGUE_EXTRA_PARAMS = {
    "ncaaf": [{"limit": "400"}, {"groups": "80", "limit": "400"}, {"groups": "81", "limit": "400"}],
    "ncaamb": [{"limit": "400"}, {"groups": "50", "limit": "400"}],
    "ncaawb": [{"limit": "400"}, {"groups": "50", "limit": "400"}],
}

LEAGUE_PATHS = {
    "nfl": "football/nfl",
    "ncaaf": "football/college-football",
    "nba": "basketball/nba",
    "wnba": "basketball/wnba",
    "ncaamb": "basketball/mens-college-basketball",
    "ncaawb": "basketball/womens-college-basketball",
    "mlb": "baseball/mlb",
    "ncaa-baseball": "baseball/college-baseball",
    "nhl": "hockey/nhl",
    "mls": "soccer/usa.1",
    "epl": "soccer/eng.1",
    "laliga": "soccer/esp.1",
    "ufc": "mma/ufc",  # experimental: fighters, not teams -- see note in matching code
}

ESPN_HOSTS = [
    "https://site.api.espn.com",
    "https://site.web.api.espn.com",
]

DATE_PAREN_RE = re.compile(r"\s*\([A-Za-z]{3,9}\.?\s+\d{1,2}\)\s*$")
TIME_SUFFIX_RE = re.compile(r"\s*[-\u2013\u2014]\s*\d{1,2}:\d{2}\s*[AaPp]\.?[Mm]\.?.*$")
LEADING_LABEL_RE = re.compile(r"^[A-Za-z0-9 .]{2,14}:\s*")
SPLIT_RE = re.compile(r"\s+(?:vs\.?|v\.?|@|at)\s+", re.IGNORECASE)

STATUS_FINAL = "STATUS_FINAL"

# Named quick-setup boxes: settings field id -> fixed league code
NAMED_GROUP_FIELDS = {
    "group_nfl": "nfl",
    "group_mlb": "mlb",
    "group_ncaaf": "ncaaf",
    "group_nba": "nba",
    "group_nhl": "nhl",
    "group_mls": "mls",
    "group_epl": "epl",
}

LAST_RESULT_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "last_result.json")
SCHEDULER_PID_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "native_scheduler.pid")
SCHEDULER_SETTINGS_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "native_scheduler_settings.json")
SCHEDULER_STARTUP_TEST_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "native_scheduler_test.json")
SCHEDULER_LOG_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "native_scheduler.log")


def _read_pid():
    try:
        with open(SCHEDULER_PID_PATH) as f:
            return int(f.read().strip())
    except Exception:
        return None


def _write_pid(pid):
    with open(SCHEDULER_PID_PATH, "w") as f:
        f.write(str(pid))


def _clear_pid():
    try:
        os.remove(SCHEDULER_PID_PATH)
    except Exception:
        pass


def _pid_is_alive(pid):
    """True OS-level liveness check -- unlike an in-memory thread flag, this
    gives the SAME correct answer no matter which worker process asks."""
    if not pid:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # process exists, just owned by another user
    except Exception:
        return False


def _find_python_executable():
    """sys.executable is NOT reliable here -- if Dispatcharr runs under
    uWSGI's embedded Python plugin, sys.executable reports the uwsgi binary
    itself (confirmed: '/dispatcharrpy/bin/uwsgi'), which chokes on our
    script arguments before Python ever runs. sys.prefix/exec_prefix still
    correctly point at the real venv root regardless of how the current
    process was launched, so look for a real python binary there first."""
    import shutil
    candidates = []
    for base in (sys.prefix, sys.exec_prefix):
        if base:
            candidates.append(os.path.join(base, "bin", "python3"))
            candidates.append(os.path.join(base, "bin", "python"))
    for name in ("python3", "python"):
        found = shutil.which(name)
        if found:
            candidates.append(found)
    for c in candidates:
        if c and os.path.isfile(c) and os.access(c, os.X_OK):
            return c, candidates
    return sys.executable, candidates  # last-resort fallback, may still be wrong



def parse_group_league_map(settings):
    """Builds the (group_name, league_code) list from the named quick-setup
    boxes plus the advanced free-text box."""
    mapping = []
    for field_id, league_code in NAMED_GROUP_FIELDS.items():
        group_name = (settings.get(field_id) or "").strip()
        if group_name:
            mapping.append((group_name, league_code))

    for line in (settings.get("group_league_map_advanced", "") or "").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        group, _, league = line.partition("=")
        group = group.strip()
        league = league.strip().lower()
        if group and league:
            mapping.append((group, league))
    return mapping


def save_last_result(mode, message):
    try:
        with open(LAST_RESULT_PATH, "w") as f:
            json.dump({"at": datetime.now(dt_timezone.utc).isoformat(), "mode": mode, "message": message}, f)
    except Exception:
        pass  # best-effort only; never let this break the actual run


def load_last_result():
    try:
        with open(LAST_RESULT_PATH) as f:
            return json.load(f)
    except Exception:
        return None


def parse_schedule_times(raw_text):
    times = []
    for token in (raw_text or "").split(","):
        token = token.strip()
        if not token:
            continue
        try:
            hh, mm = token.split(":")
            hh, mm = int(hh), int(mm)
            if 0 <= hh <= 23 and 0 <= mm <= 59:
                times.append((hh, mm))
        except Exception:
            continue
    return times


INTERVAL_RE = re.compile(
    r"^\s*(?:every\s+)?(\d+)\s*(m|min|mins|minute|minutes|h|hr|hrs|hour|hours)?\s*$", re.IGNORECASE
)


def parse_schedule_config(raw_text):
    """Accepts either a comma list of clock times ('06:00,13:00') or a single
    interval expression ('every 1h', '30m', '2 hours'). Returns a dict:
    {'type': 'times', 'times': [(h, m), ...]} or {'type': 'interval', 'minutes': N}.
    """
    raw = (raw_text or "").strip()
    if not raw:
        return None

    if ":" in raw:
        times = parse_schedule_times(raw)
        return {"type": "times", "times": times} if times else None

    m = INTERVAL_RE.match(raw)
    if m:
        n = int(m.group(1))
        unit = (m.group(2) or "m").lower()
        minutes = n * 60 if unit.startswith("h") else n
        if minutes > 0:
            return {"type": "interval", "minutes": minutes}
    return None


RAW_PREFIX_RE = re.compile(r"^\s*[A-Za-z][A-Za-z0-9\-]*\s+\d+\s*:\s*")
RAW_AT_SUFFIX_RE = re.compile(r"\s*@\s*[A-Za-z]{3,9}\.?\s+\d{1,2}\s+\d{1,2}:\d{2}\s*[APap][Mm]\s*$")


def parse_teams_from_channel_name(name):
    if not name:
        return None
    cleaned = name.strip()
    # Raw provider format that never went through the rename regex:
    #   "NCAAF 068: Northwestern vs Oregon @ Oct 31 3:30 PM"
    # Strip the "LABEL 068:" prefix and the "@ Oct 31 3:30 PM" suffix so these
    # channels are matched like renamed ones instead of being ignored.
    cleaned = RAW_PREFIX_RE.sub("", cleaned)
    cleaned = RAW_AT_SUFFIX_RE.sub("", cleaned)
    cleaned = DATE_PAREN_RE.sub("", cleaned)
    cleaned = TIME_SUFFIX_RE.sub("", cleaned)
    stripped_label = LEADING_LABEL_RE.sub("", cleaned)
    candidate = stripped_label if SPLIT_RE.search(stripped_label) else cleaned

    parts = SPLIT_RE.split(candidate)
    parts = [p.strip() for p in parts if p.strip()]
    if len(parts) == 2:
        return parts[0], parts[1]
    return None


FILLER_WORDS = {"state", "university", "college"}


def _strip_filler(s):
    """Removes generic institutional words (State, University, College) so a
    match can be checked on the actual distinguishing name underneath. Only
    used as a secondary check -- see the gray-zone logic in name_score."""
    words = [w for w in s.lower().split() if w not in FILLER_WORDS]
    return " ".join(words) if words else s.lower()


def _first_word_prefix_bonus(a, b):
    """Real teams are sometimes abbreviated by shortening the first word
    (Appalachian -> App, Mississippi -> Miss). If one string's first word is
    a genuine prefix of the other's (3+ letters, to avoid 'So' matching both
    'South' and 'Southern' and 'Southeast' indiscriminately), that's real
    evidence of a match."""
    wa = a.split()[0] if a.split() else ""
    wb = b.split()[0] if b.split() else ""
    if len(wa) >= 3 and len(wb) >= 3 and wa != wb and (wa.startswith(wb) or wb.startswith(wa)):
        return 78.0
    return 0.0


def _containment_ratio(a, b, bonus=90.0, allow_prefix=False):
    r = difflib.SequenceMatcher(None, a, b).ratio() * 100 if a and b else 0.0
    if a and b and (a in b or b in a):
        r = max(r, bonus)
    if allow_prefix and a and b:
        r = max(r, _first_word_prefix_bonus(a, b))
    return r


_ABBREV_EXPANSIONS = [
    (re.compile(r"\bnc\b", re.I), "north carolina"),
    (re.compile(r"\bsc\b", re.I), "south carolina"),
    (re.compile(r"\bso\.?$", re.I), "southern"),
    (re.compile(r"\bst\.?$", re.I), "state"),
]


def _token_variants(token):
    """The original token plus a version with common channel-title abbreviations
    expanded (NC Central -> North Carolina Central, Charleston So. -> Charleston
    Southern). Both are scored and the better result wins, so names that already
    matched (NC State) are never made worse."""
    variants = [token]
    expanded = token
    for pattern, repl in _ABBREV_EXPANSIONS:
        expanded = pattern.sub(repl, expanded)
    if expanded.lower() != token.lower():
        variants.append(expanded)
    return variants


def name_score(token, entity):
    return max(_name_score_raw(v, entity) for v in _token_variants(token)) if token else 0.0


def _name_score_raw(token, entity):
    """Scores how well `token` (a team name parsed from a channel title)
    matches a real ESPN team entity. Structured by field trustworthiness:
    bare location/shortDisplayName fields are often just a shared state/city
    name (many different real schools share one), so they can only nudge an
    already-supported score, never create one on their own. A second,
    'gray-zone' pass catches the specific failure mode where two DIFFERENT
    schools both happen to contain the same generic word (Youngstown State
    vs Kent State) -- it re-checks the match with that generic word
    stripped, while still crediting a genuine match (Iowa State vs Iowa
    State Cyclones) via containment on the stripped core.
    """
    if not token:
        return 0.0
    token_l = token.lower().strip()

    # FULL identifiers: location+mascot combined, or an athlete's full name.
    # Specific enough that a strong ratio (or containment) is trustworthy.
    full_fields = [entity.get("displayName"), entity.get("fullName")]
    full_fields = [f.lower() for f in full_fields if f]
    primary = 0.0
    for f in full_fields:
        primary = max(primary, _containment_ratio(token_l, f, 90.0, allow_prefix=True))

    # SHORT/specific fields: abbreviation, nickname, name. difflib's ratio on
    # short strings is naturally generous (a 1-letter-off 3-letter
    # abbreviation still reads as ~67% similar), so partial credit here is
    # capped hard -- near-exact or nothing.
    secondary_fields = [entity.get("abbreviation"), entity.get("nickname"), entity.get("name")]
    secondary_fields = [f.lower() for f in secondary_fields if f]
    secondary = 0.0
    for f in secondary_fields:
        r = difflib.SequenceMatcher(None, token_l, f).ratio() * 100
        if token_l == f:
            r = 92.0
        elif len(token_l) <= 5 or len(f) <= 5:
            r = r if r >= 90 else 0.0
        secondary = max(secondary, r)

    # SUPPLEMENTARY: shortDisplayName and bare location are frequently just
    # the state/city name alone (shared by many unrelated schools -- Georgia,
    # Arkansas, Iowa...). They can only nudge a score that already has
    # independent support, never manufacture a match on their own.
    supp_fields = [entity.get("shortDisplayName"), entity.get("location")]
    supp_fields = [f.lower() for f in supp_fields if f]
    supp = 0.0
    for f in supp_fields:
        supp = max(supp, _containment_ratio(token_l, f, 90.0, allow_prefix=True))

    best = max(primary, secondary)
    if best >= 40:
        best = max(best, min(best + 5, supp))

    # Gray-zone safety net: scores in this range are often a coincidental
    # shared-filler-word match rather than a real match on the actual
    # place/mascot. Verify using the filler-word-stripped "core" too (still
    # allowing core containment/prefix credit, so a genuine match survives).
    if 55 <= best < 88:
        core_token = _strip_filler(token_l)
        core_support = 0.0
        for f in full_fields + secondary_fields + supp_fields:
            core_support = max(core_support, _containment_ratio(core_token, _strip_filler(f), 90.0, allow_prefix=True))
        if core_support < 70:
            best = min(best, 45.0)

    return best


def _entity_for_competitor(competitor):
    """Works for team sports (competitor['team']) and MMA (competitor['athlete'])."""
    return competitor.get("team") or competitor.get("athlete") or {}


def score_competitors_against_teams(team_a, team_b, competitors):
    if len(competitors) != 2:
        return 0.0, None

    e0 = _entity_for_competitor(competitors[0])
    e1 = _entity_for_competitor(competitors[1])

    s1a = name_score(team_a, e0)
    s1b = name_score(team_b, e1)
    score1 = min(s1a, s1b)

    s2a = name_score(team_a, e1)
    s2b = name_score(team_b, e0)
    score2 = min(s2a, s2b)

    if score1 >= score2:
        return score1, {"team_a_idx": 0, "team_b_idx": 1}
    return score2, {"team_a_idx": 1, "team_b_idx": 0}


def fetch_espn_events(league_code, dates, logger=None):
    """Fetch and merge ESPN scoreboard events for a league across date strings,
    trying a fallback host if the primary one fails."""
    league_path = LEAGUE_PATHS.get(league_code)
    if not league_path:
        if logger:
            logger.warning("Unknown league code '%s', skipping", league_code)
        return []

    # ESPN's default college scoreboards only return a featured subset (mostly FBS),
    # so lower-division games (FCS etc.) never matched and were treated as stale.
    # Ask for each division group explicitly, with a high limit, and de-duplicate.
    extra_param_sets = LEAGUE_EXTRA_PARAMS.get(league_code, [{}])

    events = []
    seen_ids = set()
    for date_str in dates:
        any_fetched = False
        for extra in extra_param_sets:
            fetched = False
            for host in ESPN_HOSTS:
                url = f"{host}/apis/site/v2/sports/{league_path}/scoreboard"
                params = {"dates": date_str}
                params.update(extra)
                try:
                    resp = requests.get(url, params=params, timeout=10)
                    resp.raise_for_status()
                    data = resp.json()
                    for ev in data.get("events", []):
                        ev_id = ev.get("id")
                        if ev_id is not None:
                            if ev_id in seen_ids:
                                continue
                            seen_ids.add(ev_id)
                        events.append(ev)
                    fetched = True
                    break
                except Exception as exc:
                    if logger:
                        logger.warning("ESPN fetch failed (%s) for %s %s %s: %s",
                                       host, league_code, date_str, extra, exc)
            any_fetched = any_fetched or fetched
        if not any_fetched and logger:
            logger.warning("All ESPN hosts failed for %s %s", league_code, date_str)
    return events


def build_summary_message(dry_run, to_enable, to_disable, total_checked, cap=20):
    verb_enable = "would enable" if dry_run else "enabled"
    verb_disable = "would disable" if dry_run else "disabled"
    lines = [
        f"Checked {total_checked} channels: {len(to_enable)} {verb_enable}, "
        f"{len(to_disable)} {verb_disable}."
    ]
    if to_enable:
        names = [getattr(c, "name", "?") for c in to_enable[:cap]]
        extra = f" (+{len(to_enable) - cap} more)" if len(to_enable) > cap else ""
        lines.append("ON: " + "; ".join(names) + extra)
    if to_disable:
        names = [getattr(c, "name", "?") for c in to_disable[:cap]]
        extra = f" (+{len(to_disable) - cap} more)" if len(to_disable) > cap else ""
        lines.append("OFF: " + "; ".join(names) + extra)
    return "\n".join(lines)


class Plugin:
    name = "Sport Manager"
    version = "0.14.7"
    description = (
        "Compares auto-synced sports channels against ESPN's live schedule and "
        "turns channels on for game day / off once the game is over or unmatched. "
        "Can run on a schedule."
    )

    fields = [
        {"id": "hdr_setup", "label": "Setup", "type": "info",
         "description": "Enter the exact Dispatcharr channel group name for each league. "
                         "Leave blank to skip. Advanced box below covers: "
                         + ", ".join(k for k in sorted(LEAGUE_PATHS.keys()) if k not in NAMED_GROUP_FIELDS.values())},
        {"id": "group_nfl", "label": "NFL Channel Group Name", "type": "string", "default": "USA | NFL"},
        {"id": "group_mlb", "label": "MLB Channel Group Name", "type": "string", "default": "USA | MLB"},
        {"id": "group_ncaaf", "label": "NCAAF Channel Group Name", "type": "string", "default": "USA | NCAAF"},
        {"id": "group_nba", "label": "NBA Channel Group Name", "type": "string", "default": ""},
        {"id": "group_nhl", "label": "NHL Channel Group Name", "type": "string", "default": ""},
        {"id": "group_mls", "label": "MLS Channel Group Name", "type": "string", "default": ""},
        {"id": "group_epl", "label": "EPL (Premier League) Channel Group Name", "type": "string", "default": ""},
        {"id": "group_league_map_advanced", "label": "Additional Group -> League Mappings (advanced)",
         "type": "text", "default": ""},
        {"id": "div_profile", "label": "─" * 48, "type": "info", "description": ""},
        {"id": "hdr_profile", "label": "Channel Profile (REQUIRED for visibility toggling)", "type": "info",
         "description": "This plugin toggles the blue enable/disable switch on the profile you name below -- "
                        "exactly like clicking it by hand. It writes ONLY to that profile's per-channel switch and "
                        "nothing else. Enter the exact profile name (e.g. 'XCODES SPORTS'). "
                        "Run 'Debug: Inspect Channel Profile Fields' to see your available profile names."},
        {"id": "profile_name", "label": "Profile Name", "type": "string", "default": "",
         "help_text": "Exact name of the Channel Profile whose blue toggle should be flipped. "
                      "If blank or not found, Apply will refuse to change anything (safe by default)."},
        {"id": "div_1", "label": "─" * 48, "type": "info", "description": ""},
        {"id": "viewer_timezone", "label": "Your Timezone (IANA name)", "type": "string",
         "default": "America/Los_Angeles"},
        {"id": "div_2", "label": "─" * 48, "type": "info", "description": ""},
        {"id": "hdr_matching", "label": "Matching & Confidence", "type": "info", "description": ""},
        {"id": "lookback_days", "label": "Days to look back", "type": "number", "default": 1},
        {"id": "lookahead_days", "label": "Days to look ahead", "type": "number", "default": 3},
        {"id": "match_threshold", "label": "Match confidence threshold (0-100)", "type": "number", "default": 60},
        {"id": "div_3", "label": "─" * 48, "type": "info", "description": ""},
        {"id": "hdr_behavior", "label": "Behavior", "type": "info", "description": ""},
        {"id": "also_require_not_final", "label": "Turn OFF Channel once ESPN marks game score as final.",
         "type": "boolean", "default": True},
        {"id": "final_grace_minutes", "label": "Grace period after Final (minutes)", "type": "number", "default": 0},
        {"id": "disable_unmatched", "label": "Turn off channels with no game match at all",
         "type": "boolean", "default": False,
         "help_text": "Only affects channels whose title DID look like 'Team A vs Team B' but couldn't be "
                       "matched to a current ESPN game (i.e. stale). Channels with no parseable matchup at all "
                       "(linear feeds like 'NFL Network' or 'Red Zone') are never touched by this setting."},
        {"id": "div_4", "label": "─" * 48, "type": "info", "description": ""},
        {"id": "hdr_schedule", "label": "Automatic Scheduling", "type": "info",
         "description": "Set the run times below, then go to the Actions tab: click 'Native Scheduler: Test "
                        "Startup' first to confirm it can start in your environment, then 'Native Scheduler: "
                        "Enable'. It runs as a real separate OS process, so its status is accurate no matter "
                        "which worker answers your request, and it survives individual worker restarts. The "
                        "one thing it does NOT survive is the whole container restarting -- if that happens, "
                        "just re-enable it. If you need scheduling that survives a full container restart too, "
                        "the alternative is an OS-level cron job (outside Dispatcharr entirely) calling "
                        "POST /api/plugins/plugins/<plugin_key>/run/ with {\\\"action\\\": \\\"apply\\\"}."},
        {"id": "schedule_times", "label": "Run times", "type": "string",
         "default": "",
         "help_text": "Clock times like 06:00,13:00,18:00 -- OR an interval like 'every 1h' or '30m'. "
                      "Used by the Native Scheduler actions on the Actions tab."},
    ]

    actions = [
        {"id": "debug_fields", "label": "Debug: Inspect Channel Model Fields", "button_label": "Inspect Fields",
         "button_variant": "subtle", "button_color": "gray"},
        {"id": "debug_profile_fields", "label": "Debug: Inspect Channel Profile Fields",
         "button_label": "Inspect Profile Fields", "button_variant": "subtle", "button_color": "gray"},
        {"id": "preview", "label": "Preview (Dry Run)", "button_label": "Preview",
         "button_variant": "outline", "button_color": "blue"},
        {"id": "show_last_result", "label": "Show Last Result", "button_label": "Show Last Result",
         "button_variant": "outline", "button_color": "cyan"},
        {"id": "native_scheduler_test", "label": "Native Scheduler: Test Startup (run this FIRST)",
         "button_label": "Test Startup", "button_variant": "outline", "button_color": "teal"},
        {"id": "native_scheduler_enable",
         "label": "Native Scheduler: Enable (real OS process, survives worker restarts)",
         "button_label": "Enable Native Scheduler", "button_variant": "filled", "button_color": "green"},
        {"id": "native_scheduler_disable", "label": "Native Scheduler: Disable (kills the process)",
         "button_label": "Disable / Kill Native Scheduler", "button_variant": "outline", "button_color": "red"},
        {"id": "native_scheduler_status",
         "label": "Native Scheduler: Status (true, worker-independent check)",
         "button_label": "Check Native Status", "button_variant": "subtle", "button_color": "gray"},
        {"id": "apply", "label": "Apply Now", "button_label": "Apply Now",
         "button_variant": "filled", "button_color": "green",
         "confirm": {"required": True, "title": "Apply channel changes?",
                     "message": "This will enable or disable channels in your configured groups."}},
    ]

    # ---------- Dispatcharr entrypoints ----------

    def run(self, action: str, params: dict, context: dict):
        settings = context.get("settings", {})
        logger = context.get("logger")

        if action == "debug_fields":
            return self._debug_fields(logger)
        if action == "debug_profile_fields":
            return self._debug_profile_fields(logger)
        if action == "show_last_result":
            return self._show_last_result()
        if action in ("preview", "apply"):
            return self._run_toggle(settings, logger, dry_run=(action == "preview"))
        if action == "native_scheduler_test":
            return self._native_scheduler_test(logger)
        if action == "native_scheduler_enable":
            return self._native_scheduler_enable(settings, logger)
        if action == "native_scheduler_disable":
            return self._native_scheduler_disable(logger)
        if action == "native_scheduler_status":
            return self._native_scheduler_status()

        return {"status": "error", "message": f"Unknown action: {action}"}

    def stop(self, context: dict):
        logger = context.get("logger")
        self._native_scheduler_disable(logger)

    # ---------- Debug ----------

    def _debug_fields(self, logger):
        from apps.channels.models import Channel
        field_names = sorted(f.name for f in Channel._meta.get_fields())
        if logger:
            logger.info("Channel model fields: %s", field_names)
        return {"status": "ok", "message": "Channel fields: " + ", ".join(field_names),
                "channel_fields": field_names}

    def _debug_profile_fields(self, logger):
        """Read-only diagnostic. Lists your Channel Profiles and the fields on
        ChannelProfileMembership so you can confirm the exact profile name to
        put in settings. This plugin writes ONLY to the 'enabled' boolean on
        ChannelProfileMembership (the blue toggle) for the profile you select,
        and to no other field."""
        results = {}
        for label, import_path in [
            ("ChannelProfile", "apps.channels.models"),
            ("ChannelProfileMembership", "apps.channels.models"),
        ]:
            try:
                module = __import__(import_path, fromlist=[label])
                model = getattr(module, label)
                fields = sorted(f.name for f in model._meta.get_fields())
                results[label] = fields
            except Exception as exc:
                results[label] = f"ERROR: {exc}"

        try:
            from apps.channels.models import ChannelProfile
            profiles = [{"id": p.id, "name": p.name} for p in ChannelProfile.objects.all()[:20]]
            results["existing_profiles"] = profiles
        except Exception as exc:
            results["existing_profiles"] = f"ERROR: {exc}"

        if logger:
            logger.info("Profile model inspection (read-only, no writes made): %s", results)
        return {"status": "ok", "message": str(results), "details": results}

    def _show_last_result(self):
        last = load_last_result()
        if not last:
            return {"status": "ok", "message": "No Preview, Apply, or scheduled run has happened yet."}
        return {"status": "ok", "message": f"[{last.get('mode')} @ {last.get('at')}]\n{last.get('message')}"}

    def _get_channels_in_groups(self, group_names, logger):
        from apps.channels.models import Channel
        candidates = ["channel_group", "group", "channelgroup"]
        for field in candidates:
            try:
                qs = Channel.objects.filter(**{f"{field}__name__in": group_names})
                _ = qs.count()
                return list(qs)
            except Exception:
                continue
        if logger:
            logger.warning(
                "Could not find a working group relationship field on Channel. "
                "Run 'Debug: Inspect Channel Model Fields' and adjust the plugin."
            )
        return []

    def _resolve_profile(self, settings, logger):
        """Returns the ChannelProfile object matching the configured
        profile_name, or None if not configured / not found. Never raises."""
        profile_name = (settings.get("profile_name") or "").strip()
        if not profile_name:
            if logger:
                logger.warning("Sport Manager: no Profile Name configured -- refusing to change visibility.")
            return None
        try:
            from apps.channels.models import ChannelProfile
            profile = ChannelProfile.objects.filter(name=profile_name).first()
            if profile is None:
                if logger:
                    logger.warning(
                        "Sport Manager: Profile Name '%s' not found -- refusing to change visibility. "
                        "Check the exact name via 'Debug: Inspect Channel Profile Fields'.", profile_name)
            return profile
        except Exception as exc:
            if logger:
                logger.warning("Sport Manager: error resolving profile '%s': %s", profile_name, exc)
            return None

    def _apply_profile_visibility(self, settings, to_enable, to_disable, logger, dry_run):
        """Flips ONLY the ChannelProfileMembership.enabled boolean (the blue
        toggle) for the configured profile. Writes to nothing else -- never
        touches Channel.hidden_from_output or any other field. If a channel
        has no membership row yet in this profile, one is created (Dispatcharr
        doesn't always pre-create rows for every channel in every profile,
        especially newer/secondary ones) rather than silently skipped.
        Returns a dict of counts so the caller can surface real diagnostics
        in the visible message, instead of this only being in backend logs.

        REDUNDANT SAFETY: this function refuses to write anything if dry_run
        is not explicitly False, even though its only call site already
        guards on this. Defense in depth -- a caller mistake elsewhere can
        never turn this into a write during Preview."""
        if dry_run is not False:
            if logger:
                logger.error("Sport Manager: _apply_profile_visibility called with dry_run=%r -- "
                             "refusing to write anything. This should never happen; please report it.", dry_run)
            return {"profile_found": False, "profile_name": (settings.get("profile_name") or "").strip(),
                    "changed_on": 0, "changed_off": 0, "created": 0, "errors": 0, "blocked_by_dry_run_guard": True}

        result = {"profile_found": False, "profile_name": (settings.get("profile_name") or "").strip(),
                   "changed_on": 0, "changed_off": 0, "created": 0, "errors": 0}

        profile = self._resolve_profile(settings, logger)
        if profile is None:
            return result  # safe no-op: nothing configured or profile missing
        result["profile_found"] = True
        result["profile_name"] = profile.name

        from apps.channels.models import ChannelProfileMembership
        from django.db import transaction

        def set_enabled(channels, value):
            changed = created = errors = 0
            for ch in channels:
                try:
                    membership, was_created = ChannelProfileMembership.objects.get_or_create(
                        channel_profile=profile, channel=ch, defaults={"enabled": value})
                    if was_created:
                        created += 1
                        if logger:
                            logger.info("Sport Manager: created membership row for channel %s in profile '%s' "
                                        "(set enabled=%s)", getattr(ch, "id", "?"), profile.name, value)
                    elif membership.enabled is not value:
                        membership.enabled = value
                        membership.save(update_fields=["enabled"])
                        changed += 1
                except Exception as exc:
                    errors += 1
                    if logger:
                        logger.warning("Sport Manager: failed toggling channel %s: %s",
                                       getattr(ch, "id", "?"), exc)
            return changed, created, errors

        with transaction.atomic():
            n_on, c_on, e_on = set_enabled(to_enable, True)
            n_off, c_off, e_off = set_enabled(to_disable, False)

        result["changed_on"] = n_on
        result["changed_off"] = n_off
        result["created"] = c_on + c_off
        result["errors"] = e_on + e_off

        if logger:
            logger.info("Sport Manager: profile '%s' -- changed %d/%d (on/off), created %d new membership rows, "
                        "%d errors.", profile.name, n_on, n_off, result["created"], result["errors"])
        return result

    # ---------- Core toggle logic (shared by preview/apply/scheduler) ----------

    def _run_toggle(self, settings, logger, dry_run):
        tz_name = settings.get("viewer_timezone", "America/Los_Angeles")
        tz = ZoneInfo(tz_name) if ZoneInfo else dt_timezone.utc

        now_local = datetime.now(tz)
        today_local_date = now_local.date()

        lookback_days = int(settings.get("lookback_days", 1) or 0)
        lookahead_days = int(settings.get("lookahead_days", 3) or 0)
        threshold = float(settings.get("match_threshold", 60) or 60)
        also_require_not_final = bool(settings.get("also_require_not_final", True))
        disable_unmatched = bool(settings.get("disable_unmatched", False))

        date_strs = [
            (today_local_date + timedelta(days=offset)).strftime("%Y%m%d")
            for offset in range(-lookback_days, lookahead_days + 1)
        ]

        mapping = parse_group_league_map(settings)
        if not mapping:
            return {"status": "error", "message": "No valid Channel Group -> League mappings configured."}

        leagues_needed = sorted({league for _, league in mapping})
        league_events = {league: fetch_espn_events(league, date_strs, logger) for league in leagues_needed}

        report = []
        to_enable = []
        to_disable = []

        for group_name, league in mapping:
            channels = self._get_channels_in_groups([group_name], logger)
            events = league_events.get(league, [])

            for channel in channels:
                teams = parse_teams_from_channel_name(getattr(channel, "name", ""))
                entry = {
                    "channel_id": getattr(channel, "id", None),
                    "channel_name": getattr(channel, "name", ""),
                    "group": group_name, "league": league,
                    "parsed_teams": teams, "matched_event": None,
                    "match_score": 0.0, "decision": None, "reason": "",
                }

                if not teams:
                    # No parseable "Team A vs Team B" structure at all -- this
                    # almost certainly means the channel was never a per-game
                    # channel to begin with (a linear feed like "NFL Network"
                    # or "Red Zone", or a generic sports channel). That's a
                    # fundamentally different situation from a real game
                    # channel whose title is just stale, so it's never
                    # touched here, regardless of disable_unmatched -- that
                    # setting is only for channels that DID reference a game
                    # but couldn't be matched to one currently happening.
                    entry["decision"] = "unchanged"
                    entry["reason"] = "Could not parse two team names from channel title -- leaving untouched " \
                                       "(likely a linear/non-game channel, not a stale one)"
                    report.append(entry)
                    continue

                team_a, team_b = teams
                scored_events = []  # (score, event) -- collect ALL candidates first

                for event in events:
                    try:
                        competitions = event["competitions"]
                    except KeyError:
                        continue
                    # Most sports: one competition per event. UFC-style cards: many.
                    for competition in competitions:
                        competitors = competition.get("competitors", [])
                        score, _assign = score_competitors_against_teams(team_a, team_b, competitors)
                        if score > 0:
                            scored_events.append((score, event))

                best_score, best_event = 0.0, None
                if scored_events:
                    best_score = max(s for s, _e in scored_events)
                    # Same two teams can appear on multiple days in the fetch
                    # window (a normal back-to-back series) -- ALL of those
                    # score identically. Among ties at the top score, pick
                    # whichever is closest to today, not just whichever was
                    # scanned first (which, since dates are fetched oldest-
                    # first, would otherwise silently lock onto an already-
                    # finished earlier game instead of today's).
                    tied = [e for s, e in scored_events if s == best_score]

                    def _date_distance(ev):
                        try:
                            ev_dt = datetime.fromisoformat(ev.get("date", "").replace("Z", "+00:00"))
                            ev_date = ev_dt.astimezone(tz).date()
                            return abs((ev_date - today_local_date).days)
                        except Exception:
                            return 9999

                    best_event = min(tied, key=_date_distance)

                entry["match_score"] = round(best_score, 1)

                if best_event is None or best_score < threshold:
                    entry["decision"] = "unchanged"
                    entry["reason"] = f"No confident ESPN match (best score {round(best_score, 1)})"
                    if disable_unmatched:
                        entry["decision"] = "disable"
                        to_disable.append(channel)
                    report.append(entry)
                    continue

                event_date_str = best_event.get("date", "")
                try:
                    event_dt_utc = datetime.fromisoformat(event_date_str.replace("Z", "+00:00"))
                    event_dt_local = event_dt_utc.astimezone(tz)
                except Exception:
                    event_dt_local = None

                status_name = (
                    best_event.get("status", {}).get("type", {}).get("name", "")
                    or best_event.get("competitions", [{}])[0].get("status", {}).get("type", {}).get("name", "")
                )

                entry["matched_event"] = {
                    "name": best_event.get("name"),
                    "date_local": event_dt_local.isoformat() if event_dt_local else event_date_str,
                    "status": status_name,
                }

                is_today = event_dt_local is not None and event_dt_local.date() == today_local_date
                is_final = status_name == STATUS_FINAL

                should_enable = is_today
                if should_enable and also_require_not_final and is_final:
                    should_enable = False

                entry["decision"] = "enable" if should_enable else "disable"
                entry["reason"] = (
                    f"Matched '{best_event.get('name')}' (score {entry['match_score']}), "
                    f"status={status_name}, event_local_date={event_dt_local.date() if event_dt_local else 'unknown'}"
                )

                (to_enable if should_enable else to_disable).append(channel)
                report.append(entry)

        profile_result = None
        if not dry_run:
            profile_result = self._apply_profile_visibility(settings, to_enable, to_disable, logger, dry_run=False)

        message = build_summary_message(dry_run, to_enable, to_disable, len(report))

        if profile_result is not None:
            if not profile_result["profile_found"]:
                pname = profile_result["profile_name"] or "(blank)"
                message = (f"** NO CHANGES MADE ** Profile '{pname}' was not found -- nothing was written. "
                            f"Run 'Debug: Inspect Channel Profile Fields' to see valid profile names.\n") + message
            else:
                profile_line = (
                    f"Profile '{profile_result['profile_name']}': "
                    f"{profile_result['changed_on']} turned ON, {profile_result['changed_off']} turned OFF"
                )
                if profile_result["created"]:
                    profile_line += f", {profile_result['created']} new membership rows created"
                if profile_result["errors"]:
                    profile_line += f", {profile_result['errors']} ERRORS (see logs)"
                message = profile_line + "\n" + message

        save_last_result("preview" if dry_run else "apply", message)

        if logger:
            for entry in report:
                logger.info("[%s] %s -> %s (%s)", entry["group"], entry["channel_name"],
                            entry["decision"], entry["reason"])

        return {
            "status": "ok", "dry_run": dry_run, "message": message,
            "checked": len(report), "enabled" if not dry_run else "would_enable": len(to_enable),
            "disabled" if not dry_run else "would_disable": len(to_disable),
            "details": report,
        }

    # ---------- Native scheduler: a real detached OS process, not a thread ----------
    #
    # Unlike the thread-based scheduler above, this spawns an actual separate
    # OS process (via subprocess.Popen with start_new_session=True, detaching
    # it from this web worker's process group). That gives it two properties
    # the thread approach fundamentally cannot have:
    #   1. It survives THIS worker being recycled/restarted -- it's not
    #      living in this worker's memory at all.
    #   2. Its status is a real, checkable OS fact (a PID either exists or it
    #      doesn't) -- ANY worker that checks gets the same correct answer,
    #      unlike an in-memory thread flag that's only visible to whichever
    #      worker happens to be holding it.
    #
    # HONEST LIMITATION: this process lives inside the same container as
    # Dispatcharr. If the whole CONTAINER restarts (not just a worker), this
    # process dies with it and needs to be re-enabled. It does NOT need host
    # crontab access, which is the tradeoff versus the cron approach --  cron
    # on the Docker HOST would survive a container restart; this won't.

    _APP_ROOT_CANDIDATES = ["/app", "/dispatcharr", os.getcwd()]

    def _daemon_script_path(self):
        return os.path.abspath(__file__)

    def _native_scheduler_test(self, logger):
        """Spawns the same subprocess machinery in a one-shot test mode: it
        just tries django.setup() and writes a pass/fail marker, then exits
        immediately, instead of looping forever. Run this BEFORE trusting the
        real scheduler -- it tells you in seconds whether the daemon can even
        start, rather than finding out an hour later that it silently failed."""
        try:
            os.remove(SCHEDULER_STARTUP_TEST_PATH)
        except Exception:
            pass

        python_bin, tried = _find_python_executable()

        proc = subprocess.Popen(
            [python_bin, self._daemon_script_path(), "--scheduler-daemon-test", SCHEDULER_STARTUP_TEST_PATH],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            start_new_session=True, close_fds=True,
        )
        try:
            raw_output, _ = proc.communicate(timeout=15)
        except subprocess.TimeoutExpired:
            proc.kill()
            raw_output, _ = proc.communicate()
        captured = (raw_output or b"").decode("utf-8", errors="replace").strip()

        try:
            with open(SCHEDULER_STARTUP_TEST_PATH) as f:
                result = json.load(f)
        except Exception as exc:
            tail = captured[-1500:] if captured else "(process produced no output at all)"
            return {"status": "error",
                    "message": f"Native scheduler test FAILED: could not read result file ({exc}). "
                                f"Tried python binary: {python_bin} (candidates checked: {tried}). "
                                f"The daemon process exited (code {proc.returncode}) before writing anything. "
                                f"Captured output:\n{tail}"}

        if result.get("ok"):
            return {"status": "ok",
                    "message": f"Native scheduler test PASSED using python binary: {python_bin}. "
                                f"The daemon process can start and connect to Django/the database. "
                                f"Safe to use 'Enable Native Scheduler'."}
        tail = f"\nCaptured output:\n{captured[-1000:]}" if captured else ""
        return {"status": "error",
                "message": f"Native scheduler test FAILED: {result.get('error')}. "
                            f"Used python binary: {python_bin}.{tail}"}

    def _native_scheduler_enable(self, settings, logger):
        config = parse_schedule_config(settings.get("schedule_times", ""))
        if not config:
            return {"status": "error",
                    "message": "Could not understand the run times. Use clock times like "
                                "'06:00,13:00,18:00', or an interval like 'every 1h' or '30m'."}

        # Kill any previous instance first so we never accumulate duplicates.
        self._native_scheduler_disable(logger)

        with open(SCHEDULER_SETTINGS_PATH, "w") as f:
            json.dump(dict(settings), f)

        python_bin, _tried = _find_python_executable()
        log_file = open(SCHEDULER_LOG_PATH, "a")
        proc = subprocess.Popen(
            [python_bin, self._daemon_script_path(), "--scheduler-daemon", SCHEDULER_SETTINGS_PATH],
            stdin=subprocess.DEVNULL, stdout=log_file, stderr=subprocess.STDOUT,
            start_new_session=True, close_fds=True,
        )
        log_file.close()  # the child process keeps its own duplicated fd open; safe to close ours
        _write_pid(proc.pid)

        if config["type"] == "times":
            desc = f"clock times {settings.get('schedule_times', '')}"
        else:
            desc = f"every {config['minutes']} minute(s)"
        return {"status": "ok",
                "message": f"Native scheduler started as a real OS process (PID {proc.pid}): runs {desc}. "
                            f"Output/errors are logged to {SCHEDULER_LOG_PATH} inside the container. "
                            f"This survives worker restarts, but NOT a full container restart -- "
                            f"re-enable after any container restart."}

    def _native_scheduler_disable(self, logger):
        pid = _read_pid()
        if pid and _pid_is_alive(pid):
            try:
                os.kill(pid, signal.SIGTERM)
            except Exception as exc:
                if logger:
                    logger.warning("Sport Manager: failed to kill native scheduler PID %s: %s", pid, exc)
        _clear_pid()
        return {"status": "ok", "message": f"Native scheduler stopped (was PID {pid})." if pid
                                            else "Native scheduler was not running."}

    def _native_scheduler_status(self):
        pid = _read_pid()
        alive = _pid_is_alive(pid) if pid else False
        msg = f"Native scheduler PID: {pid or 'none'}. Alive: {alive}. Log file: {SCHEDULER_LOG_PATH}"
        if not alive and pid:
            msg += " (Stale PID file -- the process died, check the log file above. Click Enable again.)"
            _clear_pid()
        last = load_last_result()
        if last and last.get("mode") == "scheduled":
            msg += f" Last scheduled run: {last.get('at')} -- {last.get('message')}"
        return {"status": "ok", "message": msg, "pid": pid, "alive": alive}


# =============================================================================
# Daemon entrypoint. This ONLY runs when this file is executed directly
# (`python plugin.py --scheduler-daemon ...`), which is exactly how the native
# scheduler spawns itself as a detached subprocess. Dispatcharr importing this
# file normally as a plugin module never sets __name__ to "__main__", so none
# of this code path is reachable during ordinary plugin operation.
# =============================================================================

if __name__ == "__main__":
    import time as _time

    def _daemon_setup_django():
        """Returns None on success, or an error string on failure.
        Running this file directly means Python only auto-adds THIS file's
        own directory to sys.path -- not Dispatcharr's actual project root,
        which is where the importable 'dispatcharr' package lives. Try a
        short list of likely roots (confirmed from prior tracebacks: paths
        like /app/apps/plugins/loader.py), inserting each into sys.path and
        retrying, until one actually lets 'import dispatcharr' succeed."""
        candidate_roots = ["/app", "/dispatcharr", "/data", os.getcwd()]
        last_error = None
        for root in candidate_roots:
            added = False
            if root and root not in sys.path:
                sys.path.insert(0, root)
                added = True
            try:
                import django
                django.setup()
                return None  # success -- leave sys.path as-is
            except Exception as exc:
                last_error = f"{type(exc).__name__}: {exc} (tried with '{root}' added to sys.path)"
                if added and root in sys.path:
                    sys.path.remove(root)
                continue
        return last_error or "Unknown error: no candidate project root worked"

    if len(sys.argv) >= 3 and sys.argv[1] == "--scheduler-daemon-test":
        result_path = sys.argv[2]
        err = _daemon_setup_django()
        try:
            with open(result_path, "w") as f:
                json.dump({"ok": err is None, "error": err}, f)
        except Exception:
            pass
        sys.exit(0 if err is None else 1)

    if len(sys.argv) >= 3 and sys.argv[1] == "--scheduler-daemon":
        settings_path = sys.argv[2]
        err = _daemon_setup_django()
        if err:
            # Can't reach the DB at all -- write it where the status action can see it.
            save_last_result("scheduled", f"FATAL: daemon could not start Django: {err}")
            sys.exit(1)

        with open(settings_path) as f:
            settings = json.load(f)

        config = parse_schedule_config(settings.get("schedule_times", ""))
        tz_name = settings.get("viewer_timezone", "America/Los_Angeles")
        tz = ZoneInfo(tz_name) if ZoneInfo else dt_timezone.utc

        plugin_instance = Plugin()
        last_fired_minute = None
        last_fired_at = None

        def _dlog(msg):
            print(f"[sport_manager daemon {datetime.now(tz).strftime('%Y-%m-%d %H:%M:%S')} pid={os.getpid()}] {msg}",
                  flush=True)

        def _on_signal(signum, _frame):
            try:
                name = signal.Signals(signum).name
            except Exception:
                name = str(signum)
            _dlog(f"received {name} -- exiting (ppid={os.getppid()})")
            sys.exit(0)

        # A hangup must never end the scheduler; log and exit cleanly on TERM/INT
        # so the log always says WHY it stopped instead of dying silently.
        try:
            signal.signal(signal.SIGHUP, signal.SIG_IGN)
            signal.signal(signal.SIGTERM, _on_signal)
            signal.signal(signal.SIGINT, _on_signal)
        except Exception:
            pass

        import atexit
        atexit.register(lambda: _dlog("process exiting"))
        _dlog(f"started; schedule={config}; tz={tz_name}")
        last_heartbeat = _time.time()

        while True:
            now = datetime.now(tz)
            should_fire = False

            if _time.time() - last_heartbeat >= 600:
                last_heartbeat = _time.time()
                _dlog("alive")

            if config and config["type"] == "times":
                minute_key = now.strftime("%Y-%m-%d %H:%M")
                if (now.hour, now.minute) in config["times"] and minute_key != last_fired_minute:
                    last_fired_minute = minute_key
                    should_fire = True
            elif config and config["type"] == "interval":
                if last_fired_at is None or (now - last_fired_at).total_seconds() >= config["minutes"] * 60:
                    should_fire = True

            if should_fire:
                last_fired_at = now
                _dlog("firing scheduled run")
                try:
                    result = plugin_instance._run_toggle(settings, None, dry_run=False)
                    save_last_result("scheduled", result.get("message", ""))
                    _dlog("scheduled run finished")
                except Exception as exc:
                    save_last_result("scheduled", f"ERROR during scheduled run: {type(exc).__name__}: {exc}")
                    _dlog(f"scheduled run ERROR: {type(exc).__name__}: {exc}")
                finally:
                    try:
                        from django.db import close_old_connections
                        close_old_connections()
                    except Exception:
                        pass

            _time.sleep(20)

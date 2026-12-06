"""Live timing straight from F1's own feed, for the forked f1-live plugin.

Why this exists
---------------
Tried against Spanish GP FP1 on 2026-09-11, the first live session since the
fork shipped. Every source the plugin used, or could have used, turned an
anonymous client away while the session was running:

    OpenF1              /v1/sessions?session_key=latest   401
    F1 static archive   <session>/Index.json              403
                        <session>/TimingData.jsonStream   403
    F1 SignalR classic  /signalr/negotiate                401
    F1 SignalR Core     /signalrcore/negotiate            200   <- this module

OpenF1's 401 said global access, past sessions included, is restricted to
authenticated users until the session ends. So `f1_live.LiveRaceFeed` would
have shown nothing at all during the Grand Prix. Only the static archive's
"what is on now" files stay public (StreamingStatus.json, SessionInfo.json),
and this module uses them to decide when to connect.

The Core hub accepted an anonymous Subscribe and returned the whole FP1 order
(RUS 1:34.077, ANT +0.286, HAM +0.543 ...) followed by 507 TimingData updates
in 90 seconds, 2-7 s behind the timing screens. OpenF1 is itself built on this
feed, so going direct removes the middleman that started charging.

`LiveRaceFeed` stays for replay and fixtures, which OpenF1 still serves
between sessions, and as `live.source: "openf1"` for anyone with a key.

Honest limitations
------------------
* Unofficial and undocumented. F1 has already closed the classic endpoint and
  could close this one without notice. Every failure degrades to "not live",
  and the plugin keeps showing its normal cards.
* 2-7 s behind the timing screens, measured. Not TV-instant.
* A card is a frozen bitmap in the scroll strip, so what a viewer sees is as
  old as the last strip rebuild. That bounds freshness, not this module.

Transport
---------
Long-polling over plain HTTP, through `requests`. SignalR Core also offers
WebSockets and server-sent events, but the Pi's system Python -- which is what
ledmatrix.service runs, as root -- has no websocket library, and about one
request a second is nothing to a CDN. The protocol, as verified against FP1:

    POST /signalrcore/negotiate?negotiateVersion=1     -> connectionToken
    POST /signalrcore?id=TOKEN  {"protocol":"json","version":1}<RS>
    GET  /signalrcore?id=TOKEN  first poll returns empty, the next {}<RS>
    POST /signalrcore?id=TOKEN  {"type":1,"invocationId":"0",
                                 "target":"Subscribe","arguments":[[topics]]}<RS>
    GET  ...                    type 3: the full state, one key per topic
    GET  ...                    type 1: arguments = [topic, delta, utc]

Deltas deep-merge into the held state. Where the state holds a list, a delta
addresses it by string index: race control's {"Messages": {"54": {...}}}
appends message 54 to the list the initial state delivered.

Between sessions this costs two tiny public GETs a minute. The thread does not
connect unless StreamingStatus.json says a session is streaming and
SessionInfo.json says it is a type the plugin displays, or one whose final
order it keeps (see final_snapshot()).
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional
from urllib.parse import quote

import requests

LIVETIMING = "https://livetiming.formula1.com"
HUB = LIVETIMING + "/signalrcore"
STATIC = LIVETIMING + "/static/"
RS = "\x1e"

# What FastF1 and F1's own timing player send. Plain python-requests headers
# are not what this endpoint is used to seeing, so do not stand out.
_HEADERS = {"User-Agent": "BestHTTP", "Accept-Encoding": "gzip, identity"}

TOPICS = ["SessionInfo", "SessionStatus", "TrackStatus", "LapCount",
          "TimingData", "TimingAppData", "DriverList", "RaceControlMessages",
          "ExtrapolatedClock", "Heartbeat"]

_IDLE_CHECK_S = 60       # between StreamingStatus checks when nothing is on
_RECONNECT_S = 15        # after a connection ends, before trying another
_POLL_GAP_S = 1.0        # between long polls; batches a second of updates
_POLL_TIMEOUT_S = 120    # the server holds an idle poll open for ~90 s
_HTTP_TIMEOUT_S = 10

# TrackStatus.Status. Only race-wide states get a chip, matching the OpenF1
# path: "2" (a yellow somewhere) is ignored the way sector yellows are there,
# and "7" (VSC ending) clears the chip the way "VSC ENDING" does there.
# F1's TrackStatus codes. 1 is all clear.
#
# 2026-10-12: "2" and "7" added. A local yellow produced nothing at all before
# -- no badge, no rail -- which was the half of the owner's safety-car idea
# that could not ship on 2026-10-11, because the code was never mapped.
#
# "7" is the VSC winding down, and it is mapped to VSC on purpose: the VSC is
# still in force until the track goes green, so leaving 7 unmapped would snap
# the rail back to red for the last seconds of every VSC period. Mapping it
# removes a flicker rather than adding one.
_TRACK_FLAG = {"2": "YELLOW", "4": "SC", "5": "RED", "6": "VSC", "7": "VSC"}

# SessionStatus carries two fields: "Status", the moment-to-moment state, and
# "Started", the session's phase. Seen live: FP1 ran as Started/Started and
# ended Finished/Finished. After a red flag in FP2 it read Status "Inactive",
# Started "Started" with 18 minutes still to run -- and the board went dark,
# because only Status was read. So a session is running while either field
# says so, and over when either says it is. "Aborted" is a red-flag
# suspension: still this session, and exactly when the wall wants the board.
_LIVE_STATUSES = {"started", "aborted"}
_DONE_STATUSES = {"finished", "finalised", "ends"}
# Qualifying runs in segments (Q1-Q3; the sprint shootout SQ1-SQ3), and F1 ends
# each one the way it ends the session. SessionData for 2026-09-12 qualifying:
# Started 14:00Z, Finished 14:18, Inactive 14:24, Started 14:25, Finished 14:40,
# Inactive 14:46, Started 14:47, Finished 15:00, Finalised 15:04, Ends 15:21,
# QualifyingPart 1/2/3. The other field was not "Started" in the breaks either
# (the board would have held if it had). Taking the Q1 "Finished" for the end
# stored Q1's order as the result and took the board down for Q2 and Q3; only
# the segment number (TimingData.SessionPart) tells the two apart. Finalised
# and Ends come only once the whole session is over.
_FINAL_STATUSES = {"finalised", "ends"}
_QUALI_SEGMENTS = 3


def _parse_utc(ts: Any) -> Optional[datetime]:
    """F1 stamps carry up to seven fractional digits and a Z, and drop trailing
    zeros ("12:29:54.53Z"). Before Python 3.11, fromisoformat takes exactly
    three or six, so cut or pad to six. Unpadded, 55 FP1 stamps parsed as None
    on the Windows checkout's 3.10 (the Pi runs 3.13) and a test failed."""
    if not isinstance(ts, str) or not ts.strip():
        return None
    s = ts.strip().replace("Z", "+00:00")
    if "." in s:
        head, rest = s.split(".", 1)
        i = 0
        while i < len(rest) and rest[i].isdigit():
            i += 1
        s = "%s.%s%s" % (head, rest[:i][:6].ljust(6, "0"), rest[i:])
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _int(v: Any) -> Optional[int]:
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def _value(v: Any) -> Any:
    """F1 wraps many figures as {"Value": ...}."""
    return v.get("Value") if isinstance(v, dict) else v


def _seconds(v: Any) -> Optional[float]:
    """'+0.870' -> 0.87 and '+1:02.345' -> 62.345. None for blanks and labels."""
    v = _value(v)
    if isinstance(v, (int, float)):
        return float(v)
    if not isinstance(v, str):
        return None
    s = v.strip().lstrip("+")
    if not s:
        return None
    try:
        if ":" in s:
            minutes, secs = s.split(":", 1)
            return int(minutes) * 60 + float(secs)
        return float(s)
    except ValueError:
        return None


def _race_gap(raw: Any, position: Optional[int]) -> Any:
    """GapToLeader, reshaped for f1_live.format_gap().

    The leader's own GapToLeader is the lap counter ("LAP 23"), which
    format_gap() would read as lapped, so the leader gets 0. A lapped car reads
    "1L" or "1 L"; that becomes "+1 LAP", which format_gap() labels LAPPED
    rather than printing a figure from a different lap.
    """
    if position == 1:
        return 0.0
    v = _value(raw)
    if isinstance(v, str):
        s = v.strip().upper().replace(" ", "")
        if s.endswith("L") and s[:-1].lstrip("+").isdigit():
            return "+%s LAP" % s[:-1].lstrip("+")
        if "LAP" in s:
            return v
    return _seconds(v)


def _segments(seq: Any) -> Dict[int, Any]:
    """A per-segment list by index, 0 being Q1. The initial state sends a list;
    a delta that creates one sends a dict of string indexes (see _merge)."""
    if isinstance(seq, list):
        return dict(enumerate(seq))
    if isinstance(seq, dict):
        return {_int(k): v for k, v in seq.items() if _int(k) is not None}
    return {}


def _timed_figures(line: Dict[str, Any]):
    """(gap to fastest, gap to the car ahead, best lap) for practice and qualifying.

    Practice carries these at the top level -- seen live in FP1. Qualifying is
    documented to keep one set per segment in BestLapTimes / Stats, a shape NOT
    yet seen live here. Where a segment has a time, the driver's last such
    segment wins over the top level: F1 classifies the top ten on their Q3 lap
    even when a Q2 lap was quicker, and everyone else on the segment that
    knocked them out, so that is the lap the final order stands on. Its gaps
    come from Stats at the same index, else from the top level.
    """
    gap = _seconds(line.get("TimeDiffToFastest"))
    ahead = _seconds(line.get("TimeDiffToPositionAhead"))
    best = _value(line.get("BestLapTime")) or ""
    laps = _segments(line.get("BestLapTimes"))
    timed = [i for i, lap in laps.items() if _value(lap) not in (None, "")]
    if not timed:
        return gap, ahead, best
    last = max(timed)
    stats = _segments(line.get("Stats")).get(last)
    if isinstance(stats, dict):
        # Blank is the segment's fastest car -- P1's TimeDiffToFastest is ""
        # in practice too -- so it stands rather than falling to the top level.
        if "TimeDiffToFastest" in stats:
            gap = _seconds(stats["TimeDiffToFastest"])
        if "TimeDiffToPositionAhead" in stats:
            ahead = _seconds(stats["TimeDiffToPositionAhead"])
    return gap, ahead, _value(laps[last])


# Pirelli's five. The feed also emits "UNKNOWN" and, in testing, "TEST"; a
# compound outside this set is treated as no tyre rather than drawn as one.
_COMPOUNDS = frozenset({"SOFT", "MEDIUM", "HARD", "INTERMEDIATE", "WET"})


def _current_stint(app_line: Any) -> Dict[str, Any]:
    """The set a car is on now, from its TimingAppData line.

    `Stints` is a list in a keyframe and a dict keyed by index in a delta, and
    _merge() only folds the dict back into a list when the list was there
    first. A car whose stints arrive as a delta before any keyframe -- which is
    what a mid-session connect looks like -- keeps the dict shape for the rest
    of the session, so both are handled here rather than being assumed away.

    The last stint carrying a compound wins: the feed opens an empty stint at a
    pit entry, before it knows what went on, and reading that as the current
    set would blank the tyre for the length of a stop.
    """
    stints = (app_line or {}).get("Stints")
    if isinstance(stints, dict):
        numbered = []
        for key, val in stints.items():
            idx = _int(key)
            if idx is not None and isinstance(val, dict):
                numbered.append((idx, val))
        stints = [val for _, val in sorted(numbered)]
    if not isinstance(stints, list):
        return {}
    for stint in reversed(stints):
        if isinstance(stint, dict) and stint.get("Compound"):
            return stint
    return {}


#: A race-control message names its cars as "44 (HAM)". In
#: "CARS 44 (HAM) AND 16 (LEC)" the second car carries no "CAR" of its own, so
#: match the number-and-code pair rather than the word, which picks up both.
#: The trailing "(14:03:57)" these messages carry is not a match: no 3-letter
#: code. Recorded live at Mexico City, 2026-11-01.
_RC_CAR_RE = re.compile(r"(\d{1,2})\s*\(([A-Z]{3})\)")

#: The case a stewards' message is about: the incident's own clock time, which
#: every message of a case ends with -- "NOTED (17:04:14)", then "UNDER
#: INVESTIGATION (17:04:14)", then "5 SECOND TIME PENALTY FOR CAR 10 (GAS) -
#: CAUSING A COLLISION (17:04:14)", then "PENALTY SERVED - ... (17:04:14)". A
#: track-limits case carries none and names one car. Abu Dhabi, 2026-12-06.
_RC_CASE_RE = re.compile(r"\((\d{2}:\d{2}:\d{2})\)")

#: Worst first. A car shows the most serious thing open against it, so a fresh
#: "noted" about a second incident cannot hide a penalty still to serve.
_INCIDENT_RANK = ("penalty", "investigating", "noted")


def _incident_kind(text: Any) -> str:
    """What a race-control message does to the cars it names, or "".

    "noted", "investigating" and "penalty" open a case or take it further;
    "served" and "closed" end one. The wordings, off the wire at Mexico City
    (2026-11-01) and in Abu Dhabi's race-control log (2026-12-06):

        TURN 6 INCIDENT INVOLVING CAR 63 (RUS) NOTED - CAUSING A COLLISION
        FIA STEWARDS: TURN 4 INCIDENT INVOLVING CARS 44 (HAM) AND 16 (LEC)
            UNDER INVESTIGATION (14:03:57)
        FIA STEWARDS: 5 SECOND TIME PENALTY FOR CAR 16 (LEC) - ...
        FIA STEWARDS: PENALTY SERVED - 5 SECOND TIME PENALTY FOR CAR 18 (STR)
            - TRACK LIMITS
        FIA STEWARDS: TURN 7 INCIDENT INVOLVING CAR 6 (HAD) NO FURTHER
            ACTION - LEAVING THE TRACK AND GAINING AN ADVANTAGE (17:39:21)
        FIA STEWARDS: TURN 7 INCIDENT INVOLVING CARS 81 (PIA) AND 44 (HAM)
            REVIEWED NO FURTHER INVESTIGATION (17:04:19)
        FIA STEWARDS: INCIDENT INVOLVING CAR 51 (CAM) WILL BE INVESTIGATED
            AFTER THE RACE - ...

    The endings are checked first: a served penalty names the penalty it
    ends, so SERVED has to win over PENALTY. Nothing more is said during the
    race about a case the stewards leave for after it, so that ends it here.

    A deleted lap is deliberately not one of these. "CAR 10 (GAS) LAP DELETED -
    TRACK LIMITS" is about one lap time, it is settled the moment it is
    announced rather than open against the driver, and the broadcast marks it
    differently from the incident flag this feeds. Nor is the black and white
    flag, a warning that opens no case.
    """
    up = str(text or "").upper()
    if "PENALTY" in up and "SERVED" in up:
        return "served"
    if "NO FURTHER" in up or "WILL BE INVESTIGATED AFTER" in up:
        return "closed"
    if "PENALTY" in up:
        return "penalty"
    if "UNDER INVESTIGATION" in up:
        return "investigating"
    if "NOTED" in up:
        return "noted"
    return ""


def _merge(dst: Any, src: Any) -> Any:
    """Fold one delta into the held state. See the module docstring."""
    if isinstance(src, dict):
        if isinstance(dst, dict):
            for k, v in src.items():
                if k != "_kf":
                    dst[k] = _merge(dst.get(k), v)
            return dst
        if isinstance(dst, list):
            for k, v in src.items():
                i = _int(k)
                if i is None or i < 0:
                    continue
                if i < len(dst):
                    dst[i] = _merge(dst[i], v)
                else:
                    dst.extend([None] * (i - len(dst)))
                    dst.append(_merge(None, v))
            return dst
        # "_kf" marks a keyframe; it is protocol, not data.
        return {k: _merge(None, v) for k, v in src.items() if k != "_kf"}
    return src


class SignalRLiveFeed:
    """F1's live timing, reduced to the snapshot LiveRaceFeed.state() returns.

    state() is the live board, for `session_types`. final_snapshot() is the
    order a `result_types` session finished in, kept after the live board has
    gone, whether or not that type gets live cards.

    The manager reads `replay_at` / `replay_session_key` off whichever feed it
    holds to pick a poll cadence. This one never replays, so both are None.
    """

    replay_at = None
    replay_session_key = None

    def __init__(self, logger: Optional[logging.Logger] = None,
                 session_types=("Race",),
                 result_types=("Practice", "Qualifying"),
                 freshness_s: int = 300,
                 http: Optional[requests.Session] = None,
                 now_fn: Optional[Callable[[], datetime]] = None):
        self.log = logger or logging.getLogger("f1_signalr")
        self.session_types = {str(t).lower() for t in (session_types or ("Race",))}
        # No fallback to the default, unlike session_types: () turns it off.
        self.result_types = {str(t).lower() for t in (result_types or ())}
        self.freshness_s = freshness_s
        self.http = http or requests.Session()
        self._now = now_fn or (lambda: datetime.now(timezone.utc))
        self._lock = threading.Lock()
        self._state: Dict[str, Any] = {}
        self._last_msg: Optional[datetime] = None
        self._finished_at: Optional[datetime] = None
        # True once THIS session has actually been seen under way. See
        # _running_locked(): F1 sets SessionStatus.Started to "Started" during
        # the pre-race procedure, an hour before the lights, so that field
        # alone cannot mean "running". Reset whenever the session changes.
        self._seen_live: bool = False
        self._done_path: Optional[str] = None
        # True once this connection has delivered its own full state. Until
        # then, whatever is held is left over from an earlier session.
        self._have_initial = False
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._last_error_log = 0.0

    # ── lifecycle ───────────────────────────────────────────────────────
    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="f1-live-timing",
                                        daemon=True)
        self._thread.start()

    def stop(self) -> None:
        """Ask the thread to finish. It exits at its next wait or poll."""
        self._stop.set()

    # ── feeding: the thread uses these, and tests replay a recording ────
    def feed_message(self, msg: Dict[str, Any],
                     when: Optional[datetime] = None) -> None:
        """Apply one hub message: type 3 carries the full state, type 1 a delta."""
        kind = msg.get("type")
        if kind == 3:
            result = msg.get("result")
            if isinstance(result, dict):
                beat = _parse_utc((result.get("Heartbeat") or {}).get("Utc"))
                self._load_initial(result, when or beat or self._now())
        elif kind == 1:
            args = msg.get("arguments") or []
            if len(args) >= 2 and isinstance(args[0], str):
                stamp = _parse_utc(args[2]) if len(args) > 2 else None
                self._apply(args[0], args[1], when or stamp or self._now())

    def _load_initial(self, result: Dict[str, Any], when: datetime) -> None:
        with self._lock:
            self._state = {k: _merge(None, v) for k, v in result.items()}
            self._have_initial = True
            self._last_msg = when
            # Joined after the flag: the finish was not seen, so do not dress
            # the final order up as live for another five minutes.
            self._finished_at = (when - timedelta(seconds=self.freshness_s + 1)
                                 if self._done_locked() else None)

    def _apply(self, topic: str, delta: Any, when: datetime) -> None:
        with self._lock:
            if topic == "SessionInfo" and isinstance(delta, dict):
                new_path = delta.get("Path")
                old_path = (self._state.get("SessionInfo") or {}).get("Path")
                if new_path and old_path and new_path != old_path:
                    # A new session on the same connection. Nothing held
                    # about the old one is true of this one.
                    self._state = {}
                    self._finished_at = None
                    self._seen_live = False
            self._state[topic] = _merge(self._state.get(topic), delta)
            if self._last_msg is None or when > self._last_msg:
                self._last_msg = when
            # Has this session ever actually been under way? Two things say so,
            # and neither is true during the pre-race procedure: a live Status,
            # or a session clock that is counting down. Latched, because both go
            # false again in a red-flag suspension, which is precisely when the
            # board has to stay up.
            if not self._seen_live:
                if self._status_locked() in _LIVE_STATUSES:
                    self._seen_live = True
                elif (self._state.get("ExtrapolatedClock") or {}).get("Extrapolating") is True:
                    self._seen_live = True
            if topic == "SessionStatus":
                if self._done_locked():
                    if self._finished_at is None:
                        self._finished_at = when
                else:
                    self._finished_at = None

    def _status_locked(self) -> str:
        return str((self._state.get("SessionStatus") or {}).get("Status") or "").lower()

    def _segment_locked(self) -> int:
        timing = self._state.get("TimingData") or {}
        try:
            return int(timing.get("SessionPart") or 0)
        except (TypeError, ValueError):
            return 0

    def _segments_to_come_locked(self) -> bool:
        """Qualifying before its last segment, when a Finished ends only the
        segment. See _FINAL_STATUSES."""
        info = self._state.get("SessionInfo") or {}
        if str(info.get("Type") or "").lower() != "qualifying":
            return False
        entries = (self._state.get("TimingData") or {}).get("NoEntries")
        last = (len(entries) if isinstance(entries, (list, dict)) and len(entries) >= 2
                else _QUALI_SEGMENTS)
        return 0 < self._segment_locked() < last

    def _done_locked(self) -> bool:
        """Is the session over? Either SessionStatus field can say so -- except
        a Finished in qualifying before the last segment, which ends only that
        segment (see _FINAL_STATUSES)."""
        ss = self._state.get("SessionStatus") or {}
        fields = [str(ss.get(k) or "").lower() for k in ("Status", "Started")]
        if any(f in _FINAL_STATUSES for f in fields):
            return True
        if not any(f in _DONE_STATUSES for f in fields):
            return False
        return not self._segments_to_come_locked()

    def _running_locked(self) -> bool:
        """Is the session under way, suspensions and the breaks between
        qualifying segments included? See _LIVE_STATUSES and _FINAL_STATUSES."""
        if self._done_locked():
            return False
        ss = self._state.get("SessionStatus") or {}
        status = str(ss.get("Status") or "").lower()
        if status in _LIVE_STATUSES:
            return True
        # SessionStatus.Started is the session's PHASE, not whether it is
        # running, and F1 sets it to "Started" during the pre-race procedure.
        # Measured on 2026-11-01, 45 minutes before the Mexico City lights:
        # {"Status": "Inactive", "Started": "Started"}, ExtrapolatedClock still
        # on a full "02:00:00" and not extrapolating, pit exit only just
        # closed. Taken alone this clause put the live board up at 14:15 for a
        # 15:00 race, and solo_wall then handed F1 the whole wall -- football,
        # basketball, the clock and the weather all held back for 45 minutes.
        # It cannot simply go: it is also what holds the board through a red
        # flag, where Status falls back to "Inactive" with the session still
        # running (FP2, 2026-09-11, 18 minutes left). The two look identical on
        # these two fields and differ only in history, so honour it only once
        # the session has actually been seen under way.
        if self._seen_live and str(ss.get("Started") or "").lower() == "started":
            return True
        if not self._segments_to_come_locked():
            return False
        # Between segments: Finished as one ends, then Inactive until the next
        # starts. Still the same session, so the board stays up. Before Q1 it
        # is Inactive too, but the segment is still 1 then.
        return status in _DONE_STATUSES or self._segment_locked() >= 2

    # ── the snapshot ────────────────────────────────────────────────────
    def state(self) -> Optional[Dict[str, Any]]:
        """Current snapshot, or None when nothing the plugin displays is live.

        None is the normal answer most of the week and is not an error.
        """
        now = self._now()
        with self._lock:
            info = self._state.get("SessionInfo") or {}
            stype = str(info.get("Type") or "")
            if not info or stype.lower() not in self.session_types:
                return None
            if (self._last_msg is None
                    or (now - self._last_msg).total_seconds() > self.freshness_s):
                return None     # the connection has gone quiet
            if self._running_locked():
                pass
            elif (self._done_locked() and self._finished_at is not None
                  and (now - self._finished_at).total_seconds() <= self.freshness_s):
                pass            # the flag has fallen; hold the final order briefly
            else:
                return None
            return self._snapshot_locked(now)

    def final_snapshot(self) -> Optional[Dict[str, Any]]:
        """The order a finished `result_types` session ended in, else None.

        The dict state() builds, finished True. The manager keeps its own copy
        on the ticker until the next session starts, so none of state()'s
        timing applies: no freshness check, no hold window, no need for the
        connection to be up. The held state keeps the classification after the
        thread disconnects, until a new session's state replaces it.
        session_types plays no part.
        """
        now = self._now()
        with self._lock:
            info = self._state.get("SessionInfo") or {}
            if (not info or not self._done_locked()
                    or str(info.get("Type") or "").lower() not in self.result_types):
                return None
            return self._snapshot_locked(now)

    def _snapshot_locked(self, now: datetime) -> Optional[Dict[str, Any]]:
        """The snapshot dict for the held state, None if no one is timed. The
        caller holds the lock and has already decided the session is shown."""
        info = self._state.get("SessionInfo") or {}
        stype = str(info.get("Type") or "")
        entries = self._entries_locked(timed=stype.lower() != "race")
        if not entries:
            return None
        laps = self._state.get("LapCount") or {}
        track = self._state.get("TrackStatus") or {}
        meeting = info.get("Meeting") or {}
        flag = _TRACK_FLAG.get(str(track.get("Status") or ""))
        # A red flag STOPS the session, and F1 says so in SessionStatus.Status
        # as "Aborted" -- which is why that value already counts as live.
        # TrackStatus does not stay on 5 for the length of a suspension: at
        # Mexico City on 2026-11-01 the race was red-flagged, the board showed
        # RED three times, and then TrackStatus fell back to "2" (Yellow) with
        # the cars still stopped, so the rail and the badge downgraded to
        # YELLOW on a stopped race. The owner saw it before any check did.
        # The suspension is the authoritative fact and outranks the track's
        # moment-to-moment colour, the same way mapping code 7 to VSC stopped
        # the rail snapping back for the last seconds of a VSC.
        if self._status_locked() == "aborted":
            flag = "RED"
        return {
            "source": "f1",
            "session_key": info.get("Key") or info.get("Path"),
            "session_name": info.get("Name") or "",
            "session_type": stype,
            "meeting_name": meeting.get("Name") or "",
            "country": (meeting.get("Country") or {}).get("Name") or "",
            "circuit": (meeting.get("Circuit") or {}).get("ShortName") or "",
            "lap": _int(laps.get("CurrentLap")),
            "total_laps": _int(laps.get("TotalLaps")),
            "flag": flag,
            "flag_message": track.get("Message") if flag else None,
            "finished": self._done_locked(),
            # state() only gets here with a message in hand; final_snapshot()
            # does not check, so do not assume one.
            "data_age_s": (max(0, int((now - self._last_msg).total_seconds()))
                           if self._last_msg is not None else None),
            "entries": entries,
        }

    def _incidents_locked(self) -> Dict[int, str]:
        """Which cars race control has a case open against, and how far on.

        This is the broadcast's box beside a driver. There is no per-driver
        field for it anywhere in TimingData -- checked on the wire during the
        Mexico City race, where a driver line carries only BestLapTime,
        GapToLeader, InPit, IntervalToPositionAhead, LastLapTime, Line,
        NumberOfLaps, PitOut, Position, RacingNumber, Retired, Sectors,
        ShowPosition, Speeds, Status and Stopped. So the only source is
        RaceControlMessages, which says it in prose, and the broadcast is
        parsing the same text we are.

        Each case is followed to its end, as the broadcast does (1.16.0, the
        owner's choice after Abu Dhabi). A penalty stays until it is served,
        each penalty once, so a car given two keeps its mark until both are.
        "No further action", "reviewed no further investigation" and "will be
        investigated after the race" end a noted or investigated case, and a
        penalty for one car of a two-car case decides it, so the other car's
        mark goes. Nothing is timed out. Until 1.16.0 every mark was cut after
        ten minutes, on the belief that the stewards never send an all-clear,
        and "PENALTY SERVED" counted as a fresh penalty: at Abu Dhabi that
        dropped LAW's unserved penalty 17 minutes before the flag and put GAS's
        back for ten minutes after it was served.

        The whole log is replayed in F1's numbering on every call, so a
        snapshot taken mid-race gives the same marks as the deltas did.
        """
        rcm = (self._state.get("RaceControlMessages") or {}).get("Messages")
        if not rcm:
            return {}
        if isinstance(rcm, dict):
            # A case's end only counts after its start: take them in F1's
            # numbering, whatever order the deltas came in.
            msgs = [rcm[k] for k in sorted(rcm, key=lambda k: (_int(k) is None, _int(k) or 0))]
        else:
            msgs = list(rcm)
        # [case, car, kind] for each thing open, oldest first. case is the
        # incident's clock time, or None for a case that carries none.
        held: List[List[Any]] = []
        for m in msgs:
            if not isinstance(m, dict):
                continue
            text = str(m.get("Message") or "")
            step = _incident_kind(text)
            if not step:
                continue
            keys = _RC_CASE_RE.findall(text)
            case = keys[-1] if keys else None
            cars = [n for n in (_int(num) for num, _code in _RC_CAR_RE.findall(text))
                    if n is not None]
            if step == "served":
                for n in cars:
                    owed = [h for h in held if h[1] == n and h[2] == "penalty"]
                    if owed:
                        # This case's penalty, or failing that the car's oldest.
                        held.remove(([h for h in owed if h[0] == case] or owed)[0])
            elif step == "closed":
                held = [h for h in held
                        if not (h[0] == case and h[2] != "penalty"
                                and (h[1] in cars or (not cars and case is not None)))]
            else:
                for n in cars:
                    mine = next((h for h in held if h[0] == case and h[1] == n
                                 and h[2] != "penalty"), None)
                    if mine is None:
                        held.append([case, n, step])
                    elif _INCIDENT_RANK.index(step) < _INCIDENT_RANK.index(mine[2]):
                        mine[2] = step
                if step == "penalty" and case is not None:
                    # Decided against the cars it names; the others are clear.
                    held = [h for h in held
                            if not (h[0] == case and h[1] not in cars and h[2] != "penalty")]
        out: Dict[int, str] = {}
        for _case, n, kind in held:
            prev = out.get(n)
            if prev is None or _INCIDENT_RANK.index(kind) < _INCIDENT_RANK.index(prev):
                out[n] = kind
        return out

    def _entries_locked(self, timed: bool) -> List[Dict[str, Any]]:
        timing = self._state.get("TimingData") or {}
        lines = timing.get("Lines") or {}
        drivers = self._state.get("DriverList") or {}
        app = (self._state.get("TimingAppData") or {}).get("Lines") or {}
        incidents = self._incidents_locked()
        out = []
        for num, line in (lines.items() if isinstance(lines, dict) else ()):
            if not isinstance(line, dict):
                continue
            pos = _int(line.get("Position"))
            if pos is None:
                continue
            ident = drivers.get(num) if isinstance(drivers.get(num), dict) else {}
            stint = app.get(num) if isinstance(app, dict) and isinstance(app.get(num), dict) else {}
            if timed:
                gap, interval, best = _timed_figures(line)
            else:
                gap = _race_gap(line.get("GapToLeader"), pos)
                interval = _seconds(line.get("IntervalToPositionAhead"))
                best = _value(line.get("BestLapTime")) or ""
            team = ident.get("TeamName") or ""
            # The tyre is already arriving: TimingAppData is one of the ten
            # topics subscribed at connect, and GridPos was the only thing
            # read out of it until 2026-09-26. Nothing extra is fetched.
            worn = _current_stint(stint)
            compound = str(worn.get("Compound") or "").strip().upper()
            out.append({
                "position": pos,
                "driver_number": _int(num),
                "code": ident.get("Tla") or str(num),
                "last_name": ident.get("LastName") or "",
                "first_name": ident.get("FirstName") or "",
                # normalize_constructor_id() already maps these ("Red Bull
                # Racing", "Haas F1 Team", "Audi" -> sauber). OpenF1 copies its
                # team names from this feed, and all eleven 2026 names were
                # checked against team_colors on 2026-09-11.
                "constructor_id": team,
                "team_name": team,
                "gap_to_leader": gap,
                "interval": interval,
                "lap": _int(line.get("NumberOfLaps")),
                "grid": _int(stint.get("GridPos")) or 0,
                "best_lap": best,
                # The feed says so outright, where OpenF1 made us infer it
                # from a lap deficit.
                "tyre": compound if compound in _COMPOUNDS else "",
                # Laps on this set, the figure that says who has just stopped.
                # StartLaps is what was already on them when the stint began,
                # so a scrubbed set does not read as new.
                "tyre_age": _int(worn.get("TotalLaps")),
                "tyre_new": str(worn.get("New") or "").strip().lower() == "true",
                "retired": bool(line.get("Retired")),
                "stopped": bool(line.get("Stopped")),
                "in_pit": bool(line.get("InPit")),
                # "penalty" | "investigating" | "noted" | "", from race
                # control: the broadcast's box, red for a penalty to serve.
                "incident": incidents.get(_int(num), ""),
            })
        out.sort(key=lambda e: e["position"])
        return out

    # ── the thread ──────────────────────────────────────────────────────
    def _run(self) -> None:
        backoff = 5
        while not self._stop.is_set():
            try:
                info = self._wanted_session()
                if info is None:
                    self._stop.wait(_IDLE_CHECK_S)
                    continue
                self.log.info("F1 live timing: connecting for %s, %s",
                              info.get("Name"), (info.get("Meeting") or {}).get("Name"))
                self._session_loop()
                backoff = 5
                # Never straight back in. A connection that ends at once --
                # a 204, or the bug described in _begin_connection() -- must
                # not become a reconnect loop against F1's servers.
                self._stop.wait(_RECONNECT_S)
            except Exception as exc:  # noqa: BLE001 - any failure means "not live"
                self._log_error("F1 live timing unavailable: %s", exc)
                self._stop.wait(backoff)
                backoff = min(backoff * 2, 120)

    def _wanted_session(self) -> Optional[Dict[str, Any]]:
        """SessionInfo for a streaming session we display or keep the result
        of, else None. final_snapshot() can only hand over what a connection
        delivered, so a practice is joined even when only races get cards."""
        status = self._static("StreamingStatus.json") or {}
        if status.get("Status") != "Available":
            return None
        info = self._static("SessionInfo.json")
        wanted = self.session_types | self.result_types
        if not info or str(info.get("Type") or "").lower() not in wanted:
            return None
        if info.get("Path") and info.get("Path") == self._done_path:
            return None     # still streaming, but we already saw it finish
        return info

    def _static(self, name: str) -> Optional[Dict[str, Any]]:
        r = self.http.get(STATIC + name, headers=_HEADERS, timeout=_HTTP_TIMEOUT_S)
        r.raise_for_status()
        return json.loads(r.content.decode("utf-8-sig"))

    def _send(self, url: str, obj: Dict[str, Any]) -> None:
        headers = dict(_HEADERS)
        headers["Content-Type"] = "text/plain;charset=UTF-8"
        r = self.http.post(url, headers=headers, timeout=_HTTP_TIMEOUT_S,
                           data=(json.dumps(obj) + RS).encode("utf-8"))
        r.raise_for_status()

    def _begin_connection(self) -> None:
        """Mark the held state as not yet this connection's.

        2026-09-11, FP2: FP1's finished state was still held when FP2's stream
        came up 15 minutes before the session. The first poll of a new
        connection returns before any data, _finished_for_good() read FP1's
        two-hour-old finish, and the thread disconnected and reconnected every
        0.6 s -- about five requests a second -- until the service restarted.
        The state itself is kept, so a reconnect mid-race does not blank the
        board; it just cannot end a connection until the new one reports.
        """
        with self._lock:
            self._have_initial = False

    def _session_loop(self) -> None:
        self._begin_connection()
        r = self.http.post(HUB + "/negotiate?negotiateVersion=1", headers=_HEADERS,
                           data=b"", timeout=_HTTP_TIMEOUT_S)
        r.raise_for_status()
        url = HUB + "?id=" + quote(r.json()["connectionToken"], safe="")
        self._send(url, {"protocol": "json", "version": 1})
        subscribed = False
        while not self._stop.is_set():
            r = self.http.get(url, headers=_HEADERS, timeout=_POLL_TIMEOUT_S)
            if r.status_code == 204:
                return                              # the server closed it
            r.raise_for_status()
            # Not r.text: with no charset in the reply, requests decodes as
            # Latin-1 and every accented surname on the grid comes out mangled.
            for raw in r.content.decode("utf-8", "replace").split(RS):
                if not raw.strip():
                    continue
                msg = json.loads(raw)
                kind = msg.get("type")
                if kind is None:                    # the handshake reply
                    if msg.get("error"):
                        raise RuntimeError("handshake refused: %s" % msg["error"])
                    if not subscribed:
                        self._send(url, {"type": 1, "invocationId": "0",
                                         "target": "Subscribe", "arguments": [TOPICS]})
                        subscribed = True
                        self.log.info("F1 live timing: subscribed")
                    continue
                if kind == 7:
                    raise RuntimeError("server closed: %s" % (msg.get("error") or "no reason"))
                if kind == 3 and msg.get("error"):
                    raise RuntimeError("subscribe refused: %s" % msg["error"])
                if kind in (1, 3):
                    self.feed_message(msg)
            if self._finished_for_good():
                with self._lock:
                    self._done_path = (self._state.get("SessionInfo") or {}).get("Path")
                self.log.info("F1 live timing: session over, disconnecting")
                return
            self._stop.wait(_POLL_GAP_S)

    def _finished_for_good(self) -> bool:
        """The flag fell long enough ago that the board will not change again."""
        with self._lock:
            if not self._have_initial:
                return False    # nothing from this connection yet
            if self._finished_at is None or not self._done_locked():
                return False
            return (self._now() - self._finished_at).total_seconds() > self.freshness_s + 60

    def _log_error(self, fmt: str, *args) -> None:
        """At most once a minute. A flapping endpoint would otherwise bury the
        journal, which is how the BDF font fallback stayed hidden for a day."""
        now = time.time()
        if now - self._last_error_log > 60:
            self._last_error_log = now
            self.log.warning(fmt, *args)

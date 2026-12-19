# WS Hub
# Copyright (C) 2026 Jeff Millar, WA1HCO
#
# SPDX-License-Identifier: GPL-3.0-or-later
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.
"""Is the grid a station sends believable for its call?

WSJT-X lets anyone type any grid, and a wrong one (a US call in ``FR32``, in
the Arctic Ocean) ends up in the log when the station is worked. This module
only *marks* such a grid. It never blocks a contact, never changes what is
logged, and never touches transmit.

Two marks, from most to least certain:

* **bad (red)**: the grid is outside every place a call of that DXCC entity
  could be. The entity comes from the callsign prefix through ``cty.dat``
  (``rules/cty.py``), the same resolver the Country column uses. ``W1XYZ/KH6``
  and ``VE/W1XYZ`` use the place they are operating from; ``/P``, ``/M``,
  ``/R`` and ``/QRP`` do not move the call; ``/MM`` and ``/AM`` are not
  checked at all. The regions are deliberately generous, and a square only
  has to *touch* a region (plus a margin) to pass, so grids on a border or the
  coast do not false-alarm.
* **warn (yellow)**: the grid differs from what is already known for that
  call, in this order: the operator's own log, ``CALL3.TXT`` (the list WSJT-X
  keeps), then what that call itself sent earlier this session (WSJT-X, WS
  Skim, PSK Reporter). A rover (``/R``) changes squares on purpose, so for a
  rover the same difference is only information (``info``).

A call with nothing on file gets a faint ``unverified`` mark that is only a
hover. A grid that matches what is known gets no mark. A grid that is itself
impossible for the call is never used as "known" (that is how a log that was
already contaminated would otherwise flag the *correct* grid).
"""

from __future__ import annotations

import re
import threading
import time
from collections.abc import Callable

from wims.engine.callsign import plain_call
from wims.engine.geo import display_km, distance_km

BAD = "bad"
WARN = "warn"
INFO = "info"
UNVERIFIED = "unverified"

# Degrees of slack added around every region before a square is called
# impossible. Squares are 2 x 1 degrees, so this is a couple of squares.
TOL_ENTITY = 2.0
TOL_CONTINENT = 3.0

# Same hearing seen twice inside this many seconds counts once (two seats
# decoding one transmission, or the same PSK Reporter report on every poll).
SAME_HEARING_S = 10.0
SESSION_KEEP_S = 12 * 3600.0
_SWEEP_EVERY_S = 600.0
_MAX_STAMPS = 12

_GRID = re.compile(r"^([A-R]{2})([0-9]{2})([A-X]{2})?$")

Box = tuple[float, float, float, float]  # lat_min, lat_max, lon_min, lon_max (east)

# Every part of the United States and its territories. A US call may be held
# by someone living in Hawaii or Puerto Rico, so one union serves all of them.
# Antarctic bases sign KC4, which the country file lists as Antarctica.
_US_BOXES: tuple[Box, ...] = (
    (24.3, 49.6, -125.0, -66.8),     # lower 48
    (51.0, 71.6, -180.0, -129.0),    # Alaska
    (51.0, 53.5, 172.0, 180.0),      # western Aleutians
    (16.0, 29.0, -180.0, -153.0),    # Hawaii, Midway, Johnston, Kure
    (19.0, 19.6, 166.0, 167.2),      # Wake
    (12.9, 20.7, 144.5, 146.2),      # Guam, Northern Marianas
    (17.5, 18.8, -68.5, -64.3),      # Puerto Rico, US Virgin Islands, Mona
    (18.0, 18.8, -75.4, -74.6),      # Navassa
    (19.5, 20.5, -75.5, -74.4),      # Guantanamo Bay
    (-0.5, 7.0, -163.0, -159.5),     # Palmyra, Kingman, Jarvis
    (-1.0, 1.0, -177.5, -175.5),     # Baker, Howland
    (-15.0, -10.5, -172.5, -168.0),  # American Samoa, Swains
)

_US_NAMES = frozenset({
    "united states", "alaska", "hawaii", "guam", "mariana islands",
    "northern mariana islands", "baker & howland islands", "johnston island",
    "midway island", "palmyra & jarvis islands", "american samoa",
    "swains island", "wake island", "navassa island", "us virgin islands",
    "puerto rico", "desecheo island", "guantanamo bay", "kingman reef",
})

# Canada reaches Alert at 82.5 N and Cape Columbia at 83.1 N.
_CANADA_BOXES: tuple[Box, ...] = ((41.4, 83.8, -141.2, -52.0),)

_ANTARCTICA_BOXES: tuple[Box, ...] = ((-90.0, -55.0, -180.0, 180.0),)

# By the continent letter in cty.dat. Generous on purpose: sub-Antarctic and
# remote islands the country file files under a continent are inside it.
_CONTINENT_BOXES: dict[str, tuple[Box, ...]] = {
    "NA": ((3.0, 84.0, -170.0, -10.0), (50.0, 56.0, 165.0, 180.0)),
    "SA": ((-75.0, 16.0, -115.0, -24.0),),
    "EU": ((27.0, 83.0, -32.0, 70.0),),
    "AF": ((-56.0, 40.0, -30.0, 80.0),),
    "AS": ((-12.0, 82.0, 25.0, 180.0), (60.0, 72.0, -180.0, -165.0)),
    "OC": ((-57.0, 32.0, 90.0, 180.0), (-57.0, 32.0, -180.0, -100.0)),
    "AN": _ANTARCTICA_BOXES,
}

_CONTINENT_WORDS = {
    "NA": "North America", "SA": "South America", "EU": "Europe",
    "AF": "Africa", "AS": "Asia", "OC": "Oceania", "AN": "Antarctica",
}


def clean_grid(value) -> str | None:
    """Upper-case 4- or 6-character Maidenhead grid, or None."""
    text = str(value or "").strip().upper()
    found = _GRID.match(text)
    if not found or text == "RR73":     # RR73 is a sign-off, not a place
        return None
    if found.group(3) is None:
        return text[:4]
    return text[:6]


def grid4(value) -> str | None:
    cleaned = clean_grid(value)
    return cleaned[:4] if cleaned else None


def grid_rect(grid: str) -> Box:
    """The square itself: (lat_min, lat_max, lon_min, lon_max)."""
    lon0 = (ord(grid[0]) - 65) * 20.0 - 180.0 + int(grid[2]) * 2.0
    lat0 = (ord(grid[1]) - 65) * 10.0 - 90.0 + int(grid[3])
    width, height = 2.0, 1.0
    if len(grid) >= 6:
        lon0 += (ord(grid[4]) - 65) * (2.0 / 24.0)
        lat0 += (ord(grid[5]) - 65) * (1.0 / 24.0)
        width, height = 2.0 / 24.0, 1.0 / 24.0
    return lat0, lat0 + height, lon0, lon0 + width


def _touches(rect: Box, boxes: tuple[Box, ...], tol: float) -> bool:
    lat0, lat1, lon0, lon1 = rect
    for b_lat0, b_lat1, b_lon0, b_lon1 in boxes:
        if (lat1 >= b_lat0 - tol and lat0 <= b_lat1 + tol
                and lon1 >= b_lon0 - tol and lon0 <= b_lon1 + tol):
            return True
    return False


# Tighter continental land boxes used only to label *where* an already-impossible
# grid sits in the hover tooltip. Keeps mid-ocean squares (e.g. GM89PW in the
# mid-Atlantic) from being mislabeled as a continent because _CONTINENT_BOXES
# stretches wide to cover distant islands like Greenland.
_LAND_BOXES: dict[str, tuple[Box, ...]] = {
    "NA": (
        (45.0, 72.0, -168.0, -52.0),   # Alaska, Canada, northern US, Newfoundland
        (24.0, 45.0, -126.0, -66.0),   # Lower 48 US, northern Mexico
        (7.0, 24.0, -118.0, -59.0),    # Mexico, Central America, Caribbean
        (59.5, 84.0, -74.0, -11.0),    # Greenland
    ),
    "SA": ((-56.0, 13.0, -82.0, -34.0),),
    "EU": (
        (35.0, 72.0, -10.5, 60.0),     # Continental Europe, UK, Ireland, Scandinavia
        (63.0, 67.0, -25.0, -13.0),    # Iceland
        (36.5, 40.0, -31.5, -24.5),    # Azores
    ),
    "AF": ((-35.5, 37.5, -18.0, 52.0),),
    "AS": (
        (-11.0, 78.0, 26.0, 146.0),    # Asia mainland, Japan, SE Asia
        (50.0, 72.0, 146.0, 180.0),    # Far East Siberia, Kamchatka
    ),
    "OC": (
        (-47.5, -10.0, 112.0, 179.0),  # Australia, New Zealand, Melanesia
        (18.5, 23.0, -161.0, -154.5),  # Hawaii
    ),
}


def _where(rect: Box) -> str:
    """Plain words for where a square is, for the hover."""
    lat = (rect[0] + rect[1]) / 2.0
    lon = (rect[2] + rect[3]) / 2.0
    if lat >= 66.5:
        return "Arctic"
    if lat <= -60.0:
        return "Antarctic"
    for code in ("NA", "SA", "EU", "AF", "AS", "OC"):
        for b_lat0, b_lat1, b_lon0, b_lon1 in _LAND_BOXES[code]:
            if b_lat0 <= lat <= b_lat1 and b_lon0 <= lon <= b_lon1:
                return _CONTINENT_WORDS[code]
    return "open ocean"


def _is_us(name: str) -> bool:
    return (name or "").strip().lower() in _US_NAMES


def _boxes_for(hit) -> tuple[tuple[Box, ...], float]:
    """The places a call of this entity can be, and the margin to allow."""
    name = (getattr(hit, "name", "") or "").strip()
    if _is_us(name):
        return _US_BOXES, TOL_ENTITY
    low = name.lower()
    if low == "canada":
        return _CANADA_BOXES, TOL_ENTITY
    if low == "antarctica":
        return _ANTARCTICA_BOXES, TOL_ENTITY
    boxes = _CONTINENT_BOXES.get(getattr(hit, "continent", "") or "")
    if boxes is None:
        return (), 0.0
    return boxes, TOL_CONTINENT


def region_problem(hit, grid: str) -> dict | None:
    """None when ``grid`` can belong to ``hit``'s entity (or nothing is known).

    Otherwise ``{"where": ..., "likely_typo": bool}``. A square in the polar
    caps or in open ocean is "likely typo"; a square on the wrong continent
    is only "unusual" (a ham on holiday).
    """
    rect_grid = clean_grid(grid)
    if hit is None or rect_grid is None:
        return None
    boxes, tol = _boxes_for(hit)
    if not boxes:
        return None
    rect = grid_rect(rect_grid)
    if _touches(rect, boxes, tol):
        return None
    where = _where(rect)
    return {"where": where, "likely_typo": where in ("Arctic", "Antarctic", "open ocean")}


def is_mobile_at_sea_or_air(call: str | None) -> bool:
    """``W1AW/MM`` and ``W1AW/AM`` have no fixed place, so no grid can be wrong.

    Only a trailing piece counts: a leading ``MM/`` is Scotland.
    """
    pieces = [p for p in (plain_call(call) or "").upper().split("/") if p]
    return any(p in ("MM", "AM") for p in pieces[1:])


def operating_entity(index, call: str | None):
    """The country-file record for the place the call is operating from.

    None when there is no country file, the call is not in it, or the call is
    maritime or aeronautical mobile (``/MM``, ``/AM``) and so has no place.
    """
    if index is None:
        return None
    text = (plain_call(call) or "").strip().upper()
    if not text or is_mobile_at_sea_or_air(text):
        return None
    try:
        return index.lookup(text, dxcc=True)
    except Exception:
        return None


def _is_rover_call(call: str | None) -> bool:
    pieces = [p for p in (plain_call(call) or "").upper().split("/") if p]
    return "R" in pieces[1:]


def _short_name(name: str) -> str:
    return "US" if (name or "").strip().lower() == "united states" else name


class SessionGrids:
    """Grids each call has itself sent since WS Hub started. Memory only."""

    def __init__(self) -> None:
        self._calls: dict[str, dict[str, list[float]]] = {}
        self._lock = threading.Lock()
        self._swept = 0.0

    def note(self, call: str | None, grid, when: float | None = None) -> None:
        key = (plain_call(call) or "").strip().upper()
        square = grid4(grid)
        if not key or not square:
            return
        stamp = time.time() if when is None else float(when)
        with self._lock:
            grids = self._calls.setdefault(key, {})
            stamps = grids.setdefault(square, [])
            if any(abs(stamp - old) < SAME_HEARING_S for old in stamps):
                return
            stamps.append(stamp)
            if len(stamps) > _MAX_STAMPS:
                del stamps[0]
            newest = max(stamp, self._swept)
            if newest - self._swept > _SWEEP_EVERY_S:
                self._sweep_locked(newest)

    def _sweep_locked(self, now: float) -> None:
        self._swept = now
        cut = now - SESSION_KEEP_S
        for call in list(self._calls):
            grids = self._calls[call]
            for square in list(grids):
                if max(grids[square]) < cut:
                    del grids[square]
            if not grids:
                del self._calls[call]

    def counts(self, call: str | None, now: float | None = None) -> dict[str, int]:
        key = (plain_call(call) or "").strip().upper()
        cut = (time.time() if now is None else float(now)) - SESSION_KEEP_S
        with self._lock:
            grids = self._calls.get(key) or {}
            return {sq: len(st) for sq, st in grids.items() if st and max(st) >= cut}


def _km(a: str, b: str) -> int | None:
    return display_km(distance_km(a, b))


def _join(items: list[str]) -> str:
    if len(items) <= 1:
        return "".join(items)
    return ", ".join(items[:-1]) + " and " + items[-1]


class GridCheck:
    """The one question the roster and Spotted rows ask: is this grid believable?

    ``cty``        callable giving the ``CtyIndex`` or None
    ``call3``      callable giving a ``Call3Index`` or None
    ``log_grids``  callable ``call -> {grid4: count}`` from the operator's log
    """

    def __init__(self, *, cty: Callable | None = None,
                 call3: Callable | None = None,
                 log_grids: Callable | None = None) -> None:
        self._cty = cty
        self._call3 = call3
        self._log_grids = log_grids
        self.session = SessionGrids()

    def note(self, call: str | None, grid, when: float | None = None) -> None:
        """Record a grid this call sent. Safe to call for every decode."""
        self.session.note(call, grid, when)

    def note_decode(self, msg, when: float | None = None) -> None:
        """Record the grid in a standard decode (CQ or ``CALL CALL GRID``).

        Same rules the heard-grid memory uses: a decode marked off-air or
        low-confidence, free text, and a sign-off carry no grid.
        """
        from wims.engine.callsign import is_compound_call, same_home
        from wims.udp.messages import standard_station_grid
        if getattr(msg, "off_air", False) or getattr(msg, "low_confidence", False):
            return
        pair = standard_station_grid(getattr(msg, "message", None))
        if pair is None:
            return
        parsed, grid = pair
        named = plain_call(getattr(msg, "dx_call", None)) or ""
        call = parsed
        if (named and named != parsed and same_home(named, parsed)
                and is_compound_call(named)):
            call = named
        self.note(call, grid, when)

    def _index(self):
        try:
            return self._cty() if self._cty else None
        except Exception:
            return None

    def _known(self, getter, call, hit) -> dict[str, int]:
        """A source's grids for ``call``, minus any that are impossible."""
        if getter is None:
            return {}
        try:
            found = getter(call) or {}
        except Exception:
            return {}
        return {
            sq: n for sq, n in found.items()
            if grid4(sq) and region_problem(hit, sq) is None
        }

    def check(self, call: str | None, grid, *, rover: bool = False,
              now: float | None = None) -> dict | None:
        """``None`` (nothing to say) or ``{"level": ..., "tip": ...}``."""
        sent = clean_grid(grid)
        text = (plain_call(call) or "").strip().upper()
        if not sent or not text:
            return None
        if is_mobile_at_sea_or_air(text):
            return None
        # No country file, or a call it does not list: nothing to say about
        # where the call can be, but history can still disagree below.
        hit = operating_entity(self._index(), text)
        problem = region_problem(hit, sent)
        if problem is not None:
            who = _short_name(getattr(hit, "name", "") or "")
            if problem["likely_typo"]:
                tip = f"{who} call sending {sent} \u2014 {problem['where']}, likely typo"
            else:
                tip = (f"{who} call sending {sent} \u2014 {problem['where']}, "
                       f"far from where this call is normally heard")
            return {"level": BAD, "tip": tip}
        rover = bool(rover) or _is_rover_call(text)
        sent4 = sent[:4]

        # What is already known, most trusted first.
        log_known = self._known(self._log_grids, text, hit)
        call3_listed = None
        call3_known: dict[str, int] = {}
        if self._call3 is not None:
            try:
                index = self._call3()
                call3_listed = index.get(text) if index is not None else None
            except Exception:
                call3_listed = None
        if call3_listed and region_problem(hit, call3_listed) is None:
            call3_known = {call3_listed[:4]: 1}
        if sent4 in log_known or sent4 in call3_known:
            return None

        sess = self.session.counts(text, now)
        for source, known, how in (
            ("log", log_known, None),
            ("call3", call3_known, call3_listed),
        ):
            if not known:
                continue
            best = sorted(known.items(), key=lambda kv: (-kv[1], kv[0]))
            names = [sq for sq, _n in best[:3]]
            km = _km(names[0], sent)
            far = f", {km} km" if km is not None else ""
            if source == "log":
                tip = f"Logged {_join(names)} before, now sending {sent}{far}"
            else:
                tip = f"CALL3.TXT lists {how} for this call, now sending {sent}{far}"
            return self._mark(tip, rover)

        # Nothing in the log or CALL3.TXT: compare with the call's own history.
        others = {sq: n for sq, n in sess.items()
                  if sq != sent4 and region_problem(hit, sq) is None}
        mine = sess.get(sent4, 0)
        if others:
            top_sq, top_n = sorted(others.items(), key=lambda kv: (-kv[1], kv[0]))[0]
            if top_n >= mine:
                km = _km(top_sq, sent)
                far = f", {km} km" if km is not None else ""
                tip = f"Sent {top_sq} earlier this session, now sending {sent}{far}"
                return self._mark(tip, rover)
            return None
        if mine >= 2 or rover:
            return None
        return {
            "level": UNVERIFIED,
            "tip": "Nothing on file for this call yet (log, CALL3.TXT or earlier "
                   "hearings), so its grid can't be checked",
        }

    @staticmethod
    def _mark(tip: str, rover: bool) -> dict:
        if rover:
            return {"level": INFO,
                    "tip": "Rover: changing squares is normal. " + tip}
        return {"level": WARN, "tip": tip}

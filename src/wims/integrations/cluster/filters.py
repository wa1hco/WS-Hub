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


"""Saved display filters for PSK Reporter and DX cluster rows on Spotted.

These only choose which receive-only rows are listed. Nothing is sent to a
cluster node, and nothing here transmits.
"""

from __future__ import annotations

import re

from wims.engine.dxcc import country_fields
from wims.engine.geo import distance_km, distance_km_to_latlon
from wims.integrations.cluster.modes import canonical_mode, infer_mode
from wims.integrations.cluster.psk import grid4

NEARBY_KM = 1000

FILTER_DEFAULTS = {
    "psk_direction": "both",
    "psk_window_min": 15,
    "psk_mode": "all",
    "psk_min_snr": None,
    "psk_grid": "",
    "dx_spotters": "continent",
    "dx_mode": "all",
    "dx_window_min": 15,
    "dx_path": "all",
    "dx_max": 50,
}

FILTER_CHOICES = {
    "psk_direction": ("both", "heard", "sent"),
    "psk_window_min": (5, 15, 30, 60),
    "psk_mode": ("all", "FT8", "FT4", "CW", "MSK144", "JS8"),
    "psk_min_snr": (None, -24, -20, -15, -10, -5, 0),
    "dx_spotters": ("nearby", "continent", "any"),
    "dx_mode": ("all", "CW", "Digital", "Phone"),
    "dx_window_min": (5, 10, 15, 30),
    "dx_path": ("all", "hide_dimmed", "open"),
    "dx_max": (25, 50, 100, 0),   # 0 = all
}

_SQUARE = re.compile(r"^[A-R]{2}[0-9]{2}$")
_INVALID = object()


def _parse(key: str, value):
    if key == "psk_grid":
        if value is None:
            return ""
        if not isinstance(value, str):
            return _INVALID
        text = value.strip().upper()
        if not text:
            return ""
        return text if _SQUARE.match(text) and grid4(text) == text else _INVALID
    choices = FILTER_CHOICES[key]
    if isinstance(value, bool):
        return _INVALID
    if key == "psk_min_snr" and (value is None or value == "" or value == "any"):
        return None
    for choice in choices:
        if choice is None:
            continue
        if isinstance(choice, int):
            try:
                if isinstance(value, float) and not value.is_integer():
                    return _INVALID
                if isinstance(value, (int, float, str)) and int(value) == choice:
                    return choice
            except (TypeError, ValueError, OverflowError):
                return _INVALID
        elif isinstance(value, str) and value.strip().lower() == choice.lower():
            return choice
    return _INVALID


def clean_filters(raw: dict | None) -> dict:
    """Saved filters, with defaults for files written before these existed."""
    raw = raw if isinstance(raw, dict) else {}
    out = {}
    for key, default in FILTER_DEFAULTS.items():
        if key not in raw:
            out[key] = default
            continue
        value = _parse(key, raw[key])
        out[key] = default if value is _INVALID else value
    return out


def filter_error(body: dict) -> dict | None:
    """An error for a posted filter value the operator must correct."""
    for key in FILTER_DEFAULTS:
        if key in body and _parse(key, body[key]) is _INVALID:
            if key == "psk_grid":
                return {
                    "ok": False, "error": "invalid_grid",
                    "message": "PSK Reporter grid must be a 4-character square such as FN41. Leave it blank to use the station grid from Setup.",
                }
            return {
                "ok": False, "error": "invalid_filter",
                "message": "That filter choice is not available. Choose one of the listed options.",
            }
    return None


def filter_psk(reports, filters: dict, *, grid: str, now: float) -> list:
    """Cached PSK Reporter reports that pass the operator's filters."""
    square = grid4(grid)
    if not square:
        return []
    window = int(filters.get("psk_window_min", 15)) * 60
    direction = filters.get("psk_direction", "both")
    mode = str(filters.get("psk_mode", "all") or "all").upper()
    minimum = filters.get("psk_min_snr")
    out = []
    for report in reports or []:
        if now - report.ts > window or report.ts - now > 60:
            continue
        sent = bool(report.sender_in_home or (report.sender_grid and report.sender_grid[:4] == square))
        heard = bool(report.receiver_in_home or (report.receiver_grid and report.receiver_grid[:4] == square))
        if direction == "heard":
            # Both ends in the square is not a far station (see far_station).
            if not heard or sent:
                continue
        elif direction == "sent":
            if not sent or heard:
                continue
        elif not (sent or heard):
            continue
        if mode != "ALL":
            actual = (report.mode or "").strip().upper()
            if mode == "JS8":
                # PSK Reporter also names JS8 submodes, such as JS8CALL.
                if not actual.startswith("JS8"):
                    continue
            elif actual != mode:
                continue
        if minimum is not None and (report.snr is None or report.snr < minimum):
            continue
        out.append(report)
    return out


def cluster_mode_group(mode: str, freq_hz: int = 0, band: str = "") -> str:
    """CW, Digital, or Phone for a cluster row."""
    token = canonical_mode(mode)
    if token in ("", "other", "OTHER") and freq_hz:
        token = canonical_mode(infer_mode(freq_hz, "", band))
    if token == "CW":
        return "CW"
    if token in {"SSB", "USB", "LSB", "PHONE", "FM", "NFM", "AM"}:
        return "Phone"
    if token in ("", "other", "OTHER"):
        return ""
    return "Digital"


def spotter_call(spotter: str) -> str:
    return (spotter or "").upper().split("-", 1)[0].strip()


class SpotterRegion:
    """Where cluster spotters are, relative to the station."""

    def __init__(self, *, home: str | None, station_call: str = "",
                 spotter_grid=None, entity_latlon=None):
        self.home = (home or "").strip().upper()
        self.station_call = spotter_call(station_call)
        self.continent = country_fields(self.station_call)["continent"] if self.station_call else ""
        self.spotter_grid = spotter_grid
        self.entity_latlon = entity_latlon
        self._cache: dict[str, tuple[float | None, str]] = {}

    def _locate(self, spotter: str) -> tuple[float | None, str]:
        call = spotter_call(spotter)
        if call in self._cache:
            return self._cache[call]
        continent = country_fields(call)["continent"] if call else ""
        dist = None
        if call and call == self.station_call:
            dist = 0.0
        if dist is None and self.spotter_grid is not None and call:
            found = self.spotter_grid(call)
            if found and not isinstance(found, str):
                found = getattr(found, "grid", "") or ""
            if found:
                dist = distance_km(self.home, str(found).strip().upper())
        if dist is None and self.entity_latlon is not None and call:
            try:
                center = self.entity_latlon(call)
                if center is not None:
                    dist = distance_km_to_latlon(self.home, center[0], center[1])
            except Exception:
                dist = None
        self._cache[call] = (dist, continent)
        return dist, continent

    def matches(self, spotter: str, region: str) -> bool:
        if region == "any":
            return True
        dist, continent = self._locate(spotter)
        if region == "nearby":
            return dist is not None and dist <= NEARBY_KM
        if region == "continent":
            if dist is not None and dist <= NEARBY_KM:
                return True
            if self.continent:
                return bool(continent) and continent == self.continent
            # No station call to place us: keep spots whose spotter is unknown
            # rather than emptying the list.
            return True
        return True

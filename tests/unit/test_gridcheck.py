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

"""Grid plausibility: a grid that cannot be right for the call (red), or that
disagrees with the log, CALL3.TXT or earlier hearings (yellow).

Marks only. Nothing here blocks a contact, edits the log, or touches transmit.
"""

import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from wims.engine.geo import distance_km, display_km  # noqa: E402
from wims.engine.gridcheck import (  # noqa: E402
    BAD, INFO, UNVERIFIED, WARN, GridCheck, SessionGrids, clean_grid,
    grid_rect, is_mobile_at_sea_or_air, operating_entity, region_problem,
)
from wims.engine.roster import RosterBuilder  # noqa: E402
from wims.integrations.cluster.parse import parse_spot  # noqa: E402
from wims.integrations.cluster.view import OnAir, SpotBook, build_list  # noqa: E402
from wims.integrations.n1mm.qso import LoggedQso  # noqa: E402
from wims.rules.call3 import Call3Index, find_call3  # noqa: E402
from wims.rules.cty import CtyIndex, find_cty_dat  # noqa: E402
from wims.server.state import roster_to_dict  # noqa: E402
from wims.state.logstore import LogStore  # noqa: E402
from wims.udp import encode as E  # noqa: E402
from wims.udp import messages as M  # noqa: E402

# A small country file: the shapes this check cares about, in cty.dat layout.
CTY = """\
United States:           05:  08:  NA:   37.60:    91.87:     5.0:  K:
    =KH6EE/7,AA,AB,AC,AD,AE,AF,AG,AI,AJ,AK,N,W;
Alaska:                  01:  01:  NA:   61.40:   148.87:     8.0:  KL:
    AL,NL,WL;
Hawaii:                  31:  61:  OC:   21.12:   157.48:    10.0:  KH6:
    AH6,KH6,NH6,WH6;
Canada:                  05:  09:  NA:   44.35:    78.75:     5.0:  VE:
    CF,CG,CH,CI,CJ,CK,VA,VB,VC,VD,VG,VO,VY,XJ,XK,XL,XM,XN,XO;
Greenland:               40:  05:  NA:   74.00:    42.78:     3.0:  OX:
    OY1,XP;
Fed. Rep. of Germany:    14:  28:  EU:   51.00:   -10.00:    -1.0:  DL:
    DA,DB,DC,DD,DE,DF,DG,DH,DI,DJ,DK,DM,DN,DO,DP,DQ,DR;
England:                 14:  27:  EU:   52.00:     1.00:     0.0:  G:
    2E,M;
Australia:               30:  59:  OC:  -23.70:  -132.40:   -10.0:  VK:
    AX;
Japan:                   25:  45:  AS:   36.00:  -138.00:    -9.0:  JA:
    7J,7K,7L,7M,7N,8J,8K,8L,8M,8N,JE,JF,JG,JH,JI,JJ,JK,JL,JM,JN,JO,JP,JQ,JR,JS;
Antarctica:              13:  74:  SA:  -90.00:     0.00:     0.0:  CE9:
    KC4,RI1AN;
Uruguay:                 13:  14:  SA:  -33.00:    56.00:     3.0:  CX:
    CV,CW;
"""

NOW = 1_700_000_000.0


def g(lat, lon):
    """The 4-character grid that holds a place, so tests name real places."""
    lon += 180.0
    lat += 90.0
    return (chr(65 + int(lon // 20)) + chr(65 + int(lat // 10))
            + str(int((lon % 20) // 2)) + str(int(lat % 10)))


def _cty():
    return CtyIndex.parse(CTY)


def _check(log=None, call3=None, cty=True):
    index = _cty() if cty else None
    return GridCheck(
        cty=lambda: index,
        call3=(lambda: Call3Index(call3)) if call3 is not None else None,
        log_grids=(lambda call: log.get(call, {})) if log is not None else None,
    )


# -- prefix resolution and portable forms ------------------------------------- #

def test_entity_comes_from_the_prefix_and_the_place_operated_from():
    idx = _cty()
    names = {
        "W1AW": "United States",
        "K1ABC": "United States",
        "AA1M": "United States",
        "N1XYZ": "United States",
        "W1AW/P": "United States",
        "W1AW/M": "United States",
        "W1AW/R": "United States",
        "W1AW/QRP": "United States",
        "W1AW/7": "United States",
        "KL7AA": "Alaska",
        "W1AW/KH6": "Hawaii",
        "KH6/W1AW": "Hawaii",
        "VE/W1XYZ": "Canada",
        "W1XYZ/VE3": "Canada",
        "VE3ABC/W1": "United States",
        "DL1ABC": "Fed. Rep. of Germany",
        "OX3XR": "Greenland",
        "KC4AAA": "Antarctica",
    }
    for call, name in names.items():
        hit = operating_entity(idx, call)
        assert hit is not None and hit.name == name, call
    assert operating_entity(idx, "ZZ9ZZZ") is None
    assert operating_entity(None, "W1AW") is None
    assert operating_entity(idx, "<W1AW>").name == "United States"


def test_maritime_and_aeronautical_mobile_are_not_checked():
    idx = _cty()
    assert is_mobile_at_sea_or_air("W1AW/MM")
    assert is_mobile_at_sea_or_air("W1AW/AM")
    assert not is_mobile_at_sea_or_air("W1AW/M")
    assert not is_mobile_at_sea_or_air("MM0ABC")        # Scotland, not mobile
    assert operating_entity(idx, "W1AW/MM") is None
    gc = _check()
    assert gc.check("W1AW/MM", "FR32") is None
    assert gc.check("W1AW/AM", "JN58") is None
    # A bare "/P" does not hide a wrong grid.
    assert gc.check("W1AW/P", "FR32")["level"] == BAD


# -- red: impossible for the entity ------------------------------------------- #

def test_us_call_in_the_arctic_is_red_with_a_plain_reason():
    got = _check().check("W1AW", "FR32")
    assert got == {"level": BAD, "tip": "US call sending FR32 \u2014 Arctic, likely typo"}
    assert _check().check("K1ABC", "fr32")["level"] == BAD     # case does not matter
    assert _check().check("W1AW", "FR32AA")["level"] == BAD     # 6 characters too


def test_us_calls_in_us_places_are_fine():
    gc = _check()
    for grid in ("FN42", "FN42EV", "CN87", "DM79", "EL29", "EM10", "FM18",
                 g(25.0, -81.0), g(48.0, -123.0), g(44.5, -69.0)):
        got = gc.check("W1AW", grid)
        assert got is None or got["level"] == UNVERIFIED, grid
    # Alaska (Barrow, Attu), Hawaii, Puerto Rico, Guam, American Samoa, Wake
    places = ((71.3, -156.8), (52.9, 172.9), (21.3, -157.9), (18.2, -66.5),
              (13.4, 144.7), (-14.3, -170.7), (19.3, 166.6), (51.9, -176.6))
    for lat, lon in places:
        for call in ("KL7AA", "W1AW", "KH6XYZ"):
            got = gc.check(call, g(lat, lon))
            assert got is None or got["level"] == UNVERIFIED, (call, lat, lon)


def test_border_and_near_shore_grids_do_not_false_alarm():
    gc = _check()
    # Detroit/Windsor, Seattle/Vancouver, Maine/New Brunswick, the Bahamas, Tijuana
    for grid in ("EN82", "CN88", "CN99", "FN65", "FN64", "FL15", "DM12", "EN91"):
        got = gc.check("K8ABC", grid)
        assert got is None or got["level"] == UNVERIFIED, grid
    # Mexico is outside the US but a stone's throw from it.
    got = gc.check("K8ABC", "DL92")
    assert got is None or got["level"] == UNVERIFIED


def test_other_continents_and_open_ocean_are_red_for_a_us_call():
    gc = _check()
    europe = gc.check("W1AW", "JN58")
    assert europe["level"] == BAD and "Europe" in europe["tip"]
    assert gc.check("W1AW", "IM00")["level"] == BAD         # Atlantic / Africa side
    ocean = gc.check("W1AW", "JJ00")                         # Gulf of Guinea
    assert ocean["level"] == BAD
    south = gc.check("W1AW", "RE40")
    assert south["level"] == BAD
    assert gc.check("W1AW", "AA00")["level"] == BAD         # junk default square
    assert gc.check("W1AW", g(-34.0, 151.0))["level"] == BAD  # Sydney


def test_mid_atlantic_grid_is_labeled_open_ocean_not_north_america():
    gc = _check()
    # WS8JLP sending GM89PW (~39.9 N, 42.7 W, mid-North Atlantic): red, and
    # must say open ocean (likely typo), never North America.
    got = gc.check("WS8JLP", "GM89PW")
    assert got is not None
    assert got["level"] == BAD
    assert "open ocean" in got["tip"]
    assert "likely typo" in got["tip"]
    assert "North America" not in got["tip"]
    # Lowercase 6-char and 4-char forms behave the same.
    got_low = gc.check("WS8JLP", "gm89pw")
    assert got_low == got
    got4 = gc.check("WS8JLP", "GM89")
    assert got4 is not None and got4["level"] == BAD and "open ocean" in got4["tip"]


def test_canada_and_greenland_far_north_are_not_flagged():
    gc = _check()
    # Alert, Nunavut (82.5 N), Eureka, Resolute, Iqaluit
    north = ((82.5, -62.3), (80.0, -85.9), (74.7, -94.8), (63.7, -68.5),
             (83.1, -70.0), (68.4, -133.7))
    for lat, lon in north:
        got = gc.check("VE3ABC", g(lat, lon))
        assert got is None or got["level"] == UNVERIFIED, (lat, lon)
    assert g(82.5, -62.3) == "FR82"
    # Thule, Nuuk, Station Nord, Tasiilaq, Cape Farewell
    for lat, lon in ((76.5, -68.8), (64.2, -51.7), (81.6, -16.7), (65.6, -37.6),
                     (59.8, -43.9)):
        got = gc.check("OX3XR", g(lat, lon))
        assert got is None or got["level"] == UNVERIFIED, (lat, lon)
    # But a Canadian call in Europe, or a US call that far north, is wrong.
    assert gc.check("VE3ABC", "JN58")["level"] == BAD
    assert gc.check("VE3ABC", "AA00")["level"] == BAD
    assert gc.check("W1AW", "FR82")["level"] == BAD


def test_portable_forms_use_the_place_operated_from():
    gc = _check()
    got = gc.check("W1AW/KH6", "BL11")
    assert got is None or got["level"] == UNVERIFIED
    # Operating from Hawaii: the continental US is still a place a US-held call
    # can be, but Europe is not.
    hawaii = gc.check("W1AW/KH6", "JN58")
    assert hawaii["level"] == BAD and hawaii["tip"].startswith("Hawaii call")
    can = gc.check("VE/W1XYZ", "FN03")              # Toronto: Canada, fine
    assert can is None or can["level"] == UNVERIFIED
    assert gc.check("VE/W1XYZ", "JN58")["level"] == BAD
    for suffix in ("/P", "/M", "/R", "/QRP"):
        got = gc.check("DL1ABC" + suffix, "JO62")
        assert got is None or got["level"] in (UNVERIFIED, INFO), suffix
        assert gc.check("DL1ABC" + suffix, "FN42")["level"] == BAD, suffix


def test_other_countries_use_generous_continent_regions():
    gc = _check()
    for call, grid in (("DL1ABC", "JO62"), ("DL1ABC", "IO91"), ("G4ABC", "IO81"),
                       ("JA1ABC", "PM95"), ("VK2ABC", "QF56"), ("VK2ABC", "RF73"),
                       ("CX4BAN", "GF15"), ("DL1ABC", "KO02")):
        got = gc.check(call, grid)
        assert got is None or got["level"] == UNVERIFIED, (call, grid)
    assert gc.check("DL1ABC", "FR32")["level"] == BAD
    assert gc.check("JA1ABC", "FN42")["level"] == BAD
    assert gc.check("VK2ABC", "JO62")["level"] == BAD


def test_unknown_calls_and_no_country_file_are_never_red():
    assert _check(cty=False).check("W1AW", "FR32") is None or \
        _check(cty=False).check("W1AW", "FR32")["level"] == UNVERIFIED
    assert _check().check("ZZ9ZZZ", "FR32")["level"] == UNVERIFIED
    assert _check().check("W1AW", "RR73") is None          # a sign-off, not a grid
    assert _check().check("W1AW", "") is None
    assert _check().check("", "FN42") is None


def test_region_helpers():
    assert clean_grid("fn42ev") == "FN42EV"
    assert clean_grid("FN42E") is None
    assert clean_grid("FN4") is None
    lat0, lat1, lon0, lon1 = grid_rect("FN42")
    assert (lat0, lat1, lon0, lon1) == (42.0, 43.0, -72.0, -70.0)
    hit = operating_entity(_cty(), "W1AW")
    assert region_problem(hit, "FN42") is None
    assert region_problem(hit, "FR32")["likely_typo"] is True
    assert region_problem(hit, "JN58")["likely_typo"] is False
    assert region_problem(None, "FR32") is None


# -- yellow: disagrees with what is known -------------------------------------- #

def test_log_history_mismatch_is_yellow_with_whole_km():
    gc = _check(log={"W1AW": {"FN42": 3}})
    got = gc.check("W1AW", "FN31")
    km = display_km(distance_km("FN42", "FN31"))
    assert got == {"level": WARN,
                   "tip": f"Logged FN42 before, now sending FN31, {km} km"}
    assert isinstance(km, int) and 100 < km < 250
    assert gc.check("W1AW", "FN42") is None                # matches the log
    assert gc.check("W1AW", "FN42EV") is None              # 6 characters, same square
    assert gc.check("K1XYZ", "FN31")["level"] == UNVERIFIED  # nothing on file for it


def test_log_with_several_grids_names_the_most_logged():
    gc = _check(log={"W1AW": {"FN42": 1, "FN43": 5}})
    got = gc.check("W1AW", "FN31")
    assert got["tip"].startswith("Logged FN43 and FN42 before, now sending FN31")
    assert gc.check("W1AW", "FN42") is None and gc.check("W1AW", "FN43") is None


def test_call3_mismatch_is_yellow_and_log_wins_when_both_match():
    gc = _check(call3={"W1AW": "FN31PR"})
    got = gc.check("W1AW", "FN42")
    assert got["level"] == WARN
    assert got["tip"].startswith("CALL3.TXT lists FN31PR for this call, now sending FN42, ")
    assert gc.check("W1AW", "FN31") is None
    # The log says FN42 and CALL3.TXT says FN31: either one is fine.
    both = _check(log={"W1AW": {"FN42": 2}}, call3={"W1AW": "FN31PR"})
    assert both.check("W1AW", "FN42") is None
    assert both.check("W1AW", "FN31") is None
    # A grid in neither is checked against the log first.
    assert both.check("W1AW", "FN20")["tip"].startswith("Logged FN42 before")


def test_an_impossible_logged_or_listed_grid_is_not_used_as_known():
    """A log that was already contaminated must not flag the correct grid."""
    gc = _check(log={"W1AW": {"FR32": 1}}, call3={"W1AW": "AA00AA"})
    assert gc.check("W1AW", "FN42")["level"] == UNVERIFIED
    assert gc.check("W1AW", "FR32")["level"] == BAD


def test_earlier_hearings_this_session_flag_a_changed_grid():
    gc = _check()
    for i in range(3):
        gc.note("W1AW", "FN42", NOW + i * 30)
    gc.note("W1AW", "FN31", NOW + 120)
    got = gc.check("W1AW", "FN31", now=NOW + 121)
    km = display_km(distance_km("FN42", "FN31"))
    assert got == {"level": WARN,
                   "tip": f"Sent FN42 earlier this session, now sending FN31, {km} km"}
    assert gc.check("W1AW", "FN42", now=NOW + 121) is None      # the usual grid


def test_the_correct_grid_is_not_flagged_after_a_one_off_typo():
    gc = _check()
    gc.note("W1AW", "FN31", NOW)                 # the typo, once
    for i in range(1, 4):
        gc.note("W1AW", "FN42", NOW + i * 30)    # then the right one, repeatedly
    assert gc.check("W1AW", "FN42", now=NOW + 200) is None


def test_session_counts_one_hearing_once_and_expires():
    s = SessionGrids()
    s.note("W1AW", "FN42", NOW)
    s.note("W1AW", "FN42", NOW + 3)              # two seats, one transmission
    assert s.counts("W1AW", NOW + 5) == {"FN42": 1}
    s.note("W1AW", "FN42EV", NOW + 40)
    assert s.counts("W1AW", NOW + 41) == {"FN42": 2}
    s.note("W1AW", "RR73", NOW + 50)             # not a grid
    s.note("", "FN42", NOW)
    assert s.counts("W1AW", NOW + 13 * 3600) == {}
    assert s.counts("NOBODY", NOW) == {}


def test_nothing_on_file_is_only_a_faint_unverified_mark():
    gc = _check()
    got = gc.check("W1AW", "FN42")
    assert got["level"] == UNVERIFIED
    assert "can't be checked" in got["tip"]
    gc.note("W1AW", "FN42", NOW)
    gc.note("W1AW", "FN42", NOW + 60)
    assert gc.check("W1AW", "FN42", now=NOW + 61) is None   # heard twice, consistent


def test_a_rover_changing_squares_is_only_information():
    gc = _check(log={"W1AW/R": {"FN42": 2}})
    got = gc.check("W1AW/R", "FN31")
    assert got["level"] == INFO
    assert got["tip"].startswith("Rover: changing squares is normal. Logged FN42 before")
    # The same difference for a roster row flagged is_rover (call without /R)
    again = _check(log={"W1AW": {"FN42": 2}}).check("W1AW", "FN31", rover=True)
    assert again["level"] == INFO
    # A rover with nothing on file gets no mark at all, and no red unless impossible.
    assert _check().check("K1ROV/R", "FN31") is None
    assert _check().check("K1ROV/R", "FR32")["level"] == BAD


def test_a_decode_message_feeds_the_session_memory():
    gc = _check()
    dec = M.parse(E.build_decode(
        "6M", time_ms=0, snr=-8, delta_time=0.2, delta_frequency=1200,
        message="CQ W1AW FN42"))
    gc.note_decode(dec, NOW)
    other = M.parse(E.build_decode(
        "6M", time_ms=0, snr=-8, delta_time=0.2, delta_frequency=1200,
        message="K1XYZ W1AW RR73"))
    gc.note_decode(other, NOW + 30)                       # a sign-off carries no grid
    assert gc.session.counts("W1AW", NOW + 31) == {"FN42": 1}


# -- data sources -------------------------------------------------------------- #

def test_call3_parse_and_find_from_wsjtx_folders():
    text = "// Version: 2024-08-14_14:10Z\nW1AW,FN31PR,,,\nK1ABC,fn42,,,\nBAD,ZZ99,,,\nDL1ABC,JO62QM\n"
    idx = Call3Index.parse(text)
    assert idx.get("w1aw") == "FN31PR"
    assert idx.get("K1ABC") == "FN42"
    assert idx.get("BAD") is None and idx.get("NOPE") is None
    assert len(idx) == 3
    tmp = Path(tempfile.mkdtemp())
    assert find_call3(roots=[tmp]) is None
    (tmp / "CALL3.TXT").write_text(text, encoding="latin-1")
    assert find_call3(roots=[tmp]) == tmp / "CALL3.TXT"
    assert find_call3(roots=[tmp / "CALL3.TXT"]) == tmp / "CALL3.TXT"
    assert Call3Index.load(tmp / "CALL3.TXT").get("DL1ABC") == "JO62QM"
    # The existing country-file search is unchanged.
    assert find_cty_dat(roots=[tmp]) is None


def test_log_history_counts_logged_grids_but_not_remembered_ones():
    log = LogStore(":memory:")

    def qso(n, call, grid, source="logged"):
        log.upsert(LoggedQso(
            id=str(n), call=call, band="6m", grid=grid, mode="FT8", points=1,
            is_mult=False, contest=None, timestamp=None, operator=None,
            rover_location=None, source="seed", grid_source=source))

    qso(1, "W1AW", "FN42ev")
    qso(2, "W1AW", "FN42")
    qso(3, "W1AW", "FN31")
    qso(4, "W1AW", "FN20", source="remembered")
    qso(5, "K1ABC", None)
    qso(6, "W1AW", "FR32")
    hist = log.grid_history()
    assert hist["W1AW"] == {"FN42": 2, "FN31": 1, "FR32": 1}
    assert "K1ABC" not in hist
    assert log.grid_history() is hist                    # cached until the log changes
    qso(7, "K1ABC", "FN42")
    assert log.grid_history()["K1ABC"] == {"FN42": 1}


# -- where the marks show ------------------------------------------------------ #

def _decode(mid, msg):
    return M.parse(E.build_decode(
        mid, time_ms=0, snr=-8, delta_time=0.2, delta_frequency=1200, message=msg))


def test_call_roster_rows_carry_the_mark_and_stay_in_the_list():
    gc = _check(log={"K1ABC": {"FN42": 2}})
    rb = RosterBuilder(log=None)
    now = 1_000.0
    for i, text in enumerate(("CQ W1AW FR32", "CQ K1ABC FN31", "CQ K1QQQ FN42")):
        dec = _decode("6M", text)
        rb.canonicalize(dec, "6m", now + i)
        gc.note_decode(dec, now + i)
        rb.observe_decode(dec, "6m", now + i)
    scored, _ = rb.ranked(now=now + 5)
    snap = roster_to_dict(scored, 0, now + 5, condition="open",
                          strategy="vhf-default", grid_check=gc.check)
    rows = {r["call"]: r for r in snap["candidates"]}
    assert set(rows) == {"W1AW", "K1ABC", "K1QQQ"}          # nobody is hidden
    assert rows["W1AW"]["grid_check"]["level"] == BAD
    assert rows["W1AW"]["grid"] == "FR32"                    # data is not altered
    assert rows["K1ABC"]["grid_check"]["level"] == WARN
    assert rows["K1QQQ"]["grid_check"]["level"] == UNVERIFIED
    assert rows["W1AW"]["is_needed"] is True
    # Without a checker the field is simply empty.
    plain = roster_to_dict(scored, 0, now + 5, condition="open", strategy="vhf-default")
    assert all(r["grid_check"] is None for r in plain["candidates"])
    # A checker that blows up never takes the roster down.
    def boom(*_a, **_k):
        raise RuntimeError("no")
    safe = roster_to_dict(scored, 0, now + 5, condition="open",
                          strategy="vhf-default", grid_check=boom)
    assert len(safe["candidates"]) == 3


def test_spotted_rows_carry_the_mark_and_stay_in_the_list():
    gc = _check(log={"K1ABC": {"FN42": 2}})
    log = LogStore(":memory:")
    book = SpotBook()
    book.add(parse_spot("DX de K1TTT: 50313.0 W1AW FR32 FT8 1734Z"), NOW)
    book.add(parse_spot("DX de K1TTT: 50313.0 K1ABC FN31 FT8 1734Z"), NOW)
    book.add(parse_spot("DX de K1TTT: 50313.0 K2XYZ FN20 FT8 1734Z"), NOW)
    rows, _ = build_list(
        book.rows(), now=NOW, ttl_s=900, our_grid="FN42EV", allowed=None,
        operations=[OnAir("6m", "FT8")],
        classify=lambda c, b, g, m: log.classify(c, b, g, m),
        grid_check=gc.check,
    )
    by = {r["call"]: r for r in rows}
    assert by["W1AW"]["grid_check"]["level"] == BAD
    assert by["W1AW"]["grid"] == "FR32"
    assert by["K1ABC"]["grid_check"]["level"] == WARN
    assert by["K2XYZ"]["grid_check"]["level"] == UNVERIFIED


def test_live_server_finds_the_files_and_marks_the_roster():
    """End to end through the site server: decode in, marked roster row out."""
    import os
    import time

    from wims.server.app import LiveFleet

    tmp = Path(tempfile.mkdtemp())
    data = tmp / "WSJT-X"
    data.mkdir()
    (data / "cty.dat").write_text(CTY, encoding="latin-1")
    (data / "CALL3.TXT").write_text("W1AW,FN31PR,,,\n", encoding="latin-1")
    prev = os.environ.get("XDG_DATA_HOME")
    os.environ["XDG_DATA_HOME"] = str(tmp)
    try:
        live = LiveFleet()
        now = time.time()
        live.observe_wsjtx(
            M.parse(E.build_status("6M", 50_313_000, mode="FT8", decoding=True,
                                   de_call="K1TTT", de_grid="FN42EV")),
            now=now, src_ip="10.0.0.8")
        for i, text in enumerate(("CQ W1AW FR32", "CQ K1QQQ FN42")):
            live.observe_wsjtx(
                M.parse(E.build_decode("6M", time_ms=0, snr=-8, delta_time=0.1,
                                       delta_frequency=800 + i * 100, mode="FT8",
                                       message=text)),
                now=now + 1 + i, src_ip="10.0.0.8")
        rows = {r["call"]: r for r in live.snapshot(now + 5)["roster"]["candidates"]}
        assert rows["W1AW"]["grid_check"]["level"] == BAD
        assert rows["W1AW"]["grid_check"]["tip"].startswith("US call sending FR32")
        assert rows["K1QQQ"]["grid_check"]["level"] == UNVERIFIED
        # CALL3.TXT was found in the WSJT-X folder by itself.
        assert live._gridcheck.check("W1AW", "FN42")["tip"].startswith(
            "CALL3.TXT lists FN31PR")
        assert live._gridcheck.session.counts("K1QQQ", now + 5) == {"FN42": 1}
    finally:
        if prev is None:
            os.environ.pop("XDG_DATA_HOME", None)
        else:
            os.environ["XDG_DATA_HOME"] = prev


def test_console_draws_the_marks_with_the_reason_as_hover():
    js = (ROOT / "src/wims/server/static/wims.js").read_text(encoding="utf-8")
    body = js.split("function rosGrid", 1)[1].split("function rosMessage", 1)[0]
    assert "c.grid_check" in body and "gc.tip" in body
    marks = js.split("const GRID_MARK", 1)[1].split("function rosGrid", 1)[0]
    for level in ("bad", "warn", "info", "unverified"):
        assert level in marks
    css = (ROOT / "src/wims/server/static/wims.css").read_text(encoding="utf-8")
    for cls in ("grid-bad", "grid-warn", "grid-info", "grid-unverified"):
        assert cls in css
    # Marks only: the check lives outside the transmit, inhibit and Enable TX code.
    src = (ROOT / "src/wims/engine/gridcheck.py").read_text(encoding="utf-8").lower()
    for word in ("inhibit", "enable_tx", "enable tx", "sendto", "socket"):
        assert word not in src.replace("never touches transmit", ""), word


if __name__ == "__main__":
    import traceback

    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    failed = 0
    for t in tests:
        try:
            t()
            print(f"PASS {t.__name__}")
        except Exception:
            failed += 1
            print(f"FAIL {t.__name__}")
            traceback.print_exc()
    print(f"\n{len(tests) - failed}/{len(tests)} passed")
    sys.exit(1 if failed else 0)

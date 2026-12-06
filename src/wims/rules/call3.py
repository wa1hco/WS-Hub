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
"""Read-only ``CALL3.TXT``: the call and grid list that WSJT-X ships.

One line per station: ``CALL,GRID,,,``. Lines that start with ``//`` are
comments. WS Hub does not ship the file, does not download it, and does not
write it. It reads the copy WSJT-X keeps (or the one in a WSJT-X data folder),
found the same way ``cty.dat`` is found. The grids are a hint, not a record:
the list is old in places, so a disagreement with it is only a yellow flag.
"""

from __future__ import annotations

import re
from pathlib import Path

from wims.rules.cty import first_readable, wsjtx_file_candidates

_GRID = re.compile(r"^[A-R]{2}[0-9]{2}(?:[A-X]{2})?$")


def find_call3(roots: list[str | Path] | None = None) -> Path | None:
    """The first readable ``CALL3.TXT``.

    ``roots`` limits the search (tests). With no argument, every WSJT-X data
    folder and normal install place is tried.
    """
    if roots is not None:
        for raw in roots:
            path = Path(raw)
            if path.is_file() and path.name.lower() == "call3.txt":
                return path
            if path.is_dir():
                for name in ("CALL3.TXT", "call3.txt"):
                    cand = path / name
                    if cand.is_file():
                        return cand
        return None
    found = first_readable(wsjtx_file_candidates("CALL3.TXT"))
    if found is not None:
        return found
    return first_readable(wsjtx_file_candidates("call3.txt"))


class Call3Index:
    """Call to grid. ``get`` returns the listed grid, upper case, or None."""

    def __init__(self, grids: dict[str, str] | None = None) -> None:
        self.grids: dict[str, str] = grids or {}

    @classmethod
    def parse(cls, text: str) -> "Call3Index":
        grids: dict[str, str] = {}
        for line in text.splitlines():
            line = line.strip()
            if not line or line.startswith("//"):
                continue
            parts = line.split(",", 2)
            if len(parts) < 2:
                continue
            call = parts[0].strip().upper()
            grid = parts[1].strip().upper()
            if call and _GRID.match(grid) and call not in grids:
                grids[call] = grid
        return cls(grids)

    @classmethod
    def load(cls, path: str | Path) -> "Call3Index":
        text = Path(path).read_text(encoding="latin-1", errors="replace")
        return cls.parse(text)

    def get(self, call: str | None) -> str | None:
        return self.grids.get((call or "").strip().upper())

    def __len__(self) -> int:
        return len(self.grids)

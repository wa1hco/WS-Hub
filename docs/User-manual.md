# WS Hub — User Manual

WS Hub was called WIMS before version 1.0.18. The package, folders, and some file names still use `wims` (for example `src/wims` and `C:\WIMS`).

**Audience:** contest operators and seat wranglers (W2SZ multi-multi VHF and similar).  
**Install:** [INSTALL.md](../INSTALL.md).  
**Setup how-to (WSJT-X · N1MM · Keyline):** **[operator_setup.md](operator_setup.md)**.  
**Screenshots:** refresh with `tools/dev/capture-user-manual-shots.sh` (see [manual/README.md](manual/README.md)).  
**Related:** [tester_quickstart.md](tester_quickstart.md), [plan/wims_design.md](plan/wims_design.md), [plan/wims_networking.md](plan/wims_networking.md).

---

## What WS Hub is for

WS Hub is built for **multi-multi contesting**. The launch application is the **ARRL VHF/UHF contest**, but the same patterns apply wherever several WSJT-X instances and loggers share a LAN.

Contesting today is dominated by WSJT-X digital modes, while **SSB and CW** still matter. The usual practice is to switch between FT8 and SSB/CW rather than run both at once. That creates problems:

- Missed contacts in the mode not currently in use
- Time-consuming mode switches

At W2SZ we have learned that **FT8 can decode between SSB/CW transmissions** — call it **FT8 break-in**. The scenario: a second radio listens on the band’s FT8 frequency while the SSB/CW station calls CQ or works search-and-pounce.

### Preferred minimal FT8 break-in setup

- SSB/CW radio plus a second FT8 radio
- Receive split and routed to both radios
- Transmit paths through a selection relay
- KEY line from one radio controls the selection relay
- **WS Hub keeps the two radios from transmitting at the same time**

To minimize SSB/CW workload, the FT8 radio listens continuously and reports **needed** decodes to a **call roster**. The SSB/CW operator can start WSJT-X answering a station by **clicking a roster line**. The station has to be in that WSJT-X's own decodes; WS Hub cannot start a contact with a station WSJT-X has not heard.

What’s new: the SSB/CW operator can keep calling CQ or answering S&P while WSJT-X works and logs a station. Interrupting the FT8 transmitter (via inhibit) is like losing pieces of a received signal — decoding at the DX end often still succeeds.

That overlap is the **inhibit** path: a beta/patched WSJT-X releases PTT when another radio’s KEY asserts (**TxInhibit type 18**).

### What WS Hub does today

1. **Call roster** — needed stations; click to **Work** (answer)  
2. **Inhibit** — SSB/CW KEY → WSJT-X PTT release (N1MM agent **KEY** section + Keyline)  
3. **Logging** — WSJT-X Logged QSOs → N1MM via **N1MM agent Log**  
4. **Broadcast bridge** — N1MM Broadcast Data on localhost → site **N1MM** tab via **N1MM agent Broadcast**
5. **Spotted** — stations WS Skim heard here (green **SKIM**), stations PSK Reporter has with your grid square (blue **PSKR**), and DX cluster spots (gray **CLU**) that the Goal still needs, including other bands, filtered by mode. A click selects the station and points the WSJT-X already on that band at it (mode and RX offset). It never transmits and never changes band.  
6. **Headings** — Az DX from the grid, or an approximate heading from the station's country (marked `~`) when no grid is known. No grid square is ever guessed.  
7. **Rotators** — headings read from hamlib `rotctld` on the seat, shown on Operate.

**Planned, not built:** a Spotted click that retunes the radio over CAT and points the antenna. The contact still starts from the call roster once that WSJT-X decodes the station.

---

## Quick start

- **Install:** [INSTALL.md](../INSTALL.md). Then double-click **WS Hub** on the desktop.
- **Console:** `http://<server>:8787/`. The WS Hub window opens it as an app window with Chrome, Chromium, or Edge, or a dedicated resizable Firefox window; otherwise it uses the normal default browser.
- **Updates:** the button at the top of the WS Hub window, or the **Updates** list. An update is never installed in the middle of a contact; it waits until you click **Install update** or **Install this update**.
- **Check logs:** the **Check logs** button in the WS Hub window compares the logs on this PC and opens the report in the browser. The same-named button on the console's **Log** page compares the logs on the site server's PC. There is no separate Check logs desktop icon.

**Exact app settings:** [operator_setup.md](operator_setup.md).

The launcher has **Running on this PC** (live) and **This seat will run** (remembered intent):

| Intent | Starts |
|--------|--------|
| **N1MM** | **N1MM agent** — Broadcast + Log |
| **SSB/CW KEY** | same agent with **KEY** (pick KEY COM/tty in the launcher) |
| **WSJT-X** | WSJT monitor agent (`:8790`) |
| **Site server** | Fleet console (`:8787`) — one per LAN |

### Which PC runs the site server

The station has one site server. If one already answers, every PC uses it and does not start another.

**Set up once (station owner):** on each PC that may run the site server (for example the station tower and a spare laptop), open **Other tools…** → **Site server (station owner)**:

1. Leave **This PC may host the site server** checked. It starts checked on a single PC or on the PC already running the site server, and unchecked on other seats.
2. Click **Set site password…** and type the site password twice. Use the same password on every PC that may host. Only a scrambled copy is kept on the PC.

On other seats leave the box unchecked. Those PCs only show a line such as **Site server: jeff-Precision-Tower-3420 at 192.168.2.165:8787**. They have no Start, no Site server checkbox, and no takeover button. When no site server answers they say **No site server found. The last one was on … Ask the station owner to start it.**

**On a PC that may host:**

- **Start site server** appears when no site server answers. It asks **No site server answered. Start one on this PC?** first.
- **Restart site server** and unchecking **Site server** ask first, because they affect every PC at the station.
- **Make this PC the site server** appears when another PC has the site server. It asks for the site password, then confirms: the other PC's site server stops, and this PC takes over. Before it stops, the old site server turns **Enable TX** off where WS Hub started a contact, and clears work claims. Nothing is ever keyed. The new site server starts with no claims and opens its own DX cluster connection from its Setup. The roster and decodes fill in again within an FT8 cycle or two. Seat agents follow the new site server by themselves.
- If two site servers end up running (for example the two PCs could not see each other for a while), neither stops on its own. Both PCs and the site console show **Two site servers are running. The station owner should pick one.** Use **Make this PC the site server** (password) or **Follow the other**.
- A PC that announces a site server but cannot be reached (often its firewall) does not count. A PC that may host can still start one, and is told to stop the unreachable copy.

---

## Site console

One **site server** per contest LAN. Top nav:

**Operate · Overview · WSJT-X · N1MM · Setup**

### Operate (call roster)

![Site console — Operate](manual/images/site-operate.png)

*Operate — call roster. Click a line to Work (answer); Halt TX stops QSOs this console started. Call CQ in WSJT-X.*

- Needs: WSJT multicast + N1MM contest log (seed and/or live Contacts via agent).  
- Hover the **Call roster** heading (dotted underline) for the goal's rules in one line.
- **Work** = answer that station. **CQ / run** = WSJT-X UI only.
- **Halt TX** = stop Work started from **this** browser. Other operators’ QSOs and local WSJT-X CQ are left running. If this console started two bands, Halt stops both.
- **Message**, next to Calling, is the rest of that decode: a report such as R-12, a sign-off such as 73, a grid, or the leftover text of a QSY. Hover the cell for the whole line. A long line is shortened on the row.
- **Show** is Needed, Needed and CQ, Needed and CQ or 73, or All. Hover an item for what it keeps. The choice stays in this browser.
- When the badge names the place that is needed (grid, state, DXCC, and so on), the generic **mult** badge is left off, because that word already says why the row is there. In a contest, only **mult** shows.
- A tail-end often has no grid, as in `W1XX CX4BAN R-10`. WS Hub remembers the last grid it heard for that station and shows that square as the grid. Hover it (the dotted line) for the band and the time, such as `Grid from 20m at 14:10 UTC (GF15)`. A station that is not a rover stays in the grid it already gave. A rover is a call ending in `/R`, or a station heard in two different squares. The grid that rover sent earlier in this contact is also certain: this contact is the exchange with you, from your first message to them or their first message to you, including the call just before that. That square is shown as the grid. **grid assumed**, in italics, is only a rover square from an earlier hearing. Check that one before you log. A rover's grid is filled only when it was heard in the last 10 minutes; otherwise the cell stays blank and the hover says why. **Az DX** is the heading from your grid to that station. If no grid is known, it may show an approximate heading from the station's country in the country file, marked with a tilde, and the Grid cell stays blank. Work never sends that country location as a grid. Work sends the square to the WSJT-X you are working, so its DX Grid box and the logged contact can carry it. WS Hub does not change the WSJT-X log file. If that station sends a grid while the contact is still open, the roster and WSJT-X take the new square. The record says **grid remembered** only when a rover's square came from an earlier hearing. A fixed station, and a rover square from this contact, are logged as the grid with no extra comment.
- **Grid marks.** A station can type any grid into WSJT-X, and a wrong one lands in your log if you work it. The Grid cell on the call roster and the Spotted list is marked when a grid looks wrong. Hover it for the reason. A **red** grid cannot be right for that call, such as a US call sending `FR32` in the Arctic Ocean (`US call sending FR32 — Arctic, likely typo`). WS Hub gets the country from the call's prefix, and for `W1XYZ/KH6` or `VE/W1XYZ` it uses the place they are operating from. `/P`, `/M`, `/R` and `/QRP` do not change the country, and `/MM` and `/AM` are not checked. The areas are generous, so a grid near a border or the coast is not marked, and Canada's and Greenland's far north is fine. A **yellow** grid is one that differs from what WS Hub already knows for that call: your own log first, then WSJT-X's `CALL3.TXT` list, then what that station sent earlier since WS Hub started. The hover gives the known grid and the distance, such as `Logged FN42 before, now sending FN31, 180 km`. A rover (`/R`) changes squares on purpose, so it only gets a plain hover. A faint dashed underline means nothing is on file for that call yet. WS Hub finds `CALL3.TXT` and the country file in the WSJT-X folders by itself, and there is nothing to set up. The marks never hide a station, never stop you working one, and never change your log. A grid already in your log that is itself impossible is ignored, so it does not flag the correct grid.

**TX groups** (under the roster) stays off a simple station. A group is a set of WSJT-X instances that must not transmit at the same time. Hover the **TX groups** label for that sentence. WS Hub still refuses Work when another instance in the group already holds TX — this block only changes what you see.

What is on the page:

| Situation | What you see |
|-----------|----------------|
| Each instance is in its own group, nothing is blocked, no overlap, Work has not been refused | Nothing. No heading, no banner, no table. A station with two bands and a second radio looks like this when those radios do not share a group. |
| A group has more than one instance, and all of them are quiet | A closed **TX groups** line. Open it for the table (who is in the group, who is transmitting). |
| Two transmitters in one group right now | A red line **Overlap: 20M** (the group name, written the same way as other band labels). **TX groups** opens so the table is on screen. You can close it; the red line stays. |
| Work was refused, another instance in the group holds TX, or one of several instances in a group is transmitting | A red line **Work blocked: 20M is transmitting**. **TX groups** is there, closed, if you want the table. |
| An overlap happened earlier and has stopped | The line stays as **Overlap: 20M** (amber, not flashing) until the site server is restarted, so it is not only inside a closed list. Open **TX groups** for how long ago and which instances. |

A group with more than one instance is the multi-op case: the closed **TX groups** line is how you reach the table even when nothing is wrong.

**Spotted**, under the roster, is a DX cluster list. It is not the live roster. Each line is one station on one band: call, grid, band, mode, frequency, **QSY** or **on band**, why it is needed, score, age, and how many stations spotted it. **On band** means a WSJT-X you already have running is on that band and that mode. **QSY** means it is not, so you would move a radio if the spot is worth it. The line stays either way. Spots that are already worked, or that have a grid and are too far for that band, are left off. Under a grid-only Goal such as VUCC, a spot with no grid is also left off. Under a DXCC or checklist Goal that can need a station without a grid, that spot stays. **Az DX** then shows an approximate heading from the country in the country file, marked with a tilde (`~260°`); hover it for the explanation. The Grid cell stays blank — WS Hub does not invent a square from the country. Distance to that country is not used to drop the spot as out of range. They drop off after 15 minutes.

**SKIM spots.** When WS Skim is sending its decodes to the site server, every station it decodes shows on Spotted with a green **SKIM** tag. Heard-here spots sort first, because a decode here proves the path. They are never dimmed, and the band range check is skipped for them. A cluster spot of a station that WS Skim also decodes turns into a SKIM line and takes WS Skim's exact frequency. A gray **CLU** line is a cluster spot that has not been heard here; it can be dimmed when the band looks closed toward that station. Hover the tag to see which receiver heard it and how strong. WS Skim decodes also count as proof that a band is open for ranking the CLU lines. A skimmer is receive only. It never shows as a WSJT-X program on Overview or the call roster, and nothing in WS Hub can reply to it or set it up. Skim spots drop off after 15 minutes, the same as cluster spots, and they show even with the DX cluster turned off. The line under the Spotted heading says which skim receivers are heard, on which bands, and how many decodes came in over the last five minutes.

Under the heading, checkboxes for **SSB**, **CW**, **FT8**, **FT4**, and **Other** hide spots that are not that mode. All start on. **Other** is MSK144, Q65, FM, data, and anything else. The choice is kept with the cluster settings. The count on the status line follows the boxes. The **mult** badge on a Spotted line follows the same rule as the call roster: it is left off when the place word is shown, and in a contest only **mult** shows.

The line above the list is the connection, such as `Cluster: logged in as WA1HCO, 12 spots, 3 needed`. Hover it for the node, the login, and why some spots were left off. A failure names the next step. Spots stay off until Setup turns them on (`Cluster: off. Turn it on in Setup.`).

**PSKR spots.** With **Use PSK Reporter to rank spots** on, the same PSK Reporter reports WS Hub already fetches (at most once every five minutes) also list the far stations the Goal still needs, on every band you chose, with a blue **PSKR** tag. A station counts when a receiver in your grid square heard it, or when it heard a station in your square, in the last 15 minutes. Either way it is on the air now and the path to your square is open, so the band range check is skipped and the line is never dimmed. The need check is the same one the call roster uses. The grid is the one on the report, or a grid heard earlier; it is never guessed from the country. Hover the tag to see who heard whom and how strong. **dB** is only filled when a receiver here heard that station. A WS Skim decode of the same station wins and shows as SKIM. Use it to decide whether to change bands.

**PSKReporter filter** and **DX Cluster filter** are two closed sections under the Spotted mode and source boxes. Open either one to change its filters; every change is saved automatically, and **Reset** restores that section's defaults.

- **PSKReporter filter:** **Direction** is **Both (to/from grid)**, **Heard in grid**, or **Sent from grid**. **Last** is 5, 15 (default), 30, or 60 minutes. **Mode** is All, FT8, FT4, CW, MSK144, or JS8. **Min SNR** is Any or a minimum in dB. Leave **Grid** blank to use the station grid from Setup, or enter another 4-character square. Changing a filter uses the reports already downloaded. PSK Reporter is still asked at most every five minutes, so a new grid or a longer time is fully filled on its next poll. The time also sets how far back PSK Reporter and local decodes count when ranking DX cluster paths; the other PSKReporter filters affect only PSKR lines.
- **DX Cluster filter:** **Spotters** is **Same continent** (default), **Nearby (within 1000 km)**, or **Any**. **Mode** is All, CW, Digital, or Phone. **Last** is 5, 10, 15 (default), or 30 minutes. **Path** is All paths, **Hide dimmed**, or **Open path only**. **Max spots** keeps the 25, 50 (default), or 100 highest-ranked cluster lines, or All. These filters do not hide Skim or PSKR lines. Spotted still lists only stations your Goal needs.

**Needed by band** is the line above the mode boxes. It counts the needed stations on the list for each band, with **on** where a WSJT-X is already running. Hover a band for how many came from Skim, PSK Reporter, and the cluster.

Beside the mode boxes, **Skim**, **PSKR**, and **Cluster** hide SKIM, PSKR, or CLU lines. With Skim or PSKR unchecked, a station that is also on the cluster shows as its CLU line.

**columns** beside them offers the same columns as the call roster, plus the tag, Spotter, and QSY. A fact a spot does not have, such as Calling or Message on a cluster line, shows `-`. The choice is kept in this browser.

Click a Spotted line to select that station. SKIM, PSKR, and CLU lines work the same way. If a WSJT-X is already on that band, WS Hub points it at the station: when the spot's mode differs (say FT4 while WSJT-X is on FT8), WSJT-X switches mode and moves the dial to its own frequency for that mode on that band; then the RX offset is set to the station's audio frequency. WS Hub cannot change WSJT-X's band or move the dial anywhere else: WSJT-X's network messages have no way to do that. A spot on another band, or outside the current passband, shows a one-line note instead. Nothing is transmitted, the TX frequency and DX call are not changed, and Enable Tx stays off. WSJT-X must have **Accept UDP requests** on. Pick a TX frequency and work the station from a live decode on the roster.

### Overview · WSJT-X · Log · N1MM

| Page | URL | Content |
|------|-----|---------|
| **Overview** | `/overview` | System, bands, agents, rotators |
| **WSJT-X** | `/wsjt` | Digi instances + decode activity heatmaps |
| **Log** | `/log` | Which log counts, count-since, resync, Check logs (logs on the site server's PC) |
| **N1MM** | `/n1mm` | Several N1MM stations at once (hidden when there is only one) |

(`/status` still opens Overview.)

![Site console — Overview](manual/images/site-overview.png)

![Site console — WSJT-X](manual/images/site-wsjt.png)

![Site console — N1MM](manual/images/site-n1mm.png)

### Setup

![Site console — Setup](manual/images/site-setup.png)

*Setup — Goal and install diagnostics (networking, seat configs). The log is on **Log**.*

**Goal** is Contest, Award, Just operating, or Custom. Just operating uses **Checklist**. Tick what is worth working. Each line counts the first time, on each band, or on each mode. Continent, CQ zone, and ITU zone use the country list WSJT-X already keeps. When that list is not on this computer, those three lines stay off and the tip says so. County and callsign prefix stay off. A choice saved earlier as WSJT-X Colors is turned into the matching checklist lines the next time WS Hub starts, and that list is what Setup shows after that. The log under **Log to use** is the only log those lines read.

**DX cluster** is under the Goal. **Show spots** turns the list on. It is off until you check it. The usual node is K1TTT (`k1ttt.net`, port 7373). The list also has NC7J, W3LPL, and VE7CC, or you can type another host and port. WS Hub logs in with the Cluster login if you set one, otherwise the Station call, and then only listens. Use a login such as WA1HCO-1 when two stations share one cluster node. The Station call stays your station identity. It does not post spots. **QSY cost** is how many points a spot loses when no radio is already on that band and mode. The usual cost is 8. The spot stays on the list. **All bands** starts checked, so a spot on another band can show. Uncheck a band to hide it. **Station grid** is your Maidenhead square, such as FN41 or FN41VP. If it is blank, WS Hub fills it from a running WSJT-X. It is never read from a WSJT-X settings file. **Use PSK Reporter to rank spots** starts on. The site server asks PSK Reporter, at most once every five minutes, for recent reports with one end in that square, and also uses your own recent WSJT-X decodes. Spots that look workable from here sort first. The others stay on the list, dimmed. Hover a row to see why. A gray **CLU** tag marks a cluster spot. The Cluster box next to the mode filters hides those spots when you uncheck it. Save is immediate when you change a box. The choice is kept on this PC the same way the Goal is.

**Skim receivers** is under DX cluster. It says where to point WS Skim and which skim receivers the site server hears now. In WS Skim, open **Reporting**, check **WSJT-X UDP Enable**, and set **Port** to 2237. For **Host**, use **224.0.0.73**: that reaches the site server from any PC on your network. **127.0.0.1** works only when WS Skim runs on the same PC as the site server. Setup shows the site server's name and address, and that address also works as Host. **Skimmer ids** lists which WSJT-X UDP ids are skimmers. It starts as `SKIM-*, WS-Skim*`, which covers WS Skim. Add another name if you run a different skimmer that sends WSJT-X UDP. A `*` matches anything. Leave it blank to go back to the usual list.

The line on Operate tells you what the node is doing. **connecting to k1ttt.net...** means WS Hub is opening the connection or waiting for login. **logged in as WA1HCO, no spots yet** means your callsign was sent. **logged in as WA1HCO, 12 spots, 3 needed** means spot lines arrived. If the node closes the connection or cannot be reached, the line says so and that it will try again. If the node accepts the connection and stays silent, the line says the node sent nothing and to try another node. Hover that line for how long since the last spot.

---

## N1MM agent (logger / SSB-CW PC)

In the WS Hub window, check **N1MM** and **SSB/CW KEY**.

| Section | Job |
|---------|-----|
| **Log** | Fleet digi Logged QSOs (`224.0.0.73:2237`) → local N1MM (`:52001` / `:2333`). A blank grid is filled from the last grid WS Hub heard, and the comment says the grid was remembered. The WSJT-X log can still show it blank. |
| **Broadcast** | Hear N1MM **Broadcast Data** on `127.0.0.1:12060` → site `/api/n1mm/broadcast` |
| **KEY** | Keyline CTS → same-band type-18 holds |

**N1MM Configurer:** Broadcast Data **Radio + Contacts → `127.0.0.1:12060`**.  
**WSJT/JTDX UDP reader → OFF** (the agent Log section replaces it).  
The agent finds the site server on the LAN by itself. If it does not, put the site address in the WS Hub window under **Other tools…** (site URL). This is not N1MM networking port **12070**.

![Log agent](manual/images/log-agent.png)

*N1MM agent status window (Broadcast / Log / KEY).*

---

## WSJT monitor (digi PC)

Optional. Launcher **WSJT-X** intent → local UI `http://127.0.0.1:8790/` and rows under Overview **Agents**.

![Seat agent local](manual/images/seat-agent-local.png)

*WSJT monitor — config check for instances on this PC.*

---

## Inhibit / Keyline

- Pick **KEY device** in the launcher (COM / `/dev/tty…` / `sim:up`).  
- Hardware: [tools/hardware/keyline_interface/](../tools/hardware/keyline_interface/) · flash: [eeprom/README.md](../tools/hardware/keyline_interface/eeprom/README.md).  
- Digi needs patched WSJT-X (type **18** hold; port **22372** or ephemeral via InhibitStatus).  

![Key agent](manual/images/key-agent.png)

*KEY section — CTS and targets.*

Design: [plan/wims_key_agent.md](plan/wims_key_agent.md), [protocols/wsjtx_tx_inhibit.md](protocols/wsjtx_tx_inhibit.md).

---

## Networking (short)

Authoritative: [plan/wims_networking.md](plan/wims_networking.md).

| Plane | Address |
|-------|---------|
| WSJT fleet UDP | **`224.0.0.73:2237`** (all bands; unique `--rig-name` per instance) |
| N1MM Broadcast (fleet) | **`127.0.0.1:12060`** → N1MM agent → site |
| N1MM↔N1MM mesh | **12070** (not WS Hub) |
| Site HTTP | **:8787** |
| WSJT monitor | **:8790** on that PC |

---

## Dial frequency

The WSJT-X and N1MM dial is taken as the real radio frequency. A Flex at 28.074 MHz shows as **10m**. Only a radio that reports an IF (a transverter, such as 222 MHz on a 21 MHz IF or 432 MHz on a 28 MHz IF) needs marking: mark that rig name on **Setup**, or on the seat page on that PC.

---

## Safety

- **Zero TX overlap** per resource group; fail-safe to RX.  
- **No automated or unattended transmit** — a person starts every transmit. CQ and Enable TX stay in WSJT-X.  
- Restarting the launcher **replaces** N1MM agent / WSJT monitor but **leaves the site server alone**.  

---

## Keeping screenshots current

**Launcher → Other tools… → Screenshots…** (select pages, standard name or suffix), or:

```bash
tools/dev/capture-user-manual-shots.sh
tools/dev/capture-user-manual-shots.sh --suffix contest_run
```

See [manual/README.md](manual/README.md). Catalog: [manual/shots.json](manual/shots.json).  
Images: [manual/images/](manual/images/) — Markdown paths stay fixed when you refresh.

---

## Document history

| Date | Note |
|------|------|
| 2026-11-20 | PSK Reporter needed stations as blue PSKR spots; PSKR checkbox; needed-by-band line; Spotted columns menu |
| 2026-11-18 | WS Skim decodes as green SKIM spots; Skim checkbox; Setup Skim receivers |
| 2026-11-12 | WS Hub name; install moved to INSTALL.md; Call roster tooltip; headings, rotators, and planned spot retune listed |
| 2026-11-11 | Hide a redundant mult badge on the call roster too, when a place word is shown |
| 2026-11-10 | Spotted mode checkboxes, and hide a redundant mult badge |
| 2026-10-28 | DX cluster node list. Usual node is K1TTT. A silent node says so |
| 2026-10-27 | Operate Spotted list and Setup DX cluster (other bands, QSY cost, click does not transmit) |
| 2026-10-19 | Operate TX groups: hidden until a shared group or a conflict; one-line banner |
| 2026-08-30 | Initial Markdown manual + screenshot manifest |
| 2026-09-05 | N1MM agent Broadcast/Log/KEY; console Overview/WSJT/N1MM; link operator_setup |
| 2026-09-05 | Screenshots panel (map144-style); overview/wsjt/n1mm embeds |

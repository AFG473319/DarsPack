# DarsPack Agent Harness

`scripts/app_harness.py` drives the real DarsPack desktop app so an AI
agent can **inspect, control, and observe anything in it** — the widget
tree, the catalog state, clicks, typing, combo boxes, key presses, and
screenshots — without a display. It works the same on Windows and Linux:
Qt runs offscreen by default, the Windows-only titlebar effects are
platform-guarded, and fonts fall back to Noto Sans on Linux. The harness
tests run in CI on both platforms.

The harness always works on a **sandbox library** (a temporary folder
with sample school materials). It never touches the real library.

Related: [`docs/mcp.md`](mcp.md) covers the headless MCP server, which
reads and organizes the library without opening the window at all. Use
the MCP server for library work; use this harness when the question is
about the **desktop UI itself** — what a widget shows, whether a click
does what it should, what the app looks like.

---

## 1. Quick start

```bash
# One persistent app instance, driven as JSON lines over stdin/stdout:
python scripts/app_harness.py agent

# Or one action at a time (each starts its own app instance and exits):
python scripts/app_harness.py state
python scripts/app_harness.py tree --selector main.search_box
python scripts/app_harness.py click --selector main.btn_view_cards
python scripts/app_harness.py type --selector main.search_box --text "ریاضی"
python scripts/app_harness.py shot --selector main.table --out eval/screenshots/table.png
```

On a headed desktop (a real screen instead of offscreen), add `--headed`.

---

## 2. Selectors — pointing at one widget

| Form | Meaning | Example |
|---|---|---|
| `#objectName` | Qt objectName (recursive); falls back to a MainWindow attribute, so `#search_box` works even though its objectName is `SearchField` | `#SearchField`, `#search_box` |
| `main.attr` | Attribute of the main window | `main.search_box`, `main.subject_combo`, `main.table` |
| `text=<exact>` | First widget whose `text()` equals `<exact>` | `text=وارد کردن` |
| `ClassName` | First widget of that Qt class | `QLineEdit`, `QPushButton` |

Useful attribute names on the main window: `search_box`,
`subject_combo`, `kind_combo`, `year_combo`, `table`, `import_button`,
`share_button`, `duplicates_button`, `btn_view_table`, `btn_view_cards`,
`count_label`, `unclassified_button`, `nav_all`, `nav_unclassified`,
`nav_trash`.

---

## 3. The `agent` protocol (JSON lines over stdio)

Send one JSON object per line; get one JSON object back per line. The
app stays alive between commands, so a multi-step check is fast. A bad
line or an unknown command comes back as
`{"ok": false, "error": ...}` and the loop keeps going.

```json
{"cmd": "ping"}
→ {"ok": true, "cmd": "ping", "result": {"pong": true}}

{"cmd": "state"}
→ {"ok": true, "cmd": "state", "result": {
     "search_text": "", "subject_filter": "همه‌ی درس‌ها",
     "kind_filter": "همه‌ی انواع", "year_filter": "همه‌ی سال‌ها",
     "view_mode": "table", "rows": [...], "selected_ids": [],
     "status": {"status_text": "...", "total_rows": 8},
     "window_title": "..."}}

{"cmd": "search", "text": "ریاضی"}
→ {"ok": true, "cmd": "search", "result": [ ... matching rows ... ]}

{"cmd": "click", "selector": "main.btn_view_cards"}
→ {"ok": true, "cmd": "click", "result": {"clicked": "main.btn_view_cards", "class": "QToolButton"}}

{"cmd": "screenshot", "out": "eval/screenshots/cards.png", "selector": "main.card_scroll"}
→ {"ok": true, "cmd": "screenshot", "result": {"screenshot": "eval/screenshots/cards.png"}}

{"cmd": "quit"}
→ {"ok": true, "cmd": "quit", "result": {"bye": true}}
```

### Commands

| Command | Arguments | Result |
|---|---|---|
| `ping` | — | `{"pong": true}` |
| `tree` | `selector` (optional), `max_depth` (default 12) | Widget-tree snapshot (see §4) |
| `find` | `selector`, `max_depth` (default 1) | One widget's snapshot |
| `state` | — | Search, filters, rows, selection, view mode, status |
| `search` | `text` | Matching catalog rows |
| `filter` | `subject`, `kind`, `year` (any subset) | Matching catalog rows |
| `rows` | — | All visible catalog rows |
| `status` | — | Status bar text and counters |
| `screenshot` | `out` (path), `selector` (optional) | `{"screenshot": "<path>"}` |
| `click` | `selector` | `{"clicked": ..., "class": ...}` |
| `type` | `selector`, `text` | `{"typed": ..., "current_text": ...}` |
| `select` | `selector`, `text` | `{"selected": ..., "current_text": ...}` (combo box) |
| `key` | `selector`, `text` (Qt key name, e.g. `Return`, `Escape`, `Delete`) | `{"pressed": ...}` |
| `select_row` | `row` (index) | App state after the selection |
| `quit` | — | `{"bye": true}`, then the process exits |

There is **no network port** involved: the protocol is plain stdio, so
nothing outside the machine can reach the app through it.

---

## 4. The widget tree

`tree` returns a recursive snapshot. Each node carries:

- `class` — the Qt class, e.g. `QLineEdit`, `QTableWidget`
- `object_name` — the Qt objectName (often empty)
- `text` — the widget's visible text, when it has one
- `value` — state: `checked` for buttons, `current_text` /
  `current_index` for combo boxes, `value` for spin boxes and sliders,
  `row_count` / `column_count` for tables
- `geometry` — `x`, `y`, `width`, `height` relative to the parent
- `visible`, `enabled`
- `children` — the direct child widgets

A node budget (5000 nodes) keeps a huge window from exploding the
output; nodes past the budget are dropped and the node is marked
`truncated`.

---

## 5. One-shot CLI reference

| Command | Purpose |
|---|---|
| `smoke` | Full end-to-end check (UI + dialogs + server), JSON report |
| `screenshot` | Same as `smoke`, but prints the screenshot paths |
| `search --query "..."` | Search the sandbox catalog, print matching rows |
| `test-server` | Exercise the LAN server endpoints |
| `serve [--port N]` | Start a sandbox LAN server for a browser preview |
| `tree [--selector S] [--max-depth N]` | Print the widget tree as JSON |
| `find --selector S` | Print one widget's snapshot as JSON |
| `state` | Print the app-state snapshot as JSON |
| `click --selector S` | Click a widget |
| `type --selector S --text T` | Type text as real key events (non-Latin text goes through the input-method path, because `QTest.keyClicks` aborts on it) |
| `select --selector S --text T` | Pick a combo-box option by text |
| `key --selector S --text Return` | Press a Qt key on a widget |
| `select-row --row N` | Select a catalog row, print the state |
| `shot [--selector S] --out FILE` | Capture a widget (or the window) as PNG |
| `agent` | The JSON-lines protocol (§3) |

---

## 6. Safety notes

- The sandbox library lives in a temporary directory and is deleted
  when the harness exits. The real library is never opened.
- The protocol speaks stdio only — no socket, no HTTP, nothing to
  connect to from another machine.
- The `smoke`/`test-server`/`serve` commands start the LAN share
  server bound to localhost only, with its PIN gate, exactly as the
  app does.
- Screenshots are plain PNG files; the agent reads them from disk.

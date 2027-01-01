# DarsPack Architecture (Phase B)

Status: **working v0.3.1** — core, desktop UI, LAN server + phone client and mobile sync, MCP server, and the Windows/Linux builds are implemented. The current phase is real-use bug fixing (the built exe is dogfooded and reports crashes via the in-app error dialog); test counts live in `docs/limitations.md`, which is updated with measurements.
Stack and platform constraints are locked and documented below.

## 1. Design principles

1. **Offline-first, single user.** Nothing requires a network except the explicitly enabled LAN share.
2. **App-owned library (the Zotero/calibre model).** Files are *copied* into DarsPack's own folder at import time; the original is never touched. Organization lives in the database, not in folder trees.
3. **Flag, never touch.** Duplicates and conflicts are reported; no automatic deletion or overwrite, ever.
4. **Explainable in one sitting.** Every module is one concept; no clever tricks; the *why* is commented.
5. **Persian-first.** RTL everywhere; Persian/Latin digits accepted; ی/ي and ك/ک normalized; Jalali school years.

## 2. Module map

```
src/darspack/
├── core/                 # pure logic: no UI, no network → 100% unit-testable
│   ├── normalize.py      # Persian text + filename normalization, digit handling     
│   ├── db.py             # SQLite schema creation, migrations, row helpers           
│   ├── library.py        # Library: paths, seed subjects, health check, open/create  
│   ├── hashing.py        # streaming SHA-256 + progress callback                     
│   ├── importer.py       # copy-in + hash + import-time dedup + metadata suggestion  (uses the modules above)
│   ├── detect.py         # opt-in content detection: first pages → subject/chapter/lesson/kind
│   ├── pdftext.py        # zero-dependency PDF content-stream text scanner (shared)
│   ├── dedup.py          # duplicate groups + conflict rules R1–R3 + likely versions 
│   ├── search.py         # normalized multi-token search over the catalog            
│   ├── stats.py          # library statistics dict (desktop «آمار» + MCP get_stats)  
│   ├── manifest.py       # درس‌پک manifest build + package export/verify/read        
│   ├── backup.py         # full-library backup ZIP (catalog snapshot + files)        
│   └── schoolyear.py     # Jalali school-year helpers (Mehr→Shahrivar span)          
├── ui/                   # PySide6 desktop client
│   ├── app.py            # QApplication wiring, language toggle, theme, fonts
│   ├── theme.py          # theme registry (dark/light/green) + QSS tokens, bundled Vazirmatn
│   ├── icons.py          # tinted Lucide SVGs (cached pixmaps)
│   ├── delegates.py      # table painters (kind badges, BiDi filename + extension pills)
│   ├── motion.py         # lightweight motion: popup/dialog fades, InfoBar slide,
│   │                     #   nav indicator + toggle knob (skipped headless)
│   ├── main_window.py    # app bar + toolbar, library table, filters, empty states,
│   │                     #   multi-select + row delete → files/.trash, bulk
│   │                     #   reclassify, share toggle, history/stats
│   ├── dialogs.py        # ALL dialogs in one file: classify (bulk actions,
│   │                     #   lesson/year, package prefill), bulk edit,
│   │                     #   metadata, export, verify, duplicates, settings,
│   │                     #   share (QR), history, stats
│   └── workers.py        # background workers: import (own DB connection,
│                         #   manifest metas + prefill), package export/verify,
│                         #   stats and duplicates scans
├── web/                  # LAN web client + server
│   ├── server.py         # stdlib ThreadingHTTPServer, PIN gate, endpoints           
│   ├── sync.py           # manifest/diff logic shared with packaging                 
│   └── client/           # static RTL HTML/CSS/JS + PWA manifest/icons — no build step
├── mcp/                  # Model Context Protocol stdio server for AI agents
│   ├── server.py         # JSON-RPC 2.0 / MCP tool dispatch, CLI (--selftest, --print-config)
│   ├── launch.py         # resolves a launch command that works (frozen exe vs. source)
│   ├── extractor.py      # zero-dependency text & PDF stream preview extractor
│   └── prompt.py         # 1-click AI agent connection prompt & MCP config builder
└── i18n.py               # fa/en string dictionaries (plain dicts, no Qt Linguist)
tests/                    # one test file per core module
eval/make_testset.py      # generates the labelled synthetic set from eval/benchmark-plan.md
```

⚖️ Module count is deliberately small; merge/split only with the maintainer's approval.

## 3. Data model (SQLite, normalized)

```sql
CREATE TABLE subjects (      -- درس‌ها
  id INTEGER PRIMARY KEY,
  name TEXT NOT NULL UNIQUE,             -- display name, e.g. «ریاضی»
  normalized TEXT NOT NULL UNIQUE        -- normalize(name), used for matching
);
CREATE TABLE teachers (
  id INTEGER PRIMARY KEY,
  name TEXT NOT NULL,
  normalized TEXT NOT NULL UNIQUE
);
CREATE TABLE files (
  id INTEGER PRIMARY KEY,
  stored_name TEXT NOT NULL DEFAULT '',     -- inside library: files/000123.pdf
  original_name TEXT NOT NULL,           -- as imported, never altered
  name_norm TEXT NOT NULL,               -- match key of original_name (search/conflicts)
  size_bytes INTEGER NOT NULL,
  sha256 TEXT NOT NULL,                  -- indexed; the dedup key
  imported_at TEXT NOT NULL,             -- ISO datetime
  subject_id INTEGER REFERENCES subjects(id),
  teacher_id INTEGER REFERENCES teachers(id),  -- legacy; kept for old catalogs, not edited by the UI
  chapter INTEGER,                       -- فصل, nullable
  lesson INTEGER,                        -- درس, nullable — separate from فصل
  school_year TEXT,                      -- e.g. '1405-1406' (Mehr→Shahrivar span)
  kind TEXT CHECK (kind IN ('جزوه','نمونه‌سوال','کاربرگ','تکلیف','سایر')),
  note TEXT DEFAULT '',
  available INTEGER NOT NULL DEFAULT 1   -- 1 = present; the startup health check flips to 0
);
CREATE INDEX idx_files_sha ON files(sha256);
CREATE INDEX idx_files_name_norm ON files(name_norm);
CREATE INDEX idx_files_subject ON files(subject_id);
CREATE INDEX idx_files_available ON files(available);
-- migration v4 adds: CREATE UNIQUE INDEX idx_files_stored_name
--   ON files(stored_name) WHERE stored_name <> ''
CREATE TABLE tags (
  id INTEGER PRIMARY KEY, name TEXT NOT NULL, normalized TEXT NOT NULL UNIQUE
);
CREATE TABLE file_tags (
  file_id INTEGER REFERENCES files(id) ON DELETE CASCADE,
  tag_id INTEGER REFERENCES tags(id) ON DELETE CASCADE,
  PRIMARY KEY (file_id, tag_id)
);
CREATE TABLE activity_log (  -- user log: what the user did, when
  id INTEGER PRIMARY KEY, ts TEXT NOT NULL, action TEXT NOT NULL, detail TEXT DEFAULT ''
);
CREATE INDEX idx_log_ts ON activity_log(ts);
CREATE TABLE hint_rules (    -- learned token→subject memory (A4): pre-fill only
  token TEXT PRIMARY KEY, subject_id INTEGER REFERENCES subjects(id),
  hits INTEGER NOT NULL DEFAULT 0, last_used TEXT NOT NULL
);
CREATE TABLE hint_votes (    -- one vote count per token + candidate subject
  token TEXT NOT NULL, subject_id INTEGER NOT NULL REFERENCES subjects(id) ON DELETE CASCADE,
  hits INTEGER NOT NULL DEFAULT 0, last_used TEXT NOT NULL,
  PRIMARY KEY (token, subject_id)
);
CREATE TABLE import_skips (  -- duplicates the importer refused to copy
  id INTEGER PRIMARY KEY, ts TEXT NOT NULL, sha256 TEXT NOT NULL,
  size_bytes INTEGER NOT NULL,      -- bytes the library never had to store
  original_name TEXT NOT NULL       -- feeds the stats dialog's «حجم صرفه‌جویی‌شده»
);
```

**Schema versions & ownership:** the schema carries `PRAGMA user_version` (current: 4) and `PRAGMA application_id` (`0x4453504B`, ASCII "DSPK"). `db.connect()` checks ownership *before* `journal_mode=WAL`, so pointing DarsPack at another program's `catalog.db` raises `ForeignCatalogError` without mutating its journal mode or tables; legacy catalogs without the stamp but with DarsPack's tables are adopted and stamped by `db.migrate()` under `BEGIN IMMEDIATE`. On every open, `db.migrate()` runs ordered migration steps (each in its own transaction, version bumped after success) — migration 1 added the `lesson` column to catalogs created before درس and فصل became separate columns; migration 4 adds a partial unique index on `files.stored_name` (skipped with a log entry if an existing catalog already has duplicate names). Background servers open with `maintain=False` and call `db.check_compatibility()` to verify ownership and schema version instead of migrating or querying blindly. Fresh installs create the current shape directly. Tables added with `CREATE TABLE IF NOT EXISTS` (the latest: `import_skips`) also appear on old catalogs at the next open, no version bump needed. Skipped duplicates from before that table existed are not retroactively recorded.

Storage layout (⚖️ flat, no subject folders — the catalog *is* the organization; avoids renames/invalid chars):

```
<library root, default Documents\DarsPackLibrary, user-relocatable>
├── catalog.db
├── files/000001.pdf, 000002.docx, …     # id + original extension only
├── files/.trash/                       # deleted files moved here (safe storage)
└── files/.trash_meta/<name>.json       # deleted file metadata sidecars (tags, original_name, imported_at)
```

Import is crash-safe: copy to `files/tmp_…` → verify size → atomic rename → single DB transaction → activity-log entry.

## 4. Core algorithms

### 4.1 Normalization 
`normalize(s)`: map ي→ی, ك→ک, Arabic → Persian digits (and accept Latin), collapse ZWNJ-adjacent whitespace for matching (keep ZWNJ in display), strip diacritics, casefold Latin. Applied to: names, tags, subjects, search queries. Tests are a data table of input→expected pairs.

### 4.2 Filename heuristic 
Parse common Persian school patterns to *suggest* (never auto-apply without the import-review step): subject from a fixed list — canonical names only, e.g. «علوم تجربی» (the official textbook name), matched longest-first so the longer name always wins; chapter from «فصل ۳/فصل سه» into `chapter` and «درس ۳» into the separate `lesson` column; kind from keywords (نمونه سوال/سوالات/تست/بانک سوال→نمونه‌سوال، جزوه/مرور/جمع بندی/فرمول، کاربرگ، تکلیف/تمرین); grade word (نهم/هشتم/هفتم) as a display hint. The heuristic returns plain values, no confidence score — the review dialog is where the user reviews and confirms them.

### 4.2a Opt-in content detection (تشخیص از متن فایل)
`core/detect.py`, off unless `settings.json` has `"detect_from_content": true` (Settings → «تشخیص خودکار از متن فایل»; a damaged or missing value is off). During import, after the duplicate pre-check and before the copy, it samples the source: a PDF's content streams in file order until 4 000 characters (in practice the first page or two — the page tree is not parsed), or the first 4 000 characters of a text file (256 KB byte cap). Files with no text layer — scanned PDFs, images, unknown types — sample as "" and detection falls back to filename evidence. No network, no OCR, no new dependency: PDF streams go through `core/pdftext.py`, the same scanner the MCP preview uses.

Each field is scored from two kinds of evidence — the sample and the filename — and emitted only above a floor: subject 0.60 in text, +0.15 in the first 300 characters, +0.10 per repeat (cap +0.20), +0.35 in the filename; chapter/lesson 0.75 in text, 0.50 in the filename; kind 0.65 in text, 0.45 in the filename. Bands are high ≥ 0.75, medium ≥ 0.55, low ≥ 0.40; **below 0.40 the field is dropped instead of guessed**. Two subject candidates within 0.10 of each other are ambiguous and the subject is dropped — an empty field is safer than a wrong درس. Word-boundary matching keeps «هنر» out of «هنرمند»; the subject vocabulary is the library's own `subjects` table (defaults only when it is empty), plus four short-form aliases (ریاضیات، علوم، اجتماعی، زبان انگلیسی) that apply only when their canonical name exists.

Every detected field travels to the classification dialog as pre-fill (`subject/chapter/lesson/kind`, plus `confidence` and `source`). Content-confirmed `chapter`/`lesson`/`kind` at or above the importer's store threshold (score ≥ 0.60; filename-only hits stay below it) are also stored at import — a manifest value still wins — while the **subject is never auto-applied** and remains pre-fill only. The dialog marks content-detected values with a tooltip («از متن فایل حدس زده شد — اطمینان: زیاد/متوسط/کم») and swaps its banner hint when any row was detected. A parser failure is caught and ignored: detection can never fail an import. Desktop imports only — phone uploads and MCP imports do not run it.

**Import flow (revised 2026-10-24 — a deliberate architectural decision): categorizing is the app's main job, so the app asks.** Import copies + hashes + dedups silently, then a **classification review dialog** opens for every newly imported file, pre-filled from the filename heuristic — the user confirms or fixes subject/chapter/lesson/kind. The importer itself applies only chapter/lesson/kind hints; the **subject is never auto-applied**, so any file the user hasn't classified counts as unclassified. Unclassified files stay visible: a «بدون درس» filter in the subject dropdown plus a status-bar count keeps nudging until the catalog is complete. Phone uploads (no dialog on the phone) land unclassified and are completed on the desktop through the same filter. With the opt-in detection above, the dialog's pre-fill can also come from the file's own first pages; the subject among them is still reviewed before it is ever stored, while content-confirmed chapter/lesson/kind follow the store threshold in §4.2a.

**Library startup (open):** create tables → run migrations → no preset subjects are seeded (subjects appear once used, so an existing library is never touched) → sweep crash leftovers → **health check**: stat every stored file; missing or size-changed files get `available=0` (healed back to 1 once the file is restored). One stat per file — the full SHA-256 re-hash is available on demand via `health_check(deep=True)` («بررسی عمیق سلامت» in the packages menu) and catches same-size corruption. If an existing catalog has no `application_id` stamp and zero `files` rows while `files/` still holds stored bytes (power loss, truncated/zero-byte `catalog.db`, restoring only `files/`), startup **does not sweep** — it leaves the files in place, logs the skip and sets `catalog_empty_with_files` so the UI warns the user to take a copy and restore from a backup. Any file the sweep does move to `.trash` gets a sidecar with its original name, size and SHA-256, so restoring it keeps its identity. A learned token→subject memory (`hint_rules`) feeds extra pre-fills to the heuristic once the user has confirmed the same token→subject pair twice; it changes suggestions only, never stored metadata.

### 4.3 Duplicate & conflict rules (core algorithm)
- **R1 — exact duplicate:** same `sha256`. Grouped; UI shows groups and total wasted bytes.
- **R2 — version conflict:** same normalized `original_name`, different `sha256` → «نسخه‌های متفاوت با نام یکسان» — flagged.
- **R3 — rename hint:** same `sha256`, different normalized names → «یک محتوا با نام‌های مختلف».
- **R4-lite — likely versions:** names differing only by re-download noise («x (1).pdf», «نسخه نهایی», «final», «v2») with different content → «نسخه‌های احتمالی» — a weak hint, flag-only; false positives are acceptable because nothing acts on the group automatically.
- Import-time check: an arriving sha256 that already exists is reported immediately — naming the file it duplicates («تکرارِ «X» است») — and skipped unless the user explicitly chooses «با وجود این نگه دار».

### 4.4 Search 
The query is normalized, split into tokens (a «فصل ۵»/«درس ۳» phrase stays atomic), and the tokens are AND-ed: every token must match somewhere among the filename, subject name, tags, the note, or the kind — and a فصل/درس phrase also matches the structured chapter/lesson columns, so classified files are found regardless of their filename. Ranking: a prefix match on the first token beats a contains match; ties by recency. Queries are capped at 8 tokens (a pasted paragraph can never hang the search). **Documented limitations:** the note is matched as stored (no `note_norm` column yet — typing-style differences inside a note don't match), and search covers names and metadata only — not the text *inside* PDFs (FTS5+Persian tokenization is future work).

### 4.5 درس‌پک package format v1 

```
package.zip
├── manifest.json    # {"format":"darspack-package","version":1,"created":"…",
│                    #  "files":[{"path":"files/000012.pdf","name":original,
│                    #            "sha256":"…","size":123,"subject":"ریاضی",
│                    #            "chapter":3,"lesson":null,"school_year":"…",
│                    #            "kind":"نمونه‌سوال","tags":[…]}]}
├── index.html       # offline RTL browsable index of the contents (works on any
│                    #  device with a browser — the package explains itself)
└── files/…
```
`verify(zip)`: for each manifest entry — member exists? size matches? recomputed SHA-256 matches? — producing an exact missing/corrupt list. Never repairs. The manifest's own SHA-256 is shown at export time for out-of-band comparison. `sync.py` reuses the same file-list/diff logic for the LAN protocol. Importing a package round-trips its metadata: chapter/lesson/kind/school_year are applied like import suggestions, while subject/tags come back as pre-fill for the classification dialog — never auto-applied. A full-library backup is the same package plus the catalog snapshot (`catalog.db`) and a restore guide; verify whitelists those two backup members.

### 4.6 Jalali school year
`school_year(jdate) → '1405-1406'` (Mehr 1 starts a year). Tests: year boundary on 1 Mehr, leap Esfand 29 (1399/1403), late-Shahrivar files.

### 4.7 Trash Bin & Safe Restore (سطل زباله)
When files are deleted from the library, they are not permanently destroyed. Instead, the physical file is moved to `files/.trash/`, its row in `files` is removed (cascading `file_tags`), and an atomic metadata sidecar is saved in `files/.trash_meta/{trash_name}.json` containing the original filename, stored name, subject, chapter, lesson, kind, tags, and original `imported_at` timestamp.
- **TrashDialog:** Displays all trashed files with original names, subjects, sizes, and Jalali deletion dates.
- **Restore:** Restores the file atomically to `files/`, handles name collisions (`~1`, `~2`), restores catalog metadata, and re-associates all tags.
- **Delete Selected:** Permanently purges only the selected files (and their sidecars) from disk with confirmation; the rest of the trash is untouched. Logged as `delete_trash`.
- **Empty Trash:** Permanently purges files and sidecars from disk with confirmation.

### 4.8 Exam Revision Pack Builder (بسته‌ساز شب امتحان)
Allows students and teachers to curate revision bundles (`ExamPackDialog`) filtered by subject and exam-oriented material (`نمونه‌سوال`, `جزوه`, `کاربرگ`). Files are presented in a checklist table showing subject, kind, chapter, and file size, and can be exported as a standalone portable package (`.zip` with manifest and RTL offline index) or imported into another DarsPack instance.

## 5. Threading model (keeps the UI responsive)

- Import/hash: one `QThread` worker per batch, progress signals → progress bar; UI never blocks.
- Web server: its own `ThreadingHTTPServer` thread, started/stopped by the share toggle.
- SQLite: one connection per thread, WAL mode, foreign keys ON, 5-second busy timeout. Concurrent writers are serialized by SQLite's write lock, not a Python mutex. Two narrow `threading.Lock`s cover operations that span SQLite and disk: `db._SCHEMA_LOCK` serializes first-open schema setup/migration, and `Library._move_lock` serializes filesystem moves (trash, restore, sweep) within one `Library` instance.
- Optimistic edits: `db.immediate_tx()` takes `BEGIN IMMEDIATE` before reading the row, so the read and the write of a metadata update or migration share one write transaction and a concurrent edit cannot slip between them. `with conn:` alone is not enough: Python's sqlite3 starts a deferred transaction only on the first DML statement, leaving a gap after the read.

## 6. LAN web client & sync (opt-in)

- **Server:** stdlib `http.server.ThreadingHTTPServer`, bound to all interfaces *only while* «اشتراک‌گذاری در شبکه» is on; off by default; never exposed beyond the LAN. Speaks HTTP/1.1 with keep-alive (every response carries an exact Content-Length — that invariant is what makes connection reuse safe), so a phone reuses one connection instead of paying a fresh connection + library open per request. Server threads open their library *without* the maintenance passes (schema init / orphan sweep / health check are the desktop app's job at open; skipping them also removes the sweep-vs-upload race) but call `db.check_compatibility()` first and refuse an uninitialized folder rather than creating a zero-byte `catalog.db`. Handler threads are joinable, so stopping the server waits for in-flight requests before closing their SQLite connections.
- **Auth:** 6-digit random PIN generated per session, shown in the desktop UI; every `/api/*` call requires it; `hmac.compare_digest` comparison; 5 failed attempts per IP → 30 s lockout. Plain HTTP on LAN is a documented limitation (no TLS on LAN; threat model = casual classmates, not attackers).
- **Endpoints:** `GET /` (RTL client), `GET /api/manifest` (catalog JSON), `GET /api/subjects` (every subject with its file count + the unclassified count, in one SQL — feeds the phone's filter chips), `GET /api/search?q=&subject_id=&kind=&unclassified=` (filters pass through to `search()`; malformed values are ignored, Persian digits accepted), `GET /api/file/<id>` — inline viewing for a small whitelist (`.pdf .png .jpg .jpeg .gif .txt` get a fixed Content-Type + `Content-Disposition: inline` so a phone opens a جزوه in the browser), everything else downloads as `application/octet-stream`; `POST /api/upload?name=&kind=&lesson=&subject=` with **raw body** (no multipart — avoids deprecated `cgi`; the browser client sends a File blob as the request body). `kind`/`lesson` are the uploader's explicit choice and are stored; `subject` is **never** stored — it travels back on the response as `prefill` for the desktop classify dialog and the file lands unclassified («بدون درس»), consistent with classification-first. Uploads are staged in the OS temp folder (never the library root) and deleted in a `finally`. API responses carry `Cache-Control: no-store` so a phone never sees a stale catalog.
- **PC ↔ mobile app sync (protocol v1).** The standalone mobile app syncs its whole library with the PC over the same opt-in session (same address + PIN): `GET /api/sync-manifest` returns one entry per SHA-256 with full metadata (subject name, chapter, lesson, kind, school_year, tags, note) plus the hashes this library has trashed; `GET /api/file/<id>` (Range-capable) downloads bytes to a missing side; `POST /api/sync-upload` takes a raw body like `/api/upload` but requires a `sha256` parameter verified against the staged bytes and stores the sender's already-confirmed metadata on the new row; `POST /api/sync-meta` (small JSON body) completes blank fields on content both sides already have. The merge is **fill-blanks-only**: a non-empty local value is never overwritten (subject/kind compare normalized, tags merge by union), conflicts are reported back, and file names never travel (desktop `original_name` is the immutable import record). **Deletions never propagate**: a trashed hash only suppresses re-downloading that file to the device that trashed it — the other device's copy is untouched. The phone shows a per-file preview checklist before anything moves, and re-running sync is idempotent because identity is the hash. A synced file's subject is stored as-is (it was confirmed by the owner on the other device); the classification-first rule still governs every ordinary import and browser upload.
- **Model: hub-authoritative (browser client).** The browser phone client browses/searches (chips: «همه» / «بدون درس» / one per subject, Persian digits in counts and file sizes), downloads what it needs, and uploads picks which flow through the *same* importer (hash → dedup → suggestion → activity log). Offline PWA caching is documented future work.
- Demo fallback for isolated school Wi-Fi: phone hotspot with the laptop joined.

## 7. Internationalization
`i18n.py`: two plain dicts (`fa`, `en`) + `tr(key)`; language toggle in settings. The desktop app is fully bilingual; the **web client is Persian-only** (v1 scope — its classmates are Persian speakers, and one static RTL page needs no string table). Qt Linguist rejected — overkill, harder to explain (⚖️).

## 8. Security boundaries
No secrets exist pre-cloud (none stored, none asked). No telemetry, no auto network. Library and DB are user files; the only "protection" is OS user accounts. Cloud (if ever) = OAuth read-only + OS keyring, decided in the final days at the earliest.

## 9. Test strategy
| Test file | Covers |
|---|---|
| test_normalize.py | the normalization table; ي/ی, ك/ک, ZWNJ, ۰-۹/0-9, mixed |
| test_schoolyear.py | Mehr boundary, leap Esfand, Shahrivar tail |
| test_importer.py | copy-in, crash-safe rename, dedup-at-import, per-file error containment |
| test_detect.py | content sampling (text/PDF/unsupported), scoring and bands, ambiguity, fallback, pre-fill-only import wiring |
| test_dedup.py | R1/R2/R3 on the planted-labelled fixture set |
| test_manifest.py | export→verify round-trip; tamper (one flipped byte → exact file named); missing member |
| test_search.py | normalized matching, Persian/Latin digit queries, ranking, unclassified filter |
| test_classify.py | the classification flow: prefill from the heuristic / a package manifest / learned hints, bulk apply, lesson/year fields, unclassified tracking |
| test_server.py | PIN gate, lockout, upload→importer path, manifest endpoint, per-thread libraries |
| test_sync.py | catalog manifest + the pure diff |
| test_worker_errors.py | the import worker ALWAYS emits done; one bad file never hangs the UI |
| test_ui_dialogs.py | every dialog constructs offscreen; metadata/classify save paths; QR SVG; stats; history; button-wiring guards |
| test_web_client.py | phone client: JS parses (`node --check`), every `$('id')` exists, no implicit globals |

Lessons learned while dogfooding (all now test-enforced): background threads must always report completion even on failure; SQLite connections stay on their creating thread (server uses per-thread connections); Qt's `clicked` passes `checked` to plain-function slots (wire zero-arg lambdas); the browser client must not rely on implicit id-globals.

Every reported performance number (startup, RAM, export/verify time) is measured on the target laptop by an `eval/` script.

## 10. Trade-offs (chosen → rejected)

| Choice | Rejected | Why |
|---|---|---|
| stdlib `http.server` | Flask/aiohttp | zero new deps; 1–5 LAN clients don't need async |
| Flat `files/000123.ext` | subject folders | catalog is the organizer; avoids renames/invalid paths |
| `LIKE` search | SQLite FTS5 | Persian tokenization is weak; honest limitation instead |
| dict i18n | Qt Linguist | explainable in one sentence |
| raw-body upload | multipart | `cgi` is deprecated/removed; one less parser |
| `QThread` hashing | QThreadPool / single-thread | keeps the UI responsive with real speedup on large PDFs |
| PyInstaller onedir + Inno | onefile exe | faster startup, smaller installer — measure both before deciding |

# Author String Linker: details

[README.md](README.md) gives the overview and the usual procedure. This file
gives the folder layout, the command line, all the checks, the commands that
the program writes, the settings and the database.

## Folder layout

```
linker_gui.pyw        double-click this file to open the window
README.md             overview
DETAILS.md            this file
output/               QuickStatements files (qs3_batch_*.txt): upload these files
output/reports/       duplicate ORCIDs and DOIs, exported logs
data/                 database, settings, error log: you do not need to open these files
app/                  program code (also the command line)
```

The program makes `data/` and `output/` automatically. If you have files from
the old one-folder layout, the program moves them to the correct folders when a
new version starts for the first time.

The window and the command line use the same settings file,
`data/linker_settings.json`. You can also edit the top of
`app/wd_author_linker.py`, but the settings file has priority.

## Command line

Run these commands from the program folder:

```
python app/wd_author_linker.py selftest                 name-matching tests, no network
python app/wd_author_linker.py refresh-orcids           step 0
python app/wd_author_linker.py harvest --orcids 2000    step 1 (alias: find)
python app/wd_author_linker.py harvest --dump FOLDER    step 1 from a Crossref data file
python app/wd_author_linker.py verify --max-papers 2000 step 2 (alias: process); 0 = all
python app/wd_author_linker.py generate                 step 3 (alias: write)
python app/wd_author_linker.py files                    earlier QuickStatements files
python app/wd_author_linker.py stats
python app/wd_author_linker.py export-logs
python app/wd_author_linker.py longrun --until 07:00
python app/wd_author_linker.py longrun --hours 8 --steps verify
```

`generate` options:

| Option | Meaning |
|---|---|
| `--select new` | Verified matches that the program did not write yet (default) |
| `--select written [--older-than D]` | Matches that the program wrote before, but that are not on Wikidata yet. With `--older-than D`, only matches that the program last wrote D days ago or more |
| `--select file --file NAME` | The matches from one earlier file (`files` shows the list) |
| `--select all` | All verified matches |
| `--max-papers N` | Stop after N papers (0 = no limit) |
| `--check-only` | Check again and update the status. Do not write a file |
| `--workaround` | Use the QS3 workaround style one time |

`longrun` options:

- `--hours H` or `--until HH:MM`. If you use neither, the run continues until
  no work is left.
- `--steps harvest,verify`: one step or the two steps (default: the two steps).
- `--orcids N`: the number of ORCIDs in each cycle.
- `--refresh-days D`: if the ORCID list is older than D days, download it first.
- `--outage-wait MIN`: after a service outage, wait this number of minutes, then
  continue.

To stop, click Stop or push Ctrl+C. The program keeps the progress. The next
run continues from that point.

## What each step does

**0. Download ORCID list (`refresh-orcids`).** One large query gets all the
(item, ORCID) pairs. If an ORCID is on two or more items, the program writes it
to `output/reports/duplicate_orcids.ods` and does not use it. The program also
does not use the other ORCIDs of those items. If the query gives fewer than
100,000 rows, the program keeps the old list.

**1. Find candidates (`harvest`).** The program takes the next N ORCIDs that it
did not search in the last `RECHECK_DAYS`. It asks Crossref for their works:
50 ORCIDs in each request and a maximum of 1,000 works on each page. It follows
the "next page" cursor of Crossref, thus the 1,000-result limit of Crossref
has no effect. The program keeps each (ORCID, author item, DOI, author
position, Crossref name) as a candidate.

- Crossref cannot make a page that is larger than 100 MB. This can occur for
  papers with thousands of authors. If this occurs, the program asks for the
  same page again with fewer works. It calculates the number from the size of
  the error. The remaining pages of that batch use the same smaller size.
- If 10 works are too many, the program divides the ORCIDs into two halves.
  If an ORCID fails again, the program writes it to
  `output/reports/crossref_too_large.ods` and tries again later.
- If the program finds a skipped candidate again after `RECHECK_DAYS`, it
  checks that candidate again. It does not check verified, applied and
  already-linked candidates again.

**1. Find candidates from a data file (`harvest --dump FOLDER`).** The program
reads the yearly public data file of Crossref, not the API. The data file is a
folder of `.jsonl.gz` files. The program also reads the `.json.gz` files of
older years.

- The program reads each work one time and looks for all usable ORCIDs at the
  same time. Thus, one scan covers the full list in approximately one hour.
  (Measured: 200 files in 19 to 23 s with 8 processes. There are approximately
  36,000 files.)
- Many processes read the files at the same time (`DUMP_WORKERS`). 0 = the
  number of CPU cores minus 1, with a maximum of 8.
- The program saves the candidates of each file when it completes that file.
  It records the file in the `dump_files` table. If you stop the scan, the next
  scan continues with the remaining files.
- If you download the ORCID list again during this time, the scan starts again
  from the first file.
- If a file is damaged, the program shows an error and skips the file. To try
  the file again, run the scan again.
- When the program has read all the files, it records all usable ORCIDs as
  "searched now" in `orcid_progress`. The API search then skips them until
  `RECHECK_DAYS` have passed. The next API search also finds works that Crossref
  added after it made the data file.
- The long run always uses the API.

**2. Verify candidates (`verify`).** For each waiting DOI, the program does
these steps:

1. It finds the paper in the query service (5,000 DOIs in each query, in the
   two graphs). It keeps the result for `RECHECK_DAYS`. If no item has the DOI,
   the program skips it. If two or more items have the DOI, the program writes
   it to `duplicate_dois.ods`.
2. It reads the paper and the authors.
3. It does the checks below.

Step 2 does not write commands. If the program verified matches on a paper
in the last `RECHECK_DAYS`, that paper waits. This prevents two edits to one
paper in a short time.

- *Many DOIs to find.* Sometimes more than 300,000 waiting DOIs have no recent
  result. (The program estimates this number from samples.) Then the program
  first downloads all the DOIs on Wikidata. This is one query for each graph,
  approximately 35 million rows and 2.5 GB. It takes a few minutes. The program
  finds the DOIs in this file, then deletes the file. The program compares DOIs
  in upper case.
- *Query service.* The program uses the QLever service of Wikimedia. Since the
  graph split of 2025, this service has two endpoints:
  - `query-scholarly-next.wikidata.org` for scholarly articles;
  - `query-next.wikidata.org` for all other items, for example people and
    books.

  The program finds DOIs in the two graphs. It reads papers from the scholarly
  graph first, then from the main graph. It reads authors from the main graph
  first, then from the scholarly graph. The service does not accept requests
  that are larger than approximately 48 kB (HTTP 413). Thus, the program
  divides queries into parts of a maximum of 45 kB (approximately 2,500
  papers). If the service refuses a query, the program sends it again in two
  halves.
- *Papers and authors.* When `VERIFY_WITH_QLEVER` is on (the default), the
  program reads papers and authors from the query service:
  - It collects 5,000 papers and gets the number of statements on each paper.
  - It reads the papers in queries of a maximum of 200,000 statements. These
    are the P2093, P50 and P356 statements, with their rank and series
    ordinals, and the revision ID.
  - It reads 10,000 authors in each query: human or not, ORCIDs, labels and
    redirects.
  - The service is a live copy of Wikidata. If a query stops at its time
    limit, the program sends it again in two halves.

  When the setting is off, the program uses the Wikidata API, with 50 items in
  each request.

**3. Write QuickStatements (`generate`).** For the selected verified matches,
the program reads the paper and author items from live Wikidata. It does the
checks again. Then it gives each match a status:

| Result of the new check | New status |
|---|---|
| The match passes | It stays *verified*. The program writes commands (if "Only check" is off) |
| The author is now in P50, and the program wrote the match before | *applied* |
| The author is now in P50, and the program did not write the match | *already linked* |
| The match fails a check | *skipped*, with the reason |
| The match passes, but the program cannot copy the statement in the workaround style | It stays *verified*. The program does not write it (`not_written: ...` in the log) |

## Checks before a match is verified

If a check fails, the program skips the candidate and records the reason (see
`stats`).

- The DOI is still on the paper (live P356, all ranks).
- In the Crossref record, the ORCID is on one author only. (Optional: Crossref
  marks the ORCID as authenticated.) No author item is at two positions. No
  two candidates use the same position.
- The author item exists and is not a redirect. It is human (Q5). It still has
  the ORCID. It is not an author (P50) of the paper yet. No P50 statement uses
  that series ordinal.
- The Crossref name has a given name and a family name, in Latin script. The
  author has a Latin-script label that matches the Crossref name.
- One non-deprecated P2093 statement has the Crossref position as its only
  series ordinal. If the paper has no series ordinals, the program skips it.
  (If `REQUIRE_ORDINAL` is off, the program uses a unique name match.)
- The string is in Latin script. QuickStatements can write it safely: it has no
  quotes, curly quotes, tabs, `|`, `\`, comment markers or spaces at the
  start or end. It matches the Crossref name and the same label. It occurs only
  one time on the paper (all ranks). No other string on the paper matches this
  person.
- No two candidates use the same string.

### Name matching

The program accepts these differences:

- initials and full names;
- reversed order ("Smith, J. A.") and PubMed style ("Smith JA");
- middle names that are not there;
- diacritics and letters such as ß, ø and ł;
- hyphens ("J.-P."), apostrophes, suffixes (Jr, III) and particles (van, de
  la).

With `ALLOW_DROPPED_SECOND_SURNAME`, "J. Smith" matches "John Smith Jones".
The three-way check keeps this safe: string to Crossref name, label to
Crossref name, and string to label. A string with only a surname never
matches. `selftest` runs the examples.

## The commands that the program writes

The program writes tab-separated QuickStatements V1. The commands for one paper
are on lines that follow each other.

**Standard style** (`SWITCH_PROPERTY_AND_VALUE`):

```
SWITCH_PROPERTY_AND_VALUE  Q123  P2093  "J. A. Smith"  P50  Q456 /* summary */
Q123  P50  Q456  P1932  "J. A. Smith"
```

The first line changes the string statement into an author statement. The
statement keeps its ID, rank, qualifiers and references. The second line adds
P1932. At this time, the QS3 bug blocks this style.

**Workaround style** (`QS3_SWITCH_WORKAROUND` on; the file names end in
`_workaround.txt`):

```
Q123  P50  Q456  R+  P1545  "1"  P1932  "J. A. Smith"  S248  Q5188229  S813  +2020-01-05T00:00:00Z/11  !S854  "https://..." /* summary */
-STATEMENT  Q123$5E8A...
```

The first line adds the author statement. It has:

- the rank of the string statement (`R+` only if that rank was preferred);
- all the qualifiers, and P1932;
- all the references. The `S` parts make one reference. `!S` starts the next
  reference.

The second line removes the string statement by its ID. Thus, it can remove
only that statement. The add command is first. If "Combine commands" is off and
the remove command fails, the paper keeps an extra string. The paper does not
lose a statement.

The program can copy these value types:

- items and other entities;
- strings, URLs and external IDs;
- monolingual text;
- dates (Gregorian, Julian or other calendars; no time zone and no
  before/after values);
- quantities (with or without bounds and unit);
- coordinates (Earth or another globe; decimal precision only);
- somevalue and novalue.

The program does not write the match if:

- a value has a different type;
- the statement ID does not start with the ID of the paper;
- QuickStatements would write a value in a different form.

The edit summary (`EDIT_SUMMARY`) is at the end of the first line. QS3 joins
the summaries of combined commands. Thus, keep the summary short.

## Settings

All these settings are on the Settings tab. The program saves only the values
that are different from the defaults. Thus, better defaults in new versions
have an effect.

| Setting | Default | Meaning |
|---|---|---|
| `CONTACT_EMAIL`, `WIKIDATA_USERNAME` | (necessary) | In the User-Agent, and sent to Crossref |
| `CROSSREF_PLUS_TOKEN` | empty | Optional key |
| `DB_PATH`, `OUTPUT_DIR` | `data/linker.sqlite3`, `output` | The path starts at the program folder |
| `QS3_SWITCH_WORKAROUND` | off | Step 3 writes the workaround style |
| `MAX_PAPERS_PER_FILE` | 2000 | After this number of papers, the program starts a new file |
| `EDIT_SUMMARY` | `author name string to author item, Crossref ORCID {orcid}` | |
| `REQUIRE_ORDINAL` | on | Skip strings that have no series ordinal |
| `REQUIRE_HUMAN` | on | The author must be an instance of human (Q5) |
| `VERIFY_WITH_QLEVER` | on | Step 2 reads papers and authors from the query service in large groups, not from the Wikidata API |
| `REQUIRE_AUTHENTICATED_ORCID` | off | Use only ORCIDs that Crossref marks as authenticated |
| `ALLOW_DROPPED_SECOND_SURNAME` | on | "J. Smith" matches "John Smith Jones" |
| `RECHECK_DAYS` | 30 | Time before the program searches an ORCID again or checks a skipped candidate again. Also the minimum time between two edits to one paper |
| `CROSSREF_DELAY`, `WIKIDATA_DELAY`, `WDQS_DELAY` | 1.5, 1.0, 1.0 s | Minimum time between requests (`WDQS_DELAY`: the query service of Wikimedia) |
| `WIKIDATA_MAXLAG` | 5 | |
| `SAFETY_FACTOR` | 2 | Use half of the rate limit that a service gives |
| `HTTP_TIMEOUT`, `HTTP_RETRIES`, `RATE_LIMIT_RETRIES`, `RECOVER_AFTER` | 120, 5, 6, 10 | |
| Batch sizes | 50 ORCIDs, 1000 works on each page, 5000 DOIs, 50 items | Crossref, Crossref, query service (divided into parts of 45 kB), Wikidata |
| `DUMP_WORKERS` | 0 (automatic) | Processes that read a Crossref data file |

## Rate limits and politeness

The program sends one request at a time. For each service, it waits a minimum
time after the end of the last request. If a service gives its rate limit in
the response headers, the program increases the wait to use only half of that
limit.

If a service sends HTTP 429:

- The program waits for the time in `Retry-After`.
- If there is no `Retry-After`, the Wikimedia services (query service and
  Wikidata API) wait 5, 10, 20, 40, 80 and 160 s. The rate-limit rules of
  Wikimedia tell clients to wait a minimum of 5 s, then increase the wait.
  Crossref waits 1, 2, 4, 8, 15 and 15 minutes.
- The program also doubles an extra wait between requests. After
  `RECOVER_AFTER` good requests in sequence, it halves that extra wait.

After server errors and timeouts, the program tries again with longer waits.
If the server sends `Retry-After`, the program waits for that time. Requests to
Wikidata send `maxlag`.

The User-Agent follows the policy of Wikimedia
(https://www.mediawiki.org/wiki/Wikimedia_APIs/Rate_limits):
`AuthorStringLinkerBot/<version> (<your user page>; mailto:<your email>)
python-requests/<version>`.

The program records all failed responses in `data/http_errors.txt`.

## Files

| File | Contents |
|---|---|
| `output/qs3_batch_<UTC time>.txt` | QuickStatements to upload (`_workaround` in the name: workaround style) |
| `output/reports/duplicate_orcids.ods` | ORCIDs on more than one item (possible merges) |
| `output/reports/duplicate_dois.ods` | DOIs on more than one item (possible merges) |
| `output/reports/crossref_too_large.ods` | ORCIDs that Crossref could not send. The program tries each one again after `RECHECK_DAYS` |
| `output/reports/paper_log.ods` | From `export-logs`: each check of a paper (QID, revision ID, UTC time, strings, candidates, matches, author QIDs, file, step) |
| `output/reports/decisions.ods` | From `export-logs`: each candidate with its outcome, reason, matched string and the last time that the program wrote it |
| `output/reports/files_written.ods` | From `export-logs`: each match in each file, with its current status |
| `data/linker.sqlite3` | All the data and logs (open it with "DB Browser for SQLite") |
| `data/http_errors.txt` | Failed requests |

The reports are OpenDocument spreadsheets (`.ods`). LibreOffice, Excel and
Google Sheets can open them. The header row is bold and frozen. The program
makes each report again from the database, thus it always shows the current
data. If a report is open in a spreadsheet program, the program puts the time
in the name of the new report.

## Database

| Table | Contents |
|---|---|
| `orcid_holders` | (ORCID, item, multi) from step 0. `multi = 1` shows that the ORCID is on 2 or more items |
| `orcid_progress` | The last search of each ORCID and its number of works (`-1`: Crossref could not send it) |
| `candidates` | One row for each (author item, DOI): Crossref data, `status` (pending or done), `outcome` (verified, applied, already_linked, skipped), `reason`, `matched_string`, `decided_at`, `written_at` (the last time that the program wrote it; empty = not yet), `times_written`, `batch_file` (last file) |
| `exports` | One row for each match in each file: file, time, style |
| `doi_map` | Saved results of DOI-to-paper searches (one query for 5,000 DOIs, or the full list one time) |
| `paper_log` | One row for each check of a paper. `step` is verify, generate, recheck, or process (older versions). `n_changed` is the number of matches that the program verified (verify) or wrote (generate) |
| `dump_files` | The files of a Crossref data file that the program read: folder, file, time, works, candidates, newest `indexed` date |
| `meta` | The date of the ORCID list, the database version, the last complete data-file scan, the last download of all Wikidata DOIs |

The program keeps DOIs in upper case, the same as Wikidata. When the program
starts, it updates databases from older versions automatically. Old *linked*
candidates become verified matches that the program wrote to the file that the
database shows for them.

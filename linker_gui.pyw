#!/usr/bin/env python3
"""
linker_gui.pyw - a plain window for app/wd_author_linker.py.

Double-click it, or run:  python linker_gui.pyw
Expected folder layout:
    linker_gui.pyw          this window
    README.md               overview; DETAILS.md has the details
    app/                    program code (wd_author_linker.py)
    data/                   database, settings, error log (created automatically)
    output/                 QuickStatements files
    output/reports/         duplicate lists and exported logs
Settings are saved to data/linker_settings.json, which the command line uses too.
"""

import os
import queue
import subprocess
import sys
import threading
import time
import traceback
from datetime import datetime

import tkinter as tk
from tkinter import filedialog, messagebox, ttk

sys.dont_write_bytecode = True          # no __pycache__ folders
_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _HERE)                 # fallback: everything in one folder
sys.path.insert(0, os.path.join(_HERE, "app"))
import wd_author_linker as L  # noqa: E402

# ----------------------------------------------------------------------------
# What the Settings tab shows: (group, [(setting, label, help), ...])
# ----------------------------------------------------------------------------
SETTINGS_LAYOUT = [
    ("Identity and keys", [
        ("CONTACT_EMAIL", "Contact email", "Required. Sent to Crossref/OpenAlex/Wikidata so they can reach you."),
        ("WIKIDATA_USERNAME", "Wikidata username", "Required. Put in the User-Agent."),
        ("CROSSREF_PLUS_TOKEN", "Crossref Plus token", "Optional (paid service)."),
        ("OPENALEX_API_KEY", "OpenAlex API key", "Optional; raises your daily allowance."),
    ]),
    ("Files", [
        ("DB_PATH", "Database file", "All progress and logs. Relative to the program folder."),
        ("OUTPUT_DIR", "Output folder", "QuickStatements files; reports go in its reports/ subfolder."),
    ]),
    ("QuickStatements output (step 3)", [
        ("QS3_SWITCH_WORKAROUND", "Work around the QS3 switch bug",
         "Instead of SWITCH_PROPERTY_AND_VALUE (rejected by QS3 for P2093 -> P50), add a new P50 "
         "statement restating the qualifiers, references and rank, then remove the string by its "
         "statement ID. The statement ID changes; matches that can't be restated exactly are not "
         "written."),
        ("MAX_PAPERS_PER_FILE", "Papers per QS file", "A new file is started after this many papers."),
        ("EDIT_SUMMARY", "Edit summary", "{orcid} is filled in. Keep it short."),
    ]),
    ("Matching rules", [
        ("REQUIRE_ORDINAL", "Require series ordinal", "Skip strings without a series ordinal (P1545)."),
        ("REQUIRE_HUMAN", "Author must be human (Q5)", ""),
        ("USE_OPENALEX_VETO", "OpenAlex veto", "Skip when OpenAlex shows a different ORCID there."),
        ("VERIFY_WITH_QLEVER", "Step 2 reads Wikidata through QLever",
         "Thousands of papers per query instead of 50 per Wikidata API request. Step 3 always "
         "reads each paper live from Wikidata before writing."),
        ("USE_QLEVER_DEV", "Use qlever.dev instead of Wikimedia",
         "Off: Wikimedia's own QLever service (query-next and query-scholarly-next.wikidata.org), "
         "under Wikimedia's rate-limit rules. On: the University of Freiburg's qlever.dev, which "
         "is often overloaded."),
        ("REQUIRE_AUTHENTICATED_ORCID", "Only authenticated ORCIDs", "Much stricter; far fewer matches."),
        ("ALLOW_DROPPED_SECOND_SURNAME", "Allow dropped second surname", '"M. Husar" matches "Mateo Husar Garcia".'),
        ("RECHECK_DAYS", "Re-check after (days)", "Also the minimum gap between two edits to one paper."),
    ]),
    ("Politeness (seconds between requests)", [
        ("CROSSREF_DELAY", "Crossref", "Raised automatically if Crossref asks."),
        ("OPENALEX_DELAY", "OpenAlex", ""),
        ("WIKIDATA_DELAY", "Wikidata", ""),
        ("WDQS_DELAY", "Wikidata query service", "Wikimedia's QLever service; one request at a time."),
        ("QLEVER_DELAY", "qlever.dev", "Only used when qlever.dev is switched on."),
        ("WIKIDATA_MAXLAG", "Wikidata maxlag", "Wikidata asks bots to wait when its servers lag."),
        ("SAFETY_FACTOR", "Safety factor", "2 = use half of a service's advertised limit."),
    ]),
    ("Retries and batch sizes", [
        ("HTTP_TIMEOUT", "Request timeout (s)", ""),
        ("HTTP_RETRIES", "Retries on errors", ""),
        ("RATE_LIMIT_RETRIES", "Waits on rate limiting", "When the service gives no wait time: Wikimedia 5, 10, 20, 40... s; others 1, 2, 4, 8, 15... minutes."),
        ("RECOVER_AFTER", "Speed back up after", "Successful requests in a row before a rate-limit slowdown is halved."),
        ("CROSSREF_ORCIDS_PER_REQUEST", "ORCIDs per Crossref request", ""),
        ("CROSSREF_ROWS", "Works per Crossref page", "Starting size; lowered automatically when a page is too large."),
        ("DUMP_WORKERS", "Processes reading a data file", "0 = automatic (CPU cores minus 1, at most 8)."),
        ("QLEVER_DOIS_PER_QUERY", "DOIs per query", "Bigger = fewer requests. Wikimedia's service is sent smaller parts automatically (it refuses requests over ~48 kB)."),
        ("WIKIDATA_IDS_PER_REQUEST", "Items per Wikidata request", "50 is the maximum for normal accounts."),
        ("OPENALEX_DOIS_PER_REQUEST", "DOIs per OpenAlex request", ""),
    ]),
]

GUI_DEFAULTS = {
    "dark": False,
    "harvest_orcids": "1000",
    "harvest_source": "api",        # api | dump
    "harvest_dump": "",             # folder of a Crossref public data file
    "process_max_papers": "2000",   # papers to verify
    "gen_select": "new",            # new | written | file
    "gen_older_than": "0",
    "gen_max_papers": "0",
    "gen_check_only": False,
    "long_find": True,
    "long_verify": True,
    "long_mode": "hours",        # hours | until | none
    "long_hours": "8",
    "long_until": "07:00",
    "long_orcids": "1000",
    "long_refresh_days": "14",
    "long_outage_wait": "15",
}

PALETTES = {
    False: dict(bg="#f3f3f3", fg="#1e1e1e", field="#ffffff", muted="#6b6b6b",
                border="#c8c8c8", accent="#2f6fdb", select="#cfe0fb", button="#e4e4e4",
                button_active="#d6d6d6", disabled="#a0a0a0"),
    True: dict(bg="#1e1f22", fg="#dcdcdc", field="#2b2d31", muted="#9a9a9a",
               border="#3c3f45", accent="#5b9bff", select="#2f4a73", button="#34373c",
               button_active="#41454b", disabled="#6a6a6a"),
}


class QueueWriter:
    """Replaces sys.stdout/sys.stderr so the worker's output goes to the log."""

    def __init__(self, q):
        self.q = q

    def write(self, text):
        if text:
            self.q.put(("log", text.replace("\r", "\n")))

    def flush(self):
        pass


class Flow(ttk.Frame):
    """Lays its children out left to right and starts a new line when the
    next one doesn't fit, so rows of controls adapt to the window width."""

    def __init__(self, parent, padx=12, pady=2, **kw):
        super().__init__(parent, **kw)
        self.items, self.padx, self.pady = [], padx, pady
        self.bind("<Configure>", lambda e: self.relayout())

    def add(self, widget):
        self.items.append(widget)
        self.after_idle(self.relayout)
        return widget

    def relayout(self):
        width = self.winfo_width()
        if width <= 1:
            width = sum(w.winfo_reqwidth() + self.padx for w in self.items)
        x = y = row_h = 0
        for w in self.items:
            rw, rh = w.winfo_reqwidth(), w.winfo_reqheight()
            if x and x + rw > width:
                x, y, row_h = 0, y + row_h + self.pady, 0
            w.place(x=x, y=y)
            x += rw + self.padx
            row_h = max(row_h, rh)
        height = y + row_h
        if int(self.cget("height")) != height:
            self.configure(height=height)


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("Author String Linker")
        self.geometry("1000x760")
        self.minsize(760, 660)

        self.q = queue.Queue()
        self.worker = None
        self.job_name = ""
        self.started_at = None
        self._prog_base, self._prog_at = "", 0.0   # progress text, time of its last update

        sys.stdout = QueueWriter(self.q)     # so start-up messages reach the log
        sys.stderr = QueueWriter(self.q)
        try:
            saved = L.load_settings()
        except L.UserError as e:            # files couldn't be moved into data/
            messagebox.showerror("Author String Linker", str(e))
            self.destroy()
            raise SystemExit(1)
        except Exception as e:  # unreadable settings file
            saved = {}
            messagebox.showwarning("Settings", f"Could not read {L.SETTINGS_FILE}:\n{e}")
        self.gui = dict(GUI_DEFAULTS, **(saved.get("gui") or {}))

        self.style = ttk.Style(self)
        self.style.theme_use("clam")
        self.dark = tk.BooleanVar(value=bool(self.gui.get("dark")))
        self.setting_vars = {}
        self.run_buttons = []

        self._build()
        self.apply_theme()
        self.load_setting_fields()
        self.refresh_overview()

        L.PROGRESS_HOOK = lambda *a: self.q.put(("progress",) + a)
        L.OVERALL_HOOK = lambda *a: self.q.put(("overall",) + a)

        self.protocol("WM_DELETE_WINDOW", self.on_close)
        self.after(150, self.poll)
        self.log_line(f"Settings file: {os.path.abspath(L.SETTINGS_FILE)}")

    # ------------------------------------------------------------------ layout
    def _build(self):
        nb = ttk.Notebook(self)
        nb.pack(fill="both", expand=True, padx=8, pady=(8, 4))
        run_tab = ttk.Frame(nb, padding=8)
        settings_tab = ttk.Frame(nb, padding=0)
        nb.add(run_tab, text="Run")
        nb.add(settings_tab, text="Settings")
        self._build_run(run_tab)
        self._build_settings(settings_tab)

        self.status = tk.StringVar(value="Idle")
        ttk.Label(self, textvariable=self.status, style="Muted.TLabel",
                  padding=(10, 0, 10, 4)).pack(fill="x")

    def _entry(self, parent, key, width=8):
        var = tk.StringVar(value=str(self.gui.get(key, "")))
        self.gui_vars[key] = var
        return ttk.Entry(parent, textvariable=var, width=width)

    def _button(self, parent, text, cmd, **kw):
        b = ttk.Button(parent, text=text, command=cmd, **kw)
        self.run_buttons.append(b)
        return b

    @staticmethod
    def _autowrap(label, margin=0):
        """Wrap the label's text to whatever width its cell gets."""
        label.configure(wraplength=150)
        label.bind("<Configure>", lambda e: label.configure(wraplength=max(e.width - margin, 60)))
        return label

    def _step_frame(self, parent, title, text):
        lf = ttk.LabelFrame(parent, text=title, padding=(8, 4, 8, 8))
        lf.columnconfigure(1, weight=1)
        self._autowrap(ttk.Label(lf, text=text, style="Muted.TLabel", justify="left")).grid(
            row=0, column=0, columnspan=3, sticky="ew", pady=(0, 6))
        lf.rowconfigure(9, weight=1)     # keeps each step's button at the bottom
        return lf

    def _layout_steps(self, width):
        """Three step panels side by side, or steps 1 and 2 stacked beside
        step 3 when the window is narrow."""
        mode = 3 if width >= 900 else 2
        if mode == self._steps_mode:
            return
        self._steps_mode = mode
        f1, f2, f3 = self._step_frames
        for f in (f1, f2, f3):
            f.grid_forget()
        frame = f1.master
        for col in range(3):
            frame.columnconfigure(col, weight=0, uniform="")
        if mode == 3:
            for col in range(3):
                frame.columnconfigure(col, weight=1, uniform="steps")
            f1.grid(row=0, column=0, sticky="nsew", padx=(0, 3))
            f2.grid(row=0, column=1, sticky="nsew", padx=3)
            f3.grid(row=0, column=2, sticky="nsew", padx=(3, 0))
        else:
            for col in range(2):
                frame.columnconfigure(col, weight=1, uniform="steps")
            f1.grid(row=0, column=0, sticky="nsew", padx=(0, 3), pady=(0, 3))
            f2.grid(row=1, column=0, sticky="nsew", padx=(0, 3), pady=(3, 0))
            f3.grid(row=0, column=1, rowspan=2, sticky="nsew", padx=(3, 0))

    def _build_run(self, tab):
        self.gui_vars = {}

        # step 0: setup
        setup = ttk.Frame(tab)
        setup.pack(fill="x", pady=(0, 6))
        self._button(setup, "0. Download ORCID list", self.do_refresh).pack(side="left")
        self._autowrap(ttk.Label(
            setup, style="Muted.TLabel",
            text="Needed before step 1, then every few weeks: every Wikidata item with an "
                 "ORCID (one large QLever query).")).pack(side="left", fill="x", expand=True,
                                                          padx=8)

        steps = ttk.Frame(tab)
        steps.pack(fill="x")

        # step 1
        f1 = self._step_frame(
            steps, "1. Find candidates (Crossref)",
            "Asks the Crossref API for the works of the next ORCIDs, or reads a downloaded "
            "Crossref data file for all of them at once. Each author + DOI found becomes "
            "a candidate. Nothing is checked yet.")
        self.harvest_source = tk.StringVar(value=self.gui.get("harvest_source", "api"))
        ttk.Radiobutton(f1, text="API: ORCIDs", variable=self.harvest_source,
                        value="api").grid(row=1, column=0, sticky="w", pady=2)
        self._entry(f1, "harvest_orcids").grid(row=1, column=1, sticky="w", padx=6)
        ttk.Radiobutton(f1, text="Data file", variable=self.harvest_source,
                        value="dump").grid(row=2, column=0, sticky="w", pady=2)
        row = ttk.Frame(f1)
        row.grid(row=2, column=1, columnspan=2, sticky="ew", padx=(6, 0))
        row.columnconfigure(0, weight=1)
        dump_entry = self._entry(row, "harvest_dump", 10)
        dump_entry.grid(row=0, column=0, sticky="ew")
        dump_entry.bind("<FocusIn>", lambda e: self.harvest_source.set("dump"))
        self._button(row, "Browse...", self.choose_dump).grid(row=0, column=1, padx=(4, 0))
        self._autowrap(ttk.Label(
            f1, style="Muted.TLabel", justify="left",
            text="Crossref's yearly public data file (a folder of .jsonl.gz files). Reading "
                 "it takes about an hour and can be stopped and resumed. Afterwards the API "
                 "search skips those ORCIDs until they are due again.")).grid(
            row=3, column=0, columnspan=3, sticky="ew", pady=(2, 0))
        self._button(f1, "Find candidates", self.do_harvest).grid(
            row=10, column=0, columnspan=3, sticky="e", pady=(6, 0))

        # step 2
        f2 = self._step_frame(
            steps, "2. Verify candidates (Wikidata)",
            "Checks waiting candidates against the paper and author items (read from QLever in "
            "bulk) and OpenAlex. Those that pass become verified matches. Writes no commands.")
        ttk.Label(f2, text="Papers to verify (0 = all)").grid(row=1, column=0, sticky="w", pady=2)
        self._entry(f2, "process_max_papers").grid(row=1, column=1, sticky="w", padx=6)
        self._button(f2, "Verify candidates", self.do_process).grid(
            row=10, column=0, columnspan=3, sticky="e", pady=(6, 0))

        # step 3
        f3 = self._step_frame(
            steps, "3. Write QuickStatements",
            "Re-checks the chosen matches live on Wikidata and writes commands for those that "
            "still pass. Matches now on Wikidata are marked applied.")
        f3.columnconfigure(1, weight=1)
        self.gen_select = tk.StringVar(value=self.gui.get("gen_select", "new"))
        ttk.Radiobutton(f3, text="Not yet written", variable=self.gen_select,
                        value="new").grid(row=1, column=0, columnspan=3, sticky="w")
        ttk.Radiobutton(f3, text="Written, not on Wikidata yet", variable=self.gen_select,
                        value="written").grid(row=2, column=0, columnspan=3, sticky="w")
        row = ttk.Frame(f3)
        row.grid(row=3, column=0, columnspan=3, sticky="w", padx=(22, 0))
        ttk.Label(row, text="at least").pack(side="left")
        self._entry(row, "gen_older_than", 3).pack(side="left", padx=3)
        ttk.Label(row, text="days old").pack(side="left")
        ttk.Radiobutton(f3, text="From file", variable=self.gen_select,
                        value="file").grid(row=4, column=0, sticky="w")
        self.gen_file = tk.StringVar()
        self.gen_files = {}
        self.gen_file_box = ttk.Combobox(f3, textvariable=self.gen_file, state="readonly",
                                         width=12)
        self.gen_file_box.grid(row=4, column=1, columnspan=2, sticky="ew", padx=(4, 0), pady=1)
        self.gen_file_box.bind("<<ComboboxSelected>>", lambda e: self.gen_select.set("file"))
        ttk.Label(f3, text="Papers (0 = all)").grid(row=5, column=0, sticky="w", pady=(4, 0))
        self._entry(f3, "gen_max_papers", 6).grid(row=5, column=1, sticky="w", padx=(4, 0),
                                                  pady=(4, 0))
        self.gen_check_only = tk.BooleanVar(value=bool(self.gui.get("gen_check_only")))
        ttk.Checkbutton(f3, text="Re-check only (no file)", variable=self.gen_check_only).grid(
            row=6, column=0, columnspan=3, sticky="w")
        bottom = ttk.Frame(f3)
        bottom.grid(row=10, column=0, columnspan=3, sticky="ew", pady=(6, 0))
        self._button(bottom, "Write QuickStatements", self.do_generate).pack(side="right")
        self.style_text = tk.StringVar()
        self._autowrap(ttk.Label(bottom, textvariable=self.style_text, style="Muted.TLabel")).pack(
            side="left", fill="x", expand=True, padx=(0, 6))

        self._step_frames = (f1, f2, f3)
        self._steps_mode = None
        self._layout_steps(1000)
        steps.bind("<Configure>", lambda e: self._layout_steps(e.width))

        # counts between the steps
        self.pipeline_text = tk.StringVar(value="")
        self._autowrap(ttk.Label(tab, textvariable=self.pipeline_text, style="Muted.TLabel")).pack(
            fill="x", pady=(4, 0))

        # long run: groups that flow onto more lines when the window is narrow
        long_ = ttk.LabelFrame(tab, text="Long run: repeats step 1 and/or 2 until a time limit "
                                         "(never step 3)", padding=(8, 2, 8, 6))
        long_.pack(fill="x", pady=(6, 0))
        flow = Flow(long_)
        flow.pack(fill="x")
        g = ttk.Frame(flow)
        ttk.Label(g, text="Repeat:").pack(side="left")
        self.long_find = tk.BooleanVar(value=bool(self.gui.get("long_find", True)))
        self.long_verify = tk.BooleanVar(value=bool(self.gui.get("long_verify", True)))
        ttk.Checkbutton(g, text="1. Find", variable=self.long_find).pack(side="left", padx=(4, 0))
        ttk.Checkbutton(g, text="2. Verify", variable=self.long_verify).pack(side="left", padx=4)
        flow.add(g)
        self.long_mode = tk.StringVar(value=self.gui.get("long_mode", "hours"))
        g = ttk.Frame(flow)
        ttk.Label(g, text="Stop:").pack(side="left")
        ttk.Radiobutton(g, text="after", variable=self.long_mode,
                        value="hours").pack(side="left", padx=(4, 0))
        self._entry(g, "long_hours", 4).pack(side="left", padx=2)
        ttk.Label(g, text="h").pack(side="left")
        ttk.Radiobutton(g, text="at", variable=self.long_mode,
                        value="until").pack(side="left", padx=(10, 0))
        self._entry(g, "long_until", 6).pack(side="left", padx=2)
        ttk.Radiobutton(g, text="when nothing is left", variable=self.long_mode,
                        value="none").pack(side="left", padx=(10, 0))
        flow.add(g)
        for key, before, after, width in [
                ("long_orcids", "ORCIDs per cycle", "", 6),
                ("long_refresh_days", "Re-download ORCID list if older than", "days", 4),
                ("long_outage_wait", "After an outage, wait", "min", 4)]:
            g = ttk.Frame(flow)
            ttk.Label(g, text=before).pack(side="left")
            self._entry(g, key, width).pack(side="left", padx=3)
            if after:
                ttk.Label(g, text=after).pack(side="left")
            flow.add(g)
        flow.add(self._button(flow, "Start long run", self.do_longrun))

        # tools + stop
        tools = ttk.Frame(tab, padding=(0, 6, 0, 2))
        tools.pack(fill="x")
        self.stop_btn = ttk.Button(tools, text="Stop", command=self.do_stop,
                                   style="Stop.TButton", state="disabled")
        self.stop_btn.pack(side="right")
        tool_flow = Flow(tools, pady=4)
        tool_flow.pack(side="left", fill="x", expand=True)
        tool_flow.add(self._button(tool_flow, "Stats", self.do_stats))
        tool_flow.add(self._button(tool_flow, "Export logs", self.do_export))
        tool_flow.add(self._button(tool_flow, "Name self-test", self.do_selftest))
        tool_flow.add(ttk.Button(tool_flow, text="Open output folder", command=self.open_output))
        tool_flow.add(ttk.Button(tool_flow, text="Clear log", command=self.clear_log))

        # progress
        prog = ttk.Frame(tab)
        prog.pack(fill="x", pady=(2, 4))
        # long runs: progress over every ORCID that needs searching (shown when used)
        self.overall = ttk.Frame(prog)
        self.overall_text = tk.StringVar(value="")
        self._autowrap(ttk.Label(self.overall, textvariable=self.overall_text,
                                 style="Muted.TLabel", justify="left")).pack(fill="x")
        self.overall_bar = ttk.Progressbar(self.overall, mode="determinate", maximum=1)
        self.overall_bar.pack(fill="x", pady=(0, 4))
        self.prog_text = tk.StringVar(value="")
        self.prog_label = ttk.Label(prog, textvariable=self.prog_text, style="Muted.TLabel")
        self.prog_label.pack(anchor="w")
        self.prog_bar = ttk.Progressbar(prog, mode="determinate", maximum=1)
        self.prog_bar.pack(fill="x")

        # log: takes whatever height is left
        logf = ttk.Frame(tab)
        logf.pack(fill="both", expand=True)
        self.log = tk.Text(logf, wrap="word", height=3, width=40, borderwidth=1, relief="solid",
                           font=("Consolas" if sys.platform.startswith("win") else "TkFixedFont", 10))
        sb = ttk.Scrollbar(logf, command=self.log.yview)
        self.log.configure(yscrollcommand=sb.set, state="disabled")
        self.log.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")

    def refresh_overview(self):
        """Update the counts between the steps, the file list and the style note."""
        self.style_text.set(
            "Style: " + ("QS3 workaround" if self.setting_vars["QS3_SWITCH_WORKAROUND"].get()
                         else "SWITCH") + " (see Settings)")
        try:
            db = L.open_db()
            q = lambda sql: db.execute(sql).fetchone()[0]  # noqa: E731
            pending = q("SELECT COUNT(*) FROM candidates WHERE status='pending'")
            new = q("SELECT COUNT(*) FROM candidates WHERE outcome='verified' AND written_at IS NULL")
            written = q("SELECT COUNT(*) FROM candidates WHERE outcome='verified' "
                        "AND written_at IS NOT NULL")
            applied = q("SELECT COUNT(*) FROM candidates WHERE outcome='applied'")
            files = L.written_files(db)
            db.close()
        except Exception as e:  # database busy or unreadable: leave the old values
            self.pipeline_text.set(f"(could not read the database: {e})")
            return
        self.pipeline_text.set(
            f"Waiting for step 2: {pending:,} candidates.   Waiting for step 3: {new:,} "
            f"matches.   Written, not yet seen on Wikidata: {written:,}.   Applied: {applied:,}.")
        self.gen_files = {f"{name}   ({still} of {n} still verified)": name
                          for name, n, still, when in files}
        current = self.gen_file.get()
        self.gen_file_box.configure(values=list(self.gen_files))
        if current not in self.gen_files:
            self.gen_file.set("")

    def _build_settings(self, tab):
        canvas = tk.Canvas(tab, highlightthickness=0, borderwidth=0)
        sb = ttk.Scrollbar(tab, command=canvas.yview)
        inner = ttk.Frame(canvas, padding=10)
        inner.bind("<Configure>", lambda e: canvas.configure(scrollregion=canvas.bbox("all")))
        win = canvas.create_window((0, 0), window=inner, anchor="nw")
        canvas.bind("<Configure>", lambda e: canvas.itemconfigure(win, width=e.width))
        canvas.configure(yscrollcommand=sb.set)
        canvas.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        self.settings_canvas = canvas

        def wheel(e):
            canvas.yview_scroll(int(-e.delta / 120) if e.delta else (1 if e.num == 5 else -1), "units")
        canvas.bind("<Enter>", lambda e: (canvas.bind_all("<MouseWheel>", wheel),
                                          canvas.bind_all("<Button-4>", wheel),
                                          canvas.bind_all("<Button-5>", wheel)))
        canvas.bind("<Leave>", lambda e: (canvas.unbind_all("<MouseWheel>"),
                                          canvas.unbind_all("<Button-4>"),
                                          canvas.unbind_all("<Button-5>")))

        for group, items in SETTINGS_LAYOUT:
            lf = ttk.LabelFrame(inner, text=group, padding=10)
            lf.pack(fill="x", pady=(0, 10))
            lf.columnconfigure(0, minsize=170)
            lf.columnconfigure(2, weight=1)
            for row, (name, label, hint) in enumerate(items):
                default = L.DEFAULTS[name]
                if isinstance(default, bool):
                    var = tk.BooleanVar()
                    ttk.Checkbutton(lf, text=label, variable=var).grid(
                        row=row, column=0, columnspan=2, sticky="w", pady=2)
                else:
                    var = tk.StringVar()
                    ttk.Label(lf, text=label).grid(row=row, column=0, sticky="w", pady=2)
                    width = 8 if isinstance(default, (int, float)) else 30
                    show = "*" if name.endswith(("TOKEN", "API_KEY")) else ""
                    ttk.Entry(lf, textvariable=var, width=width, show=show).grid(
                        row=row, column=1, sticky="w", padx=(0, 10))
                self._autowrap(ttk.Label(lf, text=hint, style="Muted.TLabel")).grid(
                    row=row, column=2, sticky="ew")
                self.setting_vars[name] = var

        btns = ttk.Frame(inner)
        btns.pack(fill="x")
        ttk.Button(btns, text="Save settings", command=self.save_settings_clicked).pack(side="left")
        ttk.Button(btns, text="Undo changes", command=self.load_setting_fields).pack(side="left", padx=6)
        ttk.Button(btns, text="Restore defaults", command=self.restore_defaults).pack(side="left")
        ttk.Checkbutton(btns, text="Dark theme", variable=self.dark,
                        command=self.toggle_theme).pack(side="right")

    # ------------------------------------------------------------------ theme
    def apply_theme(self):
        p = PALETTES[self.dark.get()]
        s = self.style
        s.configure(".", background=p["bg"], foreground=p["fg"], fieldbackground=p["field"],
                    bordercolor=p["border"], lightcolor=p["bg"], darkcolor=p["bg"],
                    troughcolor=p["field"], selectbackground=p["select"],
                    selectforeground=p["fg"], insertcolor=p["fg"], focuscolor=p["accent"])
        s.configure("TLabel", background=p["bg"], foreground=p["fg"])
        s.configure("Muted.TLabel", foreground=p["muted"])
        s.configure("Title.TLabel", font=("TkDefaultFont", 13, "bold"))
        s.configure("TLabelframe", background=p["bg"], bordercolor=p["border"])
        s.configure("TLabelframe.Label", background=p["bg"], foreground=p["fg"])
        s.configure("TButton", background=p["button"], foreground=p["fg"], padding=(10, 4))
        s.map("TButton", background=[("disabled", p["bg"]), ("active", p["button_active"])],
              foreground=[("disabled", p["disabled"])])
        s.configure("Stop.TButton", foreground="#ffffff", background="#b33a3a")
        s.map("Stop.TButton", background=[("disabled", p["bg"]), ("active", "#c94a4a")],
              foreground=[("disabled", p["disabled"])])
        s.configure("TEntry", fieldbackground=p["field"], foreground=p["fg"])
        s.map("TEntry", fieldbackground=[("disabled", p["bg"])])
        for w in ("TCheckbutton", "TRadiobutton"):
            s.configure(w, background=p["bg"], foreground=p["fg"], indicatorbackground=p["field"],
                        indicatorforeground=p["fg"])
            s.map(w, background=[("active", p["bg"])],
                  indicatorbackground=[("selected", p["accent"]), ("active", p["field"])])
        s.configure("TNotebook", background=p["bg"], bordercolor=p["border"])
        s.configure("TNotebook.Tab", background=p["button"], foreground=p["fg"],
                    padding=(12, 3, 12, 3))
        # clam's own map gives the selected tab less padding than the others;
        # replace it so the selected tab is the larger one
        s.map("TNotebook.Tab", background=[("selected", p["bg"])],
              padding=[("selected", (12, 6, 12, 3))],
              lightcolor=[("selected", p["bg"]), ("!selected", p["button"])])
        s.configure("TCombobox", fieldbackground=p["field"], foreground=p["fg"],
                    background=p["button"], arrowcolor=p["fg"])
        s.map("TCombobox", fieldbackground=[("readonly", p["field"])],
              foreground=[("readonly", p["fg"])],
              selectbackground=[("readonly", p["field"])],
              selectforeground=[("readonly", p["fg"])])
        self.option_add("*TCombobox*Listbox.background", p["field"])
        self.option_add("*TCombobox*Listbox.foreground", p["fg"])
        self.option_add("*TCombobox*Listbox.selectBackground", p["select"])
        self.option_add("*TCombobox*Listbox.selectForeground", p["fg"])
        s.configure("Horizontal.TProgressbar", background=p["accent"], troughcolor=p["field"])
        s.configure("Vertical.TScrollbar", background=p["button"], troughcolor=p["bg"],
                    arrowcolor=p["fg"])
        self.configure(background=p["bg"])
        self.settings_canvas.configure(background=p["bg"])
        self.log.configure(background=p["field"], foreground=p["fg"], insertbackground=p["fg"],
                           selectbackground=p["select"], highlightbackground=p["border"])

    def toggle_theme(self):
        self.apply_theme()
        self.gui["dark"] = self.dark.get()
        self._save_gui_only()

    # ------------------------------------------------------------------ settings
    def load_setting_fields(self):
        for name, var in self.setting_vars.items():
            v = getattr(L, name)
            var.set(v if isinstance(v, bool) else str(v))

    def restore_defaults(self):
        if messagebox.askyesno("Restore defaults", "Reset every setting to its default?\n"
                               "(Not saved until you press Save settings.)"):
            for name, var in self.setting_vars.items():
                d = L.DEFAULTS[name]
                var.set(d if isinstance(d, bool) else str(d))

    def read_setting_fields(self):
        """Validate all fields; returns {name: value} or raises ValueError."""
        out, bad = {}, []
        for group, items in SETTINGS_LAYOUT:
            for name, label, _ in items:
                try:
                    out[name] = L.coerce_setting(name, self.setting_vars[name].get())
                except ValueError:
                    bad.append(f"{label} ({group})")
        if bad:
            raise ValueError("These settings are not valid numbers:\n  " + "\n  ".join(bad))
        return out

    def collect_gui(self):
        for k, var in self.gui_vars.items():
            self.gui[k] = var.get().strip()
        self.gui["long_mode"] = self.long_mode.get()
        self.gui["long_find"] = self.long_find.get()
        self.gui["long_verify"] = self.long_verify.get()
        self.gui["gen_select"] = self.gen_select.get()
        self.gui["harvest_source"] = self.harvest_source.get()
        self.gui["gen_check_only"] = self.gen_check_only.get()
        self.gui["dark"] = self.dark.get()

    def save_all(self, quiet=True):
        """Apply and save settings + window values. Returns False on bad input."""
        try:
            values = self.read_setting_fields()
        except ValueError as e:
            messagebox.showerror("Settings", str(e))
            return False
        L.apply_settings(values)
        self.collect_gui()
        try:
            L.save_settings(extra={"gui": self.gui})
        except OSError as e:
            messagebox.showerror("Settings", f"Could not save {L.SETTINGS_FILE}:\n{e}")
            return False
        if not quiet:
            self.log_line(f"Settings saved to {os.path.abspath(L.SETTINGS_FILE)}")
        return True

    def _save_gui_only(self):
        try:
            L.save_settings(extra={"gui": self.gui})
        except OSError:
            pass

    def save_settings_clicked(self):
        if self.worker and self.worker.is_alive():
            messagebox.showinfo("Settings", "Settings can't be changed while a job runs. "
                                "Stop it first, or save after it finishes.")
            return
        self.save_all(quiet=False)
        self.refresh_overview()

    # ------------------------------------------------------------------ helpers
    def int_field(self, key, label, minimum=0):
        try:
            v = int(self.gui_vars[key].get().strip())
            if v < minimum:
                raise ValueError
            return v
        except ValueError:
            messagebox.showerror("Input", f"'{label}' must be a whole number"
                                 + (f" of at least {minimum}." if minimum else "."))
            return None

    def log_line(self, text):
        self._append(text + "\n")

    def _append(self, text):
        self.log.configure(state="normal")
        at_end = self.log.yview()[1] > 0.98
        self.log.insert("end", text)
        # keep the log from growing forever during long runs
        lines = int(self.log.index("end-1c").split(".")[0])
        if lines > 5000:
            self.log.delete("1.0", f"{lines - 4000}.0")
        if at_end:
            self.log.see("end")
        self.log.configure(state="disabled")

    def clear_log(self):
        self.log.configure(state="normal")
        self.log.delete("1.0", "end")
        self.log.configure(state="disabled")

    def open_output(self):
        path = L.ensure_dir(L.output_dir())
        try:
            if sys.platform.startswith("win"):
                os.startfile(path)  # noqa
            elif sys.platform == "darwin":
                subprocess.Popen(["open", path])
            else:
                subprocess.Popen(["xdg-open", path])
        except Exception as e:
            messagebox.showinfo("Output folder", f"{path}\n\n({e})")

    # ------------------------------------------------------------------ jobs
    def start(self, name, fn, needs_config=True):
        if self.worker and self.worker.is_alive():
            return
        if not self.save_all():
            return
        if needs_config:
            try:
                L.check_config()
            except L.UserError as e:
                messagebox.showerror("Settings needed", str(e))
                return
        L.STOP.clear()
        self.job_name, self.started_at = name, datetime.now()
        for b in self.run_buttons:
            b.configure(state="disabled")
        self.stop_btn.configure(state="normal")
        self.overall.pack_forget()      # shown again by a long run that searches ORCIDs
        # until the job reports progress, show that it is busy
        self._prog_base, self._prog_at = "Starting", time.time()
        self.prog_text.set(self._prog_base)
        self.prog_bar.configure(mode="indeterminate", value=0)
        self.log_line(f"\n--- {name} started {self.started_at:%Y-%m-%d %H:%M} ---")
        self.worker = threading.Thread(target=self._run_job, args=(fn,), daemon=True)
        self.worker.start()

    def _run_job(self, fn):
        try:
            fn()
        except L.UserError as e:
            print(f"Problem: {e}")
        except L.StopRequested as e:
            print(f"Stopped ({e}). Progress so far is saved.")
        except L.ServiceError as e:
            print(f"Stopped: {e}\nProgress so far is saved; try again later.")
        except Exception:
            print("Unexpected error:\n" + traceback.format_exc())
        finally:
            self.q.put(("done",))

    def do_stop(self):
        if self.worker and self.worker.is_alive():
            L.STOP.set()
            self.stop_btn.configure(state="disabled")
            self.status.set(f"Stopping {self.job_name}... (finishing the current step)")

    def do_refresh(self):
        if messagebox.askyesno("Download ORCID list",
                               "This downloads about 2 million rows from QLever in one query "
                               "and replaces the current list. Continue?"):
            self.start("Download ORCID list", lambda: L.cmd_refresh_orcids(L.types_ns()))

    def choose_dump(self):
        start = self.gui_vars["harvest_dump"].get().strip()
        folder = filedialog.askdirectory(
            parent=self, title="Folder of the Crossref public data file",
            initialdir=start if os.path.isdir(start) else None, mustexist=True)
        if folder:
            self.gui_vars["harvest_dump"].set(os.path.normpath(folder))
            self.harvest_source.set("dump")

    def do_harvest(self):
        if self.harvest_source.get() == "dump":
            path = self.gui_vars["harvest_dump"].get().strip()
            if not path:
                self.choose_dump()
                path = self.gui_vars["harvest_dump"].get().strip()
                if not path:
                    return
            if not os.path.exists(path):
                messagebox.showerror("Data file", f"Not found:\n{path}")
                return
            self.start("1. Find candidates (data file)",
                       lambda: L.cmd_scan_dump(L.types_ns(path=path)), needs_config=False)
            return
        n = self.int_field("harvest_orcids", "ORCIDs to search", 1)
        if n is not None:
            self.start("1. Find candidates", lambda: L.cmd_harvest(L.types_ns(orcids=n)))

    def do_process(self):
        n = self.int_field("process_max_papers", "Papers to verify")
        if n is not None:
            self.start("2. Verify candidates", lambda: L.cmd_verify(L.types_ns(max_papers=n)))

    def do_generate(self):
        select = self.gen_select.get()
        older = self.int_field("gen_older_than", "Older than (days)")
        n = self.int_field("gen_max_papers", "Papers")
        if older is None or n is None:
            return
        name = ""
        if select == "file":
            name = self.gen_files.get(self.gen_file.get(), "")
            if not name:
                messagebox.showerror("Input", "Choose the earlier file whose matches should "
                                              "be written again.")
                return
        args = L.types_ns(select=select, file=name, older_than=older, max_papers=n,
                          check_only=self.gen_check_only.get())
        self.start("3. Write QuickStatements" if not args.check_only else "3. Re-check matches",
                   lambda: L.cmd_generate(args))

    def do_longrun(self):
        mode = self.long_mode.get()
        hours = until = None
        if mode == "hours":
            try:
                hours = float(self.gui_vars["long_hours"].get())
                if hours <= 0:
                    raise ValueError
            except ValueError:
                messagebox.showerror("Input", "Hours must be a number above 0.")
                return
        elif mode == "until":
            until = self.gui_vars["long_until"].get().strip()
            try:
                L.parse_deadline(until=until)
            except L.UserError as e:
                messagebox.showerror("Input", str(e))
                return
        steps = [name for name, var in (("harvest", self.long_find),
                                        ("verify", self.long_verify)) if var.get()]
        if not steps:
            messagebox.showerror("Input", "Tick at least one step for the long run.")
            return
        n = self.int_field("long_orcids", "ORCIDs per cycle", 1)
        rd = self.int_field("long_refresh_days", "Download ORCID list first if older than")
        ow = self.int_field("long_outage_wait", "Outage wait", 1)
        if None in (n, rd, ow):
            return
        args = L.types_ns(hours=hours, until=until, orcids=n, refresh_days=rd, outage_wait=ow,
                          steps=steps)
        self.start("Long run", lambda: L.cmd_longrun(args))
        if self.worker and self.worker.is_alive():
            self.log_line("Keep this computer from sleeping while the long run is going "
                          "(it pauses while asleep). You can press Stop at any time.")

    def do_stats(self):
        self.start("Stats", lambda: L.cmd_stats(None), needs_config=False)

    def do_export(self):
        self.start("Export logs", lambda: L.cmd_export_logs(None), needs_config=False)

    def do_selftest(self):
        self.start("Name self-test", lambda: L.cmd_selftest(None), needs_config=False)

    # ------------------------------------------------------------------ queue
    def poll(self):
        latest_progress = latest_overall = None
        texts = []
        try:
            while True:
                item = self.q.get_nowait()
                if item[0] == "log":
                    texts.append(item[1])
                elif item[0] == "progress":
                    latest_progress = item[1:]
                elif item[0] == "overall":
                    latest_overall = item[1:]
                elif item[0] == "done":
                    if texts:
                        self._append("".join(texts))
                        texts = []
                    self.job_finished()
        except queue.Empty:
            pass
        if texts:
            self._append("".join(texts))
        if latest_overall:
            text, done, total = latest_overall
            self.overall_text.set(text)
            self.overall_bar.configure(maximum=max(total, 1), value=min(done, total))
            if not self.overall.winfo_ismapped():
                self.overall.pack(fill="x", before=self.prog_label)
        now = time.time()
        if latest_progress:
            desc, n, total, unit, postfix = latest_progress
            if total:
                self.prog_bar.configure(mode="determinate", maximum=max(total, 1), value=n)
                txt = f"{desc}: {n:,} / {total:,} {unit}"
            else:
                self.prog_bar.configure(mode="indeterminate")
                txt = f"{desc}: {n:,} {unit}" if n else f"{desc}..."
            self._prog_base = txt + (f"   ({postfix})" if postfix else "")
            self._prog_at = now
            self.prog_text.set(self._prog_base)
        running = self.worker is not None and self.worker.is_alive()
        if running:
            # loading indicator: the bar keeps moving when the job can't measure
            # its progress, and a quiet phase shows how long it has been busy
            if str(self.prog_bar.cget("mode")) == "indeterminate":
                self.prog_bar.step(3)
            quiet = now - self._prog_at
            if self._prog_at and quiet >= 3:
                self.prog_text.set(f"{self._prog_base}   (working... {int(quiet)}s)")
        if running and self.started_at:
            mins = int((datetime.now() - self.started_at).total_seconds() // 60)
            if not L.STOP.is_set():
                self.status.set(f"Running: {self.job_name} (started {self.started_at:%H:%M}, "
                                f"{mins // 60} h {mins % 60:02d} min)")
        self.after(150, self.poll)

    def job_finished(self):
        for b in self.run_buttons:
            b.configure(state="normal")
        self.stop_btn.configure(state="disabled")
        self.prog_bar.configure(mode="determinate")
        self._prog_at = 0.0
        self.prog_text.set(self._prog_base)
        if self.started_at:
            self.log_line(f"--- {self.job_name} finished {datetime.now():%H:%M} ---")
        self.status.set(f"Idle (last job: {self.job_name}, finished {datetime.now():%H:%M})")
        self.worker = None
        self.refresh_overview()

    def on_close(self):
        if self.worker and self.worker.is_alive():
            if not messagebox.askyesno("Quit", f"{self.job_name} is still running. Stop it and quit?\n"
                                       "Progress so far is saved."):
                return
            L.STOP.set()
            self.worker.join(timeout=5)
        self.collect_gui()
        self._save_gui_only()
        sys.stdout, sys.stderr = sys.__stdout__, sys.__stderr__
        self.destroy()


if __name__ == "__main__":
    App().mainloop()

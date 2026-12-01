"""
esn-activity: register an ESN section event on activities.esn.org from an event folder.

Event folder:
    pub-crawl/
        event.txt         the event copy exactly as published (Italian is fine)
        jupiter_...xlsx   Jupiter subscription export (or any participants .csv)
        notes.md          optional: your feedback, used for the "results" fields
        main.jpg + 2 more photos for the photo script (scripts/activities)

    esn-activity config               one time: set your section, city, photo script
    esn-activity login                one time: log in, the browser profile is kept
    esn-activity fill pub-crawl/      Claude works out every field -> you review event.yaml
                                      -> photos processed -> form filled -> you click Save
    esn-activity fill pub-crawl/ -v 8          say there were 8 volunteers (otherwise asked)
    esn-activity fill pub-crawl/ -- -y 70      options after -- go to `activities`
    esn-activity prepare pub-crawl/   only generate event.yaml
    esn-activity schema               list every option label the form accepts

Install: pip install .   then: playwright install chromium
"""
from __future__ import annotations

import argparse
import csv
import difflib
import json
import os
import shlex
import re
import subprocess
import sys
import time
from pathlib import Path

import yaml
from playwright.sync_api import Page, sync_playwright, TimeoutError as PWTimeout

BASE = "https://activities.esn.org"
APP_DIR = Path(os.environ.get("ESN_ACTIVITY_HOME", Path.home() / ".local/share/esn-activity"))
CONFIG_FILE = Path(os.environ.get("ESN_ACTIVITY_CONFIG", Path.home() / ".config/esn-activity/config.yaml"))
DEFAULT_CONFIG = {
    "section": "",                     # e.g. "ESN Perugia", as shown in the Organiser dropdown
    "city": "",                        # default city for event locations, e.g. "Perugia"
    "province": "",                    # default province/region code, e.g. "PG"
    "country_code": "IT",              # default country (ISO 2-letter)
    "activity_type": "physical-activity",  # the /add/<type> form to use
    "image_command": "activities",     # photo script, run inside the event folder (see scripts/)
    "browser": "chrome",               # "chrome": your real Chrome (passes Cloudflare); "playwright": bundled Chromium
    "cdp_url": "http://127.0.0.1:9222",  # DevTools port of that Chrome
    "chrome_path": "",                 # only if Chrome isn't found automatically
}


def load_config() -> dict:
    cfg = dict(DEFAULT_CONFIG)
    if CONFIG_FILE.exists():
        cfg.update(yaml.safe_load(CONFIG_FILE.read_text(encoding="utf-8")) or {})
    return cfg


CFG = load_config()
DEFAULT_TYPE = CFG["activity_type"]
PROFILE_DIR = APP_DIR / "browser-profile"
SCHEMA_CACHE = APP_DIR / "schema.json"
P = "field_ct_act_"  # Drupal field prefix used by every field on the form

CHECKBOX_FIELDS = ["objectives", "types", "target_audience", "how_event_financed"]
SELECT_FIELDS = {"initiative": "initiative", "project": "project", "currency": "part_fee_currency"}
RATING = {"n/a": 0, "n a": 0, "na": 0, "none": 0, "0": 0, "low": 1, "1": 1, "medium": 2, "2": 2, "high": 3, "3": 3}

TEXT_SECTIONS = {  # markdown heading in event.md -> yaml key -> form textarea
    "goal": "goal_activity",
    "description": "description",
    "positive aspects": "res_pos_aspect",
    "negative aspects": "res_neg_aspect",
    "room for improvement": "res_room_improve",
    "accessibility actions": "actions_meet_access",
}


# --------------------------------------------------------------------------- utils

def die(msg: str) -> None:
    print(f"error: {msg}", file=sys.stderr)
    sys.exit(1)


def norm(s: str) -> str:
    s = s.lower().replace("&", " and ")
    return re.sub(r"[^a-z0-9]+", " ", s).strip()


def best_match(wanted: str, options: dict[str, str], what: str) -> str:
    """options: label -> value. Returns the value whose label best matches `wanted`."""
    w = norm(str(wanted))
    by_norm = {norm(lbl): val for lbl, val in options.items() if lbl.strip()}
    if w in by_norm:
        return by_norm[w]
    if str(wanted) in options.values():  # raw value given
        return str(wanted)
    contains = [k for k in by_norm if w and (w in k or k in w)]
    if len(contains) == 1:
        return by_norm[contains[0]]
    close = difflib.get_close_matches(w, list(by_norm), n=1, cutoff=0.6)
    if close:
        return by_norm[close[0]]
    labels = "\n  - ".join(l for l in options if l.strip())
    die(f'no {what} option matches "{wanted}". Valid options:\n  - {labels}')


def md_to_html(text: str) -> str:
    text = text.strip()
    if not text:
        return ""
    try:
        import markdown
        return markdown.markdown(text)
    except ImportError:
        paras = [p.strip().replace("\n", "<br>") for p in re.split(r"\n\s*\n", text) if p.strip()]
        return "".join(f"<p>{p}</p>" for p in paras)


# --------------------------------------------------------------------------- event data

def read_event(folder: Path, use_yaml: bool = True) -> dict:
    """Read the event copy (event.md / event.txt) and merge event.yaml over it.

    The copy is passed to Claude as-is. Optional extras in the same file:
    YAML front matter (fixed values), and a "## Notes" section with your own
    feedback (what went well/badly), which Claude uses for the results fields.
    """
    data: dict = {}
    cands = [folder / "event.md", folder / "event.txt"] + sorted(
        p for p in [*folder.glob("*.md"), *folder.glob("*.txt")]
        if p.name.lower() not in ("notes.md", "readme.md", "alt-texts.txt"))
    src = next((p for p in cands if p.exists()), None)
    body = ""
    if src:
        raw = src.read_text(encoding="utf-8")
        m = re.match(r"^---\s*\n(.*?)\n---\s*\n(.*)$", raw, re.S)
        if m:
            data.update(yaml.safe_load(m.group(1)) or {})
            body = m.group(2)
        else:
            body = raw
    # pull out "## Notes" and the hand-written result sections, the rest is the copy
    parts = re.split(r"^#{1,3}\s+(notes|goal|positive aspects|negative aspects|room for improvement|accessibility actions)\s*$",
                     body, flags=re.M | re.I)
    copy = parts[0]
    for i in range(1, len(parts), 2):
        head, text = norm(parts[i]), parts[i + 1].strip()
        if head == "notes":
            data["_notes"] = text
        elif head in TEXT_SECTIONS:
            data.setdefault(TEXT_SECTIONS[head], text)
    data["_copy"] = copy.strip()

    y = folder / "event.yaml"
    if use_yaml and y.exists():
        data.update(yaml.safe_load(y.read_text(encoding="utf-8")) or {})
    return data


def find_participants_file(folder: Path, cfg: dict) -> Path | None:
    if cfg.get("file"):
        return folder / cfg["file"]
    for pat in ("jupiter*subscription*.xlsx", "*.xlsx", "participants.csv", "*.csv"):
        hits = sorted(folder.glob(pat))
        if hits:
            return hits[0]
    return None


def load_participants(path: Path) -> tuple[list[dict], dict]:
    """Return (participant rows, event info). Handles Jupiter subscription exports and plain CSVs."""
    if path.suffix.lower() in (".xlsx", ".xlsm"):
        import openpyxl
        wb = openpyxl.load_workbook(path, data_only=True)

        def sheet_rows(ws):
            vals = [r for r in ws.iter_rows(values_only=True) if any(v not in (None, "") for v in r)]
            if not vals:
                return []
            head = [str(h or "").strip() for h in vals[0]]
            return [{h: ("" if v is None else str(v)) for h, v in zip(head, r)} for r in vals[1:]]

        names = {ws.title.upper(): ws for ws in wb.worksheets}
        event = (sheet_rows(names["EVENT"]) or [{}])[0] if "EVENT" in names else {}
        # Jupiter: one sheet per subscription status; only CONFIRMED + APPROVED took part
        wanted = [s for s in ("CONFIRMED", "APPROVED") if s in names]
        sheets = [names[s] for s in wanted] or [ws for t, ws in names.items() if t != "EVENT"][:1]
        rows = [r for ws in sheets for r in sheet_rows(ws)]
        return rows, event
    text = path.read_text(encoding="utf-8-sig")
    dialect = csv.Sniffer().sniff(text.splitlines()[0], delimiters=",;\t")
    return list(csv.DictReader(text.splitlines(), dialect=dialect)), {}


def count_participants(folder: Path, cfg: dict) -> tuple[dict, dict]:
    """Count participants locally (rows never leave this machine). Returns (counts, event info).

    Default rules (override in event.yaml under `participants:`):
      - paid events: only rows that paid (yes/no column like "Partecipazione"/"Fee") are counted
      - role other than PARTICIPANT, or kind ESNER/NEWBIE/VOLUNTEER/BOARD/STAFF -> volunteer
      - kind LOCAL/ITALIAN -> local student, everyone else -> international student
    """
    cfg = cfg or {}
    path = find_participants_file(folder, cfg)
    if not path or not path.exists():
        return {}, {}
    rows, event = load_participants(path)
    rows = [r for r in rows if any((v or "").strip() for v in r.values())]
    if not rows:
        return {}, event
    headers = list(rows[0].keys())

    def col(key, pattern):
        explicit = cfg.get(key)
        if explicit:
            if explicit not in headers:
                die(f'column "{explicit}" not in {path.name}; columns: {headers}')
            return explicit
        return next((h for h in headers if h and re.search(pattern, h, re.I)), None)

    kind_col = col("kind_column", r"^kind$|^type$|tipo|category")
    role_col = col("role_column", r"^role$|ruolo")
    acc_col = col("access_column", r"accessib|special need|disab")
    yes = {"yes", "si", "sì", "true", "1", "x", "y"}
    no = {"no", "false", "0", "n", ""}
    vol_kinds = [k.lower() for k in cfg.get("volunteer_kinds",
                                            ["esner", "newbie", "volunteer", "board", "staff", "organi"])]
    local_kinds = [k.lower() for k in cfg.get("local_kinds", ["local", "italian", "italiano", "domestic"])]

    # Fee-paid column: the name changes per event ("Partecipazione", "Fee", "Quota", ...).
    # Pick a fee-ish header that is not the ESN membership fee and holds only yes/no values.
    att_col = cfg.get("paid_column")
    if att_col and att_col not in headers:
        die(f'column "{att_col}" not in {path.name}; columns: {headers}')
    if not att_col:
        for h in headers:
            if (h and re.search(r"partecip|quota|fee|paid|pagat|pagament|payment|ticket", h, re.I)
                    and not re.search(r"membership|tessera|esn ?card|associat", h, re.I)
                    and all((r.get(h) or "").strip().lower() in yes | no for r in rows)):
                att_col = h
                break

    total = len(rows)
    # On paid events, not having paid means not having come. Free events have no such
    # column (or nobody paid), and then everyone registered is counted.
    if att_col and cfg.get("attended_only", True):
        paid = [r for r in rows if (r.get(att_col) or "").strip().lower() in yes]
        if paid:
            rows = paid
    counts = {"local": 0, "international": 0, "coordinators": 0, "access_needs": 0}
    for r in rows:
        kind = (r.get(kind_col) or "").lower() if kind_col else ""
        role = (r.get(role_col) or "").lower() if role_col else ""
        if (role and role not in ("participant", "partecipante")) or any(k in kind for k in vol_kinds):
            counts["coordinators"] += 1
        elif any(k in kind for k in local_kinds):
            counts["local"] += 1
        else:
            counts["international"] += 1
        if acc_col:
            a = (r.get(acc_col) or "").strip().lower()
            if a and a not in {"no", "none", "n/a", "na", "-", "false", "0", "nessuna", "no."}:
                counts["access_needs"] += 1
    att = f", {len(rows)} paid ({att_col})" if att_col and len(rows) != total else ""
    print(f"participants: {path.name}: {total} registered{att} -> {counts['international']} international, "
          f"{counts['local']} local, {counts['coordinators']} volunteers in the list")
    return counts, event


# --------------------------------------------------------------------------- images

def prepare_images(folder: Path, reuse: bool, extra_args: list[str]) -> dict:
    """Run the user's `activities` script in the event folder and collect its output."""
    out = folder / "ESN_upload"
    if not (reuse and (out / "main_1920x460.jpg").exists()):
        cmd = [*shlex.split(CFG["image_command"]), *extra_args]
        print(f"running: {' '.join(cmd)}  (in {folder})")
        try:
            subprocess.run(cmd, cwd=folder, check=True)  # inherits stdin: its y/N prompt still works
        except FileNotFoundError:
            die(f"`{cmd[0]}` is not on your PATH (set image_command in {CONFIG_FILE})")
        except subprocess.CalledProcessError as e:
            die(f"`{cmd[0]}` failed with exit code {e.returncode}")

    main = out / "main_1920x460.jpg"
    gallery = sorted((out / "gallery").glob("*.jpg"))
    if not main.exists():
        die(f"{main} not found after running `{CFG['image_command']}`")

    alts: dict[str, str] = {}
    alt_file = out / "alt-texts.txt"
    if alt_file.exists():
        for line in alt_file.read_text(encoding="utf-8").splitlines():
            m = re.match(r"^\s*[`*\-]*\s*([\w./\-]+\.jpe?g)\s*[`*]*\s*:\s*(.+)$", line, re.I)
            if m:
                alts[Path(m.group(1)).name] = m.group(2).strip().strip('"')
    else:
        print("  warning: no alt-texts.txt; alt fields will be left empty")
    return {
        "main": (main, alts.get(main.name, "")),
        "gallery": [(g, alts.get(g.name, "")) for g in gallery],
    }


# --------------------------------------------------------------------------- browser

CHROME_PROFILE = APP_DIR / "chrome-profile"


def find_chrome() -> str:
    """Locate the user's normal Google Chrome (or Chromium/Edge/Brave) executable."""
    if CFG.get("chrome_path"):
        return CFG["chrome_path"]
    import shutil
    for name in ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser",
                 "brave-browser", "microsoft-edge"):
        if shutil.which(name):
            return shutil.which(name)
    for path in (
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        "/Applications/Chromium.app/Contents/MacOS/Chromium",
        "/Applications/Brave Browser.app/Contents/MacOS/Brave Browser",
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    ):
        if Path(path).exists():
            return path
    die(f"Google Chrome not found. Set chrome_path in {CONFIG_FILE}")


def cdp_alive(url: str) -> bool:
    import urllib.request
    try:
        with urllib.request.urlopen(f"{url}/json/version", timeout=2):
            return True
    except Exception:
        return False


def start_chrome(open_url: str | None = None) -> None:
    """Start the user's real Chrome as a normal browser with a dedicated profile.

    It is not driven by Playwright while you log in, so Cloudflare sees a normal
    browser and a human. The tool attaches to it later through the DevTools port.
    """
    url = CFG["cdp_url"]
    if cdp_alive(url):
        return
    port = url.rsplit(":", 1)[-1]
    CHROME_PROFILE.mkdir(parents=True, exist_ok=True)
    cmd = [find_chrome(), f"--remote-debugging-port={port}", f"--user-data-dir={CHROME_PROFILE}",
           "--no-first-run", "--no-default-browser-check"]
    if open_url:
        cmd.append(open_url)
    subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    for _ in range(40):
        if cdp_alive(url):
            return
        time.sleep(0.5)
    die(f"Chrome started but its DevTools port ({url}) does not answer. Close every window "
        f"of that Chrome profile and try again.")


class Browser:
    """A tab in your real Chrome (default), or a Playwright Chromium if browser: playwright."""

    def __init__(self, headless: bool = False):
        APP_DIR.mkdir(parents=True, exist_ok=True)
        self.pw = sync_playwright().start()
        self.mode = CFG.get("browser", "chrome")
        if self.mode == "playwright":
            self.ctx = self.pw.chromium.launch_persistent_context(
                str(PROFILE_DIR), headless=headless, viewport={"width": 1400, "height": 900})
            self.page = self.ctx.pages[0] if self.ctx.pages else self.ctx.new_page()
        else:
            start_chrome()
            self.browser = self.pw.chromium.connect_over_cdp(CFG["cdp_url"])
            self.ctx = self.browser.contexts[0]
            self.page = self.ctx.new_page()
            self.page.bring_to_front()

    def close(self):
        try:
            if self.mode == "playwright":
                self.ctx.close()
            elif not self.page.is_closed():
                self.page.close()  # only our tab; your Chrome stays open and logged in
        except Exception:
            pass
        finally:
            self.pw.stop()


def logged_in(page: Page) -> bool:
    return page.locator('a:has-text("Log out")').count() > 0


def open_form(page: Page, activity_type: str) -> None:
    page.goto(f"{BASE}/add/{activity_type}", wait_until="domcontentloaded")
    if page.locator('input[name="title[0][value]"]').count() == 0:
        die("form not found: you are probably logged out. Run `esn-activity login` first.")


def wait_ajax(page: Page, timeout: float = 60) -> None:
    """Wait for Drupal AJAX (jQuery) requests and throbbers to finish."""
    time.sleep(0.4)
    page.wait_for_function(
        "() => (!window.jQuery || jQuery.active === 0) && !document.querySelector('.ajax-progress')",
        timeout=timeout * 1000,
    )


def scrape_schema(page: Page) -> dict:
    schema = page.evaluate(
        r"""(P) => {
        const lab = e => ((document.querySelector(`label[for="${e.id}"]`) || {}).innerText || '').trim();
        const out = {checkboxes: {}, selects: {}, matrices: {}};
        for (const f of %s) {
            out.checkboxes[f] = {};
            document.querySelectorAll(`input[type=checkbox][name^="${P}${f}["]`)
                .forEach(e => out.checkboxes[f][lab(e)] = e.name);
        }
        for (const [k, f] of Object.entries(%s)) {
            const s = document.querySelector(`select[name="${P}${f}"]`);
            out.selects[k] = {};
            if (s) [...s.options].forEach(o => out.selects[k][o.text.trim()] = o.value);
        }
        document.querySelectorAll('input[type=radio]').forEach(r => {
            const m = r.name.match(/(accessible|environ_sust)-row-\d+$/);
            if (!m) return;
            const tr = r.closest('tr');
            const q = tr ? tr.querySelector('th,td').innerText.trim() : r.name;
            (out.matrices[m[1]] = out.matrices[m[1]] || {})[q] = r.name;
        });
        return out;
    }""" % (json.dumps(CHECKBOX_FIELDS), json.dumps(SELECT_FIELDS)),
        P,
    )
    SCHEMA_CACHE.write_text(json.dumps(schema, indent=2, ensure_ascii=False))
    return schema


def select_by_label(page: Page, field: str, wanted, options: dict | None = None, what: str | None = None):
    sel = page.locator(f'select[name="{field}"]')
    if options is None:
        options = {o["t"]: o["v"] for o in sel.evaluate("s => [...s.options].map(o => ({t: o.text.trim(), v: o.value}))")}
    sel.select_option(value=best_match(wanted, options, what or field))


def set_rich_text(page: Page, field: str, text: str) -> None:
    html = md_to_html(text)
    how = page.evaluate(
        """([name, html]) => {
            const ta = document.querySelector(`textarea[name="${name}"]`);
            if (!ta) return 'missing';
            const id = ta.getAttribute('data-ckeditor5-id');
            const inst = id && window.Drupal && Drupal.CKEditor5Instances && Drupal.CKEditor5Instances.get(id);
            if (inst) { inst.setData(html); inst.updateSourceElement && inst.updateSourceElement(); return 'ck'; }
            ta.value = html; ta.dispatchEvent(new Event('change', {bubbles: true})); return 'plain';
        }""",
        [field, html],
    )
    if how == "missing":
        print(f"  warning: text field {field} not found on the form")


def set_plain_text(page: Page, field: str, text: str) -> None:
    loc = page.locator(f'textarea[name="{field}"]')
    if loc.count() and loc.first.get_attribute("data-ckeditor5-id"):
        set_rich_text(page, field, text)
    elif loc.count():
        loc.fill(text.strip())


def check_radio(page: Page, name: str, value) -> None:
    page.locator(f'input[type=radio][name="{name}"][value="{value}"]').check(force=True)


def upload_images(page: Page, images: dict) -> None:
    main_path, main_alt = images["main"]
    print(f"  uploading spotlight {main_path.name}")
    page.set_input_files(f'input[name="files[{P}img_highlight_0]"]', str(main_path))
    alt_sel = f'input[name^="{P}img_highlight[0]"][name$="[alt]"]'
    try:
        page.wait_for_selector(alt_sel, timeout=120_000)
    except PWTimeout:
        raise_upload_error(page, "spotlight")
    page.fill(alt_sel, main_alt)

    gallery = images["gallery"]
    if not gallery:
        return
    print(f"  uploading {len(gallery)} gallery images")
    page.set_input_files(f'input[name="files[{P}img_gallery_0][]"]', [str(g) for g, _ in gallery])
    gal_alt = f'input[name^="{P}img_gallery["][name$="[alt]"]'
    try:
        page.wait_for_function(
            "([s, n]) => document.querySelectorAll(s).length >= n", arg=[gal_alt, len(gallery)], timeout=180_000
        )
    except PWTimeout:
        raise_upload_error(page, "gallery")
    wait_ajax(page)

    # match each alt input to its file by the file name shown next to it
    rows = page.evaluate(
        """(s) => [...document.querySelectorAll(s)].map(inp => {
            let c = inp;
            for (let i = 0; i < 8 && c && !c.querySelector('a[href*="/files/"], .file a'); i++) c = c.parentElement;
            const a = c && c.querySelector('a[href*="/files/"], .file a');
            return {name: inp.name, file: a ? a.textContent.trim() : ''};
        })""",
        gal_alt,
    )
    remaining = list(gallery)
    for i, row in enumerate(rows):
        match = next((g for g in remaining if row["file"] and row["file"].startswith(g[0].stem)), None)
        if match is None and remaining:
            match = remaining[0]  # fall back to upload order
        if match is None:
            break
        remaining.remove(match)
        page.fill(f'input[name="{row["name"]}"]', match[1])


def raise_upload_error(page: Page, which: str):
    errs = page.locator(".messages--error, .form-item--error-message, [role=alert]").all_inner_texts()
    die(f"{which} upload did not finish. Site says: {' | '.join(e.strip() for e in errs) or 'nothing (timeout)'}")


def fill_form(page: Page, ev: dict, counts: dict, images: dict | None, schema: dict) -> None:
    print("filling form...")
    page.fill('input[name="title[0][value]"]', str(ev["title"]))

    # organiser: first real option (your section) unless specified
    org = page.locator(f'select[name="{P}organiser"]')
    opts = org.evaluate("s => [...s.options].filter(o => o.value && o.value !== '_none').map(o => o.text.trim())")
    wanted = ev.get("organiser") or (CFG["section"] if CFG["section"] and any(
        norm(CFG["section"]) == norm(o) for o in opts) else opts[0])
    select_by_label(page, f"{P}organiser", wanted, what="organiser")

    check_radio(page, f"{P}has_external_organ", 1 if ev.get("external_organisations") else 0)
    if ev.get("external_organisations"):
        print("  note: external organisations are not automated yet; add them by hand before saving")
    role = norm(str(ev.get("organisation_is", "main")))
    check_radio(page, f"{P}organisation_is", 614 if "partic" in role else 613)

    # dates
    start = str(ev["start_date"])
    page.fill(f'input[name="{P}dates[0][value][date]"]', start)
    page.fill(f'input[name="{P}dates[0][end_value][date]"]', str(ev.get("end_date", start)))

    # location: country change rebuilds the address widget via AJAX
    loc = ev.get("location", {}) or {}
    country = str(loc.get("country_code", CFG["country_code"])).upper()
    cc = f'select[name="{P}location[0][address][country_code]"]'
    if page.locator(cc).input_value() != country:
        page.select_option(cc, value=country)
        wait_ajax(page)
        page.wait_for_selector(f'[name="{P}location[0][address][address_line1]"]')
    a = f"{P}location[0][address]"
    page.fill(f'[name="{a}[address_line1]"]', str(loc.get("address", "")))
    if loc.get("address_extra") and page.locator(f'[name="{a}[address_line3]"]').count():
        page.fill(f'[name="{a}[address_line3]"]', str(loc["address_extra"]))
    page.fill(f'[name="{a}[postal_code]"]', str(loc.get("postal_code", "")))
    page.fill(f'[name="{a}[locality]"]', str(loc.get("city", "")))
    area = page.locator(f'select[name="{a}[administrative_area]"]')
    if area.count() and loc.get("province"):
        select_by_label(page, f"{a}[administrative_area]", loc["province"], what="province")

    if ev.get("registration_link"):
        page.fill(f'input[name="{P}link_registrat[0][uri]"]', str(ev["registration_link"]))

    # selects
    for key, field in SELECT_FIELDS.items():
        val = ev.get(key) if key != "currency" else ev.get("currency", "Euro" if ev.get("participation_fee") else None)
        if val:
            select_by_label(page, f"{P}{field}", val, schema["selects"].get(key), what=key)

    # checkbox groups
    yaml_keys = {"objectives": "objectives", "types": "types", "target_audience": "target_audience",
                 "how_event_financed": "financed_by"}
    for field, key in yaml_keys.items():
        for wanted in ev.get(key, []) or []:
            name = best_match(wanted, schema["checkboxes"][field], key)
            page.locator(f'input[type=checkbox][name="{name}"]').check(force=True)

    # texts
    for key in ("goal_activity", "description", "res_pos_aspect", "res_neg_aspect", "res_room_improve"):
        if ev.get(key):
            set_rich_text(page, f"{P}{key}[0][value]", str(ev[key]))
    if ev.get("actions_meet_access"):
        set_plain_text(page, f"{P}actions_meet_access[0][value]", str(ev["actions_meet_access"]))

    # numbers (yaml overrides CSV counts)
    nums = {
        "num_local_part": ev.get("num_local", counts.get("local")),
        "num_int_stud": ev.get("num_international", counts.get("international")),
        "num_coordinators": ev.get("num_coordinators", counts.get("coordinators")),
        "participation_fee": ev.get("participation_fee"),
    }
    for field, v in nums.items():
        if v is not None:
            page.fill(f'input[name="{P}{field}[0][value]"]', str(v))

    acc_n = ev.get("num_access_needs", counts.get("access_needs"))
    if acc_n is not None:
        check_radio(page, f"{P}has_ppl_access_need", 1 if int(acc_n) > 0 else 0)
        if int(acc_n) > 0:
            num = page.locator(f'input[name="{P}num_ppl_access_need[0][value]"]')
            num.wait_for(state="visible", timeout=5000)
            num.fill(str(acc_n))

    if "objectives_reached" in ev:
        check_radio(page, f"{P}res_object_reach", 1 if ev["objectives_reached"] else 0)

    # rating matrices: {question label: n/a|low|medium|high}
    for key, matrix in (("accessibility", "accessible"), ("sustainability", "environ_sust")):
        for q, level in (ev.get(key) or {}).items():
            name = best_match(q, schema["matrices"].get(matrix, {}), f"{key} question")
            lvl = RATING.get(norm(str(level)))
            if lvl is None:
                die(f"{key}.{q}: use n/a, low, medium or high (got {level!r})")
            check_radio(page, name, lvl)

    if images:
        upload_images(page, images)


def wait_for_save(page: Page) -> None:
    print("\n>>> Everything is filled in. Review the form in the browser and click Save.")
    print(">>> (Close that tab to quit without saving.)")
    try:
        page.wait_for_url(lambda u: "/add/" not in u, timeout=0)
        page.wait_for_load_state("domcontentloaded")
        print(f"saved: {page.url}")
        time.sleep(2)
    except Exception:
        print("browser closed, nothing saved.")


# --------------------------------------------------------------------------- claude

PREPARE_PROMPT = """You are filling in the ESN International "Register your activity" form (activities.esn.org)
for {section}, a local Erasmus Student Network section based in {city}.
Work out every field from the information below and answer with ONE YAML document.

Rules:
- Write all text in English (translate from Italian), clear and factual, no emojis, no hashtags.
- The copy may contain the registration period AND the event time. Dates/times are the EVENT time, not registration.
  Times in the Jupiter export are UTC; trust the copy for local times.
- Default location: city {city}, province {province}, country {country}. Give the real postal code of the address if you know it.
- Assume no external organisations and {section} is the main organiser, unless the copy or notes say otherwise.
- Participation fee: the price in the copy, without bank/transaction commissions. 0 if free.
- Only use option labels exactly as listed. Pick what genuinely fits; do not tick everything.
- positive_aspects / negative_aspects / room_for_improvement: only from the organiser notes; omit them if there are none.
- objectives_reached: true unless the notes say otherwise.

Keys:
title: short clean event name (Title Case, no emojis)
start_date: YYYY-MM-DD
end_date: YYYY-MM-DD   (an event ending after midnight still ends on the start date)
location: {{address: street/square and number, postal_code: "string", city: string, country_code: 2-letter ISO, province: code or omit}}
registration_link: URL (only if present)
objectives: 1-3 items from: {objectives}
types: 1-2 items from: {types}
target_audience: items from: {target_audience}
financed_by: items from: {financed}
initiative: one of [{initiative}] or omit
project: one of [{project}] or omit
participation_fee: number
goal_activity: 2-3 sentences on what the activity aims to achieve for international students
description: 1-3 short paragraphs describing the activity (what, where, when, what the fee included), markdown allowed
objectives_reached: true/false
accessibility: map with EVERY one of [{acc}] -> n/a|low|medium|high  (literal rating of that aspect, e.g. noise level of a pub crawl is high)
sustainability: map with EVERY one of [{sus}] -> n/a|low|medium|high  (how much the activity addressed it)
positive_aspects: markdown
negative_aspects: markdown
room_for_improvement: markdown

Output ONLY the YAML. No code fences, no comments, no explanation.

--- PARTICIPANT COUNTS (already computed, do not output) ---
{counts}

--- JUPITER EVENT RECORD ---
{event_info}

--- ORGANISER NOTES ---
{notes}

--- EVENT COPY ---
{copy}
"""

# yaml keys Claude writes -> keys fill_form reads
CLAUDE_KEY_MAP = {"positive_aspects": "res_pos_aspect", "negative_aspects": "res_neg_aspect",
                  "room_for_improvement": "res_room_improve"}


def ensure_schema(activity_type: str, refresh: bool = False) -> dict:
    if refresh or not SCHEMA_CACHE.exists():
        print("reading the form's options from activities.esn.org...")
        b = Browser(headless=True)
        try:
            open_form(b.page, activity_type)
            return scrape_schema(b.page)
        finally:
            b.close()
    return json.loads(SCHEMA_CACHE.read_text())


def ask_claude(folder: Path, ev: dict, counts: dict, event_info: dict, schema: dict) -> dict:
    if not ev.get("_copy"):
        die(f"no event.md / event.txt with the event copy in {folder}")
    lst = lambda d: "; ".join(k for k in d if k and not k.startswith("-"))
    info = {k: v for k, v in event_info.items()
            if k.lower() not in ("owner", "responsibles") and v not in ("", None)}  # no names to Claude
    notes_file = folder / "notes.md"
    notes = ev.get("_notes") or (notes_file.read_text(encoding="utf-8") if notes_file.exists() else "")
    prompt = PREPARE_PROMPT.format(
        objectives=lst(schema["checkboxes"]["objectives"]), types=lst(schema["checkboxes"]["types"]),
        target_audience=lst(schema["checkboxes"]["target_audience"]),
        financed=lst(schema["checkboxes"]["how_event_financed"]),
        initiative=lst(schema["selects"]["initiative"]), project=lst(schema["selects"]["project"]),
        acc=lst(schema["matrices"].get("accessible", {})), sus=lst(schema["matrices"].get("environ_sust", {})),
        counts=json.dumps(counts) if counts else "unknown",
        event_info=json.dumps(info, ensure_ascii=False) if info else "none",
        notes=notes.strip() or "none", copy=ev["_copy"],
        section=CFG["section"] or "the local ESN section",
        city=CFG["city"] or "the section's city (infer it from the copy)",
        province=CFG.get("province") or "infer or omit",
        country=CFG["country_code"],
    )
    print("asking Claude to work out the fields...")
    try:
        res = subprocess.run(["claude", "-p", prompt], capture_output=True, text=True, check=True)
    except FileNotFoundError:
        die("`claude` (Claude Code) is not on your PATH")
    except subprocess.CalledProcessError as e:
        die(f"claude failed: {(e.stderr or e.stdout).strip()}")
    text = re.sub(r"^```\w*\s*$", "", res.stdout.strip(), flags=re.M)
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as e:
        die(f"could not parse Claude's answer ({e}):\n{res.stdout}")
    if not isinstance(data, dict):
        die(f"could not parse Claude's answer:\n{res.stdout}")
    for a, b in CLAUDE_KEY_MAP.items():
        if a in data:
            data[b] = data.pop(a)
    return data


def write_event_yaml(folder: Path, data: dict, force: bool) -> Path:
    out = folder / "event.yaml"
    if out.exists() and not force:
        out = folder / "event.suggested.yaml"
    out.write_text("# generated by esn-activity with Claude. Edit freely; `fill` uses this file.\n"
                   + yaml.safe_dump(data, sort_keys=False, allow_unicode=True, width=100), encoding="utf-8")
    return out


def review_yaml(path: Path) -> None:
    """Show the generated yaml and let the user accept, edit or abort."""
    while True:
        print("\n" + path.read_text(encoding="utf-8"))
        ans = input(f"Use this? [Y]es / [e]dit / [n]o (abort): ").strip().lower()
        if ans in ("", "y", "yes"):
            return
        if ans in ("n", "no"):
            die(f"aborted. Edit {path} and run fill again.")
        if ans in ("e", "edit"):
            subprocess.run([os.environ.get("EDITOR", "nano"), str(path)])


def resolve_volunteers(args, ev: dict, counts: dict) -> None:
    """Volunteers rarely sign up on Jupiter, so ask if nothing else gives the number."""
    if args.volunteers is not None:
        counts["coordinators"] = args.volunteers
    elif "num_coordinators" in ev:
        return
    else:
        listed = counts.get("coordinators", 0)
        hint = f" ({listed} signed up on Jupiter, Enter = {listed})" if listed else ""
        while True:
            v = input(f"How many ESN volunteers organised/helped?{hint} ").strip()
            if not v and listed:
                break
            if v.isdigit():
                counts["coordinators"] = int(v)
                break


# --------------------------------------------------------------------------- commands

def cmd_prepare(args) -> None:
    folder = Path(args.event).resolve()
    ev = read_event(folder, use_yaml=False)
    counts, event_info = count_participants(folder, ev.get("participants"))
    schema = ensure_schema(args.type, args.refresh_schema)
    out = write_event_yaml(folder, ask_claude(folder, ev, counts, event_info, schema), args.force)
    print(f"wrote {out}. Check it, then: esn-activity fill {args.event}")


def cmd_login(args) -> None:
    if CFG.get("browser", "chrome") != "playwright":
        start_chrome(f"{BASE}/user/login")
        print("A Chrome window is open on activities.esn.org.\n"
              "Pass the Cloudflare check and log in with your ESN account, by hand.\n"
              "Leave that Chrome open (or reopen it any time with `esn-activity chrome`).")
        input("Press Enter here once you are logged in... ")
    b = Browser()
    try:
        b.page.goto(f"{BASE}/user/login", wait_until="domcontentloaded")
        if CFG.get("browser", "chrome") == "playwright":
            print("Log in with your ESN account in the browser window (waiting up to 5 minutes)...")
            b.page.wait_for_selector('a:has-text("Log out")', timeout=300_000)
        elif not logged_in(b.page):
            die("not logged in yet: finish logging in in Chrome, then run `esn-activity login` again")
        print("logged in, session saved.")
    finally:
        b.close()


def cmd_chrome(args) -> None:
    start_chrome(BASE)
    print(f"Chrome is running with the esn-activity profile ({CFG['cdp_url']}).")


CONFIG_TEMPLATE = """# esn-activity configuration
section: "ESN Perugia"          # your section, as in the Organiser dropdown on activities.esn.org
city: "Perugia"                 # default city for events
province: "PG"                  # default province/region code (optional)
country_code: "IT"              # default country, ISO 2-letter
activity_type: "physical-activity"
image_command: "activities"     # photo script run inside the event folder (see scripts/activities)
browser: "chrome"               # use your real Chrome, so Cloudflare lets you in
# chrome_path: "/usr/bin/google-chrome"   # only if it isn't found automatically
"""


def cmd_config(args) -> None:
    if not CONFIG_FILE.exists():
        CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
        CONFIG_FILE.write_text(CONFIG_TEMPLATE, encoding="utf-8")
        print(f"created {CONFIG_FILE}, edit it with your section's details")
    else:
        print(f"{CONFIG_FILE}:\n")
    print(CONFIG_FILE.read_text(encoding="utf-8"))


def cmd_schema(args) -> None:
    s = ensure_schema(args.type, refresh=True)
    for group, d in [*s["checkboxes"].items(), *s["selects"].items(), *s["matrices"].items()]:
        print(f"\n{group}:")
        for label in d:
            if label and not label.startswith("-"):
                print(f"  - {label}")
    print(f"\n(saved to {SCHEMA_CACHE})")


def cmd_fill(args) -> None:
    folder = Path(args.event).resolve()
    ev = read_event(folder)
    counts, event_info = count_participants(folder, ev.get("participants"))

    if not (folder / "event.yaml").exists() or args.regenerate:
        schema = ensure_schema(args.type)
        out = write_event_yaml(folder, ask_claude(folder, ev, counts, event_info, schema), force=True)
        if not args.yes:
            review_yaml(out)
        ev = read_event(folder)
    for req in ("title", "start_date"):
        if not ev.get(req):
            die(f"`{req}` missing in event.yaml")
    resolve_volunteers(args, ev, counts)

    images = None if args.no_images else prepare_images(folder, args.reuse_images, args.activities_args)

    b = Browser(headless=False)
    try:
        open_form(b.page, args.type)
        schema = scrape_schema(b.page)
        fill_form(b.page, ev, counts, images, schema)
        wait_for_save(b.page)
    finally:
        b.close()


def main() -> None:
    ap = argparse.ArgumentParser(prog="esn-activity", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--type", default=DEFAULT_TYPE, help="form type in /add/<type> (default: physical-activity)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("config", help="create/show the config file (section, city, ...)").set_defaults(fn=cmd_config)
    sub.add_parser("login", help="log in once; the browser profile is reused").set_defaults(fn=cmd_login)
    sub.add_parser("chrome", help="open the Chrome window the tool works in").set_defaults(fn=cmd_chrome)
    sub.add_parser("schema", help="list all option labels from the live form").set_defaults(fn=cmd_schema)

    p = sub.add_parser("prepare", help="only generate event.yaml with Claude")
    p.add_argument("event")
    p.add_argument("--force", action="store_true", help="overwrite an existing event.yaml")
    p.add_argument("--refresh-schema", action="store_true")
    p.set_defaults(fn=cmd_prepare)

    f = sub.add_parser("fill", help="Claude works out the fields, photos get processed, form gets filled; you click Save")
    f.add_argument("event")
    f.add_argument("-v", "--volunteers", type=int, help="number of ESN volunteers (otherwise asked)")
    f.add_argument("--regenerate", action="store_true", help="ask Claude again even if event.yaml exists")
    f.add_argument("-y", "--yes", action="store_true", help="don't stop to review event.yaml")
    f.add_argument("--reuse-images", action="store_true", help="skip `activities` if ESN_upload/ exists")
    f.add_argument("--no-images", action="store_true")
    f.add_argument("activities_args", nargs=argparse.REMAINDER,
                   help="anything after `--` goes to `activities`, e.g. -- -y 70")
    f.set_defaults(fn=cmd_fill)

    args = ap.parse_args()
    if getattr(args, "activities_args", None) and args.activities_args[:1] == ["--"]:
        args.activities_args = args.activities_args[1:]
    args.fn(args)


if __name__ == "__main__":
    main()

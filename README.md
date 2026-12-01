<h1 align="center">esn-activity</h1>

<p align="center">
  <b>Register your ESN section's events on <a href="https://activities.esn.org">ESN Activities</a> without filling in the form by hand.</b>
</p>

<p align="center">
  <img alt="status" src="https://img.shields.io/badge/status-work%20in%20progress-orange">
  <img alt="python" src="https://img.shields.io/badge/python-3.9%2B-blue">
  <img alt="license" src="https://img.shields.io/badge/license-MIT-green">
</p>

> [!WARNING]
> **This is very much a work in progress.** It was built for one section's workflow and has barely been tested against the live site. The login, photo upload and address steps may break, and the ESN form can change at any time. Always check what the tool filled in before you click Save, and please [open an issue](../../issues) when something goes wrong.

---

## What it does

You give it an event folder: the event copy, the participant list and three photos. It handles the rest:

| Step | Who | What happens |
|:---:|---|---|
| 1 | 🤖 **AI model** | Reads the copy and works out every field: title, dates, location, objectives, type, audience, financing, an English description and goal, accessibility and sustainability ratings. It only picks options that exist on the live form. |
| 2 | 👀 **You** | Review the result in `event.yaml`. Accept it, edit it or stop. |
| 3 | 🖼️ **Photo script** | Crops the spotlight photo to 1920×460, resizes the gallery and writes alt texts. |
| 4 | 🌐 **Browser** | A real Chromium window (Playwright) fills in the form and uploads the photos with their alt texts. |
| 5 | ✅ **You** | Check the form and click **Save**. The tool never saves on its own. |

> [!NOTE]
> Not affiliated with or endorsed by ESN AISBL. The tool drives the normal web form with your own login, exactly as you would by hand.

## Requirements

- **Python 3.9+**
- **[Claude Code](https://docs.claude.com/en/docs/claude-code/overview)**, installed and logged in (`claude` on your PATH)
- **[ImageMagick 7](https://imagemagick.org)** (`magick`), used by the photo script
- An **ESN account** that can register activities for your section

## Installation

```bash
git clone https://github.com/koba2002/esn-activity.git
cd esn-activity
pip install .
playwright install chromium
```

Then two one-time setup steps:

```bash
esn-activity config   # creates ~/.config/esn-activity/config.yaml: set your section and city
esn-activity login    # your Chrome opens: pass the Cloudflare check and log in by hand
```

The tool works inside your **real Google Chrome**, started with its own separate profile. You log in there by hand, and the tool only attaches to that window later to fill in the form. A browser launched by automation gets stuck in an endless Cloudflare check, which is why it works this way. Leave that Chrome window open between runs. If you close it, `esn-activity chrome` reopens it, still logged in.

`pip install .` also puts the photo script `activities` (from `scripts/`) on your PATH.

## Quick start

**1. Make a folder for the event:**

```
pub-crawl/
├── event.txt          the event copy as published (any language)
├── participants.xlsx  Jupiter (ESN Italy) export, or any CSV/XLSX
├── notes.md           optional: how it went (fills the results fields)
├── main.jpg           spotlight photo
├── photo1.jpg         gallery photo
└── photo2.jpg         gallery photo
```

There's a ready-made example in [`examples/pub-crawl`](examples/pub-crawl). Its participant data is fake.

**2. Run it:**

```bash
esn-activity fill pub-crawl/
```

**3. Review `event.yaml`, check the filled-in form, click Save.** 🎉

## Commands

| Command | What it does |
|---|---|
| `esn-activity fill <folder>` | The full flow: AI draft, review, photos, form |
| `esn-activity prepare <folder>` | Only write `event.yaml` |
| `esn-activity schema` | List every valid option label on the form |
| `esn-activity config` | Create or show the config file |
| `esn-activity login` | Open Chrome and log in to ESN Activities by hand (session is kept) |
| `esn-activity chrome` | Reopen the Chrome window the tool works in |

Options for `fill`:

| Option | What it does |
|---|---|
| `-v 8` | 8 volunteers took part (otherwise it asks) |
| `-y` | Don't stop to review `event.yaml` |
| `--regenerate` | Ask the AI model again even if `event.yaml` exists |
| `--reuse-images` | Keep the existing `ESN_upload/` folder |
| `-- -y 70` | Anything after `--` goes to the photo script (here: crop lower) |
| `--type online-activity` | Use another form (`/add/<type>`), placed before `fill` |

## How participants are counted

Counting happens **on your machine**. Participant rows are **never sent to the AI model**, only the totals.

- 📋 **Jupiter exports:** only the `CONFIRMED` and `APPROVED` sheets are read.
- 💶 **Paid events:** a yes/no column named like a fee (`Partecipazione`, `Fee`, `Quota`, `Paid`...) decides who took part. The ESN membership fee column is ignored. On free events everyone registered is counted.
- 🙋 **Volunteers:** `kind` is ESNER, NEWBIE, VOLUNTEER, BOARD or STAFF, or the `role` is not PARTICIPANT. Volunteers rarely sign up, so the tool asks for the real number.
- 🏠 **Local students:** `kind` is LOCAL or ITALIAN. Everyone else counts as an international student.

Anything can be overridden in `event.yaml`:

```yaml
num_local: 0
num_international: 120
num_coordinators: 8
num_access_needs: 0

participants:
  file: other-name.csv
  paid_column: "Quota"
  volunteer_kinds: [esner, newbie]
```

## Defaults

Unless the copy or your notes say otherwise, the tool assumes:

- no external organisations, and your section is the main organiser
- no local students and nobody with access needs
- the objectives were reached

## Configuration

`~/.config/esn-activity/config.yaml`:

```yaml
section: "ESN Perugia"            # as shown in the Organiser dropdown
city: "Perugia"                   # default city for events
province: "PG"                    # default province/region code (optional)
country_code: "IT"                # ISO 2-letter
activity_type: "physical-activity"
image_command: "activities"       # photo script, run inside the event folder
browser: "chrome"                 # your real Chrome; "playwright" = bundled Chromium (Cloudflare blocks it)
# chrome_path: "/usr/bin/google-chrome"   # only if Chrome isn't found automatically
```

`image_command` can be any script that runs inside the event folder and produces:

- `ESN_upload/main_1920x460.jpg`
- `ESN_upload/gallery/*.jpg`
- optionally `ESN_upload/alt-texts.txt`, one `file: alt text` line per image

## Privacy

> [!IMPORTANT]
> Participant exports contain personal data. `.gitignore` keeps `*.xlsx`, `*.csv` and photos out of git, but keep your event folders **outside** this repo anyway.

The AI model receives only the event copy, your notes, the event record (without owner/responsible names) and the participant totals.

## Roadmap

- [x] The AI model works out all fields from the event copy
- [x] Participant counts from Jupiter exports and CSVs
- [x] Photo upload with alt texts
- [ ] Tested end to end on the live site
- [ ] External organisations and partners (for now it ticks "No")
- [ ] Pull the copy and participants straight from Jupiter
- [ ] Optional `--submit` to save automatically

## Troubleshooting

| Problem | Fix |
|---|---|
| Cloudflare check loops forever | Make sure `browser: "chrome"` is set in the config, then run `esn-activity login` again |
| `Google Chrome not found` | Set `chrome_path` in the config |
| `DevTools port does not answer` | Close every window of the esn-activity Chrome profile, then run `esn-activity chrome` |
| `form not found: you are probably logged out` | Log in again in that Chrome window |

## Development

```bash
pip install -e ".[dev]"
pytest
```

Issues and pull requests are welcome, especially from other sections whose exports or workflows look different.

## License

[MIT](LICENSE) © Giordano Burri

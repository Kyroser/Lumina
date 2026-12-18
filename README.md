# Lumina

A content automation system for Persian and English social channels. Lumina collects tech/AI news, drafts posts with free-tier LLMs, reviews quality, generates branded cards, schedules and publishes to multiple platforms, and exposes an encrypted web dashboard for approval and monitoring.

It runs entirely on **GitHub Actions + GitHub Pages** with **zero server cost**. All persistent state lives in JSON files committed to the repository, and all secrets live in GitHub Secrets.

---

## Highlights

- **Publishing core** — queue, slot planner, retries, geo-block detection, dry-run mode, atomic JSON writes, and schema migrations.
- **Platforms** — Telegram, Bale, Eitaa, Rubika, X (with thread support), and Instagram (carousel/assisted mode).
- **Admin bot** — Telegram/Bale admin chat with slash and hashtag commands (`/idea`, `/test`, `#note`, `/approve`, `/skip`, `/report`, and more).
- **Content pipeline** — RSS/Atom collection, cross-source trend detection, 118 built-in angles + automatic angle proposals, free-tier LLM drafting, QC, source grounding, optional editorial review, and brand card rendering.
- **Owner input** — send an idea in admin chat and Lumina turns it into a post awaiting approval.
- **Encrypted dashboard** — GitHub Pages UI with overview, queue, history, angles, sources, tools, reports, and settings tabs. Data is decrypted in the browser.
- **Reports & growth** — daily and weekly JSON reports with admin notifications, plus manual member-growth snapshots and charts.
- **Safe defaults** — dry-run never calls LLMs or networks, never saves state, and one failing platform never blocks the others.

---

## Tech Stack & Requirements

- Python **3.11+**
- Minimal dependencies in `requirements.txt`: `requests`, `PyYAML`, `cryptography`
- Optional content extras in `requirements-content.txt`: `feedparser`, `trafilatura`, `playwright`
- GitHub Actions (cron + manual dispatch) and GitHub Pages
- No external database or server

---

## Repository Layout

```text
.
├── bot/
│   ├── admin/              # Admin bot router, service, transport, texts
│   ├── commands/           # Dashboard command file processor
│   ├── platforms/          # Platform adapters and assisted packs
│   ├── approvals.py        # Approval flow logic
│   ├── cli.py              # `python -m bot ...` CLI
│   ├── config.py           # Config loading, env expansion, defaults
│   ├── content.py          # Writer, LLM drafts, QC/editorial/owner input
│   ├── dashboard.py        # Payload build + encrypted bundle export
│   ├── jsonmerge.py        # Three-way JSON merge driver for shared state files
│   ├── llm.py              # Free-tier LLM providers, cache, quotas
│   ├── media.py            # Branded card rendering
│   ├── models.py           # Post/Variant models
│   ├── planner.py          # Scheduling and slot planning
│   ├── publish.py          # Publish cycle orchestration
│   ├── qc.py               # Quality checks and grounding
│   ├── queue.py            # Queue store
│   ├── reports.py          # Daily/weekly reports and growth snapshots
│   ├── scheduling.py       # Time helpers and timezone handling
│   ├── sources.py          # RSS/Atom collection and trends
│   ├── state.py            # State store + schema migrations
│   └── tools_kb.py         # Tool knowledge base validation
├── dashboard/              # Static dashboard source (HTML/CSS/JS)
├── docs/                   # Exported dashboard (GitHub Pages root)
├── data/                   # State, queue, angles, tools, brand config, reports
├── media/generated/        # Rendered brand cards (committed for runners)
├── tests/                  # stdlib unittest suite (256 tests)
├── .github/workflows/      # Publish, Content, Reports, Commands, Pages, Tests
├── config.yaml             # Main configuration
├── requirements.txt
├── requirements-content.txt
└── .env.example
```

---

## How It Works

### 1. Content pipeline

1. **Collect** RSS/Atom feeds (OpenAI, DeepMind, Hugging Face, TechCrunch AI, Ars Technica AI, BBC Persian Tech, Hacker News, Product Hunt, The Verge AI, Meta AI, Mistral AI, arXiv AI/CL, Reddit r/artificial, Google News AI/FA, Zoomit, Digiato, TechRasa, plus optional feeds).
2. **Detect trends** across sources and store them in `state.trending`.
3. **Pick angles** from the angle library or propose new ones from fresh sources, trends, and coverage gaps.
4. **Draft** with Gemini, Groq, or any OpenAI-compatible provider, with local quotas, caching, and request budgets.
5. **Review** with QC (score, similarity, diversity, claims, safe CTA, source grounding) and optional editorial review.
6. **Render** branded cards (7 templates).
7. **Plan slots** in Tehran time with minimum gaps and deterministic jitter.
8. **Queue** posts for approval or direct scheduling.

### 2. Publishing

- `publish.yml` runs every 15 minutes, polls the admin chat, runs healthchecks when due, and publishes due posts.
- Supported modes: automatic publishing, approval mode (`initial` / `manual` / `auto`), and assisted packs for geo-blocked or restricted platforms.
- X supports threads up to `max_thread_parts` and enforces a monthly tweet cap before sending.
- Partial thread failures raise `PartialSendError` and generate an assisted pack for the remaining parts.

### 3. Admin bot

Commands are accepted in Telegram or Bale admin chat:

| Command | Purpose |
| --- | --- |
| `/help` | Show command help |
| `/status` | Overall status |
| `/queue` | List queued posts |
| `/preview <post>` | Preview a post |
| `/ok <post>` | Approve a post |
| `/skip <post>` / `/reject <post>` | Skip or reject |
| `/edit <post> <text>` | Edit post text |
| `/note <text>` | Save a planning note |
| `/idea <text>` or `#idea <text>` | Turn an owner idea into a post awaiting approval |
| `/test <text>` or `#test <text>` | Create a test post awaiting approval |
| `/now <post>` / `/reschedule <post> <when>` | Publish now or reschedule |
| `/pin <post>` | Pin a post |
| `/platforms` | Platform status |
| `/pause` / `/resume` | Pause or resume publishing |
| `/verify <tool> ...` | Verify tool facts |
| `/report [daily\|weekly]` | Generate/view reports |
| `/growth <platform> <members>` | Record a growth snapshot |

Hashtag shortcuts `#idea`, `#test`, and `#note` are also supported.

### 4. Dashboard

- Encrypted bundle (`AES` + `PBKDF2`) built at deploy time from `data/state.json` and `data/queue.json`.
- Decrypted in the browser using the passphrase; the bundle is not committed to git.
- Tabs: **Overview**, **Queue**, **History**, **Angles**, **Sources**, **Tools**, **Reports**, **Settings**.
- Dashboard commands are written to `data/commands/*.json` and applied by the `Process dashboard commands` workflow.

### 5. Reports

- `reports.yml` runs daily at **23:30 Tehran** (`0 20 * * *` UTC) and writes **yesterday's** daily report.
- On Saturday Tehran-local time it also writes the previous Saturday–Friday weekly report.
- Reports are stored as `data/reports/<YYYY-MM-DD>.json` and `<YYYY-MM-DD>-weekly.json`.
- Retention keeps the **last 30 reports** (`keep_days: 30`, `max_files: 30`).
- Optional admin notification via `--notify`.

---

## Quick Start (Local)

```bash
git clone https://github.com/<owner>/<repo>.git
cd <repo>
python3.11 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
```

Validate the configuration (offline mode works without credentials):

```bash
python -m bot validate --offline
```

Common local commands:

```bash
# Publish cycle (dry-run makes no network calls or writes)
python -m bot publish --dry-run
python -m bot publish --platform telegram

# Admin bot
python -m bot admin poll

# Queue
python -m bot queue list --all

# Content
python -m bot content run --dry-run
python -m bot content run --language fa --limit 1

# Sources
python -m bot collect --dry-run
python -m bot collect --feed openai --limit 5 --json

# Angles
python -m bot angles list --language fa --json

# Reports & growth
python -m bot reports generate --kind daily --dry-run
python -m bot reports due --notify
python -m bot reports list --limit 10
python -m bot reports show --kind weekly
python -m bot reports growth instagram 1200 --dry-run

# Dashboard
python -m bot dashboard export --out docs
python -m bot dashboard export --out docs --static-only

# Platform tools
python -m bot platforms healthcheck --json

# Alerts
python -m bot alert "Test alert"
```

Run the test suite:

```bash
python -m unittest discover -s tests -t .
```

---

## Configuration

Everything is configured in `config.yaml`. Key sections:

- `project` — name, timezone (`Asia/Tehran`), languages, primary language.
- `paths` — state, queue, reports, assisted packs, tools, brand assets.
- `schedule` — posting windows per platform, minimum gap, jitter.
- `content` — daily post counts (default 5 fa / 2 en), approvals, similarity, diversity, QC, grounding, editorial, owner input.
- `limits` — per-run limits, attempts, retries, late limits.
- `platforms` — per-platform settings and feature flags.
- `sources` — feeds, limits, freshness, trend limit, prompt context sizes.
- `llm` — temperature, output tokens, timeouts, per-run request budget, caching.
- `media` — card templates, output directory, retention, font/browser settings.
- `reports` — enablement, weekly mode, retention, chart days.
- `dashboard` — passphrase iterations, history limits, repo/branch.
- `geo_block` — geo-block handling and assisted pack retention.

Environment variables in `config.yaml` use `${VAR}` or `${VAR:-fallback}`. Keep secrets out of `config.yaml`.

### Key Feature Switches

```yaml
content:
  qc:
    grounding: true          # hard-fail facts not found in the source excerpt
  editorial:
    enabled: false           # optional LLM editorial pass (offline fallback)
    min_score: 6.5
  owner:
    polish: true             # optional LLM rewrite that must preserve facts
    max_chars: 4000

llm:
  max_output_tokens: 1000      # keep free-tier TPM usage low
  max_requests_per_run: 8
  rate_limit_retries: 2         # honor provider retry-after on HTTP 429
  rate_limit_max_wait_seconds: 75
  circuit_breaker_after: 2      # skip a failing provider for the rest of the run
  timeout_seconds: 60
  system_prompt_max_chars: 7160

writer:
  max_posts_per_run: 3
  source_excerpt_chars: 900    # excerpt sent to the LLM
  recent_titles_in_prompt: 4

sources:
  trends_limit: 8

platforms:
  x:
    threads_enabled: true
    max_thread_parts: 4
    monthly_post_limit: 450
```

### Source Grounding

When a post carries a source excerpt, Lumina checks numbers, dates/month names, declared entities, quoted spans, and attributed quotes against that excerpt. Missing facts fail QC with `unsupported_*` codes. Posts without excerpts are not affected.

### Owner Input

`/idea`, `/test`, `#idea`, `#test`, and `#note` create posts from owner text. Language is auto-detected (Persian/English), optional LLM polish must preserve numbers, URLs, Latin names, and quoted terms, and every owner-originated post waits for approval. Dry-run only previews and writes nothing.

---

## GitHub Setup

### 1. Create the repository

Push this project to GitHub. `GUIDE.md` is intentionally ignored for local/personal use. Do not commit `.env`.

### 2. Add Secrets

Go to **Settings → Secrets and variables → Actions** and add the secrets you need:

| Secret | Used by |
| --- | --- |
| `TELEGRAM_BOT_TOKEN` | Publish, Content, Reports, Commands |
| `TELEGRAM_CHANNEL_ID` | Publish, Content, Reports, Commands |
| `BALE_BOT_TOKEN` | Publish, Content, Reports, Commands |
| `BALE_CHANNEL_ID` | Publish, Content, Reports, Commands |
| `ADMIN_BOT_TOKEN` | Admin chat |
| `ADMIN_CHAT_ID` | Admin chat notifications |
| `EITAA_BOT_TOKEN` / `EITAA_CHANNEL_ID` | Eitaa (if enabled) |
| `RUBIKA_BOT_TOKEN` / `RUBIKA_CHANNEL_ID` | Rubika (if enabled) |
| `X_API_TOKEN` | X (if enabled) |
| `INSTAGRAM_ACCESS_TOKEN` / `INSTAGRAM_USER_ID` | Instagram (if enabled) |
| `GEMINI_API_KEY` | LLM provider |
| `GROQ_API_KEY` | LLM provider |
| `OPENROUTER_API_KEY` | Optional OpenAI-compatible provider |
| `DASHBOARD_PASSPHRASE` | Dashboard encryption/decryption |

Platform tokens are referenced by `token_env` in `config.yaml`, so secret names can be changed if you prefer.

### 3. Enable GitHub Pages

- **Settings → Pages → Build and deployment → Source: GitHub Actions**
- Run the **Deploy dashboard (GitHub Pages)** workflow.
- Open the Pages URL and enter `DASHBOARD_PASSPHRASE` to unlock the dashboard.

### 4. Workflows

| Workflow | Trigger | Purpose |
| --- | --- | --- |
| `Publish` | Cron every 15 min + manual | Poll admin, healthcheck, publish due posts, commit state |
| `Content` | Cron every 4 hours + manual | Collect, draft, QC, render media, queue posts |
| `Reports` | Cron `0 20 * * *` (23:30 Tehran) + manual | Generate daily/weekly reports, optional notify |
| `Process dashboard commands` | Push to `data/commands/*.json`, cron every 30 min + manual | Apply dashboard commands, commit results |
| `Deploy dashboard (GitHub Pages)` | Push to dashboard code, cron every 30 min + manual | Build encrypted bundle, deploy `docs/` |
| `Tests` | Push/PR to `main` | Run unit tests |

All workflows that commit data share the `lumina-state` concurrency group. Commits use rebase + retry, and `data/state.json` / `data/queue.json` use a three-way JSON merge driver (`bot/jsonmerge.py`, configured in `.gitattributes` and each workflow) so concurrent state updates merge instead of producing text conflicts.

---

## Platform Notes

- **Telegram** — HTML parse mode, photos/captions, albums, blockquotes, optional link preview off by default.
- **Bale** — Bot API compatible; geo-block signatures route to assisted packs.
- **Eitaa** — Eitaayar-style API; conservative defaults; geo-block keywords and status codes configured.
- **Rubika** — Rubika Bot API v3; conservative defaults; geo-block handling enabled.
- **X** — plain text, 280-character weighted limit (URLs count as 23), long posts split into threaded replies, monthly cap checked before sending, images stay in assisted packs.
- **Instagram** — Graph API container flow or assisted mode; carousel posts supported; media required for actual publishing.

Third-party API endpoints and permissions change over time. Defaults are conservative; verify credentials and limits on each platform before enabling automatic publishing.

### Assisted Packs

When a post cannot be sent automatically (geo-block, missing media, platform restriction, X monthly cap, partial thread failure), Lumina writes a ready-to-paste pack to `data/assisted/` and notifies the admin. Pack retention is controlled by `geo_block.max_packs_kept`.

### Media Templates

`data/brand.yaml` defines 7 templates:

- `quote_card`
- `tip_card`
- `tool_of_day`
- `carousel_cover`
- `carousel_slide`
- `cta_card`
- `carousel_cta` (always appended as the final carousel slide)

Rendering uses Playwright when available. `--dry-run` skips rendering and pack writes.

---

## State & Data

- `data/state.json` — runtime state (schema **v4**): usage metrics, source health, trends, plan, assistant packs metadata, owner inputs, proposed angles, reports metadata, growth snapshots, dashboard logs.
- `data/queue.json` — queued posts and per-platform variants.
- `data/angles.json` — angle library.
- `data/tools.json` — tool knowledge base; freshness checks use a 60-day window for price/access claims.
- `data/brand.yaml` — brand colors, fonts, templates, watermark.
- `data/banned_phrases.json` — banned phrase list.
- `data/persona.md` — channel voice and style guide.
- `data/reports/` — generated daily/weekly report JSON.
- `data/assisted/` — manual publishing packs.
- `media/generated/` — rendered cards.

State schema migrations run automatically on load. JSON writes are atomic. `REPLACE_ME` placeholders are never sent to LLMs or platforms.

---

## Testing

The suite uses only the Python standard library:

```bash
python -m unittest discover -s tests -t . -v
```

Current status: **256 tests passing**.

Coverage includes config validation, models, state migrations, queue, planner, approval logic, admin routing/commands, LLM providers/cache/quota, content pipeline, QC/grounding/editorial, owner input, proposed angles, sources/feed parsing, media rendering with mocks, all platform adapters, assisted packs, X threads and monthly caps, reports/growth, dashboard payload/encryption/export, CLI wiring, and workflow-safe dry-run behavior.

Some tests use mocks for external HTTP, Playwright, LLM, and feed parsing because those services/packages are optional locally.

---

## Security Notes

- Never commit `.env`, API keys, PEM/key files, or `docs/data/`.
- The dashboard bundle is encrypted at rest and excluded from git.
- `GUIDE.md` is ignored by default for personal documentation.
- The repository must be **private** if you enable the dashboard or store personal owner notes in `data/`, even though the dashboard bundle itself is encrypted.
- Use a strong, unique `DASHBOARD_PASSPHRASE`; changing it requires re-exporting the bundle.
- Rotate any token immediately if a secret is accidentally committed.

---

## Limitations

- X, Instagram Graph, Bale, Eitaa, and Rubika APIs cannot be verified offline; test them with your real credentials before relying on automation.
- Feed URLs and third-party usage terms should be reviewed and kept current.
- Playwright/Chromium and brand fonts must be installed for real media rendering; install `requirements-content.txt` and run `playwright install --with-deps chromium` (the Content workflow does this).
- Reports summarize only data recorded by Lumina; member growth uses manual snapshots.
- The dashboard requires a browser; automated browser tests are not included.
- GitHub scheduled workflows can be delayed at busy times.

---

## License

Personal project. Add a license file if you plan to share or open-source it.

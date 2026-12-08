# LeadSense v3 — Full Codebase Audit, Bug Report & Free-Tier AI Roadmap

**Audit Date:** 2026-12-08  
**Scope:** Complete review of `app/`, `frontend/`, `alembic/`, and `docs/`  
**Goal:** Turn LeadSense from a local single-user prototype into a high-converting, `$0`-budget AI SaaS for agencies.

---

## 1. Executive Summary & Reality Check

LeadSense currently has a clean FastAPI security foundation, 8 signal source adapters (`github`, `show_hn`, `product_hunt`, `vc_funding`, `reddit`, `youtube`, `greenhouse`, `rss`), database tables for agency workflows (`TeamMember`, `OutreachLog`, `ScanRun`, `RadarConfig`), and a 6-view dashboard (`frontend/`).

However, **three major gaps** currently block real-world use and conversions:
1. **Frontend ↔ Backend Disconnects:** Key UI actions (Booking, Archiving, Restoring, Billing) don't save to the database, and CORS blocks `PUT`/`PATCH`/`DELETE` for cross-origin setups.
2. **Broken Discovery & Scoring:** The Radar ICP collapses to a single keyword (often `"india"`), causing scrapers to throw away most relevant leads, while scoring sliders are mostly unimplemented.
3. **Zero AI Implemented Yet:** Although `docs/superpowers/specs/2026-11-20-signal-portal-design.md` specifies **Gemini `2.5-flash-lite` + Groq fallback**, there is **no AI client, prompt, or LLM logic anywhere in `app/`**. Even the UI's "Regenerate" pitch button only swaps between two hardcoded JavaScript strings.

---

## 2. Critical Bugs (Frontend ↔ Backend & Persistence)

| # | Bug | Where | User Impact |
|---|---|---|---|
| **B1** | **Status changes don't save** | `frontend/app.js` (lines 657–668, 755–772) | Clicking **Mark booked**, **Archive lead**, or **Restore** only updates in-memory JS state. It never calls `PATCH /leads/{lead_id}`, so refreshing the page wipes all changes. |
| **B2** | **CORS blocks writes & auth headers** | `app/main.py` (lines 126–132) | `CORSMiddleware` only allows `GET`, `POST` and headers `Accept`, `Content-Type`. Cross-origin requests using `PUT` (`/leads/radar`), `PATCH`/`DELETE` (`/leads/{id}`), `Authorization`, or `X-API-Key` fail preflight. |
| **B3** | **UI CSV export is unsafe** | `frontend/app.js` (lines 720–732) | `exportLeadsCsv()` builds raw CSV in JS without quote-escaping or formula-injection protection, bypassing the hardened `GET /leads/export` endpoint (`app/services/export.py`). |
| **B4** | **500-lead cap & fake quota** | `frontend/app.js` (lines 129, 488) | Dashboard loads `GET /leads/?limit=500` once and paginates in memory. Leads beyond 500 are invisible, and the `0 / 250` quota bar just counts `state.leads.length` (dropping if leads are deleted). |
| **B5** | **Auth locks out the UI** | `app/core/auth.py` + `frontend/app.js` | Turning on `AUTH_REQUIRED=true` requires `X-API-Key` or `Bearer` token on writes, but `frontend/app.js` never sends auth headers or prompts for a key. |

---

## 3. Backend, Scraper & Scoring Bugs

| # | Bug | Where | Impact |
|---|---|---|---|
| **B6** | **Dead agency tables & schemas** | `app/db/models.py`, `app/schemas/lead.py`, `app/api/leads.py` | `TeamMember`, `OutreachLog`, and `ScanRun` exist in SQLite/Alembic, but have **zero API routes**. `ScanRun` is never recorded on sync, outreach drafts/sends aren't saved, and team assignment has no endpoints. |
| **B7** | **Background scheduler stuck in v1** | `app/services/automation.py` | `auto_sync_github_gigs()` is hardcoded to `GitHubProvider().fetch_leads("fastapi")`. It ignores `RadarConfig`, `SYNC_KEYWORDS`, and `apply_radar_scoring()`. |
| **B8** | **No cooldown on 7 of 8 sources** | `app/api/leads.py` (lines 217–252) | `sync_cooldown.claim()` only runs for `source == "github"`. Rapidly syncing Reddit, Show HN, Product Hunt, VC Funding, YouTube, RSS, or Greenhouse has no cooldown. |
| **B9** | **Scrapers silently drop redirects** | `app/services/providers/launches.py`, `rss.py`, `reddit.py`, `youtube.py`, `job_boards.py` | All use `allow_redirects=False` and `continue` on non-200 status. Any feed returning `301`/`302`/`308` (e.g., `www.` or trailing-slash redirects) silently returns 0 leads. |
| **B10** | **Radar ICP collapses to 1 word** | `app/services/radar.py` (lines 21–28) | `build_radar_search_keyword()` picks only the **first** valid term from `target_location` + `industry`. Because `target_location` defaults to `"India"`, searches become `"india"`, missing most SaaS/AI leads. |
| **B11** | **RSS/Launch feeds over-filter** | `launches.py` (line 69), `rss.py` (line 63) | Items are dropped if their title doesn't literally contain `keyword` (unless `keyword` is `"all"` or `"fastapi"`). With `keyword="india"`, almost every Product Hunt & TechCrunch Venture lead is discarded. |
| **B12** | **Scoring penalizes custom keywords** | `app/services/scorer.py`, `app/services/radar.py` | `ProgressionEngine` averages `my_skills` across `len(tech_stack)`. Unknown search keywords score `0` and drag down the average. Meanwhile, `weight_recency`, `weight_contact`, and `auto_tune` in `RadarConfig` are completely unused. |
| **B13** | **Inconsistent source names** | `app/services/providers/*.py` | Providers save `"Show HN"`, `"Product Hunt"`, `"VC Funding"`, while `RadarConfig` stores `"show_hn"`, `"product_hunt"`, `"vc_funding"`. |
| **B14** | **Contact/MX fields never populated** | `app/db/models.py` | `contact_email`, `email_source`, `mx_verified`, and `mx_checked_at` are always empty, so **Open in Gmail** opens with a blank `To:` field. |

---

## 4. Free-Tier AI Architecture (`$0/month` Strategy)

Because the product is an **AI-powered** agency SaaS on a strict `$0` budget, AI must be used **selectively where it directly increases reply/booking rates**—never wasted on bulk scraping or simple filtering.

### Recommended `$0` Model Stack
1. **Primary Model:** **Google Gemini `2.5-flash-lite`** (or `gemini-2.5-flash` via Google AI Studio Free Tier) — fast, low-latency, supports structured JSON output for gap audits and pitch generation.
2. **Automatic Fallback:** **Groq Free Tier** (`llama-3.1-8b-instant` for fast classification/pitches, `llama-3.3-70b-versatile` for deeper dossier audits) — triggers automatically if Gemini returns `429` rate-limit errors.
3. **Cost & Quota Guardrails:**
   - **On-Demand Only:** Never run LLM calls during background/bulk `POST /leads/sync`. Only trigger AI when a user clicks **Research Lead** or **Generate Pitch** (or on top-scoring leads).
   - **Cache in DB:** Store generated audits (`ai_audit_json`) and pitches (`OutreachLog`) in the database so reopening a lead costs `0` tokens.
   - **Strict Grounding:** Pass only the scraped facts (title, signal source, URL, extracted homepage text, `RadarConfig.offer`) into the prompt and forbid invented metrics or fake familiarity.

### 4 High-ROI AI Features to Add

1. **Smart ICP-to-Query Expander (Fixes Discovery):**
   - *Problem:* Searching `"india"` or `"B2B SaaS"` literally misses 90% of buyers.
   - *AI Role:* When the user saves `RadarConfig` (`industry`, `company_size`, `offer`, `target_location`), make **one** cached LLM call to generate 3–5 clean, source-specific search queries (e.g., for Show HN, Reddit, GitHub) and relevant positive/negative keywords.
2. **On-Demand Lead Gap Auditor (Dossier Intelligence):**
   - *Problem:* Cold pitches fail when they don't show you looked at the prospect's business.
   - *AI Role:* After fetching the lead's public homepage/changelog/YouTube feed (via SSRF-safe HTTP fetch), the LLM outputs a structured JSON audit:
     - `company_summary` (1 sentence)
     - `detected_gaps` (e.g., *"No product demo video above the fold"*, *"Changelog hasn't updated in 45 days"*)
     - `recommended_angle` tied to `RadarConfig.offer`
3. **Signal-Grounded Pitch Humanizer (`email` + `DM`):**
   - *Problem:* Current pitch is a generic `"hey X, saw Y, open to a chat?"`.
   - *AI Role:* Generate a **<55-word plain-text email** (lowercase subject, zero AI clichés like *"hope this finds you well"* or em-dashes, 1 specific observation from the audit, soft CTA) plus a **1–2 sentence DM** for Reddit/X/LinkedIn.
4. **Reply Sentiment & Follow-Up Suggester:**
   - *Problem:* Agencies need to triage replies fast.
   - *AI Role:* When a user pastes/logs a reply in `OutreachLog`, classify it (`positive_reply`, `objection`, `not_interested`, `unsubscribe`) and draft a tailored next response.

---

## 5. High-Conversion Product & SaaS Improvements

1. **Wire the Core Conversion Loop First:**
   - Connect **Mark booked**, **Archive**, and **Restore** to `PATCH /leads/{id}`.
   - Expose `ScanRun`, `OutreachLog`, and `TeamMember` endpoints so `Last discovery`, `Due Today` follow-ups (Steps 1–4), and team send caps (`25/day` per member) are real.
   - Fix `RadarConfig` scoring so `weight_gap`, `weight_recency`, `weight_fit`, and `weight_contact` actually compute a transparent 0–100 score.
2. **Public Contact Extraction + Honest MX Checks:**
   - On Dossier research, check the prospect's public domain (`/`, `/about`, `/contact`) for `mailto:` or public business emails + social handles (X, LinkedIn, GitHub), and run a DNS MX lookup (labeled clearly as *"Domain accepts email (MX)"*, not *"Guaranteed deliverable"*).
3. **Conversion Analytics (Not Just Volume):**
   - Track **Reply Rate** and **Booked Rate per Signal Source** (e.g., *VC Funding: 14% reply rate vs. GitHub: 2%*) so agencies double down on high-converting channels.
4. **Multi-Tenant SaaS Readiness (Before External Customers):**
   - Add `workspace_id` to every table, migrate from SQLite to Postgres (Supabase) with Row-Level Security (RLS), validate Supabase JWTs in FastAPI, and track monotonic `leads_used_this_cycle` for billing tiers.

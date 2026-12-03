"""
track_applications.py

End-of-day job application tracker.

What it does:
1. Searches Gmail for likely application-related emails (confirmations,
   rejections, next-round/assessment invites) received since the last
   successful run (tracked in state/last_run.json).
2. Sends each candidate email's subject + sender + body to Gemini, which
   classifies it and extracts structured fields (company, role, platform).
3. Confirmations are appended as new "Applied" rows; rejections and
   next-round emails update the status of the matching existing row (or add
   a new row if the original application was never logged).
4. Updates the "last run" timestamp and the set of processed Gmail message IDs.
5. On days with updates, emails a summary to NOTIFY_EMAIL (optional), plus a
   separate reminder for each application that moved to a next round.

Environment variables required (set as GitHub Actions secrets):
- GMAIL_CLIENT_ID
- GMAIL_CLIENT_SECRET
- GMAIL_REFRESH_TOKEN        (reuse the same OAuth app you already use for
                               sending Gmail notifications in the job-application-agent)
- GEMINI_API_KEY
- START_DATE (optional)        YYYY-MM-DD; scan emails from this date instead
                               of the last run (set from the Run workflow form)
- RESET_DATA (optional)        "RESET" clears all tracked applications first
- GMAIL_APP_PASSWORD, NOTIFY_EMAIL (optional) -- send the daily summary from
                               the tracked mailbox to NOTIFY_EMAIL

Files this script reads/writes, in TRACKER_DATA_DIR (default: next to this
script; the workflow uses a checkout of the `data` branch):
- applications.csv           the running log
- applications_by_company.md the same, grouped by company
- state/last_run.json        {"last_run_utc": "...", "processed_ids": [...]}
"""

import os
import re
import json
import csv
import io
import base64
import smtplib
import sys
import time
from email.message import EmailMessage
from datetime import datetime, timedelta, timezone
from pathlib import Path

from google.oauth2.credentials import Credentials
from google.auth.exceptions import RefreshError
from google.auth.transport.requests import Request
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

# google-genai 3.x uses httpx2 (same API, new name); 2.x uses httpx. Only the
# network error classes are needed, to retry dropped connections.
try:
    import httpx2 as httpx
except ImportError:
    import httpx
from google import genai
from google.genai import errors as genai_errors
from google.genai import types as genai_types

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

REPO_ROOT = Path(__file__).resolve().parent
# The workflow checks out the `data` branch into its own folder and points
# TRACKER_DATA_DIR at it, so the data never lands on the code branch.
DATA_DIR = Path(os.environ.get("TRACKER_DATA_DIR") or REPO_ROOT).resolve()
CSV_PATH = DATA_DIR / "applications.csv"
STATE_PATH = DATA_DIR / "state" / "last_run.json"
SUMMARY_PATH = DATA_DIR / "applications_by_company.md"

CSV_HEADERS = [
    "company",
    "role",
    "job_id",
    "skills_required",
    "date_applied",
    "platform",
    "status",
    "email_subject",
    "gmail_message_id",
    "status_updated",
    "next_step_details",
    # Added later; older rows have them blank.
    "next_step_type",
    "next_step_due",
    "first_response_date",
    "work_mode",
    "location",
    "employment_type",
    "salary",
    # Job-safety check and duplicate detection (see "Job safety" below).
    "sender",
    "risk_level",
    "risk_reasons",
    "duplicate_group",
]

STATUS_APPLIED = "Applied"
STATUS_REJECTED = "Rejected"
STATUS_NEXT_ROUND = "Next Round"
STATUS_OFFER = "Offer"

# Details about the job that any email may mention; filled in when a row
# doesn't have them yet.
JOB_DETAIL_FIELDS = (
    "role", "job_id", "skills_required", "platform",
    "work_mode", "location", "employment_type", "salary",
)
# Two confirmations for the same company and role this close together are one
# application (e.g. LinkedIn's "application sent" plus the company's own email).
DUPLICATE_WINDOW_DAYS = 3

# Keywords that decide which emails are recorded. Matching is case-insensitive
# and looks at the subject and body. Edit these lists to tune what gets picked up.
CONFIRMATION_PHRASES = [
    "thank you",
    "thank you for applying",
    "thanks for applying",
    "your application has been received",
    "we have received your application",
    "we've received your application",
]

REJECTION_PHRASES = [
    "unfortunately",
    "large volume",
    "unable",
    "not moving forward",
    "not be moving forward",
    "we have decided",
    "other candidate",
    "other candidates",
    "move forward with other candidates",
    "decided to pursue other candidates",
]

NEXT_STEP_PHRASES = [
    "assessment",
    "survey",
    "next round",
    "next step",
    "coding challenge",
    "online test",
    "hackerrank",
    "codesignal",
    "interview",
]

OFFER_PHRASES = [
    "offer letter",
    "pleased to offer",
    "happy to offer",
    "excited to offer",
    "job offer",
]

# Words that tie an email to a job application, so generic emails that just
# say "thank you" or "unfortunately" aren't sent to the LLM.
JOB_CONTEXT_TERMS = [
    "application", "applied", "applying", "position", "candidacy", "candidate",
]


def _gmail_or(terms: list[str]) -> str:
    # Gmail matches phrases anywhere, so drop a phrase that already contains a
    # shorter one in the list ("thank you for applying" is covered by "thank you").
    # Fewer terms keeps each search under Gmail's per-minute query-cost quota.
    # Whole-word check, since Gmail doesn't treat "candidate" as matching "candidates".
    terms = [
        t for t in terms
        if not any(o != t and re.search(rf"\b{re.escape(o)}\b", t) for o in terms)
    ]
    return "(" + " OR ".join(f'"{t}"' for t in terms) + ")"


# Gmail rejects one big search with every keyword ("Quota exceeded for quota
# metric 'Total Query Cost'"), so run a small search per group and merge the
# results. Bare terms (no "subject:" prefix) also match the body; each keyword
# must appear with a job word. The LLM does the precise classification afterward.
GMAIL_QUERIES = [
    '(subject:"application" OR subject:"applied")',
] + [
    f"{_gmail_or(phrases)} {_gmail_or(JOB_CONTEXT_TERMS)}"
    for phrases in (CONFIRMATION_PHRASES, REJECTION_PHRASES, NEXT_STEP_PHRASES, OFFER_PHRASES)
]

# Applied to every search. Confirmations/rejections land in Primary or Updates;
# Promotions/Social and job-alert digests are mostly noise that would use up
# the Gemini free-tier quota. (LinkedIn's "application sent" emails come from
# jobs-noreply@, not jobalerts-noreply@, so they are kept.)
# -from:me skips your own sent mail: replies to recruiters and the tracker's
# own summary and reminder emails, which mention the same keywords.
GMAIL_EXCLUDE = (
    "-from:me -category:promotions -category:social "
    "-from:jobalerts-noreply@linkedin.com -from:alert@indeed.com"
)

# Tried in order; when the first is overloaded (503) or rate-limited, the
# lighter model usually still has capacity.
GEMINI_MODELS = ["gemini-flash-latest", "gemini-flash-lite-latest"]
# The SDK waits forever by default; a request that hangs counts as a failure
# after this long, and the next model is tried.
GEMINI_TIMEOUT_SECONDS = 90
# A run stops taking new emails after this many minutes, saves its progress,
# and leaves the rest for the next run (override with MAX_RUN_MINUTES).
DEFAULT_MAX_RUN_MINUTES = 40

EXTRACTION_PROMPT = """You are helping track the status of job applications from emails \
(e.g. from LinkedIn, Indeed, Greenhouse, Lever, Workday, iCIMS, SmartRecruiters, Ashby, \
a company's own careers page, etc.).

Email metadata:
Date received: {email_date}
From: {sender}
Subject: {subject}
Body: {snippet}

Keyword matches found by a simple text scan (hints only; use your judgment):
- confirmation keywords: {confirmation_hits}
- rejection keywords: {rejection_hits}
- next-step keywords: {next_step_hits}
- offer keywords: {offer_hits}

Classify the email as exactly one email_type:
- "application_confirmation": confirms a job application was submitted/received \
(typically "Thank you for applying", "We have received your application").
- "rejection": the company is not moving forward with the candidate (typically \
"Unfortunately...", "due to the large volume of applications", "we are unable to...", \
"not moving forward", "decided to pursue other candidates").
- "next_step": the candidate is being taken forward, e.g. an online assessment, \
coding challenge, survey/questionnaire to complete, or an interview invitation/scheduling. \
A reminder to complete a step that was already requested is still "next_step".
- "offer": the company is offering the candidate the job.
- "other": anything else (newsletters, job-alert digests, recommendations, marketing, \
account/security emails, or emails not about a specific application by the candidate).

An email that only confirms the candidate finished a step ("Thank you for completing \
the assessment", "We received your responses") is "other", since nothing new is asked.

Keywords are only hints: "thank you" also appears in rejections, and "unable" or \
"survey" can appear in unrelated emails. Decide based on the overall meaning.

Extract the company and role the email is about. For "next_step", put the action \
required and any assessment/survey/scheduling link in next_step_details (copy links \
exactly as they appear). Some emails include a requisition/job ID (e.g. "Job ID: 12345", \
"Req #R-00123") and/or required skills; extract them if present, otherwise use null. \
Also extract, only when the email states them:
- work_mode: "Remote", "Hybrid" or "On-site".
- location: city and state/country of the job.
- employment_type: "Full-time", "Part-time", "Contract", "Internship" or "Temporary".
- salary: the pay or range exactly as written (e.g. "$85,000-$95,000/yr").
- next_step_type (only for "next_step"): "Assessment" (test, coding challenge, \
recorded/video screening), "Survey" (questionnaire, form, work-authorization or EEO \
questions), "Interview" (call or interview to attend or schedule), or "Other".
- scam_signals: short phrases for any warning signs of a fake job or recruitment scam \
that the email actually shows, for example: asks for money or fees, asks you to buy \
equipment or deposit a check, asks for SSN or bank details before a formal offer, \
interview only by chat app (Telegram, WhatsApp, Signal), an offer without any interview, \
pay far above normal for the role, vague company details, pressure to act immediately, \
recruiter using a personal email address. An empty list when there are none; do not \
flag normal hiring emails.
- next_step_due (only for "next_step"): the deadline to complete it, or the date of a \
scheduled interview, as YYYY-MM-DD. Work out relative deadlines ("within 4 days", \
"by Friday") from the date received.

Do not guess or invent values that are not actually present in the text.

Respond with ONLY JSON, no other text. Normally that is one object in the shape below. \
If the email is about several different applications (e.g. "updates on your 3 \
applications"), respond with a JSON array containing one such object per application.
The object's exact shape:
{{
  "email_type": "application_confirmation" | "rejection" | "next_step" | "offer" | "other",
  "company": "string or null",
  "role": "string or null",
  "platform": "string or null (e.g. LinkedIn, Indeed, Greenhouse, Workday, Company Careers Page)",
  "job_id": "string or null",
  "skills_required": "comma-separated string or null",
  "next_step_details": "string or null",
  "next_step_type": "Assessment" | "Survey" | "Interview" | "Other" | null,
  "next_step_due": "YYYY-MM-DD or null",
  "work_mode": "Remote" | "Hybrid" | "On-site" | null,
  "location": "string or null",
  "employment_type": "Full-time" | "Part-time" | "Contract" | "Internship" | "Temporary" | null,
  "salary": "string or null",
  "scam_signals": ["string", ...]
}}
"""


# ---------------------------------------------------------------------------
# Gmail
# ---------------------------------------------------------------------------

REQUIRED_ENV_VARS = [
    "GMAIL_CLIENT_ID",
    "GMAIL_CLIENT_SECRET",
    "GMAIL_REFRESH_TOKEN",
    "GEMINI_API_KEY",
]


def fatal(title: str, message: str):
    """Stop the run with an error shown on the Actions run page, not only in the log."""
    gh_annotation("error", title, message)
    sys.exit(f"ERROR: {message}")


def check_env():
    missing = [name for name in REQUIRED_ENV_VARS if not os.environ.get(name)]
    if missing:
        fatal(
            "Missing secrets",
            f"Missing required secret(s): {', '.join(missing)}. "
            "Add them under Settings -> Secrets and variables -> Actions.",
        )


def get_gmail_service():
    creds = Credentials(
        token=None,
        refresh_token=os.environ["GMAIL_REFRESH_TOKEN"],
        client_id=os.environ["GMAIL_CLIENT_ID"],
        client_secret=os.environ["GMAIL_CLIENT_SECRET"],
        token_uri="https://oauth2.googleapis.com/token",
        scopes=["https://www.googleapis.com/auth/gmail.readonly"],
    )
    try:
        creds.refresh(Request())
    except RefreshError as e:
        fatal(
            "Gmail sign-in failed",
            f"Gmail OAuth refresh failed: {e}. "
            "Check the GMAIL_* secrets. Most often (invalid_grant) the refresh "
            "token has expired or been revoked: if your "
            "Google Cloud OAuth consent screen is in 'Testing' mode, refresh tokens "
            "expire after 7 days -- set it to 'In production' (Google Auth Platform "
            "-> Audience -> Publish app), then run get_refresh_token.py locally and "
            "update the GMAIL_REFRESH_TOKEN secret.",
        )
    return build("gmail", "v1", credentials=creds, cache_discovery=False)


def _execute_with_retry(request, attempts: int = 4):
    """Execute a Gmail API request, backing off on rate-limit errors."""
    for attempt in range(attempts):
        try:
            # num_retries covers 5xx responses and dropped connections.
            return request.execute(num_retries=3)
        except HttpError as e:
            rate_limited = e.resp.status == 429 or (
                e.resp.status == 403 and "rateLimitExceeded" in str(e)
            )
            if not rate_limited or attempt == attempts - 1:
                raise
            wait = 30 * (attempt + 1)
            print(f"[debug] Gmail rate limit; retrying in {wait}s")
            time.sleep(wait)


def search_candidate_messages(service, since_utc: datetime):
    # Gmail search only supports day granularity for "after:", so we filter
    # more precisely afterward using the message's internalDate.
    after_str = since_utc.strftime("%Y/%m/%d")

    message_ids = []
    for terms in GMAIL_QUERIES:
        query = f"{terms} {GMAIL_EXCLUDE} after:{after_str}"
        request = service.users().messages().list(userId="me", q=query, maxResults=100)
        while request is not None:
            response = _execute_with_retry(request)
            message_ids.extend(m["id"] for m in response.get("messages", []))
            request = service.users().messages().list_next(request, response)
    # The searches overlap; keep the first occurrence of each ID.
    return list(dict.fromkeys(message_ids))


def _extract_plain_text(payload: dict) -> str:
    """Walk a Gmail message payload and return the best plain-text body found."""
    if payload.get("mimeType") == "text/plain" and payload.get("body", {}).get("data"):
        return base64.urlsafe_b64decode(payload["body"]["data"]).decode("utf-8", errors="ignore")

    for part in payload.get("parts", []) or []:
        text = _extract_plain_text(part)
        if text:
            return text
    return ""


def _all_text(payload: dict) -> str:
    """Every text/plain and text/html part, decoded and joined, for the
    job-safety checks (links often live only in the HTML part)."""
    out = []
    if payload.get("mimeType") in ("text/plain", "text/html") and payload.get("body", {}).get("data"):
        out.append(base64.urlsafe_b64decode(payload["body"]["data"]).decode("utf-8", errors="ignore"))
    for part in payload.get("parts", []) or []:
        out.append(_all_text(part))
    return "\n".join(x for x in out if x)


def fetch_message_summary(service, msg_id: str):
    msg = _execute_with_retry(
        service.users().messages().get(userId="me", id=msg_id, format="full")
    )
    headers = {h["name"]: h["value"] for h in msg["payload"].get("headers", [])}
    internal_date_ms = int(msg["internalDate"])

    body_text = _extract_plain_text(msg["payload"]) or msg.get("snippet", "")
    # Cap length so we don't blow up prompt size on huge HTML-derived emails.
    body_text = body_text[:4000]

    return {
        "id": msg_id,
        "sender": headers.get("From", ""),
        "subject": headers.get("Subject", ""),
        "snippet": body_text,
        "full_text": _all_text(msg["payload"])[:50000] or body_text,
        "internal_date": datetime.fromtimestamp(internal_date_ms / 1000, tz=timezone.utc),
    }


# ---------------------------------------------------------------------------
# Gemini extraction
# ---------------------------------------------------------------------------

def keyword_hits(email: dict) -> dict[str, list[str]]:
    """Code-level scan for the configured keywords. Passed to the LLM as hints
    and logged for debugging; the LLM makes the final call since keywords like
    "thank you" also show up in rejections."""
    haystack = f"{email['subject']} {email['snippet']}".lower()
    return {
        "confirmation": [p for p in CONFIRMATION_PHRASES if p in haystack],
        "rejection": [p for p in REJECTION_PHRASES if p in haystack],
        "next_step": [p for p in NEXT_STEP_PHRASES if p in haystack],
        "offer": [p for p in OFFER_PHRASES if p in haystack],
    }


EMAIL_TYPE_TO_STATUS = {
    "application_confirmation": STATUS_APPLIED,
    "rejection": STATUS_REJECTED,
    "next_step": STATUS_NEXT_ROUND,
    "offer": STATUS_OFFER,
}


def gh_annotation(level: str, title: str, message: str):
    """Show a message on the GitHub Actions run page (no-op formatting outside CI)."""
    message = message.replace("%", "%25").replace("\r", "").replace("\n", "%0A")
    print(f"::{level} title={title}::{message}")


class LLMUnavailableError(Exception):
    """Gemini could not be reached; the email should be retried next run."""


def generate_with_retry(client: "genai.Client", prompt: str, attempts: int = 4):
    """Call Gemini, falling back across GEMINI_MODELS and backing off on
    rate-limit / overload errors (common on the free tier)."""
    for attempt in range(attempts):
        errors_by_model = {}
        for model in GEMINI_MODELS:
            try:
                return client.models.generate_content(
                    model=model,
                    contents=prompt,
                    config=genai_types.GenerateContentConfig(
                        max_output_tokens=2000,
                        response_mime_type="application/json",
                    ),
                )
            except genai_errors.ClientError as e:
                # 429: rate-limited; 404: model alias not available to this key.
                if e.code not in (404, 429):
                    raise
                last_error = e
            except (genai_errors.ServerError, httpx.HTTPError) as e:
                # httpx.HTTPError covers dropped connections mid-request.
                last_error = e
            errors_by_model[model] = str(last_error)[:300]
            print(f"  [debug] Gemini {model} error ({last_error})")
        if attempt == attempts - 1:
            break
        wait = 15 * (attempt + 1)
        print(f"  [debug] all Gemini models failed; retrying in {wait}s")
        time.sleep(wait)
    raise LLMUnavailableError("; ".join(f"{m}: {e}" for m, e in errors_by_model.items()))


def extract_with_llm(client: "genai.Client", email: dict) -> list[dict]:
    """Classify one email. Returns one dict per application it is about
    (usually one), leaving out anything that is not a tracked email type."""
    hits = keyword_hits(email)
    prompt = EXTRACTION_PROMPT.format(
        email_date=email["internal_date"].strftime("%Y-%m-%d (%A)"),
        sender=email["sender"],
        subject=email["subject"],
        snippet=email["snippet"],
        confirmation_hits=", ".join(hits["confirmation"]) or "none",
        rejection_hits=", ".join(hits["rejection"]) or "none",
        next_step_hits=", ".join(hits["next_step"]) or "none",
        offer_hits=", ".join(hits["offer"]) or "none",
    )
    response = generate_with_retry(client, prompt)
    text = (response.text or "").strip()
    print(f"  [debug] subject={email['subject']!r}")
    print(f"  [debug] keyword_hits={hits}")
    print(f"  [debug] gemini raw response: {text!r}")

    try:
        data = json.loads(text)
    except json.JSONDecodeError as e:
        print(f"  [debug] JSON parse failed: {e}")
        return []

    # Usually one object; an array when the email covers several applications.
    items = data if isinstance(data, list) else [data]
    results = []
    for item in items:
        if not isinstance(item, dict):
            print(f"  [debug] ignoring non-object item in Gemini response: {item!r}")
        elif item.get("email_type") not in EMAIL_TYPE_TO_STATUS:
            print(f"  [debug] Gemini classified this as {item.get('email_type')!r}; ignoring")
        else:
            results.append(item)
    return results


# ---------------------------------------------------------------------------
# State + CSV
# ---------------------------------------------------------------------------

def load_state() -> dict:
    if STATE_PATH.exists():
        return json.loads(STATE_PATH.read_text())
    return {"last_run_utc": None, "processed_ids": []}


def _write_atomically(path: Path, text: str):
    """Write via a temporary file and rename, so a run cancelled mid-write
    never leaves a half-written file behind."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, newline="")
    os.replace(tmp, path)


def save_state(state: dict):
    _write_atomically(STATE_PATH, json.dumps(state, indent=2))


def load_rows() -> list[dict]:
    if not CSV_PATH.exists():
        return []
    with CSV_PATH.open(newline="") as f:
        # Older CSVs lack the newer columns; fill them in as blank.
        return [{h: row.get(h) or "" for h in CSV_HEADERS} for row in csv.DictReader(f)]


def save_rows(rows: list[dict]):
    """Write applications.csv grouped by company (then by date_applied)."""
    rows.sort(key=lambda r: (r["company"].lower(), r["date_applied"]))
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=CSV_HEADERS)
    writer.writeheader()
    writer.writerows(rows)
    _write_atomically(CSV_PATH, buf.getvalue())


def _norm(text: str | None) -> str:
    return " ".join((text or "").lower().split())


def _loosely_equal(a: str, b: str) -> bool:
    # "TransUnion" vs "TransUnion LLC", "Data Analyst" vs "Data Analyst Intern".
    return bool(a and b) and (a in b or b in a)


_ROLE_ABBREVIATIONS = {"sr": "senior", "jr": "junior", "mgr": "manager", "eng": "engineer", "assoc": "associate"}


def _role_words(role: str) -> set[str]:
    words = re.findall(r"[a-z0-9]+", role.lower())
    return {_ROLE_ABBREVIATIONS.get(w, w) for w in words}


def _same_role(a: str, b: str) -> bool:
    """Loose title match: one contains the other, or they share most words
    ("Sr Data Analyst" ~ "Senior Data Analyst", but not "BI Analyst" ~ "Data Analyst")."""
    if _loosely_equal(a, b):
        return True
    wa, wb = _role_words(a), _role_words(b)
    return bool(wa and wb) and len(wa & wb) / len(wa | wb) >= 0.5


def find_matching_row(rows: list[dict], company: str | None, role: str | None) -> dict | None:
    """Find the logged application a status email refers to: same company and
    a matching role, most recently applied. When the email names no role, or a
    row has no role, the latest application at that company is used. When the
    email names a role that differs from every logged one, there is no match
    (a new row is added rather than updating a different job)."""
    company_n, role_n = _norm(company), _norm(role)
    same_company = [r for r in rows if _loosely_equal(_norm(r["company"]), company_n)]
    if not same_company:
        return None
    if role_n:
        candidates = [r for r in same_company if _same_role(_norm(r["role"]), role_n)]
        if not candidates:
            candidates = [r for r in same_company if not r["role"].strip()]
    else:
        candidates = same_company
    return max(candidates, key=lambda r: r["date_applied"]) if candidates else None


def find_duplicate(rows: list[dict], company: str | None, role: str | None, day: str) -> dict | None:
    """A row this confirmation repeats: same company, same role (or both
    blank), applied within DUPLICATE_WINDOW_DAYS."""
    company_n, role_n = _norm(company), _norm(role)
    for r in rows:
        if not _loosely_equal(_norm(r["company"]), company_n):
            continue
        r_role = _norm(r["role"])
        if (role_n or r_role) and not _loosely_equal(r_role, role_n):
            continue
        try:
            gap = abs((datetime.fromisoformat(day) - datetime.fromisoformat(r["date_applied"])).days)
        except ValueError:
            continue
        if gap <= DUPLICATE_WINDOW_DAYS:
            return r
    return None


def _clean_date(value) -> str:
    """Keep a YYYY-MM-DD the model returned; drop anything else."""
    value = (value or "").strip()
    try:
        datetime.strptime(value, "%Y-%m-%d")
    except ValueError:
        return ""
    return value


# Placeholder values the model sometimes returns instead of null.
_NOT_STATED = {"unknown", "unknown role", "unknown company", "n/a", "na", "none", "null", "not specified", "not stated"}


def _value(extracted: dict, field: str) -> str:
    value = str(extracted.get(field) or "").strip()
    return "" if value.lower() in _NOT_STATED else value


def _fill_details(row: dict, extracted: dict):
    for field in JOB_DETAIL_FIELDS:
        if not row[field] and _value(extracted, field):
            row[field] = _value(extracted, field)


def _link_host(text: str) -> str:
    m = re.search(r"https?://([^/\s)>\]]+)", text or "")
    return m.group(1).lower() if m else ""


def _is_same_step(row: dict, step_type: str, details: str, due: str) -> bool:
    """Whether a next-step email repeats the step this row already has (a
    reminder or follow-up), rather than asking for something new. New means:
    a different step type, a link to a different site, or a changed date."""
    if row["status"] != STATUS_NEXT_ROUND:
        return False
    # Rows logged before step types were recorded have none; don't treat that as a change.
    if row["next_step_type"] and step_type != row["next_step_type"]:
        return False
    old_host, new_host = _link_host(row["next_step_details"]), _link_host(details)
    if old_host and new_host and old_host != new_host:
        return False
    if due and due != row["next_step_due"]:
        # An interview being scheduled or moved always matters; for other steps
        # only a changed deadline does (a first-seen one is just filled in).
        if step_type == "Interview" or row["next_step_due"]:
            return False
    return True


def record_email(rows: list[dict], email: dict, extracted: dict) -> tuple[str, dict]:
    """Apply one classified email to rows, and run the job-safety check on it."""
    action, row = _record_email(rows, email, extracted)
    no_application = action == "added" and row["status"] != STATUS_APPLIED
    points, reasons = assess_risk(
        email, row["company"] or _value(extracted, "company"),
        extracted.get("scam_signals") or [], no_application_on_record=no_application,
        own_address=MAILBOX,
    )
    apply_risk(row, points, reasons, _sender_address(email.get("sender", "")))
    return action, row


def _record_email(rows: list[dict], email: dict, extracted: dict) -> tuple[str, dict]:
    """Apply one classified email to rows.
    Returns ("added" | "updated" | "duplicate" | "repeat", row); a duplicate
    confirmation or a repeat of an open next step is not news."""
    status = EMAIL_TYPE_TO_STATUS[extracted["email_type"]]
    email_date = email["internal_date"].strftime("%Y-%m-%d")
    is_next_step = status == STATUS_NEXT_ROUND

    if status == STATUS_APPLIED:
        row = find_duplicate(rows, extracted.get("company"), extracted.get("role"), email_date)
        if row is not None:
            _fill_details(row, extracted)
            return "duplicate", row
    else:
        row = find_matching_row(rows, extracted.get("company"), extracted.get("role"))
        if row is not None and is_next_step:
            step_type = _value(extracted, "next_step_type") or "Other"
            details = _value(extracted, "next_step_details")
            due = _clean_date(extracted.get("next_step_due"))
            if _is_same_step(row, step_type, details, due):
                # Keep the original step and date; only fill in what was missing.
                row["next_step_details"] = row["next_step_details"] or details
                row["next_step_due"] = row["next_step_due"] or due
                _fill_details(row, extracted)
                return "repeat", row
        if row is not None:
            row["status"] = status
            row["status_updated"] = email_date
            row["first_response_date"] = row["first_response_date"] or email_date
            row["next_step_details"] = (extracted.get("next_step_details") or "") if is_next_step else row["next_step_details"]
            row["next_step_type"] = (extracted.get("next_step_type") or "Other") if is_next_step else row["next_step_type"]
            # A deadline only matters while the next step is open.
            row["next_step_due"] = _clean_date(extracted.get("next_step_due")) if is_next_step else ""
            _fill_details(row, extracted)
            return "updated", row

    row = {field: "" for field in CSV_HEADERS}
    _fill_details(row, extracted)
    row.update(
        {
            # For a status email with no logged application, the email date is
            # the best available stand-in for when it was applied.
            "date_applied": email_date,
            "company": _value(extracted, "company"),
            "status": status,
            "email_subject": email["subject"],
            "gmail_message_id": email["id"],
            "status_updated": email_date,
            "first_response_date": "" if status == STATUS_APPLIED else email_date,
            "next_step_details": (extracted.get("next_step_details") or "") if is_next_step else "",
            "next_step_type": (extracted.get("next_step_type") or "Other") if is_next_step else "",
            "next_step_due": _clean_date(extracted.get("next_step_due")) if is_next_step else "",
        }
    )
    rows.append(row)
    return "added", row


# ---------------------------------------------------------------------------
# Job safety: warning signs of fake jobs and recruitment scams
# ---------------------------------------------------------------------------
# No check can prove a job is real. These flag the common signs of fake job
# offers so you can verify the company before sharing details or money.

FREE_EMAIL_DOMAINS = {
    "gmail.com", "googlemail.com", "yahoo.com", "ymail.com", "outlook.com", "hotmail.com",
    "live.com", "msn.com", "aol.com", "icloud.com", "me.com", "mac.com", "protonmail.com",
    "proton.me", "gmx.com", "gmx.net", "mail.com", "yandex.com", "yandex.ru", "zoho.com",
    "zohomail.com", "qq.com", "163.com", "rediffmail.com", "inbox.com",
}

# Job boards and hiring systems that send email on a company's behalf.
HIRING_PLATFORM_DOMAINS = {
    "greenhouse.io", "greenhouse-mail.io", "lever.co", "myworkday.com", "myworkdayjobs.com",
    "myworkdaysite.com", "workday.com", "icims.com", "smartrecruiters.com", "ashbyhq.com",
    "workable.com", "workablemail.com", "jobvite.com", "bamboohr.com", "taleo.net", "oracle.com",
    "oraclecloud.com", "successfactors.com", "successfactors.eu", "sap.com", "linkedin.com",
    "indeed.com", "indeedemail.com", "dice.com", "ziprecruiter.com", "glassdoor.com",
    "ultipro.com", "ukg.com", "paylocity.com", "paycom.com", "adp.com", "jazzhr.com",
    "applytojob.com", "breezy.hr", "recruitee.com", "teamtailor.com", "teamtailor-mail.com",
    "pinpointhq.com", "rippling.com", "gem.com", "avature.net", "eightfold.ai",
    "phenompeople.com", "hirevue.com", "codesignal.com", "hackerrank.com", "peoplematter.com",
    "dayforcehcm.com", "ceridian.com", "freshteam.com", "personio.de", "comeet.co",
    "hrmdirect.com", "gosnaphop.com", "wellfound.com", "joinhandshake.com", "builtin.com",
    "careerbuilder.com", "monster.com", "simplyhired.com", "otta.com", "welcometothejungle.com",
    "paradox.ai", "curately.ai", "pinpoint.email", "talent.com", "hiringthing.com", "clearcompany.com",
}

URL_SHORTENERS = {"bit.ly", "tinyurl.com", "goo.gl", "ow.ly", "is.gd", "rebrand.ly", "cutt.ly", "shorturl.at", "rb.gy"}

# (pattern, reason, points). Matching is case-insensitive over the whole email.
RISK_PATTERNS = [
    (r"\b(purchase|buy)\s+(the\s+|your\s+|a\s+|an\s+|some\s+|all\s+)?(necessary\s+|required\s+|needed\s+|office\s+|work\s+)?(equipment|laptops?|computers?|supplies)\b",
     "Asks you to buy equipment or supplies", 3),
    (r"\b(deposit|cash|mobile deposit of)\s+(the|a|this|your)\s+che(ck|que)\b|\b(send|mail)\s+you\s+a\s+che(ck|que)\b",
     "Mentions depositing a check", 3),
    (r"\b(gift ?cards?|bitcoin|crypto ?currency|western union|moneygram|zelle|cash ?app)\b",
     "Mentions gift cards, crypto or money-transfer apps", 3),
    (r"\b(training|registration|application|processing|onboarding) fees?\b|\b(pay|send)\b.{0,25}\bfee\b",
     "Asks for a fee", 3),
    (r"\b(social security( number)?|ssn|bank account (number|details|info)|routing number|copy of your (id|passport|driver'?s licen[cs]e))\b",
     "Asks for SSN, bank details or ID", 2),
    (r"\b(interview|chat|contact|message|reach|text|add|connect)\w*\b.{0,30}\b(on|via|through|using|over)\s+(telegram|whats ?app|signal|wickr|wire app|google hangouts|teams chat)\b"
     r"|\b(telegram|whats ?app|signal|wickr)\s+(interview|chat|id|number|handle|username)\b|\b(interview|conducted|held)\s+(via|over|by)\s+(text|chat|instant messag)",
     "Wants to talk or interview on a chat app", 2),
]


def _sender_address(sender: str) -> str:
    m = re.search(r"[\w.+-]+@[\w-]+(\.[\w-]+)+", sender or "")
    return m.group(0).lower() if m else ""


def _base_domain(host: str) -> str:
    """The registrable part of a host: careers.acme.co.uk -> acme.co.uk."""
    parts = host.lower().strip(".").split(".")
    if len(parts) >= 3 and parts[-2] in {"co", "com", "org", "net", "ac", "gov"} and len(parts[-1]) == 2:
        return ".".join(parts[-3:])
    return ".".join(parts[-2:])


_COMPANY_FILLER = {
    "inc", "llc", "ltd", "corp", "corporation", "co", "company", "the", "group", "plc", "lp", "llp",
    "technologies", "technology", "tech", "solutions", "services", "consulting", "systems", "global",
    "international", "holdings", "partners", "labs", "and",
}


def _domain_matches_company(domain: str, company: str) -> bool:
    all_words = [w for w in re.findall(r"[a-z0-9]+", (company or "").lower())
                 if w not in {"inc", "llc", "ltd", "corp", "corporation", "co", "company", "the", "plc", "lp", "llp", "and"}]
    words = [w for w in all_words if w not in _COMPANY_FILLER]
    if not words:
        return False
    label = _base_domain(domain).split(".")[0]
    joined = "".join(words)
    acronym = "".join(w[0] for w in all_words)
    return (
        joined in domain
        or label in joined
        or any(len(w) >= 4 and w in domain for w in words)
        or (len(acronym) >= 3 and label.startswith(acronym))
    )


def _is_platform(domain: str) -> bool:
    return _base_domain(domain) in HIRING_PLATFORM_DOMAINS


def assess_risk(email: dict, company: str, model_signals=(), no_application_on_record=False,
                own_address: str = "") -> tuple[int, list[str]]:
    """Score one email for signs of a fake job. Returns (points, reasons).
    own_address is your mailbox: an email you sent yourself (a reply or
    forward) says nothing about the sender."""
    reasons: list[tuple[str, int]] = []
    address = _sender_address(email.get("sender", ""))
    if own_address and address == own_address.lower():
        address = ""
    domain = address.split("@")[-1] if address else ""
    # The company's own domain or a known hiring system: a phrase like "Cash
    # App" or "SSN" there is usually legitimate (a fintech's name, a background
    # check), so it is noted but scores less.
    trusted = bool(domain) and (_is_platform(domain) or (bool(company) and _domain_matches_company(domain, company)))
    if domain in FREE_EMAIL_DOMAINS:
        reasons.append((f"Sent from a personal email address ({address}), not a company one", 2))
    elif domain and not _is_platform(domain) and company and not _domain_matches_company(domain, company):
        reasons.append((f"Sender's domain ({domain}) doesn't match {company} or a known hiring system", 1))

    text = f"{email.get('subject', '')}\n{email.get('full_text') or email.get('snippet', '')}"
    # Phrases are matched on the visible words only, not HTML tags or link
    # addresses (footers often link to WhatsApp and the like).
    words = re.sub(r"https?://\S+", " ", re.sub(r"<style.*?</style>|<[^>]+>", " ", text, flags=re.DOTALL | re.IGNORECASE))
    words = re.sub(r"&nbsp;|\s+", " ", words)
    for pattern, reason, points in RISK_PATTERNS:
        if re.search(pattern, words, re.IGNORECASE):
            reasons.append((reason, 1 if trusted else points))

    hosts = {_base_domain(h) for h in re.findall(r"https?://([^/\s\"'<>)]+)", text)}
    if hosts & URL_SHORTENERS:
        reasons.append(("Uses shortened links that hide where they go", 1))
    if "forms.gle" in hosts or re.search(r"docs\.google\.com/forms", text):
        reasons.append(("Asks you to fill in a Google Form", 1))
    if no_application_on_record and domain and not _is_platform(domain):
        reasons.append((f"You have no application on record with {company or 'this company'}", 1))

    for signal in list(model_signals or [])[:2]:
        if isinstance(signal, str) and signal.strip():
            reasons.append((f"Gemini: {signal.strip()[:120]}", 2))

    seen, unique = set(), []
    for reason, points in reasons:
        if reason.lower() not in seen:
            seen.add(reason.lower())
            unique.append((reason, points))
    return sum(p for _, p in unique), [r for r, _ in unique]


RISK_LEVELS = [(4, "High"), (2, "Medium"), (0, "Low")]
# The tracked mailbox, set in main(); emails sent from it are never flagged.
MAILBOX = ""
# Bump when the checks change, so earlier Medium/High results are re-checked once.
RISK_CHECK_VERSION = 2
_LEVEL_POINTS = {"High": 4, "Medium": 2, "Low": 0, "": -1}


def apply_risk(row: dict, points: int, reasons: list[str], sender: str = ""):
    """Record a check on a row, keeping the highest risk seen in any of its emails."""
    if sender and not row["sender"]:
        row["sender"] = sender
    level = next(name for threshold, name in RISK_LEVELS if points >= threshold)
    if _LEVEL_POINTS[level] >= _LEVEL_POINTS[row["risk_level"]]:
        row["risk_level"] = level
    old = [r for r in row["risk_reasons"].split("; ") if r]
    row["risk_reasons"] = "; ".join(dict.fromkeys(old + reasons))[:600]


# ---------------------------------------------------------------------------
# Duplicate applications
# ---------------------------------------------------------------------------

def _company_key(company: str) -> str:
    words = [w for w in re.findall(r"[a-z0-9]+", (company or "").lower())
             if w not in {"inc", "llc", "ltd", "corp", "corporation", "co", "company", "the", "plc", "lp", "llp"}]
    return " ".join(words)


def _same_application(a: dict, b: dict) -> bool:
    """Whether two rows look like applying twice to the same job: same
    company, and the same job ID, or (when job IDs don't contradict) the same
    role title give or take word order and abbreviations."""
    if _company_key(a["company"]) != _company_key(b["company"]):
        return False
    ja, jb = a["job_id"].strip().lower(), b["job_id"].strip().lower()
    if ja and jb:
        return ja == jb
    wa, wb = _role_words(a["role"]), _role_words(b["role"])
    if not wa or not wb:
        return False
    return wa == wb or len(wa & wb) / len(wa | wb) >= 0.75


def mark_duplicate_applications(rows: list[dict]) -> int:
    """Set duplicate_group on rows that repeat an application (the earliest
    row's message ID, shared by the group); clear it on the rest. Returns the
    number of groups."""
    by_company: dict[str, list[dict]] = {}
    for r in rows:
        r["duplicate_group"] = ""
        key = _company_key(r["company"])
        if key and key != "unknown company":
            by_company.setdefault(key, []).append(r)
    groups = 0
    for rs in by_company.values():
        rs = sorted(rs, key=lambda r: (r["date_applied"], r["gmail_message_id"]))
        for i, a in enumerate(rs):
            if a["duplicate_group"]:
                continue
            members = []
            for b in rs[i + 1:]:
                if b["duplicate_group"] or not _same_application(a, b):
                    continue
                # A group never mixes different job IDs (two postings).
                ids = {r["job_id"].strip().lower() for r in [a, *members] if r["job_id"].strip()}
                if b["job_id"].strip() and ids and b["job_id"].strip().lower() not in ids:
                    continue
                members.append(b)
            if members:
                groups += 1
                for r in [a, *members]:
                    r["duplicate_group"] = a["gmail_message_id"] or f"{a['company']}|{a['date_applied']}"
    return groups


def earlier_application(row: dict, rows: list[dict]) -> dict | None:
    """The first application in this row's duplicate group, if it isn't this row."""
    if not row["duplicate_group"]:
        return None
    first = min((r for r in rows if r["duplicate_group"] == row["duplicate_group"]),
                key=lambda r: (r["date_applied"], r["gmail_message_id"]))
    return None if first is row else first


def write_grouped_summary():
    """Write applications_by_company.md: one section per company, listing each
    role/job_id/skills/status/date, for a quick human-readable grouped view."""
    rows = load_rows()
    by_company: dict[str, list[dict]] = {}
    for row in rows:
        by_company.setdefault(row["company"] or "Unknown", []).append(row)

    lines = ["# Applications by Company", ""]
    for company in sorted(by_company, key=str.lower):
        entries = by_company[company]
        lines.append(f"## {company} ({len(entries)})")
        for r in entries:
            job_id_part = f" — Job ID: {r['job_id']}" if r["job_id"] else ""
            lines.append(f"- **{r['role'] or 'Unknown role'}**{job_id_part}")
            status = r["status"]
            if r["status_updated"] and status != STATUS_APPLIED:
                status += f" (updated {r['status_updated']})"
            via = f" via {r['platform']}" if r["platform"] else ""
            lines.append(f"  - Applied: {r['date_applied']}{via} — Status: {status}")
            if r["next_step_details"]:
                due = f" (due {r['next_step_due']})" if r["next_step_due"] else ""
                lines.append(f"  - Next step: {r['next_step_details']}{due}")
            job = ", ".join(x for x in (r["work_mode"], r["employment_type"], r["location"], r["salary"]) if x)
            if job:
                lines.append(f"  - Job: {job}")
            if r["skills_required"]:
                lines.append(f"  - Skills: {r['skills_required']}")
        lines.append("")

    _write_atomically(SUMMARY_PATH, "\n".join(lines))


# ---------------------------------------------------------------------------
# Email summary
# ---------------------------------------------------------------------------

STATUS_HEADINGS = [
    (STATUS_APPLIED, "Applied"),
    (STATUS_NEXT_ROUND, "Next round"),
    (STATUS_OFFER, "Offer"),
    (STATUS_REJECTED, "Rejected"),
]


def build_summary_email(updates: list[dict], rows: list[dict]) -> tuple[str, str]:
    """Return (subject, body) for the run's updates, grouped by status."""
    today = datetime.now(timezone.utc).strftime("%d %b %Y")
    lines = [f"Job tracker update - {today}", ""]

    risky = [r for r in updates if r["risk_level"] in ("High", "Medium")]
    if risky:
        lines.append(f"Check before replying ({len(risky)}): these show signs of a fake job.")
        for r in risky:
            lines.append(f"  - [{r['risk_level']} risk] {r['company'] or 'Unknown company'} - {r['role'] or 'Unknown role'}")
            lines.append(f"      Why: {r['risk_reasons']}")
        lines += [
            "  Verify the company yourself (its own website, or LinkedIn) before sharing",
            "  personal details. Real employers never ask you to pay or buy equipment.",
            "",
        ]

    for status, heading in STATUS_HEADINGS:
        group = [r for r in updates if r["status"] == status]
        if not group:
            continue
        lines.append(f"{heading} ({len(group)}):")
        for r in group:
            lines.append(f"  - {r['company'] or 'Unknown company'} - {r['role'] or 'Unknown role'}")
            first = earlier_application(r, rows) if status == STATUS_APPLIED else None
            if first:
                lines.append(f"      You already applied for this on {_pretty_date(first['date_applied'])}"
                             + (f" via {first['platform']}" if first["platform"] else ""))
            if status == STATUS_NEXT_ROUND:
                date_label = "interview" if r["next_step_type"] == "Interview" else "deadline"
                due = _pretty_date(r["next_step_due"]) if r["next_step_due"] else "not stated"
                lines.append(f"      Email received {_pretty_date(r['status_updated'])}; {date_label}: {due}")
                if r["next_step_details"]:
                    lines.append(f"      Next step: {r['next_step_details']}")
        lines.append("")

    totals = " / ".join(
        f"{sum(r['status'] == status for r in rows)} {heading.lower()}"
        for status, heading in STATUS_HEADINGS
    )
    lines.append(f"All applications: {totals}")
    dup_groups = len({r["duplicate_group"] for r in rows if r["duplicate_group"]})
    if dup_groups:
        lines.append(f"Possible duplicate applications: {dup_groups} job(s) you applied to more than once")
    url = dashboard_url()
    if url:
        lines.append(f"Dashboard: {url}")

    subject = f"Job tracker: {len(updates)} update(s) - {today}"
    return subject, "\n".join(lines)


def dashboard_url() -> str | None:
    """The GitHub Pages address of index.html for this repo, when run in Actions."""
    repo = os.environ.get("GITHUB_REPOSITORY")
    if not repo or "/" not in repo:
        return None
    owner, name = repo.split("/", 1)
    return f"https://{owner.lower()}.github.io/{name}/"


def _pretty_date(day: str) -> str:
    try:
        return datetime.strptime(day, "%Y-%m-%d").strftime("%b %d, %Y").replace(" 0", " ")
    except ValueError:
        return day or "unknown"


def _risk_warning(row: dict) -> list[str]:
    if row["risk_level"] not in ("High", "Medium"):
        return []
    return [
        f"WARNING - {row['risk_level']} risk this may be a fake job: {row['risk_reasons']}",
        "Verify the company yourself before sharing personal details. Real employers",
        "never ask you to pay, buy equipment or deposit a check.",
        "",
    ]


def build_reminder_email(row: dict) -> tuple[str, str]:
    """Return (subject, body) for one application that moved to a next round
    or got an offer."""
    what = row["role"] or "an application"
    company = row["company"] or "a company"
    role_part = f" - {row['role']}" if row["role"] else ""
    check = " [check: possible scam]" if row["risk_level"] == "High" else ""
    if row["status"] == STATUS_OFFER:
        lines = _risk_warning(row) + [
            f"{company} has made you an offer for {what}. Congratulations!",
            "",
            f"Received: {_pretty_date(row['status_updated'])}",
            "Check the original email for the details and any reply-by date.",
        ]
        url = dashboard_url()
        if url:
            lines += ["", f"All your applications: {url}"]
        return f"Offer from {company}{role_part}{check}", "\n".join(lines)

    is_interview = row["next_step_type"] == "Interview"
    date_label = "Interview date" if is_interview else "Deadline"
    lines = _risk_warning(row) + [
        f"{company} has moved your application for {what} to the next round.",
        "",
        f"Email received: {_pretty_date(row['status_updated'])}",
        f"{date_label}: " + (_pretty_date(row["next_step_due"]) if row["next_step_due"] else "not stated in the email"),
        "",
        f"What to do: {row['next_step_details'] or 'See the email from ' + company + ' for details.'}",
    ]
    if row["next_step_type"]:
        lines.append(f"Type: {row['next_step_type']}")
    link = re.search(r"https?://[^\s)>\]]+", row["next_step_details"] or "")
    if link:
        lines.append(f"Link: {link.group(0)}")
    lines.append(
        f"Applied: {_pretty_date(row['date_applied'])}" + (f" via {row['platform']}" if row["platform"] else "")
    )
    if not row["next_step_due"]:
        lines += [
            "",
            "Check the original email for the interview date and time."
            if is_interview
            else "Assessments and surveys often expire within a few days, so check the original email.",
        ]
    lines += [
        "",
        "You get this email once per step. Follow-up emails about the same step "
        "won't send another; a new step, a new interview date or a changed "
        "deadline will.",
    ]
    url = dashboard_url()
    if url:
        lines += ["", f"All your applications: {url}"]
    due = f" (due {_pretty_date(row['next_step_due'])})" if row["next_step_due"] and not is_interview else ""
    return f"Action needed: next round at {company}{role_part}{due}{check}", "\n".join(lines)


def send_email(sender: str, subject: str, body: str) -> str | None:
    """Send one email via Gmail SMTP using an app password. Returns None on
    success, otherwise why it wasn't sent. Never raises, so email problems
    don't fail the run."""
    password = os.environ.get("GMAIL_APP_PASSWORD")
    recipient = os.environ.get("NOTIFY_EMAIL")
    if not (password and recipient):
        return "not configured (GMAIL_APP_PASSWORD / NOTIFY_EMAIL)"

    msg = EmailMessage()
    msg["From"] = sender
    msg["To"] = recipient
    msg["Subject"] = subject
    msg.set_content(body)
    try:
        with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=30) as smtp:
            # Google shows app passwords in groups of four; spaces are optional.
            smtp.login(sender, password.replace(" ", ""))
            smtp.send_message(msg)
    except (smtplib.SMTPException, OSError) as e:
        return str(e)
    return None


def send_notifications(sender: str, updates: list[dict], rows: list[dict]):
    """The daily summary, plus one reminder per application that moved to a
    next round in this run."""
    if not os.environ.get("GMAIL_APP_PASSWORD") or not os.environ.get("NOTIFY_EMAIL"):
        print("[debug] email not configured (GMAIL_APP_PASSWORD / NOTIFY_EMAIL)")
        return

    error = send_email(sender, *build_summary_email(updates, rows))
    if error:
        gh_annotation("warning", "Email not sent", f"Could not send the summary: {error}")
    else:
        gh_annotation("notice", "Email sent", f"Summary of {len(updates)} update(s) sent")

    reminders = [r for r in updates if r["status"] in (STATUS_NEXT_ROUND, STATUS_OFFER)]
    failed = []
    for row in reminders:
        error = send_email(sender, *build_reminder_email(row))
        if error:
            failed.append(f"{row['company']}: {error}")
    if reminders:
        sent = len(reminders) - len(failed)
        gh_annotation("notice", "Next-round reminders", f"Sent {sent} of {len(reminders)} reminder(s)")
    if failed:
        gh_annotation("warning", "Reminder not sent", "; ".join(failed))


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

# Earlier applications are checked a batch per run (code checks only, no
# Gemini quota used) until all are done; CHECK_ALL_EARLIER=true does them all.
DEFAULT_EARLIER_CHECKS_PER_RUN = 300


# Subjects of the tracker's own emails; rows created from them before
# -from:me was added are removed.
OWN_EMAIL_SUBJECTS = ("Job tracker:", "Action needed:", "Offer from ")


def remove_rows_from_own_notifications(rows: list[dict], mailbox: str) -> int:
    junk = [r for r in rows if r["sender"] == mailbox.lower() and r["email_subject"].startswith(OWN_EMAIL_SUBJECTS)]
    for r in junk:
        rows.remove(r)
    return len(junk)


def check_earlier_applications(gmail, rows: list[dict], run_started: datetime, max_minutes: float, persist,
                               state: dict | None = None):
    """Run the job-safety check on rows recorded before it existed, by
    re-reading the email each row came from. After the checks change
    (RISK_CHECK_VERSION), Medium and High results are re-checked once."""
    if state is not None and state.get("risk_check_version", 1) < RISK_CHECK_VERSION:
        for r in rows:
            if r["risk_level"] in ("Medium", "High"):
                r["risk_level"] = r["risk_reasons"] = ""
        state["risk_check_version"] = RISK_CHECK_VERSION
    todo = [r for r in rows if not r["risk_level"] and r["gmail_message_id"]]
    if not todo:
        return
    limit = len(todo) if os.environ.get("CHECK_ALL_EARLIER", "").lower() == "true" else DEFAULT_EARLIER_CHECKS_PER_RUN
    done = failed = 0
    for row in todo[:limit]:
        if (datetime.now(timezone.utc) - run_started).total_seconds() > max_minutes * 60:
            break
        try:
            email = fetch_message_summary(gmail, row["gmail_message_id"])
        except Exception as e:  # noqa: BLE001 - e.g. the email was deleted
            row["risk_level"] = "Low"
            row["risk_reasons"] = f"Original email unavailable ({type(e).__name__})"
            failed += 1
            continue
        points, reasons = assess_risk(email, row["company"], own_address=MAILBOX)
        apply_risk(row, points, reasons, _sender_address(email["sender"]))
        done += 1
        if done % 50 == 0:
            persist()
    gh_annotation(
        "notice",
        "Checked earlier applications",
        f"Ran the job-safety check on {done} earlier application(s)"
        + (f"; {failed} original email(s) no longer available" if failed else "")
        + f"; {len(todo) - done - failed} left for later runs.",
    )


def parse_start_date(value: str) -> datetime:
    try:
        return datetime.strptime(value.strip(), "%Y-%m-%d").replace(tzinfo=timezone.utc)
    except ValueError:
        fatal("Bad start date", f"Start date {value!r} is not a date like 2026-10-01 (YYYY-MM-DD).")


def main():
    check_env()
    start_date = os.environ.get("START_DATE", "").strip()
    since_override = parse_start_date(start_date) if start_date else None

    if os.environ.get("RESET_DATA", "").strip().upper() == "RESET":
        # Fresh start, e.g. after copying this repo as a template.
        save_rows([])
        save_state({"last_run_utc": None, "processed_ids": []})
        gh_annotation("notice", "Reset", "Cleared all tracked applications; starting fresh.")

    state = load_state()
    processed_ids = set(state.get("processed_ids", []))

    if since_override:
        # Already-processed emails are still skipped, so this never double-counts.
        since = since_override
    elif state.get("last_run_utc"):
        since = datetime.fromisoformat(state["last_run_utc"])
    else:
        # First run with no start date: look back 7 days.
        since = (datetime.now(timezone.utc) - timedelta(days=7)).replace(hour=0, minute=0, second=0, microsecond=0)

    gmail = get_gmail_service()
    mailbox = gmail.users().getProfile(userId="me").execute()["emailAddress"]
    global MAILBOX
    MAILBOX = mailbox
    gh_annotation("notice", "Mailbox", f"Scanning {mailbox}")
    llm = genai.Client(
        api_key=os.environ["GEMINI_API_KEY"],
        # google-genai 3.x defaults to the v1 API, which doesn't serve the
        # "-latest" model aliases; 2.x used v1beta.
        http_options=genai_types.HttpOptions(api_version="v1beta", timeout=GEMINI_TIMEOUT_SECONDS * 1000),
    )
    max_minutes = float(os.environ.get("MAX_RUN_MINUTES") or DEFAULT_MAX_RUN_MINUTES)

    run_started = datetime.now(timezone.utc)
    candidate_ids = search_candidate_messages(gmail, since)
    changes = 0
    llm_failed = False
    print(f"[debug] since={since.isoformat()}")

    emails = []
    for msg_id in candidate_ids:
        if msg_id in processed_ids:
            print(f"[debug] {msg_id}: skipped, already in processed_ids")
            continue

        email = fetch_message_summary(gmail, msg_id)
        if _sender_address(email["sender"]) == mailbox.lower():
            print(f"[debug] {msg_id}: skipped, sent by you")
            processed_ids.add(msg_id)
            continue
        if email["internal_date"] <= since:
            print(
                f"[debug] {msg_id}: skipped, internal_date={email['internal_date'].isoformat()} "
                f"<= since={since.isoformat()}"
            )
            continue
        emails.append(email)

    # Oldest first, so a confirmation is logged before a later rejection or
    # next-round email for the same application arrives in the same run.
    emails.sort(key=lambda e: e["internal_date"])
    rows = load_rows()

    def persist():
        # Saved after every email so a crash mid-run keeps the work done so
        # far; the workflow commits these files even when this step fails.
        mark_duplicate_applications(rows)
        save_rows(rows)
        write_grouped_summary()
        state["processed_ids"] = list(processed_ids)[-2000:]  # cap growth
        save_state(state)

    updates = []
    skipped = []
    for done, email in enumerate(emails):
        msg_id = email["id"]
        if (datetime.now(timezone.utc) - run_started).total_seconds() > max_minutes * 60:
            # Held back like a Gemini outage, so the rest are picked up next run.
            gh_annotation(
                "notice",
                "Time limit reached",
                f"Stopped after {max_minutes:g} minutes with {len(emails) - done} of "
                f"{len(emails)} emails left; the next run continues from here.",
            )
            llm_failed = True
            break
        try:
            extracted = extract_with_llm(llm, email)
        except LLMUnavailableError as e:
            # Leave it unprocessed and stop here; last_run_utc is held back
            # below so this email is picked up again on the next run.
            gh_annotation(
                "warning",
                "Gemini unavailable",
                f"Stopped before {msg_id}; remaining emails will be retried next run. Error: {e}",
            )
            llm_failed = True
            break
        except Exception as e:  # noqa: BLE001 - one odd email must not stop the run
            extracted = []
            skipped.append(f"{email['subject']!r} ({type(e).__name__}: {e})")
        processed_ids.add(msg_id)  # mark as seen regardless, to avoid reprocessing

        for item in extracted:
            try:
                action, row = record_email(rows, email, item)
            except Exception as e:  # noqa: BLE001
                skipped.append(f"{email['subject']!r} ({type(e).__name__}: {e})")
                continue
            print(f"[debug] {msg_id}: {action} {row['company']} / {row['role'] or '?'} -> {row['status']}")
            # A row updated twice in one run (e.g. applied, then assessment)
            # is reported once, with its latest status. A repeat confirmation
            # only fills in details, so it isn't news.
            if action not in ("duplicate", "repeat") and not any(u is row for u in updates):
                updates.append(row)
                changes += 1
        persist()

    if skipped:
        gh_annotation(
            "warning",
            "Skipped emails",
            f"Could not process {len(skipped)} email(s); the rest were recorded. " + "; ".join(skipped)[:2000],
        )

    removed = remove_rows_from_own_notifications(rows, mailbox)
    if removed:
        gh_annotation("notice", "Cleaned up", f"Removed {removed} row(s) created from the tracker's own emails.")
    check_earlier_applications(gmail, rows, run_started, max_minutes, persist, state)

    # On a Gemini outage keep the old window so skipped emails are retried;
    # processed_ids prevents the ones already handled from being re-logged.
    if not llm_failed:
        state["last_run_utc"] = run_started.isoformat()
    # Always rewrite, so older CSVs pick up the newer columns.
    persist()

    if updates:
        send_notifications(mailbox, updates, rows)

    if rows:
        dup_rows = [r for r in rows if r["duplicate_group"]]
        gh_annotation(
            "notice",
            "Job safety and duplicates",
            f"{sum(r['risk_level'] == 'High' for r in rows)} high-risk and "
            f"{sum(r['risk_level'] == 'Medium' for r in rows)} medium-risk applications "
            f"({sum(1 for r in rows if not r['risk_level'])} not checked yet); "
            f"{len({r['duplicate_group'] for r in dup_rows})} groups of possible duplicate "
            f"applications ({len(dup_rows)} applications). See the dashboard for details.",
        )

    gh_annotation(
        "notice",
        "Summary",
        f"Scanned {len(candidate_ids)} candidate emails, recorded {changes} application update(s).",
    )


if __name__ == "__main__":
    try:
        main()
    except Exception:
        import traceback
        gh_annotation("error", "Tracker crashed", traceback.format_exc()[-3000:])
        raise

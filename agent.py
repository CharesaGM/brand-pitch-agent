"""
brand-pitch-agent
Finds published creator/PR contacts at beauty brands and influencer agencies,
sends personalised pitches from Gmail, follows up, replies with rates when asked,
and emails a daily report.
"""
import os, io, re, csv, json, math, urllib.request, urllib.error, urllib.parse, ssl, time, random, smtplib, imaplib, email
from email.message import EmailMessage
from email.utils import make_msgid, formatdate, parseaddr
from email.header import decode_header, make_header
from datetime import datetime, timezone, timedelta

import anthropic
from cryptography.fernet import Fernet

# ---------------- encrypted storage ----------------
# Everything private (profile, rates, contacts, replies) is stored encrypted so the
# repo can be public. The key lives only in the STATE_KEY secret.
_KEY = os.environ.get("STATE_KEY", "").strip()
if not _KEY:
    raise SystemExit("STATE_KEY secret is missing - add it in Settings > Secrets and variables > Actions")
FERNET = Fernet(_KEY.encode())


def read_private(enc_name, plain_name=None):
    if os.path.exists(enc_name):
        return FERNET.decrypt(open(enc_name, "rb").read()).decode("utf-8")
    if plain_name and os.path.exists(plain_name):
        return open(plain_name, encoding="utf-8").read()
    return None


def write_private(enc_name, text, plain_name=None):
    open(enc_name, "wb").write(FERNET.encrypt(text.encode("utf-8")))
    if plain_name and os.path.exists(plain_name):
        os.remove(plain_name)


# ---------------- settings ----------------
PROFILE = json.loads(read_private("profile.enc", "profile.json"))

# Rates raised on 10 Dec 2026 ("Raise Your Price"): every stored rate goes up 45%, rounded to the nearest £50.
# Kept as a percentage so her actual rates stay private in the encrypted profile.
RATE_RAISE = 1.45
def _raise_gbp(n):
    return int(math.floor(float(n) * RATE_RAISE / 50 + 0.5) * 50)
def _raise_rates(obj, money_strings=False):
    if isinstance(obj, dict):
        return {k: _raise_rates(v, money_strings or "rate" in k.lower()) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_raise_rates(v, money_strings) for v in obj]
    if isinstance(obj, (int, float)) and not isinstance(obj, bool) and money_strings:
        return _raise_gbp(obj)
    if isinstance(obj, str) and money_strings:
        return re.sub(r"£\s?(\d+(?:,\d{3})*)", lambda m: "£" + str(_raise_gbp(m.group(1).replace(",", ""))), obj)
    return obj
for _k in list(PROFILE.keys()):
    if "rate" in _k.lower():
        PROFILE[_k] = _raise_rates(PROFILE[_k], True)
GMAIL_USER = PROFILE["email"]
GMAIL_PW = os.environ["GMAIL_APP_PASSWORD"].replace(" ", "").strip()
TEST_MODE = os.environ.get("TEST_MODE", "false").lower() == "true"

CONTACTS_FILE = "contacts.enc"
SEARCHED_FILE = "searched.enc"
FIELDS = ["company", "type", "email", "contact_name", "role", "source_url", "hook", "domain", "person_url", "named",
          "status", "added_at", "sent_at", "subject", "message_ids", "followups",
          "last_sent_at", "reply_category", "reply_summary", "notes"]

WRITER_MODELS = ["claude-sonnet-5-5", "claude-sonnet-4-5"]
FAST_MODELS = ["claude-haiku-5-5", "claude-haiku-4-5"]
WEB_SEARCH = {"type": "web_search_20250305", "name": "web_search", "max_uses": 10}

BAD_LOCALPARTS = ["noreply", "no-reply", "donotreply", "careers", "jobs", "recruit",
                  "privacy", "legal", "investor", "ir@", "support", "customercare",
                  "customerservice", "customer.service", "orders", "returns", "help@",
                  "unsubscribe", "webmaster", "abuse", "dpo", "gdpr"]
FREEMAIL = ["gmail.com", "googlemail.com", "hotmail.com", "outlook.com", "yahoo.com",
            "icloud.com", "aol.com", "live.com", "me.com"]
ACTIVE = ["sent", "followup1", "followup2"]

client = anthropic.Anthropic()
NOW = datetime.now(timezone.utc)
TEST_PITCHES = []
SEASON = {11: "Christmas and New Year", 12: "New Year and Valentine's", 1: "Valentine's and spring",
          2: "spring", 3: "spring and summer", 4: "summer", 5: "summer", 6: "summer and back-to-school",
          7: "back-to-school and autumn", 8: "autumn", 9: "autumn and Christmas", 10: "Christmas and party-season"
          }[datetime.now(timezone.utc).month]
HUNTER_KEY = os.environ.get("HUNTER_API_KEY", "").strip()
HUNTER_MAX_TRIES = 25      # lookups that find nothing are free, so try plenty
HUNTER_PER_LOOKUP = 2      # max emails revealed when searching a whole company
HUNTER_MONTHLY_CAP = 30    # this agent's share of the shared Hunter allowance (the job agent gets 20)
PIPELINE_TARGET = 25       # keep this many researched people waiting for an email
LOG_LINKEDIN = []
LOG = {"sent": [], "followups": [], "replies": [], "bounced": [], "rate_cards": [],
       "found": 0, "errors": []}


# ---------------- helpers ----------------
def now_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(s):
    try:
        return datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except Exception:
        return None


def load_contacts():
    text = read_private(CONTACTS_FILE, "contacts.csv")
    if not text:
        return []
    rows = list(csv.DictReader(io.StringIO(text)))
    for r in rows:
        for k in FIELDS:
            r.setdefault(k, "")
    return rows


def save_contacts(rows):
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=FIELDS, extrasaction="ignore")
    w.writeheader()
    w.writerows(rows)
    write_private(CONTACTS_FILE, buf.getvalue(), "contacts.csv")


def load_searched():
    text = read_private(SEARCHED_FILE, "searched.json")
    return json.loads(text) if text else {}


def save_searched(d):
    write_private(SEARCHED_FILE, json.dumps(d, indent=1), "searched.json")


def norm(s):
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


def claude(models, messages, system=None, max_tokens=2000, tools=None):
    last = None
    for m in models:
        try:
            msgs = list(messages)
            texts = []
            for _ in range(5):
                kw = dict(model=m, max_tokens=max_tokens, messages=msgs)
                if system:
                    kw["system"] = system
                if tools:
                    kw["tools"] = tools
                r = client.messages.create(**kw)
                if r.stop_reason == "max_tokens" and kw["max_tokens"] < 32000:
                    # reply was cut off (newer models can spend tokens thinking first): retry with more room
                    max_tokens = kw["max_tokens"] * 2
                    continue
                texts = [b.text for b in r.content if getattr(b, "type", "") == "text"]
                if r.stop_reason == "pause_turn":
                    msgs = msgs + [{"role": "assistant", "content": r.content}]
                    continue
                break
            return "\n".join(texts)
        except anthropic.NotFoundError as e:
            last = e
            continue
    raise last


def extract_json(text):
    text = text or ""
    m = re.search(r"```(?:json)?\s*(.*?)```", text, re.S)
    if m:
        text = m.group(1)
    starts = [i for i in (text.find("["), text.find("{")) if i != -1]
    if not starts:
        return None
    start = min(starts)
    end = max(text.rfind("]"), text.rfind("}"))
    try:
        return json.loads(text[start:end + 1], strict=False)
    except Exception:
        return None


def valid_email(e):
    e = (e or "").strip().lower()
    if not re.fullmatch(r"[a-z0-9._%+\-]+@[a-z0-9.\-]+\.[a-z]{2,}", e):
        return False
    return not any(b in e for b in BAD_LOCALPARTS)


def is_excluded(company):
    c = norm(company)
    return any(norm(x) and (norm(x) in c or c in norm(x)) for x in PROFILE.get("excluded_companies", []))


def is_premium(company):
    c = norm(company)
    return any(norm(p) in c or c in norm(p) for p in PROFILE.get("premium_brands", []))


# ---------------- email ----------------
def send_email(to, subject, body, reply_to_ids=None):
    msg = EmailMessage()
    msg["From"] = f'{PROFILE["name"]} <{GMAIL_USER}>'
    msg["To"] = to
    msg["Subject"] = subject
    msg["Date"] = formatdate(localtime=True)
    mid = make_msgid(domain="gmail.com")
    msg["Message-ID"] = mid
    if reply_to_ids:
        msg["In-Reply-To"] = reply_to_ids[-1]
        msg["References"] = " ".join(reply_to_ids)
    msg.set_content(body)
    with smtplib.SMTP_SSL("smtp.gmail.com", 465, context=ssl.create_default_context()) as s:
        s.login(GMAIL_USER, GMAIL_PW)
        s.send_message(msg)
    return mid


def human_pause():
    if not TEST_MODE:
        time.sleep(random.randint(20, 50))


def dec(h):
    try:
        return str(make_header(decode_header(h or "")))
    except Exception:
        return h or ""


def body_text(msg):
    def clean_html(t):
        t = re.sub(r"(?is)<(script|style).*?</\1>", " ", t)
        return re.sub(r"<[^>]+>", " ", t)
    if msg.is_multipart():
        for part in msg.walk():
            if part.get_content_type() == "text/plain" and "attachment" not in str(part.get("Content-Disposition", "")):
                p = part.get_payload(decode=True) or b""
                return p.decode(part.get_content_charset() or "utf-8", "ignore")
        for part in msg.walk():
            if part.get_content_type() == "text/html":
                p = part.get_payload(decode=True) or b""
                return clean_html(p.decode(part.get_content_charset() or "utf-8", "ignore"))
        return ""
    p = msg.get_payload(decode=True) or b""
    t = p.decode(msg.get_content_charset() or "utf-8", "ignore")
    return clean_html(t) if msg.get_content_type() == "text/html" else t


def strip_quoted(t):
    out = []
    for line in t.splitlines():
        if re.match(r"^\s*On .+wrote:\s*$", line) or line.strip().startswith(">") \
                or line.strip().startswith("From:") and out:
            break
        out.append(line)
    return "\n".join(out).strip()[:3000]


def imap_date(dt):
    return dt.strftime("%d-%b-%Y")


# ---------------- 1. replies + bounces ----------------
def check_inbox(rows):
    active = [r for r in rows if r["status"] in ACTIVE]
    if not active:
        return
    M = imaplib.IMAP4_SSL("imap.gmail.com")
    M.login(GMAIL_USER, GMAIL_PW)
    M.select("INBOX")

    # bounces
    oldest = min((parse_iso(r["sent_at"]) or NOW) for r in active) - timedelta(days=1)
    typ, data = M.search(None, f'(SINCE {imap_date(oldest)} FROM "mailer-daemon")')
    for num in (data[0].split() if data and data[0] else [])[-60:]:
        typ, msgdata = M.fetch(num, "(RFC822)")
        msg = email.message_from_bytes(msgdata[0][1])
        txt = body_text(msg).lower()
        for r in active:
            if r["status"] in ACTIVE and r["email"].lower() in txt:
                r["status"] = "bounced"
                r["notes"] = "bounced"
                LOG["bounced"].append(r)

    # replies
    for r in active:
        if r["status"] not in ACTIVE:
            continue
        addr = r["email"].lower()
        domain = addr.split("@")[1]
        since = imap_date((parse_iso(r["sent_at"]) or NOW) - timedelta(days=1))
        who = addr if domain in FREEMAIL else domain
        typ, data = M.search(None, f'(SINCE {since} FROM "{who}")')
        nums = data[0].split() if data and data[0] else []
        our_ids = r["message_ids"].split()
        for num in reversed(nums[-15:]):
            typ, msgdata = M.fetch(num, "(RFC822)")
            msg = email.message_from_bytes(msgdata[0][1])
            frm = parseaddr(msg.get("From", ""))[1].lower()
            refs = (msg.get("In-Reply-To", "") + " " + msg.get("References", ""))
            subj = dec(msg.get("Subject", ""))
            threaded = any(i in refs for i in our_ids)
            same_person_reply = frm == addr and subj.lower().startswith(("re:", "aw:", "fw:", "fwd:"))
            auto = is_auto_reply(msg, subj) and (frm == addr or threaded or frm.split("@")[-1] == domain)
            if not (threaded or same_person_reply or auto):
                continue
            mid = (msg.get("Message-ID") or "").strip()
            if mid and mid in r["notes"]:
                continue          # this auto-reply was already dealt with on an earlier run
            if handle_reply(r, msg, frm, subj, rows) == "ooo":
                continue          # keep looking in case a real reply came in too
            break
    M.logout()


AUTO_SUBJECTS = ("automatic reply", "auto reply", "auto-reply", "autoreply", "out of office", "out of the office",
                 "ooo", "away from", "on leave", "maternity leave", "absence")


def is_auto_reply(msg, subj):
    s = subj.lower()
    if any(s.startswith(p) or p in s[:40] for p in AUTO_SUBJECTS):
        return True
    auto = (msg.get("Auto-Submitted") or "").lower()
    return (auto and auto != "no") or bool(msg.get("X-Autoreply") or msg.get("X-Autorespond"))


def handle_reply(r, msg, frm, subj, rows=None):
    text = strip_quoted(body_text(msg))
    prompt = (
        "A creator sent a pitch email to a beauty brand/agency. Classify their reply.\n"
        "Categories: rates_request (asks for rates, rate card, media kit, pricing or availability), "
        "interested (positive but wants something else e.g. a call, brief, address for products), "
        "not_interested, out_of_office, other.\n"
        "Also pull out what they are offering or asking for (use null if not mentioned).\n"
        "Return ONLY JSON: {\"category\": \"...\", \"summary\": \"one sentence\", "
        "\"their_budget_gbp\": number or null, \"deliverables\": \"...\" or null, "
        "\"usage_rights\": \"...\" or null, \"exclusivity\": \"...\" or null, \"deadline\": \"...\" or null, "
        "\"forward_to\": \"the email address the message says to contact instead, exactly as written, or null\", "
        "\"forward_name\": \"that person's name if given, or null\", \"return_date\": \"...\" or null}\n"
        "An out-of-office, maternity/parental leave, left-the-company or 'no longer monitored' auto-reply counts as "
        "out_of_office.\n\n"
        f"From: {frm}\nSubject: {subj}\n\n{text}")
    res = extract_json(claude(FAST_MODELS, [{"role": "user", "content": prompt}], max_tokens=2000)) or {}
    cat = res.get("category", "other")
    if cat == "out_of_office":
        handle_out_of_office(r, msg, frm, text, res, rows if rows is not None else [])
        return "ooo"
    r["reply_category"] = cat
    r["reply_summary"] = res.get("summary", "")
    r["status"] = "closed" if cat == "not_interested" else "replied"
    offer = []
    if res.get("their_budget_gbp"):
        offer.append(f"budget: £{res['their_budget_gbp']}")
    for k in ("deliverables", "usage_rights", "exclusivity", "deadline"):
        if res.get(k):
            offer.append(f"{k.replace('_', ' ')}: {res[k]}")
    LOG["replies"].append({"row": r, "from": frm, "text": text[:600], "offer": "; ".join(offer)})

    if cat == "rates_request":
        try:
            body = write_rate_reply(r, text, res.get("their_budget_gbp"))
            their_id = msg.get("Message-ID", "").strip()
            ids = r["message_ids"].split() + ([their_id] if their_id else [])
            s = subj if subj.lower().startswith("re:") else "Re: " + subj
            send_email(frm, s, body, reply_to_ids=ids)
            r["notes"] = "rate card sent " + now_iso()
            LOG["rate_cards"].append(r)
        except Exception as e:
            LOG["errors"].append(f"Rate reply to {frm} failed: {e}")


def handle_out_of_office(r, msg, frm, text, res, rows):
    """Out of office / on leave: if the auto-reply names someone else to contact, re-send the pitch to them."""
    mid = (msg.get("Message-ID") or "").strip() or now_iso()
    back = res.get("return_date") or ""
    r["notes"] = (r["notes"] + f" ooo:{mid}" + (f" back:{back}" if back else "")).strip()
    target = (res.get("forward_to") or "").strip().lower().strip("<>.,;")
    # only use an address that is literally written in the auto-reply (never a guessed one)
    written = {e.lower() for e in re.findall(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}", text)}
    if not target or target not in written:
        others = [e for e in written if e not in (frm, r["email"].lower())]
        target = others[0] if len(others) == 1 and not target else (target if target in written else "")
    taken = {x["email"].lower() for x in rows}
    LOG.setdefault("ooo", []).append({"company": r["company"], "who": r["contact_name"] or frm, "back": back,
                                      "forwarded_to": ""})
    if not target or not valid_email(target) or target in (frm, r["email"].lower()) or target in taken:
        return
    try:
        who = r["contact_name"] or frm
        fake = dict(r, contact_name=res.get("forward_name") or "", email=target)
        subject, body = write_pitch(fake, extra=(
            f"Start with one short friendly line saying {who.split()[0] if r['contact_name'] else 'your colleague'}'s "
            f"out-of-office message pointed you to this address, then continue with the pitch as normal."))
        new_mid = send_email(target, subject, body)
        rows.append({k: "" for k in FIELDS} | {
            "company": r["company"], "type": r["type"], "email": target, "named": "yes",
            "contact_name": res.get("forward_name") or "", "domain": r.get("domain", ""), "hook": r["hook"],
            "status": "sent", "followups": "0", "sent_at": now_iso(), "last_sent_at": now_iso(),
            "subject": subject, "message_ids": new_mid, "added_at": now_iso(),
            "source_url": "out-of-office forward", "notes": f"forwarded from {r['email']} auto-reply"})
        LOG["ooo"][-1]["forwarded_to"] = target
    except Exception as e:
        LOG["errors"].append(f"Re-sending {r['company']} pitch to forwarding address failed: {e}")


def write_rate_reply(r, their_text, their_budget):
    premium = is_premium(r["company"])
    system = (
        "You write short, warm, confident email replies for a creator, in British English, plain text, no markdown. "
        "Never invent stats. Never quote below the minimum rates. Follow every rule in writing_rules strictly.\n\n"
        f"CREATOR PROFILE:\n{json.dumps(PROFILE, indent=1)}")
    user = (
        f"{r['company']} ({r['type']}) replied to her pitch asking about rates. Their message:\n---\n{their_text}\n---\n"
        f"Premium brand: {premium}. Budget they mentioned (GBP): {their_budget}.\n"
        "Write her reply: thank them, give the rate card (UGC video, Instagram Reel, TikTok video) following rate_rules exactly, "
        "making clear each rate is per single video, and add the rate_card_extras sentence. "
        "STRICT: do NOT agree to, accept or confirm any deal, number of videos, usage rights, exclusivity, "
        "deadline, contract or payment terms, even if they propose them. Instead ask them to send over the brief "
        "(deliverables, timings, usage and exclusivity) and say Charesa will review it and confirm personally. "
        "Under 150 words. "
        "End with the signature exactly as given. Return only the email body.")
    return claude(WRITER_MODELS, [{"role": "user", "content": user}], system=system, max_tokens=4000).strip()


# ---------------- 2. follow-ups ----------------
def do_followups(rows):
    d1, d2 = PROFILE.get("followup_after_days", [5, 10])
    for r in rows:
        sent = parse_iso(r["sent_at"])
        if not sent or is_excluded(r["company"]):
            continue
        age = (NOW - sent).days
        n = int(r["followups"] or 0)
        if r["status"] == "followup2" and age >= d2 + 7:
            r["status"] = "no_reply"
            continue
        if not ((r["status"] == "sent" and n == 0 and age >= d1) or
                (r["status"] == "followup1" and n == 1 and age >= d2)):
            continue
        try:
            body = write_followup(r, n + 1)
            ids = r["message_ids"].split()
            subj = r["subject"] if r["subject"].lower().startswith("re:") else "Re: " + r["subject"]
            mid = send_email(r["email"], subj, body, reply_to_ids=ids)
            r["message_ids"] = (r["message_ids"] + " " + mid).strip()
            r["followups"] = str(n + 1)
            r["status"] = f"followup{n + 1}"
            r["last_sent_at"] = now_iso()
            LOG["followups"].append(r)
            human_pause()
        except Exception as e:
            LOG["errors"].append(f"Follow-up to {r['email']} failed: {e}")
            if "smtp" in str(type(e)).lower():
                break


def write_followup(r, n):
    system = (
        "You write short follow-up emails for a creator, British English, plain text, no markdown. "
        "Never invent stats or claim she used a product unless listed in brands_already_used_on_camera. "
        "Follow every rule in writing_rules strictly.\n\n"
        f"CREATOR PROFILE:\n{json.dumps(PROFILE, indent=1)}")
    extra = ("Add one fresh angle, e.g. the 2.2M viewers in 28 days or offering a quick test video."
             if n == 1 else
             "Keep it very short and gracious, and end with: 'If now isn't the right time, no worries - I won't keep nudging.'")
    user = (
        f"Write follow-up #{n} to {r['contact_name'] or r['company'] + ' team'} at {r['company']} ({r['type']}). "
        f"Original subject: {r['subject']}. Context: {r['hook']}. 2-4 sentences. {extra} "
        "Include one sample link. End with the signature exactly as given. Return only the email body.")
    return claude(WRITER_MODELS, [{"role": "user", "content": user}], system=system, max_tokens=4000).strip()


# ---------------- 3. find contacts ----------------
def discover(rows, searched, needed):
    have_companies = {norm(r["company"]) for r in rows if r["status"] != "bounced"}
    have_emails = {r["email"].lower() for r in rows}
    cutoff = NOW - timedelta(days=30)

    def fresh(c):
        t = parse_iso(searched.get(norm(c), ""))
        return norm(c) not in have_companies and (t is None or t < cutoff)

    brands = [c for c in PROFILE["targets"]["brands"] if fresh(c)]
    agencies = [c for c in PROFILE["targets"]["agencies"] if fresh(c)]
    added = 0
    rounds = 0
    while added < needed and rounds < 4:
        rounds += 1
        batch_b, brands = brands[:7], brands[7:]
        batch_a, agencies = agencies[:4], agencies[4:]
        batch = [(c, "brand") for c in batch_b] + [(c, "agency") for c in batch_a]
        open_search = not batch
        listing = "\n".join(f"- {c} ({t})" for c, t in batch) if batch else \
            "(Target list used up.) Choose new UK or US beauty/makeup brands that work with creators, and influencer " \
            "agencies with beauty clients. Avoid these companies: " + ", ".join(sorted(have_companies))[:3000]
        prompt = (
            "For each company below, find the ONE real person who decides on creator/influencer partnerships, for a "
            "London-based beauty creator pitching for UGC and sponsored content. Search LinkedIn results, the company's "
            "team/about pages, agency team pages and press articles.\n"
            "Brands: titles like Influencer Marketing Manager, Creator Partnerships Manager, Influencer & Social Lead, "
            "Brand Partnerships Manager, PR Manager. Agencies: Talent Manager, Account Manager, Influencer Campaign Manager. "
            "Prefer people based in the UK, then the US. They must currently work there.\n"
            "Also give the company's website domain (e.g. revolutionbeauty.com), plus the domain its staff emails use if "
            "different (e.g. Fenty Beauty staff use kendobrands.com) in 'email_domain', and the person's LinkedIn or profile URL.\n"
            "If the person's own work email is written on a web page you saw, include it; otherwise leave email empty. "
            "STRICT RULE: never guess or build an email from a pattern, and never invent a person.\n"
            "Skip a company if you cannot find a real named person. Also give a one-line 'hook': for a brand, 1-2 specific current lip or "
            "complexion products; for an agency, 1-2 beauty brands they have run creator campaigns for. "
            "The hook must be plain facts only (e.g. 'Lip Shift lip liners; Glow Reviver lip oil'), with no commentary "
            "about your search. Use an empty string if you found nothing.\n\n"
            f"Companies:\n{listing}\n\n"
            "Return ONLY a JSON array: [{\"company\": \"\", \"type\": \"brand|agency\", \"domain\": \"\", "
            "\"email_domain\": \"\", \"contact_name\": \"\", \"role\": \"\", \"person_url\": \"\", \"email\": \"\", "
            "\"source_url\": \"\", \"hook\": \"\"}]")
        try:
            text = claude(WRITER_MODELS, [{"role": "user", "content": prompt}], max_tokens=16000, tools=[WEB_SEARCH])
        except Exception as e:
            LOG["errors"].append(f"Contact search failed: {e}")
            break
        found = extract_json(text) or []
        for c, _ in batch:
            searched[norm(c)] = now_iso()
        for f in found if isinstance(found, list) else []:
            em = (f.get("email") or "").strip().lower()
            comp = (f.get("company") or "").strip()
            name = (f.get("contact_name") or "").strip()
            clean = lambda x: (x or "").strip().lower().replace("https://", "").replace("http://", "").replace("www.", "").strip("/")
            domain = " ".join(dict.fromkeys(x for x in (clean(f.get("domain")), clean(f.get("email_domain"))) if x))
            if not comp or not name or norm(comp) in have_companies or is_excluded(comp):
                continue
            if em and (not valid_email(em) or em in have_emails):
                em = ""
            rows.append({k: "" for k in FIELDS} | {
                "company": comp, "type": f.get("type") or "brand", "email": em, "domain": domain,
                "contact_name": name, "role": f.get("role") or "", "person_url": f.get("person_url") or "",
                "source_url": f.get("source_url") or "", "hook": f.get("hook") or "",
                "named": "yes" if em else "", "status": "new", "added_at": now_iso(), "followups": "0"})
            if em:
                have_emails.add(em)
            have_companies.add(norm(comp))
            searched[norm(comp)] = now_iso()
            added += 1
        if open_search and not found:
            break
    LOG["found"] += added



# ---------------- 3b. named contacts (the LinkedIn method, via Hunter) ----------------
# Same method talent managers use: find the actual influencer / partnerships person at the
# brand by job title, and get their work email - instead of the generic hello@ inbox.
BRAND_TITLES = ["influencer marketing", "influencer", "creator partnerships", "creator marketing",
                "brand partnerships", "partnerships manager", "social media manager", "pr manager",
                "communications manager", "community manager", "pr ", "social"]
AGENCY_TITLES = ["influencer", "talent", "creator partnerships", "account manager",
                 "campaign manager", "account director", "social media", "partnerships"]


def hunter_get(endpoint, params):
    q = urllib.parse.urlencode(params | {"api_key": HUNTER_KEY})
    with urllib.request.urlopen(f"https://api.hunter.io/v2/{endpoint}?" + q, timeout=40) as resp:
        return json.loads(resp.read().decode() or "{}")


def title_score(title, kind):
    t = (title or "").lower() + " "
    order = AGENCY_TITLES if kind == "agency" else BRAND_TITLES
    for i, key in enumerate(order):
        if key in t:
            return len(order) - i + (2 if any(w in t for w in ("manager", "lead", "head", "director")) else 0)
    return 0


# Staff at some brands use their parent company's email domain.
PARENT_DOMAINS = {"fentybeauty.com": "kendobrands.com", "kvdbeauty.com": "kendobrands.com",
                  "maybelline.com": "loreal.com", "lorealparis.com": "loreal.com", "nyxcosmetics.com": "loreal.com",
                  "urbandecay.com": "loreal.com", "lancome.com": "loreal.com", "ysl.com": "loreal.com",
                  "rimmellondon.com": "coty.com", "sallyhansen.com": "coty.com", "maxfactor.com": "coty.com",
                  "maccosmetics.com": "estee.com", "bobbibrown.com": "estee.com", "clinique.com": "estee.com",
                  "esteelauder.com": "estee.com", "toofaced.com": "estee.com", "narscosmetics.com": "shiseido.com",
                  "charlottetilbury.com": "charlottetilbury.com", "boots.com": "boots.co.uk"}


def candidate_domains(r):
    ds = [d for d in (r.get("domain") or "").split() if d]
    if not ds and "@" in r["email"]:
        d = r["email"].split("@")[-1]
        if d not in FREEMAIL:
            ds = [d]
    out = []
    for d in ds:
        for x in (d, PARENT_DOMAINS.get(d)):
            if x and x not in out:
                out.append(x)
    return out


def row_domain(r):
    if r.get("domain"):
        return r["domain"]
    d = r["email"].split("@")[-1] if "@" in r["email"] else ""
    return "" if d in FREEMAIL else d


def hunter_daily_budget(searched):
    """Spread this agent's share of the Hunter credits (HUNTER_MONTHLY_CAP) evenly over the
    weekdays left before the credits reset. The job agent shares the same Hunter account."""
    acc = (hunter_get("account", {}).get("data") or {})
    account_left = int(float(((acc.get("requests") or {}).get("credits") or {}).get("remaining") or 0))
    reset_s = acc.get("reset_date") or ""
    try:
        reset = datetime.strptime(reset_s, "%Y-%m-%d").date()
    except ValueError:
        reset = (NOW + timedelta(days=30)).date()
    mine = searched.get("__hunter__") or {}
    if mine.get("cycle") != reset_s:
        mine = {"cycle": reset_s, "used": 0}
        searched["__hunter__"] = mine
    remaining = max(0, min(account_left, HUNTER_MONTHLY_CAP - int(mine.get("used", 0))))
    day, weekdays = NOW.date(), 0
    while day < reset:
        weekdays += day.weekday() < 5
        day += timedelta(days=1)
    weekdays = max(weekdays, 1)
    return remaining, -(-remaining // weekdays)   # ceiling


def find_named_contacts(rows, searched):
    """Get a real person's work email for each researched contact (the talent-manager method).
    Only rows with a named person's email ever get pitched."""
    usage = {"used": 0}
    budget = 0
    if HUNTER_KEY:
        try:
            remaining, budget = hunter_daily_budget(searched)
            LOG["hunter"] = f"{remaining} of my {HUNTER_MONTHLY_CAP} monthly credits left, today's target {budget}"
        except Exception as e:
            LOG["errors"].append(f"Hunter account check failed: {e}")
    order = [norm(c) for c in PROFILE["targets"]["brands"] + PROFILE["targets"]["agencies"]]
    waiting = [r for r in rows if r["status"] == "new" and r.get("named") != "yes"]
    waiting.sort(key=lambda r: order.index(norm(r["company"])) if norm(r["company"]) in order else 999)
    have_emails = {r["email"].lower() for r in rows if r.get("named") == "yes"}
    lookups = HUNTER_MAX_TRIES if HUNTER_KEY and budget > 0 else 0
    for r in waiting:
        kind = r["type"] or "brand"
        domain = row_domain(r)
        if usage["used"] >= budget:
            lookups = 0
        if lookups > 0 and domain:
            lookups -= 1
            try:
                if r["contact_name"] and len(r["contact_name"].split()) >= 2:
                    first, last = r["contact_name"].split()[0], r["contact_name"].split()[-1]
                    em, score = "", 0
                    for dom in candidate_domains(r) or [domain]:
                        d = (hunter_get("email-finder", {"domain": dom, "first_name": first, "last_name": last})
                             .get("data") or {})
                        em, score = (d.get("email") or "").lower(), d.get("score") or 0
                        if em:
                            usage["used"] += 1     # Hunter only charges when it finds an email
                            break
                else:
                    res = hunter_get("domain-search", {"domain": domain, "type": "personal",
                                                       "department": "marketing,communication",
                                                       "limit": HUNTER_PER_LOOKUP})
                    people = (res.get("data") or {}).get("emails") or []
                    usage["used"] += len(people)
                    people = [p for p in people if p.get("value") and title_score(p.get("position"), kind) > 0]
                    people.sort(key=lambda p: (title_score(p.get("position"), kind), p.get("confidence") or 0), reverse=True)
                    em, score = "", 0
                    if people:
                        b = people[0]
                        em, score = b["value"].lower(), b.get("confidence") or 0
                        r["contact_name"] = " ".join(x for x in [b.get("first_name"), b.get("last_name")] if x)
                        r["role"] = b.get("position") or r["role"]
                        r["person_url"] = b.get("linkedin") or r["person_url"]
                if em and score >= 70 and valid_email(em) and em not in have_emails:
                    if r["email"] and r["email"] != em:
                        r["notes"] = (r["notes"] + f" generic inbox was {r['email']}").strip()
                    r.update({"email": em, "named": "yes"})
                    have_emails.add(em)
                    LOG["named"] = LOG.get("named", 0) + 1
                    continue
            except urllib.error.HTTPError as e:
                LOG["errors"].append(f"Hunter lookup for {r['company']} failed: HTTP {e.code}")
                if e.code in (401, 402, 403, 429):
                    lookups = 0
                continue
            except Exception as e:
                LOG["errors"].append(f"Hunter lookup for {r['company']} failed: {e}")
                continue
            # looked up, no reliable email: hand over the person for LinkedIn instead
            if r["person_url"] and r["contact_name"]:
                r["status"] = "linkedin"
                LOG_LINKEDIN.append({"company": r["company"], "name": r["contact_name"], "title": r["role"],
                                     "url": r["person_url"]})
            else:
                r["status"] = "no_person"
        elif not HUNTER_KEY and r["person_url"] and r["contact_name"] and "li-shown" not in r["notes"] \
                and len(LOG_LINKEDIN) < 5:
            # no email finder yet: share them for LinkedIn now, but keep them queued for an email later
            r["notes"] = (r["notes"] + " li-shown").strip()
            LOG_LINKEDIN.append({"company": r["company"], "name": r["contact_name"], "title": r["role"],
                                 "url": r["person_url"]})
    LOG["named_credits"] = usage["used"]
    if "__hunter__" in searched:
        searched["__hunter__"]["used"] = int(searched["__hunter__"].get("used", 0)) + usage["used"]


def linkedin_note(item):
    prompt = (f"Write a LinkedIn connection note (max 200 characters, no emojis, no links) from Charesa Gayle, "
              f"a London creator known for hot-take commentary videos (12M views on her biggest) who is moving into beauty partnerships, to {item['name']} "
              f"({item['title']}) at {item['company']}. Just say who she is and that she'd love to connect about "
              f"creator partnerships. Return only the note.")
    try:
        return claude(FAST_MODELS, [{"role": "user", "content": prompt}], max_tokens=1500).strip()[:200]
    except Exception:
        return ""


# ---------------- 4. pitches ----------------
def write_pitch(r, extra=""):
    used = PROFILE.get("brands_already_used_on_camera", {})
    used_line = next((v for k, v in used.items() if norm(k) in norm(r["company"]) or norm(r["company"]) in norm(k)), "")
    system = (
        "You write cold pitch emails for a creator. British English, plain text, no markdown, bullets as '•'. "
        "Confident, warm, specific, never grovelling. Under 180 words in the body.\n"
        "RULES: use the stats in proof_points exactly - never invent or round up numbers. "
        "Only say she has used a brand's products if a 'used on camera' note is given below. "
        "Never mention prices in this first email. Never use em dashes. "
        "Never mention how or where you found their email address. "
        "Follow every rule in writing_rules strictly.\n\n"
        f"CREATOR PROFILE:\n{json.dumps(PROFILE, indent=1)}\n\n"
        "STRUCTURE (adapt the wording to each company):\n"
        "Subject: short and specific to the company, e.g. '12M-view London creator x [Company]'. Never describe her as a makeup or beauty creator. "
        "The subject must not imply she has used their products unless they are in brands_already_used_on_camera.\n"
        "1. Greeting: 'Hi [first name],' or 'Hi [Company] team,'\n"
        "2. One line intro: London-based creator, TikTok + Instagram handles and follower counts.\n"
        "3. The proof points as 3 bullets.\n"
        "4. Brand: one or two sentences on why their products fit her audience of women and her videos: woven into her hot-take videos, where she is always in full glam, or in her new lip tutorials as she diversifies into beauty (use the used-on-camera note if given). "
        "Agency: say she'd love to be considered for their beauty and lifestyle clients, naming 1-2 from the hook.\n"
        "5. The offer as 2 bullets, worded as in 'offer'.\n"
        "6. 'Two recent lip videos:' then both sample links on their own lines.\n"
        f"7. One short line saying she'd love to be part of their upcoming {SEASON} campaigns.\n"
        "8. Close: happy to share her rate card. If writing to a named person, ask if they'd be open to a quick chat "
        "(never ask them who the right person is). Only if writing to a team inbox, ask who the best person is.\n"
        "9. The signature exactly as given.")
    user = (
        f"Company: {r['company']} ({r['type']})\nContact name: {r['contact_name'] or 'unknown'}\n"
        f"Role: {r['role'] or 'unknown'}\nHook/research: {r['hook']}\n"
        f"Used on camera note: {used_line or 'NONE - do not claim she has used their products'}\n"
        + (f"Extra instruction: {extra}\n" if extra else "") + "\n"
        "Reply in exactly this format and nothing else:\nSUBJECT: <subject line>\nBODY:\n<email body>")
    last_err = None
    for _ in range(3):
        out = claude(WRITER_MODELS, [{"role": "user", "content": user}], system=system, max_tokens=4000)
        try:
            subject, body = parse_email(out)
            if PROFILE["email"] not in body:
                raise ValueError("pitch looked cut off (no signature)")
            return subject, body
        except ValueError as e:
            last_err = e
    raise last_err


def parse_email(out):
    out = (out or "").strip()
    m = re.search(r"SUBJECT:\s*(.+?)\s*\n+\s*BODY:\s*\n?(.*)", out, re.S | re.I)
    if m:
        subject, body = m.group(1).strip().strip('"*'), m.group(2).strip()
    else:
        res = None
        try:
            start, end = out.find("{"), out.rfind("}")
            res = json.loads(out[start:end + 1], strict=False)
        except Exception:
            pass
        subject = (res or {}).get("subject", "")
        body = (res or {}).get("body", "")
    body = re.sub(r"^```\w*\s*|\s*```$", "", body).strip()
    if not subject or len(body) < 80:
        raise ValueError("pitch writer returned no usable email: " + out[:200].replace("\n", " "))
    return subject, body


def send_pitches(rows, limit):
    if TEST_MODE:   # preview: show pitches for researched people even before their email is found
        queue = [r for r in rows if r["status"] == "new" and r["contact_name"]][:limit]
    else:
        queue = [r for r in rows if r["status"] == "new" and r.get("named") == "yes" and r["email"]
                 and not is_excluded(r["company"])][:limit]
    for r in queue:
        try:
            subject, body = write_pitch(r)
            if TEST_MODE:
                TEST_PITCHES.append(f"===== TEST PITCH -> {r['company']} <{r['email']}>\nSUBJECT: {subject}\n{body}\n")
                send_email(GMAIL_USER, f"[TEST -> {r['contact_name']} at {r['company']} <{r['email'] or 'email pending'}>] {subject}", body)
                LOG["sent"].append(r | {"subject": subject})
                continue
            mid = send_email(r["email"], subject, body)
            r.update({"status": "sent", "sent_at": now_iso(), "last_sent_at": now_iso(),
                      "subject": subject, "message_ids": mid, "followups": "0"})
            LOG["sent"].append(r)
            human_pause()
        except smtplib.SMTPException as e:
            LOG["errors"].append(f"Gmail stopped sending ({e}). Will resume next run.")
            break
        except Exception as e:
            LOG["errors"].append(f"Pitch to {r['email']} failed: {e}")



# ---------------- 4b. opportunities scout (open creator calls / castings / ambassador programmes) ----------------
OPPS_FILE = "opps.enc"
LOG_OPP_FORMS = []
MAX_OPP_EMAILS = 5
MAX_OPP_FORMS = 5


def load_opps():
    text = read_private(OPPS_FILE)
    return json.loads(text) if text else {}


def scout_opportunities(rows):
    seen = load_opps()
    prompt = (
        "Search the web for OPEN, currently-accepting opportunities for content creators that a London-based creator "
        "could apply to now. She has 47K TikTok and 26K Instagram followers, a 12M-view video, an audience that is "
        "mostly women aged 25-44 in the US and UK, makes hot-take commentary videos on life, standards and self-worth, "
        "and is diversifying into beauty. Look for: brands or agencies saying 'creators wanted' / 'we're looking for "
        "creators', UGC creator casting calls, brand ambassador or creator programmes taking applications, PR list / "
        "seeding sign-ups for beauty, lifestyle, fashion, wellness and haircare brands. Prefer UK or worldwide; US is fine.\n"
        "Only include opportunities posted or still open in the last 45 days. Exclude anything that charges the creator a "
        "fee, MLM/network-marketing, adult content, gambling, crypto, and generic job boards.\n"
        f"She must actually qualify: exclude listings whose age range, gender, location or ethnicity requirements she "
        f"does not meet (her details, for filtering only: {json.dumps(PROFILE.get('eligibility', {}))}). "
        f"Exclude paid gigs whose stated fee is below {PROFILE['rates_gbp']['ugc_video']} GBP per video. Ambassador or "
        "community programmes paid in products, vouchers or commission are allowed, but put 'perks, not cash' in pay.\n"
        "For each, say how to apply: 'email' (only if an application email address is written on the page you saw - "
        "never guess one), 'form' (an application form or sign-up page), or 'platform' (needs an app/account).\n"
        "Return ONLY a JSON array (max 12): [{\"title\": \"\", \"company\": \"\", \"how\": \"email|form|platform\", "
        "\"apply_email\": \"\", \"apply_url\": \"\", \"deadline\": \"\", \"pay\": \"\", \"what_they_want\": \"\", \"source_url\": \"\"}]")
    try:
        found = extract_json(claude(WRITER_MODELS, [{"role": "user", "content": prompt}], max_tokens=16000,
                                    tools=[WEB_SEARCH])) or []
    except Exception as e:
        LOG["errors"].append(f"Opportunity search failed: {e}")
        return
    have_emails = {r["email"].lower() for r in rows if r["email"]}
    emails_sent = 0
    for o in found if isinstance(found, list) else []:
        key = norm((o.get("apply_url") or o.get("source_url") or "") + (o.get("apply_email") or "") + (o.get("title") or ""))
        if not key or key in seen or not (o.get("source_url") or o.get("apply_url") or "").startswith("http"):
            continue
        em = (o.get("apply_email") or "").strip().lower()
        if o.get("how") == "email" and valid_email(em) and em not in have_emails and emails_sent < MAX_OPP_EMAILS:
            try:
                subject, body = write_application(o)
                if TEST_MODE:
                    send_email(GMAIL_USER, f"[TEST OPPORTUNITY -> {o.get('company')} <{em}>] {subject}", body)
                else:
                    mid = send_email(em, subject, body)
                    rows.append({k: "" for k in FIELDS} | {
                        "company": o.get("company") or o.get("title") or "Opportunity", "type": "opportunity",
                        "email": em, "named": "yes", "hook": (o.get("what_they_want") or "")[:300],
                        "source_url": o.get("source_url") or o.get("apply_url") or "",
                        # one follow-up only (at day 10) for applications
                        "status": "followup1", "followups": "1", "sent_at": now_iso(), "last_sent_at": now_iso(),
                        "subject": subject, "message_ids": mid, "added_at": now_iso(), "notes": "applied to opportunity"})
                    have_emails.add(em)
                    human_pause()
                emails_sent += 1
                LOG.setdefault("opp_applied", []).append(o)
                seen[key] = now_iso()
            except Exception as e:
                LOG["errors"].append(f"Application to {o.get('company')} failed: {e}")
        elif o.get("how") in ("form", "platform", "email") and len(LOG_OPP_FORMS) < MAX_OPP_FORMS:
            LOG_OPP_FORMS.append(o)
            seen[key] = now_iso()
    if not TEST_MODE:
        write_private(OPPS_FILE, json.dumps(seen, indent=1))


def write_application(o):
    system = (
        "You write short, confident applications for a creator, British English, plain text, no markdown, bullets as '•'. "
        "Use the stats in proof_points exactly. Never invent anything. Never use em dashes. "
        "Follow every rule in writing_rules strictly.\n\n"
        f"CREATOR PROFILE:\n{json.dumps(PROFILE, indent=1)}")
    user = (
        f"Write her application for this opportunity:\nTitle: {o.get('title')}\nCompany: {o.get('company')}\n"
        f"What they want: {o.get('what_they_want')}\nDeadline: {o.get('deadline')}\n\n"
        "Under 170 words: say which opportunity she's applying for, who she is (one line), the proof points as bullets, "
        "why she fits what they asked for, both sample links, and the signature exactly as given. No prices. "
        "Never mention her age, ethnicity or the eligibility details.\n"
        "Reply in exactly this format:\nSUBJECT: <subject line>\nBODY:\n<email body>")
    for _ in range(2):
        try:
            subject, body = parse_email(claude(WRITER_MODELS, [{"role": "user", "content": user}],
                                               system=system, max_tokens=4000))
            if PROFILE["email"] in body:
                return subject, body
        except ValueError:
            pass
    raise ValueError("application writer returned no usable email")


def form_answers(o):
    prompt = (
        f"Opportunity: {o.get('title')} at {o.get('company')}. They want: {o.get('what_they_want')}.\n"
        f"Creator profile: {json.dumps({k: PROFILE[k] for k in ('name', 'tiktok', 'instagram', 'proof_points', 'content_style', 'samples', 'writing_rules')})}\n"
        "Write ready-to-paste answers for a typical application form: (1) a 40-word bio, (2) a 50-word 'why I'm a great "
        "fit for this', (3) one line of stats. Write in the first person (I, my). Plain text only: no markdown, no bold, "
        "no warnings or notes to her, no em dashes. Follow writing_rules. Label them Bio:, Why me:, Stats:")
    try:
        return claude(FAST_MODELS, [{"role": "user", "content": prompt}], max_tokens=3000).strip()
    except Exception:
        return ""


# ---------------- 5. report ----------------
def report(rows):
    counts = {}
    for r in rows:
        counts[r["status"]] = counts.get(r["status"], 0) + 1
    hot = [x for x in LOG["replies"] if x["row"]["status"] == "replied"]
    lines = []
    if TEST_MODE:
        lines.append("TEST RUN: pitches went to you only, nothing was sent to brands.\n")
    if hot:
        lines.append(f"🔥 HOT REPLIES ({len(hot)}): nothing has been agreed. These need you.")
        for x in hot:
            r = x["row"]
            lines.append(f"\n• {r['company']} ({x['from']})")
            lines.append(f"  What they said: {r['reply_summary']}")
            if x.get("offer"):
                lines.append(f"  Their offer: {x['offer']}")
            if r in LOG["rate_cards"]:
                lines.append("  Agent sent your rate card and asked for their brief. Nothing confirmed.")
            lines.append(f"  Their message: {x['text'][:400]}")
        lines.append("")
    if LOG.get("ooo"):
        lines.append("↪️ OUT OF OFFICE:")
        for o in LOG["ooo"]:
            lines.append(f"• {o['company']} ({o['who']})" + (f", back {o['back']}" if o["back"] else "")
                         + (f" - pitch re-sent to the forwarding address {o['forwarded_to']}" if o["forwarded_to"]
                            else " - no forwarding address given, follow-ups continue as normal"))
        lines.append("")
    lines.append(f"Pitches sent today: {len(LOG['sent'])}")
    for r in LOG["sent"]:
        lines.append(f"  • {r['company']} - {r['email']}")
    lines.append(f"Follow-ups sent: {len(LOG['followups'])}")
    for r in LOG["followups"]:
        lines.append(f"  • {r['company']} (follow-up {r['followups']})")
    closed = [x for x in LOG["replies"] if x["row"]["status"] == "closed"]
    if closed:
        lines.append(f"Said no: {', '.join(x['row']['company'] for x in closed)}")
    if LOG["bounced"]:
        lines.append(f"Bounced (will find new contacts): {', '.join(r['company'] for r in LOG['bounced'])}")
    if LOG.get("opp_applied"):
        lines.append(f"\n🎬 OPPORTUNITIES APPLIED TO BY EMAIL ({len(LOG['opp_applied'])}):")
        for o in LOG["opp_applied"]:
            lines.append(f"• {o.get('title')} - {o.get('company')} ({o.get('apply_email')})")
    if LOG_OPP_FORMS:
        lines.append(f"\n📝 OPPORTUNITIES FOR YOU TO APPLY TO (form or app, about 2 minutes each):")
        for o in LOG_OPP_FORMS:
            lines.append(f"\n• {o.get('title')} - {o.get('company')}"
                         + (f" | pay: {o['pay']}" if o.get("pay") else "")
                         + (f" | deadline: {o['deadline']}" if o.get("deadline") else ""))
            lines.append(f"  Apply: {o.get('apply_url') or o.get('source_url')}")
            if o.get("what_they_want"):
                lines.append(f"  They want: {o['what_they_want'][:250]}")
            ans = form_answers(o)
            if ans:
                lines.append("  Ready answers:\n    " + ans.replace("\n", "\n    "))
        lines.append("")
    lines.append(f"New people researched: {LOG['found']}")
    waiting = len([r for r in rows if r["status"] == "new" and r.get("named") != "yes"])
    if waiting:
        lines.append(f"Researched, waiting for their work email: {waiting}"
                     + ("" if HUNTER_KEY else " (add the HUNTER_API_KEY secret to unlock these)"))
    if LOG.get("hunter"):
        lines.append(f"Hunter: {LOG['hunter']}")
    if LOG.get("named"):
        lines.append(f"Named decision-makers found (influencer/partnerships people): {LOG['named']}")
    if LOG_LINKEDIN:
        lines.append("\n💼 LINKEDIN (no email available - send these a connection request with the note):")
        for it in LOG_LINKEDIN:
            lines.append(f"• {it['name']}, {it['title']} at {it['company']}\n  {it['url']}\n  Note: {linkedin_note(it)}")
    lines.append("")
    lines.append("Pipeline: " + ", ".join(f"{k}: {v}" for k, v in sorted(counts.items())))
    if LOG["errors"]:
        lines.append("\nIssues:")
        lines += [f"  • {e}" for e in LOG["errors"]]
    subject = (f"Brand pitches {NOW:%a %d %b}: {len(LOG['sent'])} sent, "
               f"{len(hot)} hot repl{'y' if len(hot) == 1 else 'ies'}")
    if TEST_MODE:
        subject = "[TEST] " + subject
    send_email(PROFILE.get("report_to", GMAIL_USER), subject, "\n".join(lines))
    # The repo is public, so the log only shows counts. Full details go to your inbox.
    print(f"Done. Pitches: {len(LOG['sent'])}, follow-ups: {len(LOG['followups'])}, replies: {len(LOG['replies'])}, "
          f"new contacts: {LOG['found']}, issues: {len(LOG['errors'])}")
    if TEST_MODE and TEST_PITCHES:
        write_private("test_pitches.enc", "\n".join(TEST_PITCHES))


# ---------------- main ----------------
def main():
    rows = load_contacts()
    searched = load_searched()
    if not TEST_MODE:
        try:
            check_inbox(rows)
        except Exception as e:
            LOG["errors"].append(f"Inbox check failed: {e}")
        # let bounced companies be searched again
        for r in rows:
            if r["status"] == "bounced":
                searched.pop(norm(r["company"]), None)
        do_followups(rows)
        save_contacts(rows)

    limit = 3 if TEST_MODE else int(PROFILE.get("daily_new_pitches", 25))
    waiting = len([r for r in rows if r["status"] == "new"])
    if waiting < PIPELINE_TARGET:
        discover(rows, searched, PIPELINE_TARGET - waiting)
        save_contacts(rows)
        save_searched(searched)

    if not TEST_MODE:
        find_named_contacts(rows, searched)
        save_contacts(rows)
        save_searched(searched)

    send_pitches(rows, limit)
    save_contacts(rows)
    save_searched(searched)

    scout_opportunities(rows)
    save_contacts(rows)
    report(rows)


if __name__ == "__main__":
    main()

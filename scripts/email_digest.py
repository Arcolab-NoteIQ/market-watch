#!/usr/bin/env python3
"""Pivot Path Market Watch: weekly newsletter (Monday).

Reads data/*.json, works out what is new since the last newsletter (tracked in
email/state.json), and builds a branded HTML newsletter with two parts:
  1. Top 5 new this week: the five most important items new since the last send.
  2. All recent updates: everything else from the recent window (news, FDA 483s
     and warning letters, competitor moves), with new items flagged.
It is sent through Gmail SMTP.

Environment variables:
  GMAIL_USER          sending Gmail address (e.g. pivotpath2026@gmail.com)
  GMAIL_APP_PASSWORD  16-character Gmail app password
  MAIL_TO             comma-separated recipient list
  DASHBOARD_URL       link to the team dashboard
  UPDATE_STATE        "true" to record what was sent (scheduled runs), "false" for tests
  DRY_RUN             "true" to write the email to email/preview.html instead of sending
  TEST_ONLY_TO_SENDER "true" to send only to GMAIL_USER (manual test runs)
  SEND_TO             optional comma-separated addresses that replace MAIL_TO for one manual run
"""
import html
import json
import os
import smtplib
import ssl
import sys
from datetime import date, datetime, timedelta, timezone
from email.message import EmailMessage
from email.utils import formataddr
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
STATE_FILE = ROOT / "email" / "state.json"
IST = timezone(timedelta(hours=5, minutes=30))
TODAY = datetime.now(IST).date()

PRODUCTS = ["NoteIQ", "AnomIQ", "InvestigationIQ", "GoLanzar", "Pivot-MES", "NovaVigil"]
SERVICES = ["Pharmacovigilance", "CSV", "Data Management", "Clinical Operations", "Digital Transformation"]
SIG_ORDER = {"High": 0, "Medium": 1, "Low": 2}

TEAL, OLIVE, INK, MUTED, LINE, WARM = "#0F929D", "#20A676", "#212529", "#5f6368", "#e4e4dc", "#FCFCF5"


def load(name, default):
    try:
        return json.loads((DATA / name).read_text(encoding="utf-8"))
    except Exception:
        return default


def env(name, default=""):
    return os.environ.get(name, default).strip()


def d(s):
    try:
        return date.fromisoformat(str(s)[:10])
    except Exception:
        return None


def fmt(s):
    x = d(s)
    return x.strftime("%d %b %Y").lstrip("0") if x else ""


# Stable keys: the Monday full refresh may renumber ids and reword text, so key on URLs.
def key_news(r):
    return "n|" + (r.get("url") or r.get("headline", ""))


def key_fda(r):
    return "f|" + (r.get("url") or f"{r.get('company')}|{r.get('event_date')}")


def key_comp(r):
    return "c|" + "|".join([r.get("area", ""), r.get("competitor", ""), r.get("move_date", ""), r.get("url", "")])


def real_move(r):
    return bool(r.get("move_date")) and not str(r.get("latest_move", "")).startswith("No ")


def main():
    news = load("news.json", [])
    fda = load("fda.json", [])
    comp = [r for r in load("competitors.json", []) if real_move(r)]
    run = (load("run.json", [{}]) or [{}])[0]

    first_run = not STATE_FILE.exists()
    state = {} if first_run else json.loads(STATE_FILE.read_text(encoding="utf-8"))
    seen = state.get("seen", {})  # key -> date first emailed or first seen
    last_sent = d(state.get("last_sent")) or (TODAY - timedelta(days=7))

    if first_run:
        # Baseline: treat the last 7 days of news, moves and FDA records as new.
        cut = TODAY - timedelta(days=7)
        new_news = [r for r in news if (d(r.get("date")) or date.min) >= cut]
        new_fda = [r for r in fda if (d(r.get("event_date")) or date.min) >= cut]
        new_comp = [r for r in comp if (d(r.get("move_date")) or date.min) >= cut]
    else:
        new_news = [r for r in news if key_news(r) not in seen]
        new_fda = [r for r in fda if key_fda(r) not in seen]
        new_comp = [r for r in comp if key_comp(r) not in seen]

    # Recent window for the "All recent updates" part.
    window = int(run.get("window_days") or 30)
    since = TODAY - timedelta(days=window)
    recent_news = [r for r in news if (d(r.get("date")) or date.min) >= since]
    recent_fda = [r for r in fda if (d(r.get("event_date")) or date.min) >= since]
    recent_comp = [r for r in comp if (d(r.get("move_date")) or date.min) >= since]
    # New items always appear, even if dated before the window (e.g. a late-posted 483).
    for new, rec, key in ((new_news, recent_news, key_news), (new_fda, recent_fda, key_fda), (new_comp, recent_comp, key_comp)):
        have = {key(r) for r in rec}
        rec.extend(r for r in new if key(r) not in have)

    new_keys = {key_news(r) for r in new_news} | {key_fda(r) for r in new_fda} | {key_comp(r) for r in new_comp}
    top5 = pick_top(new_news, new_fda, new_comp)
    total_new = len(new_news) + len(new_fda) + len(new_comp)

    dash = env("DASHBOARD_URL", "https://arcolab-noteiq.github.io/market-watch/")
    subject, html_body, text_body = build(top5, recent_news, recent_fda, recent_comp, new_keys, total_new, last_sent, run, dash, window)

    if env("DRY_RUN").lower() == "true":
        out = ROOT / "email" / "preview.html"
        out.parent.mkdir(exist_ok=True)
        out.write_text(html_body, encoding="utf-8")
        (ROOT / "email" / "preview.txt").write_text(f"Subject: {subject}\n\n{text_body}", encoding="utf-8")
        print(f"Dry run: wrote {out} | subject: {subject} | new: {total_new}")
    else:
        send(subject, html_body, text_body)

    if env("UPDATE_STATE").lower() == "true":
        for r in news:
            seen.setdefault(key_news(r), TODAY.isoformat())
        for r in fda:
            seen.setdefault(key_fda(r), TODAY.isoformat())
        for r in comp:
            seen.setdefault(key_comp(r), TODAY.isoformat())
        # Forget keys older than 180 days to keep the file small.
        keep_from = (TODAY - timedelta(days=180)).isoformat()
        seen = {k: v for k, v in seen.items() if v >= keep_from}
        STATE_FILE.parent.mkdir(exist_ok=True)
        STATE_FILE.write_text(json.dumps({"last_sent": TODAY.isoformat(), "seen": seen}, indent=1, sort_keys=True), encoding="utf-8")
        print(f"State updated: {len(seen)} keys")


# ---------- email building ----------

def e(s):
    return html.escape(str(s or ""))


def a(url, label, color=TEAL):
    if url and str(url).startswith("https://"):
        return f'<a href="{e(url)}" style="color:{color};text-decoration:underline;">{e(label)}</a>'
    return e(label)


def pill(text, bg, fg="#ffffff"):
    return (f'<span style="display:inline-block;padding:1px 8px;border-radius:10px;background:{bg};color:{fg};'
            f'font-size:11px;font-weight:600;line-height:18px;">{e(text)}</span>')


SIG_COL = {"High": "#C0392B", "Medium": "#F9B200", "Low": "#808285"}
NEW_PILL = '<span style="display:inline-block;padding:1px 7px;border-radius:10px;background:#0F929D;color:#ffffff;font-size:10px;font-weight:700;line-height:16px;letter-spacing:.4px;">NEW</span>'


def pick_top(new_news, new_fda, new_comp, n=5):
    """Rank every new item into one list and keep the n most important.

    Order: High-signal news, competitor moves, Indian 483s and warning letters,
    Medium news, other FDA records, then Low news; newest first within each tier.
    """
    tiers = []
    for r in new_news:
        t = {"High": 0, "Medium": 3, "Low": 5}.get(r.get("signal"), 5)
        tiers.append((t, r.get("date", ""), "news", r))
    for r in new_comp:
        tiers.append((1, r.get("move_date", ""), "comp", r))
    for r in new_fda:
        tiers.append((2 if "India" in r.get("location", "") else 4, r.get("event_date", ""), "fda", r))
    tiers.sort(key=lambda x: x[1], reverse=True)
    tiers.sort(key=lambda x: x[0])
    out, urls = [], set()
    for _, _, kind, r in tiers:
        u = r.get("url") or ""
        if u and u in urls:
            continue  # same story already picked (e.g. a news item and its competitor move)
        urls.add(u)
        out.append((kind, r))
        if len(out) == n:
            break
    return out


def news_block(r, is_new=False):
    sig = r.get("signal", "")
    meta = (f'{NEW_PILL + " &nbsp;" if is_new else ""}{pill(r.get("area", ""), OLIVE)} &nbsp;'
            f'{pill(sig, SIG_COL.get(sig, MUTED), "#212529" if sig == "Medium" else "#ffffff")} &nbsp;'
            f'<span style="color:{MUTED};font-size:12px;">{e(fmt(r.get("date")))} · {e(r.get("type"))}</span>')
    return (f'<tr><td style="padding:12px 0;border-bottom:1px solid {LINE};">'
            f'<div style="margin-bottom:4px;">{meta}</div>'
            f'<div style="font-size:15px;font-weight:700;color:{INK};margin:4px 0;">{a(r.get("url"), r.get("headline"), INK)}</div>'
            f'<div style="font-size:14px;color:{INK};line-height:1.5;"><b>Why it matters:</b> {e(r.get("why_it_matters"))}</div>'
            f'<div style="font-size:12px;color:{MUTED};margin-top:4px;">{e(r.get("company"))} · {e(r.get("source"))}</div>'
            f'</td></tr>')


def comp_block(r, is_new=False):
    grp = f' ({e(r.get("group"))})' if r.get("group") else ""
    return (f'<tr><td style="padding:12px 0;border-bottom:1px solid {LINE};">'
            f'<div style="margin-bottom:4px;">{NEW_PILL + " &nbsp;" if is_new else ""}{pill(r.get("area"), TEAL)} &nbsp;'
            f'<span style="color:{MUTED};font-size:12px;">{e(fmt(r.get("move_date")))} · Competitor move</span></div>'
            f'<div style="font-size:15px;font-weight:700;color:{INK};margin:4px 0;">{e(r.get("competitor"))}{grp}</div>'
            f'<div style="font-size:14px;color:{INK};line-height:1.5;">{a(r.get("url"), r.get("latest_move"), INK)}</div>'
            f'</td></tr>')


def fda_block(r, is_new=False):
    syn = e(r.get("synopsis")) or f'<span style="color:{MUTED};">Observations not publicly disclosed.</span>'
    return (f'<tr><td style="padding:12px 0;border-bottom:1px solid {LINE};">'
            f'<div style="margin-bottom:4px;">{NEW_PILL + " &nbsp;" if is_new else ""}{pill(r.get("doc_type"), "#C0392B")} &nbsp;'
            f'<span style="color:{MUTED};font-size:12px;">{e(fmt(r.get("event_date")))} · {e(r.get("location"))}</span></div>'
            f'<div style="font-size:15px;font-weight:700;color:{INK};margin:4px 0;">{a(r.get("url"), r.get("company"), INK)}</div>'
            f'<div style="font-size:14px;color:{INK};line-height:1.5;">{syn}</div>'
            f'</td></tr>')


def block(kind, r, is_new=False):
    return {"news": news_block, "comp": comp_block, "fda": fda_block}[kind](r, is_new)


def section(title, accent, rows_html, note=""):
    if not rows_html:
        return ""
    n = f'<p style="margin:0 0 4px;font-size:13px;color:{MUTED};">{note}</p>' if note else ""
    return (f'<tr><td style="padding:24px 28px 0;">'
            f'<h2 style="margin:0 0 6px;font-size:18px;text-transform:uppercase;letter-spacing:.3px;color:{INK};">{e(title)} <span style="color:{OLIVE};">{e(accent)}</span></h2>{n}'
            f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0">{rows_html}</table></td></tr>')


def part_header(label, title, sub):
    return (f'<tr><td style="padding:28px 28px 0;">'
            f'<div style="font-size:11px;font-weight:700;color:{TEAL};text-transform:uppercase;letter-spacing:1px;">{e(label)}</div>'
            f'<div style="font-size:22px;font-weight:700;color:{INK};text-transform:uppercase;margin-top:2px;">{title}</div>'
            f'<div style="height:3px;width:56px;background:{OLIVE};margin:8px 0 6px;font-size:0;line-height:0;">&nbsp;</div>'
            f'<p style="margin:0;font-size:13px;color:{MUTED};">{e(sub)}</p></td></tr>')


def fda_table(rows, new_keys):
    if not rows:
        return ""
    # Newest first, then a stable sort that moves Indian sites to the top.
    rows = sorted(rows, key=lambda r: r.get("event_date", ""), reverse=True)
    rows = sorted(rows, key=lambda r: 0 if "India" in r.get("location", "") else 1)
    th = f'style="background:{OLIVE};color:#fff;text-align:left;padding:6px 8px;font-size:12px;"'
    td = f'style="padding:8px;border-bottom:1px solid {LINE};font-size:13px;vertical-align:top;color:{INK};"'
    body = "".join(
        f'<tr><td {td}>{NEW_PILL + "<br>" if key_fda(r) in new_keys else ""}<span style="font-size:11px;font-weight:700;color:{OLIVE};text-transform:uppercase;">{e(r.get("doc_type"))}</span><br>'
        f'{a(r.get("url"), r.get("company"), TEAL)}<br><span style="color:{MUTED};font-size:12px;">{e(r.get("location"))}<br>{e(fmt(r.get("event_date")))}</span></td>'
        f'<td {td}>{e(r.get("synopsis")) or f"<span style=color:{MUTED};>Not publicly disclosed</span>"}'
        f'{(" " + a(r.get("synopsis_url"), "Source")) if r.get("synopsis") and r.get("synopsis_url") and r.get("synopsis_url") != r.get("url") else ""}</td></tr>'
        for r in rows)
    return (f'<tr><td style="padding:0;"><table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="border-collapse:collapse;table-layout:fixed;">'
            f'<tr><th {th} width="38%">Company, site and date</th><th {th}>Synopsis</th></tr>{body}</table></td></tr>')


def by_signal_date(rows):
    return sorted(rows, key=lambda r: (SIG_ORDER.get(r.get("signal"), 3), "".join(chr(255 - ord(c)) for c in r.get("date", ""))))


def by_date(rows, field):
    return sorted(rows, key=lambda r: r.get(field, ""), reverse=True)


def build(top5, recent_news, recent_fda, recent_comp, new_keys, total_new, last_sent, run, dash, window):
    day = TODAY.strftime("%a %d %b").replace(" 0", " ")
    since_txt = fmt(last_sent.isoformat())
    keyf = {"news": key_news, "fda": key_fda, "comp": key_comp}
    top_keys = {keyf[k](r) for k, r in top5}

    if total_new:
        subject = f"Pivot Path Market Watch, week of {day}: {total_new} new update{'s' if total_new != 1 else ''}"
        lede = (f"{total_new} new update{'s' if total_new != 1 else ''} since {since_txt}. "
                f"The {min(5, total_new)} most important are at the top; every other update from the last {window} days follows, with new ones marked NEW.")
    else:
        subject = f"Pivot Path Market Watch, week of {day}: no new updates, recent roundup"
        lede = f"Nothing new has come in since {since_txt}. Below is everything from the last {window} days as a refresher."

    parts = []
    # Part 1: top 5 new
    if top5:
        rows = "".join(block(k, r) for k, r in top5)
        parts.append(part_header("Part 1", f'Top {len(top5)} <span style="color:{OLIVE};">new this week</span>',
                                 "Ranked by impact: high-signal news, competitor moves and Indian FDA actions first."))
        parts.append(f'<tr><td style="padding:4px 28px 0;"><table role="presentation" width="100%" cellpadding="0" cellspacing="0">{rows}</table></td></tr>')
    else:
        parts.append(part_header("Part 1", f'New <span style="color:{OLIVE};">this week</span>', f"No new updates since {since_txt}."))

    # Part 2: all recent updates (excluding the top 5 shown above)
    rn = [r for r in recent_news if key_news(r) not in top_keys]
    rf = [r for r in recent_fda if key_fda(r) not in top_keys]
    # Drop competitor moves already told as a news story (same link) in either part.
    told = {r.get("url") for _, r in top5 if r.get("url")} | {r.get("url") for r in rn if r.get("url")}
    rc = [r for r in recent_comp if key_comp(r) not in top_keys and r.get("url") not in told]
    parts.append(part_header("Part 2", f'All recent <span style="color:{OLIVE};">updates</span>',
                             f"Everything else from the last {window} days, newest first."))
    prod = [r for r in rn if r.get("area") in PRODUCTS]
    serv = [r for r in rn if r.get("area") in SERVICES]
    ai = [r for r in rn if r.get("area") not in PRODUCTS + SERVICES]
    parts.append(section("Products", "news", "".join(news_block(r, key_news(r) in new_keys) for r in by_date(prod, "date"))))
    parts.append(section("Services", "news", "".join(news_block(r, key_news(r) in new_keys) for r in by_date(serv, "date"))))
    parts.append(section("Pharma AI and", "regulation", "".join(news_block(r, key_news(r) in new_keys) for r in by_date(ai, "date"))))
    parts.append(section("Competitor", "moves", "".join(comp_block(r, key_comp(r) in new_keys) for r in by_date(rc, "move_date"))))
    parts.append(section("FDA 483s and", "warning letters", fda_table(rf, new_keys), "Indian sites listed first."))
    if not (rn or rf or rc):
        parts.append(f'<tr><td style="padding:8px 28px 0;font-size:14px;color:{MUTED};">No other updates in this period.</td></tr>')

    refreshed = fmt(run.get("refreshed"))
    html_body = f"""<!DOCTYPE html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>{e(subject)}</title></head>
<body style="margin:0;padding:0;background:#f1f1ea;font-family:'Open Sans',Helvetica,Arial,sans-serif;">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:#f1f1ea;"><tr><td align="center" style="padding:24px 12px;">
<table role="presentation" width="640" cellpadding="0" cellspacing="0" style="max-width:640px;width:100%;background:{WARM};border:1px solid {LINE};">
<tr><td style="height:5px;background:linear-gradient(90deg,#0F929D,#38AD66,#8BC33F);background-color:{OLIVE};font-size:0;line-height:0;">&nbsp;</td></tr>
<tr><td style="padding:24px 28px 0;">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0"><tr>
<td style="font-size:22px;font-weight:700;color:{INK};">Pivot <span style="color:{OLIVE};">Path</span></td>
<td align="right" style="font-size:12px;color:{MUTED};text-transform:uppercase;letter-spacing:.5px;">Weekly newsletter<br>{e(TODAY.strftime("%d %B %Y").lstrip("0"))}</td>
</tr></table>
<h1 style="margin:16px 0 0;font-size:26px;line-height:1.15;text-transform:uppercase;color:{INK};">Market &amp; competitor<br><span style="color:{OLIVE};">watch</span></h1>
<p style="margin:12px 0 0;font-size:15px;line-height:1.55;color:{INK};">{e(lede)}</p>
<p style="margin:16px 0 0;"><a href="{e(dash)}" style="display:inline-block;padding:10px 18px;background:{OLIVE};color:#ffffff;font-size:13px;font-weight:700;text-transform:uppercase;text-decoration:none;">Open the dashboard</a></p>
</td></tr>
{''.join(parts)}
<tr><td style="padding:24px 28px;margin-top:24px;font-size:12px;color:{MUTED};line-height:1.5;border-top:1px solid {LINE};">
Data last refreshed {e(refreshed)}. Ratings and "why it matters" notes are written by Claude from public sources; open the source link before using any figure in client material.<br>
Sent every Monday morning. Internal use only.
</td></tr>
</table></td></tr></table></body></html>"""

    # Plain-text version
    lines = [subject, "", lede, "", f"Dashboard: {dash}", ""]
    lines.append(f"PART 1: TOP {len(top5)} NEW THIS WEEK" if top5 else "PART 1: NEW THIS WEEK (none)")
    for k, r in top5:
        lines.append("- " + text_line(k, r))
    lines += ["", f"PART 2: ALL RECENT UPDATES (last {window} days)"]
    for title, rows, kind in (("News", by_date(rn, "date"), "news"), ("Competitor moves", by_date(rc, "move_date"), "comp"), ("FDA 483s and warning letters", by_date(rf, "event_date"), "fda")):
        if rows:
            lines.append(title.upper())
            for r in rows:
                flag = "[NEW] " if keyf[kind](r) in new_keys else ""
                lines.append("- " + flag + text_line(kind, r))
            lines.append("")
    text_body = "\n".join(lines)

    subject, html_body, text_body = (x.replace("\u2014", ", ").replace("\u2013", " to ") for x in (subject, html_body, text_body))
    return subject, html_body, text_body


def text_line(kind, r):
    if kind == "news":
        return f"[{r.get('area')}, {r.get('signal')}] {r.get('headline')} ({fmt(r.get('date'))}) {r.get('url', '')}"
    if kind == "comp":
        return f"{r.get('competitor')} ({r.get('area')}): {r.get('latest_move')} ({fmt(r.get('move_date'))}) {r.get('url', '')}"
    return f"{r.get('doc_type')}: {r.get('company')}, {r.get('location')} ({fmt(r.get('event_date'))}). {r.get('synopsis') or 'Not publicly disclosed.'}"


def mask(addr):
    name, _, dom = addr.partition("@")
    return (name[:2] + "***@" + dom) if dom else "***"


def send(subject, html_body, text_body):
    user, pw = env("GMAIL_USER"), env("GMAIL_APP_PASSWORD").replace(" ", "")
    raw = env("SEND_TO") or env("MAIL_TO")
    to = [x.strip() for x in raw.replace(";", ",").replace("\n", ",").split(",") if x.strip()]
    if env("TEST_ONLY_TO_SENDER").lower() == "true" and not env("SEND_TO"):
        to = [user]  # manual test: only the sending inbox gets it
        subject = "[TEST] " + subject
    if not (user and pw and to):
        sys.exit("Missing GMAIL_USER, GMAIL_APP_PASSWORD or MAIL_TO secret.")
    bad = [x for x in to if "@" not in x or " " in x]
    if bad:
        sys.exit(f"These recipient entries don't look like email addresses: {', '.join(mask(x) for x in bad)}")

    # One message per recipient, addressed to them, so company mail filters don't treat it as bulk Bcc mail.
    failed = []
    with smtplib.SMTP_SSL("smtp.gmail.com", 465, context=ssl.create_default_context()) as s:
        s.login(user, pw)
        for rcpt in to:
            msg = EmailMessage()
            msg["Subject"] = subject
            msg["From"] = formataddr(("Pivot Path Market Watch", user))
            msg["To"] = rcpt
            msg["Reply-To"] = user
            msg.set_content(text_body)
            msg.add_alternative(html_body, subtype="html")
            try:
                refused = s.send_message(msg)
                if refused:
                    failed.append(rcpt)
                    print(f"Refused by Gmail: {mask(rcpt)} {refused}")
                else:
                    print(f"Accepted by Gmail: {mask(rcpt)}")
            except smtplib.SMTPException as ex:
                failed.append(rcpt)
                print(f"Failed: {mask(rcpt)} ({ex})")
    print(f"Sent '{subject}' to {len(to) - len(failed)} of {len(to)} recipient(s).")
    if failed:
        sys.exit(1)


if __name__ == "__main__":
    main()

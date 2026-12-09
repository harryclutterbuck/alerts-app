"""Turn pending matches into one tidy email per subscriber and send it."""
import html as H
import json
import re
from datetime import datetime, timedelta

from urllib.parse import quote

from . import ads, db, rank, tokens
from .config import Config

YEAR = 365 * 24 * 3600

INK, MUTE, LINE, ACCENT, HL = "#101828", "#5B6577", "#D9DFEA", "#3A39E8", "#FFE98A"
SANS = "-apple-system,'Segoe UI',Helvetica,Arial,sans-serif"
SERIF = "Georgia,'Times New Roman',serif"


def latest_slot(freq, now, cfg):
    """The most recent moment a digest of this frequency was scheduled to go out (or None for instant)."""
    if freq == "instant":
        return None
    slot = now.replace(hour=cfg.digest_hour_utc, minute=0, second=0, microsecond=0)
    if freq == "daily":
        return slot if now >= slot else slot - timedelta(days=1)
    back = (now.weekday() - cfg.digest_weekday) % 7          # weekly: the most recent chosen weekday
    slot -= timedelta(days=back)
    return slot if now >= slot else slot - timedelta(days=7)


def is_due(alert, now, cfg, force=False) -> bool:
    """Daily and weekly digests leave at a fixed time (default 07:00 UTC, Mondays for weekly), so they don't
    drift around the clock. A new alert waits for the next slot after it was activated."""
    if force or alert["frequency"] == "instant":
        return True
    baseline = alert["last_sent_at"] or alert["activated_at"] or alert["created_at"]
    return datetime.fromisoformat(baseline) < latest_slot(alert["frequency"], now, cfg)


def link(cfg, kind, **kw):
    ttl = {"confirm": 7 * 24 * 3600, "manage": 2 * YEAR}.get(kind, YEAR)   # sign-up links expire with the unconfirmed-signup cleanup
    return tokens.sign({"t": kind, **kw}, cfg.secret, ttl=ttl)


_DAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]


def when_text(cfg, freq):
    """Plain-English description of when an alert's emails arrive."""
    if freq == "instant":
        return "an email shortly after a matching paper turns up"
    if freq == "daily":
        return "a digest each morning"
    return f"a digest every {_DAYS[cfg.digest_weekday % 7]} morning"


def confirm_email(cfg, name, freq, url):
    """The 'please confirm' email: returns (subject, html, text). Styled like the digest so the brand feels consistent."""
    brand, who = H.escape(cfg.brand), (f" {H.escape(cfg.brand)} is run by {H.escape(cfg.operator)}." if cfg.operator else "")
    when = when_text(cfg, freq)
    subject = f"Confirm your {cfg.brand} alert"
    html = (
        f'<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
        f'<meta name="color-scheme" content="light"><title>{H.escape(subject)}</title></head>'
        f'<body style="margin:0;background:#EDF1F7;padding:24px 12px">'
        f'<div style="display:none;max-height:0;overflow:hidden;opacity:0;color:#EDF1F7">One tap to start your alert for “{H.escape(name)}”.</div>'
        f'<div style="max-width:520px;margin:0 auto;background:#ffffff;border:1px solid {LINE};border-radius:14px;padding:30px 32px">'
        f'<div style="font:600 22px {SERIF};color:{INK}">{brand}</div>'
        f'<div style="font:400 28px/1.15 {SERIF};color:{INK};margin:26px 0 8px">Confirm your alert</div>'
        f'<div style="font:15px/1.55 {SANS};color:{MUTE}">One tap and you’re set. We’ll email you new research on:</div>'
        f'<div style="margin:16px 0 8px;padding:14px 16px;background:#E7E8FD;border-radius:10px;font:600 17px/1.35 {SERIF};color:{INK}">{H.escape(name)}</div>'
        f'<div style="font:13.5px/1.5 {SANS};color:{MUTE};margin-bottom:24px">You’ll get {H.escape(when)}.</div>'
        f'<table role="presentation" cellpadding="0" cellspacing="0" border="0"><tr><td bgcolor="{ACCENT}" style="border-radius:10px">'
        f'<a href="{H.escape(url)}" style="display:inline-block;padding:13px 28px;font:600 16px {SANS};color:#ffffff;text-decoration:none;border-radius:10px">Confirm my alert</a>'
        f'</td></tr></table>'
        f'<div style="font:12.5px/1.55 {SANS};color:{MUTE};margin-top:22px">Button not working? Copy this link into your browser:<br>'
        f'<a href="{H.escape(url)}" style="color:{ACCENT};word-break:break-all">{H.escape(url)}</a></div>'
        f'<div style="border-top:1px solid {LINE};margin-top:26px;padding-top:14px;font:12px/1.55 {SANS};color:{MUTE}">'
        f'If you didn’t ask for this, ignore this email and nothing will happen. The link works for 7 days.{who}</div>'
        f'</div></body></html>')
    text = (f"Confirm your {cfg.brand} alert for “{name}”.\n\nYou'll get {when}.\n\nConfirm here:\n{url}\n\n"
            "If you didn't ask for this, ignore this email and nothing will happen. The link works for 7 days."
            + (f"\n\n{cfg.brand} is run by {cfg.operator}." if cfg.operator else ""))
    return subject, html, text


def share_links(cfg, groups, limit=3):
    """[(alert name, link)] for alerts with topics: a link that opens the sign-up page with that search filled in.
    Contains only the search terms, nothing about the subscriber, so it is safe to forward."""
    from . import topics
    out = []
    for a, _, _ in groups:
        inc = json.loads(a["include"])
        if inc:
            out.append((a["name"], f"{cfg.base_url}/?" + topics.share_query(inc, json.loads(a["exclude"]), a["frequency"])))
    return out[:limit]


def byline(p) -> str:
    authors = json.loads(p["authors"])
    return ", ".join(authors[:3]) + (" et al." if len(authors) > 3 else "")


def via_label(p) -> str:
    """'By Jane Smith' for a paper that arrived because you follow its author; 'Possible match: by …' when only the name matched."""
    try:
        kind, _, who = (p["via"] or "").partition(":")
    except (KeyError, IndexError, TypeError):
        return ""
    if kind == "like":
        return "Suggested: similar to papers you rated Good match"
    return {"id": f"By {who}", "name": f"Possible match: by {who}"}.get(kind, "") if who else ""


def tag_line(p) -> str:
    return " · ".join(x for x in [via_label(p), p["venue"], p["published"], "Open access" if p["is_oa"] else "",
                                  "Preprint (not peer reviewed)" if p["is_preprint"] else ""] if x)


def _snippet(text, n=300):
    text = " ".join((text or "").split())
    return text if len(text) <= n else text[:n].rsplit(" ", 1)[0] + "…"


def _highlight(escaped, words):
    """Highlight whole words only, in one pass, so a word is never marked inside another word
    ('low' in 'allows') or inside the markup we have just added ('back' in 'background')."""
    ws = sorted({H.escape(w) for w in words if w}, key=len, reverse=True)
    if not ws:
        return escaped
    pat = re.compile(r"(?<![\w&#;])(" + "|".join(re.escape(w) for w in ws) + r")(?!\w)", re.I)
    return pat.sub(rf'<span style="background:{HL}">\1</span>', escaped)


def _words(alert):
    out = set()
    for t in json.loads(alert["include"]):
        out.update(w for w in re.findall(r"\w+", t) if len(w) > 2 and w.lower() != "and")
    return out


def collect(conn, sub, now, cfg: Config, force=False):
    """Pending matches for each due alert of one subscriber: [(alert, [papers], extra_count)]."""
    groups = []
    for a in conn.execute("SELECT * FROM alerts WHERE subscriber_id=? AND status='active'", (sub["id"],)):
        if not is_due(a, now, cfg, force):
            continue
        rows = conn.execute("""SELECT p.*, m.score, m.via FROM matches m JOIN papers p ON p.id=m.paper_id
                               WHERE m.alert_id=? AND m.sent_at IS NULL
                               ORDER BY m.score DESC, p.published DESC""", (a["id"],)).fetchall()
        if rows:
            rows = rank.rerank(conn, a, rows)     # best-first, using this person's "more like this" / "not relevant" history
            groups.append((a, rows[:cfg.max_per_alert], max(0, len(rows) - cfg.max_per_alert)))
    return groups


def _ad_block(cfg, ad, alert_name, why_url):
    """The one sponsored box at the foot of a digest. Always labelled, always after the papers, no images, no tracking."""
    lab = f"font:600 10.5px {SANS};letter-spacing:.08em;text-transform:uppercase;color:{MUTE}"
    e = H.escape
    return (
        f'<div style="margin-top:30px;padding:16px;background:#fff;border:1px solid {LINE};border-radius:10px">'
        f'<div style="{lab}">Sponsored</div>'
        f'<table role="presentation" style="width:100%;margin-top:10px;border-collapse:collapse"><tr>'
        f'<td style="width:64px;vertical-align:top"><div style="width:56px;height:56px;border-radius:10px;background:#E8EEFB;'
        f'color:{ACCENT};font:700 20px {SANS};text-align:center;line-height:56px">{e(ad["initials"])}</div></td>'
        f'<td style="vertical-align:top;padding-left:6px"><div style="font:600 15px/1.3 {SANS};color:{INK}">{e(ad["title"])}</div>'
        f'<div style="font:13px/1.45 {SANS};color:{MUTE};margin-top:3px">{e(ad["body"])} <span style="white-space:nowrap">· {e(ad["sponsor"])}</span></div>'
        f'<div style="margin-top:9px"><a href="{e(ad["url"])}" style="display:inline-block;padding:7px 14px;border:1px solid {ACCENT};'
        f'border-radius:8px;color:{ACCENT};text-decoration:none;font:600 13px {SANS}">{e(ad["cta"])}</a></div></td></tr></table>'
        f'<div style="font:11.5px/1.45 {SANS};color:{MUTE};margin-top:10px">Shown because of your alert “{e(alert_name)}”. '
        f'Sponsors never receive your email address or what you read. '
        f'<a href="{e(why_url)}" style="color:{MUTE}">Why am I seeing this? Hide ads</a></div></div>')


def _wants_ads(cfg, sub):
    if not cfg.ads_enabled:
        return False
    try:
        return not sub["ads_off"]
    except (KeyError, IndexError, TypeError):
        return True


def render(cfg: Config, sub, groups, batch=None, suggest=None):
    total = sum(len(p) + x for _, p, x in groups)
    first = groups[0][0]
    if len(groups) == 1:
        subject = f"{total} new {'paper' if total == 1 else 'papers'} for “{first['name']}”"
    else:
        subject = f"{total} new papers across your {len(groups)} alerts"
    batch = batch or db.iso(db.now_dt())             # names this send; matches get this sent_at, so "see all" can find them again
    manage = f"{cfg.frontend_url}/manage?t={link(cfg, 'manage', s=sub['id'])}"
    saved_url = f"{cfg.base_url}/saved/{link(cfg, 'saved', s=sub['id'])}"
    unsub = f"{cfg.base_url}/unsubscribe/{link(cfg, 'unsub', s=sub['id'])}"

    h, t = [], [f"{cfg.brand}: {subject}", ""]
    suggest = suggest or {}

    def add_card(p, a, words):
        by, tags = byline(p), tag_line(p)
        save = f"{cfg.base_url}/s/{link(cfg, 'save', s=sub['id'], p=p['id'])}"
        up = f"{cfg.base_url}/f/{link(cfg, 'fb', a=a['id'], p=p['id'], v='up')}"
        down = f"{cfg.base_url}/f/{link(cfg, 'fb', a=a['id'], p=p['id'], v='down')}"
        h.append(
            f'<div style="padding:14px 0;border-top:1px solid {LINE}">'
            f'<a href="{H.escape(p["url"])}" style="font:600 18px/1.3 {SERIF};color:{ACCENT};text-decoration:none">'
            f'{H.escape(p["title"])}</a>'
            f'<div style="font:12.5px {SANS};color:{MUTE};margin:3px 0 6px">{H.escape(by)}<br>{H.escape(tags)}</div>'
            f'<div style="font:14px/1.5 {SANS};color:{INK}">{_highlight(H.escape(_snippet(p["abstract"])), words)}</div>'
            f'<div style="font:12.5px {SANS};margin-top:7px"><a href="{up}" style="color:{ACCENT}">Good match</a>'
            f' &nbsp;·&nbsp; <a href="{down}" style="color:{MUTE}">Poor match</a>'
            f' &nbsp;·&nbsp; <a href="{save}" style="color:{ACCENT}">Save</a></div></div>')
        t.extend([p["title"], f"{by} | {tags}", _snippet(p["abstract"]), p["url"], ""])

    for a, papers, extra in groups:
        words = _words(a)
        h.append(f'<h2 style="font:600 13px {SANS};color:{MUTE};margin:28px 0 4px">{H.escape(a["name"])}</h2>')
        t += [f"== {a['name']} ==", ""]
        for p in papers:
            add_card(p, a, words)
        if extra:
            all_url = f"{cfg.base_url}/all/{link(cfg, 'all', a=a['id'], b=batch)}"
            n = len(papers) + extra
            h.append(f'<div style="font:13px {SANS};color:{MUTE};padding:10px 0;border-top:1px solid {LINE}">'
                     f'{extra} more matched this period. <a href="{all_url}" style="color:{ACCENT}">See all {n} papers</a>, '
                     f'or add “leave out” terms to narrow this alert.</div>')
            t += [f"+ {extra} more matched. See all {n} papers: {all_url}", "Or add 'leave out' terms to narrow this alert.", ""]
        more = suggest.get(a["id"]) or []
        if more:
            off = f"{cfg.base_url}/ml/{link(cfg, 'ml', a=a['id'])}"
            h.append(f'<div style="font:600 13px {SANS};color:{MUTE};margin:26px 0 2px;border-top:2px solid {LINE};padding-top:14px">You might also like</div>'
                     f'<div style="font:12.5px/1.5 {SANS};color:{MUTE};margin-bottom:4px">These didn’t match your search terms. They’re here because they’re similar to papers '
                     f'you rated “Good match”. <a href="{off}" style="color:{MUTE}">Stop these suggestions</a></div>')
            t += ["-- You might also like --", "Not matched by your search terms, but similar to papers you rated Good match.", f"Stop these: {off}", ""]
            for p in more:
                add_card(p, a, set())
    body = "".join(h)
    ad_html = ad_text = ""
    if _wants_ads(cfg, sub):
        hit = ads.pick(ads.load(cfg.ads_file), groups, sub["id"], db.now_dt().date())
        if hit:
            ad, alert_name = hit
            why = f"{cfg.base_url}/ads/{link(cfg, 'ads', s=sub['id'])}"
            ad_html = _ad_block(cfg, ad, alert_name, why)
            ad_text = (f"\n-- Sponsored --\n{ad['title']}\n{ad['body']} ({ad['sponsor']})\n{ad['url']}\n"
                       f"Shown because of your alert '{alert_name}'. Why am I seeing this, or hide ads: {why}\n")
    shares = share_links(cfg, groups)
    share_html = ("<div style=\"margin-top:8px\">Know a colleague who’d want this? " + " &nbsp;·&nbsp; ".join(
        f'<a href="{H.escape(u)}" style="color:{ACCENT}">{H.escape(n)}</a>' for n, u in shares) + "</div>") if shares else ""
    share_text = "".join(f"Share “{n}” with a colleague: {u}\n" for n, u in shares)
    feedback = f"mailto:{cfg.contact_email}?subject={quote('Feedback on ' + cfg.brand)}"
    who = f" {H.escape(cfg.brand)} is run by {H.escape(cfg.operator)}; reply or write to {H.escape(cfg.contact_email)}." if cfg.operator else ""
    sources_url = f"{cfg.base_url}/sources"
    who = f", run by {H.escape(cfg.operator)}" if cfg.operator else ""
    html = (f'<!doctype html><html><body style="margin:0;background:#EDF1F7;padding:24px 12px">'
            f'<div style="max-width:620px;margin:0 auto;background:#fff;border:1px solid {LINE};border-radius:14px;padding:26px 28px">'
            f'<div style="font:600 22px {SERIF};color:{INK}">{H.escape(cfg.brand)}</div>'
            f'<div style="font:italic 16px {SERIF};color:{INK};margin-top:14px">Here’s what’s new for your alerts.</div>'
            f'{body}{ad_html}'
            f'<div style="border-top:1px solid {LINE};margin-top:26px;padding-top:16px;font:12px/1.7 {SANS};color:{MUTE};text-align:center">'
            f'<a href="{manage}" style="color:{ACCENT}">Edit or pause</a> &nbsp;·&nbsp; '
            f'<a href="{saved_url}" style="color:{ACCENT}">Saved papers</a> &nbsp;·&nbsp; '
            f'<a href="{H.escape(feedback)}" style="color:{ACCENT}">Feedback</a> &nbsp;·&nbsp; '
            f'<a href="{unsub}" style="color:{MUTE}">Unsubscribe</a>'
            f'{share_html}'
            f'<div style="margin-top:12px;font-size:11px;color:#7A8497">Sent because you confirmed an alert at {H.escape(cfg.brand)}{who}. '
            f'Papers from OpenAlex, PubMed, Europe PMC and arXiv. '
            f'<a href="{sources_url}" style="color:#7A8497;text-decoration:underline">How we find papers and use your ratings</a></div>'
            f'</div></div></body></html>')
    text = "\n".join(t) + ad_text + f"\n{share_text}Edit or pause: {manage}\nSaved papers: {saved_url}\nFeedback: {cfg.contact_email}\nUnsubscribe: {unsub}\n" + (f"\n{cfg.brand} is run by {cfg.operator} ({cfg.contact_email}).\n" if cfg.operator else "") + f"Papers from OpenAlex, PubMed, Europe PMC and arXiv. How we find papers and use your ratings: {sources_url}\n"
    headers = {"List-Unsubscribe": f"<{unsub}>", "List-Unsubscribe-Post": "List-Unsubscribe=One-Click"}
    return subject, html, text, headers


def send_due(conn, cfg: Config, mailer, now=None, force=False) -> int:
    """Send one email per subscriber with all their due alerts. Matches are marked sent only after
    the mailer succeeds, so a crash re-sends rather than silently drops."""
    now = now or db.now_dt()
    sent = 0
    subs = conn.execute("SELECT * FROM subscribers WHERE confirmed_at IS NOT NULL AND unsubscribed_at IS NULL").fetchall()
    for sub in subs:
        groups = collect(conn, sub, now, cfg, force)
        if not groups:
            continue
        suggest = {}
        for a, papers, _ in groups:
            try:
                suggest[a["id"]] = rank.suggest_similar(conn, a, exclude_ids={p["id"] for p in papers})
            except Exception as e:                    # suggestions are a bonus: never let them stop an email going out
                print(f"[suggest] skipped for alert {a['id']}: {e}")
        subject, html, text, headers = render(cfg, sub, groups, batch=db.iso(now), suggest=suggest)
        try:
            mailer.send(sub["email"], subject, html, text, headers)
        except Exception as e:
            print(f"[mail] failed for subscriber {sub['id']}: {e}")
            continue
        ts = db.iso(now)
        for a, _, _ in groups:
            conn.execute("UPDATE matches SET sent_at=? WHERE alert_id=? AND sent_at IS NULL", (ts, a["id"]))
            conn.execute("UPDATE alerts SET last_sent_at=? WHERE id=?", (ts, a["id"]))
            for p in suggest.get(a["id"], []):        # stored as matches so the web version can show and rate them; 'like:' marks them
                conn.execute("INSERT OR IGNORE INTO matches(alert_id,paper_id,score,created_at,sent_at,via) VALUES(?,?,0,?,?,'like:')",
                             (a["id"], p["id"], ts, ts))
        conn.commit()
        sent += 1
    return sent

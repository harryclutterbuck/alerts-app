"""HTTP API for the signup page. Endpoints:

POST   /api/preview                 live matches for a draft alert
POST   /api/subscribe               create a pending alert and email a confirmation link
GET    /confirm/<token>             double opt-in: activates the alert
GET    /unsubscribe/<token>         confirmation page (prevents link scanners unsubscribing people)
POST   /unsubscribe/<token>         one-click unsubscribe (RFC 8058)
GET    /f/<token>                   "good match" / "poor match" from the email
GET    /all/<token>                 every paper in one alert's email (the "See all N papers" link)
GET    /s/<token>                   save a paper from an email
GET    /saved/<token>               the saved-papers list; POST removes one; ?format=ris or csv exports
GET    /api/manage                  list alerts           (Authorization: Bearer <manage token>)
PATCH  /api/manage/alerts/<id>      edit or pause an alert
DELETE /api/manage/alerts/<id>      delete an alert
"""
import csv
import html as H
import io
import json
import os
import re
import sqlite3
import threading
import time
from collections import defaultdict
from email.utils import parseaddr
from datetime import timedelta

from urllib.parse import quote

from flask import Flask, Response, g, jsonify, request, send_from_directory

from . import db, tokens
from .config import Config
from .digest import byline, confirm_email, link, tag_line, when_text
from .mailer import make_mailer
from . import topics as topic_data
from .rank import doc_tokens, latest_feedback, rerank, suggest_leave_out
from .matcher import AlertSpec
from .sources.openalex import search_authors

VALID_SOURCES = {"openalex", "pubmed", "arxiv", "biorxiv", "europepmc"}
FREQS = {"instant", "daily", "weekly"}
EMAIL_RE = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]{2,}$")
CONSENT = "double-opt-in:v1"


class BadInput(Exception):
    pass


def default_name(include, authors) -> str:
    """What an alert is called when its owner doesn't name it: its topics, or the authors followed."""
    return (", ".join(include or []) or "By " + ", ".join(a["name"] for a in authors or []))[:80]


def clean_alert(d: dict, partial=False) -> dict:
    """Validate and normalise an alert payload from the browser."""
    out = {}
    def terms(key):
        v = d.get(key, [])
        if not isinstance(v, list) or len(v) > 20:
            raise BadInput(f"{key} must be a list of at most 20 terms")
        v = [str(x).strip() for x in v if str(x).strip()]
        if any(len(x) > 100 for x in v):
            raise BadInput(f"{key} terms must be under 100 characters")
        return v
    if not partial or "authors" in d:
        v = d.get("authors", [])
        if not isinstance(v, list) or len(v) > 10:
            raise BadInput("You can follow at most 10 authors in one alert.")
        seen, ppl = set(), []
        for x in v:
            ident = str(x.get("id", "")).strip() if isinstance(x, dict) else ""
            name = " ".join(str(x.get("name", "")).split())[:100] if isinstance(x, dict) else ""
            if not re.fullmatch(r"A\d{3,12}", ident) or not name:
                raise BadInput("That author could not be recognised. Pick them from the list again.")
            if ident not in seen:
                seen.add(ident)
                ppl.append({"id": ident, "name": name, "hint": " ".join(str(x.get("hint", "")).split())[:120]})
        out["authors"] = ppl
    if not partial or "include" in d:
        out["include"] = terms("include")
        if out["include"] and not AlertSpec.build(0, out["include"]).include:
            raise BadInput("Add at least one topic to follow.")
    if not partial or "exclude" in d:
        out["exclude"] = terms("exclude")
    if not partial or "sources" in d:
        s = d.get("sources") or sorted(VALID_SOURCES)
        if not set(s) <= VALID_SOURCES:
            raise BadInput("Unknown source.")
        out["sources"] = sorted(set(s))
    if not partial or "oa_only" in d:
        out["oa_only"] = bool(d.get("oa_only", False))
    if not partial or "preprints" in d:
        out["preprints"] = bool(d.get("preprints", True))
    if not partial or "frequency" in d:
        f = str(d.get("frequency", "weekly")).lower()
        if f not in FREQS:
            raise BadInput("Frequency must be instant, daily or weekly.")
        out["frequency"] = f
    if not partial and not out.get("include") and not out.get("authors"):
        raise BadInput("Add a topic, or pick an author to follow.")
    if not partial and not d.get("name"):
        out["name"] = default_name(out.get("include"), out.get("authors"))
    elif d.get("name"):
        out["name"] = str(d["name"])[:80]
    return out


_ICONS = '<link rel="icon" href="/favicon.svg" type="image/svg+xml"><link rel="icon" href="/favicon.ico" sizes="48x48"><link rel="apple-touch-icon" href="/apple-touch-icon.png"><meta name="theme-color" content="#3A39E8">'

_PAGE_CSS = """
:root{--bg:#EDF1F7;--panel:#fff;--ink:#101828;--mute:#5B6577;--line:#D9DFEA;--accent:#3A39E8;--accent-ink:#fff;--ok:#0F7B53;
--sans:"Instrument Sans",system-ui,-apple-system,"Segoe UI",sans-serif;--serif:"Newsreader",Georgia,"Times New Roman",serif}
@media (prefers-color-scheme:dark){:root{--bg:#0C1220;--panel:#141C2E;--ink:#E9EDF6;--mute:#9AA5BA;--line:#27324A;--accent:#8B8BFF;--accent-ink:#0C1220;--ok:#4CC999}}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink);font:15px/1.55 var(--sans);-webkit-font-smoothing:antialiased}
.wrap{max-width:520px;margin:0 auto;padding:28px 20px 56px}
.logo{font:600 22px var(--serif);letter-spacing:-.01em;display:flex;align-items:center;gap:9px;color:var(--ink);text-decoration:none;margin-bottom:28px}
.logo i{width:22px;height:22px;border:2px solid var(--accent);border-right-width:7px;border-radius:3px;display:block}
.card{background:var(--panel);border:1px solid var(--line);border-radius:14px;padding:34px 28px;text-align:center}
.tick{width:46px;height:46px;border-radius:50%;background:var(--ok);color:var(--panel);display:grid;place-items:center;margin:0 auto 14px;font-size:22px}
h1{font:400 clamp(26px,6vw,32px)/1.15 var(--serif);letter-spacing:-.01em;margin:0 0 10px}
p{color:var(--mute);margin:0 auto 16px;max-width:30em}
.chip{display:inline-block;background:var(--line);color:var(--ink);border-radius:8px;padding:6px 12px;font:600 15px var(--serif);margin:2px 0 14px}
.btn{display:inline-block;background:var(--accent);color:var(--accent-ink);font:600 15px var(--sans);padding:12px 22px;border-radius:10px;text-decoration:none;border:0;cursor:pointer}
.btn:hover{filter:brightness(1.08)}
.btn:focus-visible,a:focus-visible{outline:2px solid var(--accent);outline-offset:3px}
.btn.quiet{background:transparent;color:var(--ink);border:1.5px solid var(--line)}
a{color:var(--accent)}
.more{margin:18px 0 0;font-size:14px}
.fine{font-size:12.5px;color:var(--mute);margin:22px auto 0;max-width:30em;text-align:center}
@media(max-width:480px){.card{padding:28px 20px}}
"""


def render_simple_page(brand, title, body, tick=False, header=None):
    """A small page in the same look as the home page, for confirmation, unsubscribe and expired-link screens."""
    b, h = H.escape(brand), H.escape(header or brand)
    return Response(
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">'
        f'{_ICONS}<title>{H.escape(title)} · {b}</title>'
        '<link rel="preconnect" href="https://fonts.googleapis.com">'
        '<link href="https://fonts.googleapis.com/css2?family=Instrument+Sans:wght@400;500;600;700&family=Newsreader:ital,wght@0,400;0,600;1,400&display=swap" rel="stylesheet">'
        f'<style>{_PAGE_CSS}</style></head><body><div class="wrap">'
        f'<a class="logo" href="/"><i></i>{h}</a>'
        f'<main class="card">{"<div class=tick aria-hidden=true>✓</div>" if tick else ""}<h1>{H.escape(title)}</h1>{body}</main>'
        '</div></body></html>', mimetype="text/html")


_LIST_CSS = """
.wrap.wide{max-width:720px}
.hd{font:400 clamp(24px,5vw,31px)/1.15 var(--serif);letter-spacing:-.01em;margin:0 0 6px}
.lead{color:var(--mute);margin:0 0 20px}
.paper{background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:16px 18px;margin:0 0 12px}
.paper h2{font:600 18px/1.3 var(--serif);margin:0}
.paper h2 a{color:var(--accent);text-decoration:none}
.paper h2 a:hover{text-decoration:underline}
.meta{font-size:12.5px;color:var(--mute);margin:3px 0 8px}
.paper details summary{cursor:pointer;color:var(--accent);font-size:13.5px}
.paper details p{margin:8px 0 0;max-width:none;font-size:14px;color:var(--ink)}
.acts{display:flex;flex-wrap:wrap;gap:4px 16px;margin-top:10px;font-size:13px}
.acts a,.acts button{color:var(--accent);background:none;border:0;padding:0;font:inherit;cursor:pointer;text-decoration:none}
.acts .quiet,.acts a.quiet{color:var(--mute)}
.acts form{display:inline;margin:0}
.tools{display:flex;flex-wrap:wrap;gap:4px 16px;font-size:13.5px;margin:0 0 16px}
.empty{background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:28px 22px;text-align:center;color:var(--mute)}
"""


_RATE_CSS = """
.acts .rate{border:1.5px solid var(--line);border-radius:8px;padding:5px 12px;color:var(--ink);font-weight:600;font-size:13px;transition:background .12s,border-color .12s}
.acts .rate:hover{border-color:var(--accent)}
.acts .rate[aria-pressed=true]{background:var(--ok);border-color:var(--ok);color:var(--panel)}
.acts .rate[aria-pressed=true]::before{content:"\\2713\\00a0"}
.acts .rate[disabled]{opacity:.6;cursor:wait}
.paper.flash{border-color:var(--accent);box-shadow:0 0 0 3px color-mix(in srgb,var(--accent) 22%,transparent)}
.suggest{background:var(--panel);border:1px solid var(--accent);border-radius:12px;padding:14px 18px;margin:0 0 16px;font-size:14px}
.suggest p{margin:0 0 8px;max-width:none;color:var(--ink)}
.suggest .fine{margin:8px 0 0;text-align:left;max-width:none}
.suggest button{margin:0 8px 6px 0;border:1.5px solid var(--accent);background:transparent;color:var(--accent);border-radius:8px;padding:6px 12px;font:600 13px var(--sans);cursor:pointer}
.suggest button[aria-pressed=true]{background:var(--ok);border-color:var(--ok);color:var(--panel)}
.note{color:var(--mute);font-size:13px;margin:-8px 0 16px}
"""


_RATE_JS = r"""
(function(){
const D=JSON.parse(document.getElementById('rdata').textContent),box=document.getElementById('suggest');
const post=(u,b)=>fetch(u,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(Object.assign({t:D.t},b))}).then(r=>r.json().then(j=>({ok:r.ok,j})));
function suggest(words){
  box.innerHTML='';
  if(!words||!words.length){box.hidden=true;return}
  const p=document.createElement('p');
  p.textContent='Several papers you rated “Poor match” mention '+words.map(w=>'“'+w+'”').join(', ')+'. Skip papers containing these in future?';
  box.appendChild(p);
  words.forEach(w=>{const b=document.createElement('button');b.type='button';b.textContent='Leave out “'+w+'”';
    b.onclick=()=>{b.disabled=true;post('/api/rate/leave-out',{term:w}).then(x=>{if(x.ok){b.setAttribute('aria-pressed','true');b.textContent='✓ Leaving out “'+w+'”'}else{b.disabled=false;b.textContent=x.j.error||'Something went wrong'}}).catch(()=>{b.disabled=false})};
    box.appendChild(b)});
  const f=document.createElement('div');f.className='fine';f.textContent='This only changes this alert, and you can undo it any time from “Edit your alerts”. Papers you have already been sent stay as they are.';
  box.appendChild(f);box.hidden=false;
}
suggest(D.suggest);
document.addEventListener('click',e=>{
  const b=e.target.closest('button.rate');if(!b||b.disabled)return;
  const card=b.closest('.paper'),v=b.dataset.v,on=b.getAttribute('aria-pressed')==='true';
  const act=v==='save'?(on?'unsave':'save'):(on?'none':v);
  b.disabled=true;
  post('/api/rate',{p:+b.dataset.p,v:act}).then(x=>{
    b.disabled=false;
    if(!x.ok){b.textContent=x.j.error||'Something went wrong';return}
    if(v==='save'){b.setAttribute('aria-pressed',on?'false':'true');b.textContent=on?'Save':'Saved'}
    else{card.querySelectorAll('button.rate[data-v=up],button.rate[data-v=down]').forEach(o=>o.setAttribute('aria-pressed',(o.dataset.v===act)?'true':'false'));suggest(act==='down'?x.j.suggest:[])}
  }).catch(()=>{b.disabled=false;b.textContent='Couldn’t save. Try again'});
});
const r=new URLSearchParams(location.search).get('r');
if(r){const c=document.getElementById('p'+r);if(c){c.classList.add('flash');c.scrollIntoView({block:'center'})}}
})();
"""



def render_list_page(brand, title, lead, items, header=None, tools="", css="", script="", index_url="", desc=""):
    """A wider page for lists of papers (the 'see all' page and the saved-papers list)."""
    b, h = H.escape(brand), H.escape(header or brand)
    return Response(
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">'
        + (f'<meta name="description" content="{H.escape(desc)}"><link rel="canonical" href="{H.escape(index_url)}">'
           f'<meta property="og:title" content="{H.escape(title)} · {b}"><meta property="og:description" content="{H.escape(desc)}">'
           f'<meta property="og:type" content="website"><meta property="og:url" content="{H.escape(index_url)}">' if index_url
           else '<meta name="robots" content="noindex">') +
        f'{_ICONS}<title>{H.escape(title)} · {b}</title>'
        '<link rel="preconnect" href="https://fonts.googleapis.com">'
        '<link href="https://fonts.googleapis.com/css2?family=Instrument+Sans:wght@400;500;600;700&family=Newsreader:ital,wght@0,400;0,600;1,400&display=swap" rel="stylesheet">'
        f'<style>{_PAGE_CSS}{_LIST_CSS}{css}</style></head><body><div class="wrap wide">'
        f'<a class="logo" href="/"><i></i>{h}</a><h1 class="hd">{H.escape(title)}</h1><p class="lead">{lead}</p>'
        f'{"<div class=tools>" + tools + "</div>" if tools else ""}{items}'
        f'</div>{script}</body></html>', mimetype="text/html")


def paper_card(p, actions):
    """One paper as a card: title link, byline, collapsed abstract, then a row of actions (already-built HTML)."""
    abstract = (f'<details><summary>Abstract</summary><p>{H.escape(p["abstract"])}</p></details>' if p["abstract"] else "")
    return (f'<article class="paper"><h2><a href="{H.escape(p["url"] or "#")}" rel="noopener">{H.escape(p["title"])}</a></h2>'
            f'<div class="meta">{H.escape(byline(p))}<br>{H.escape(tag_line(p))}</div>{abstract}<div class="acts">{actions}</div></article>')


def _csv_cell(v):
    v = " ".join(str(v or "").split())
    return "'" + v if v[:1] in ("=", "+", "-", "@") else v          # stops spreadsheets running a title as a formula


def export_ris(rows) -> str:
    out = []
    for p in rows:
        out += ["TY  - " + ("UNPB" if p["is_preprint"] else "JOUR"), "TI  - " + " ".join(p["title"].split())]
        out += ["AU  - " + " ".join(a.split()) for a in json.loads(p["authors"])]
        if p["venue"]:
            out.append("JO  - " + " ".join(p["venue"].split()))
        out += ["PY  - " + p["published"][:4], "DA  - " + p["published"].replace("-", "/")]
        if p["doi"]:
            out.append("DO  - " + p["doi"])
        if p["url"]:
            out.append("UR  - " + p["url"])
        if p["abstract"]:
            out.append("AB  - " + " ".join(p["abstract"].split()))
        out += ["ER  - ", ""]
    return "\r\n".join(out)


def export_csv(rows) -> str:
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["Title", "Authors", "Journal / server", "Published", "DOI", "Link", "Peer reviewed"])
    for p in rows:
        w.writerow([_csv_cell(p["title"]), _csv_cell("; ".join(json.loads(p["authors"]))), _csv_cell(p["venue"]), p["published"],
                    _csv_cell(p["doi"]), _csv_cell(p["url"]), "No (preprint)" if p["is_preprint"] else "Yes"])
    return buf.getvalue()


_ADS_PRIVACY = (
    "<h2>Sponsored messages</h2>"
    "<p>Some emails carry one clearly labelled sponsored message after the papers. It is chosen because it relates to the topic of one "
    "of your alerts. Sponsors do not receive your email address, your name or what you read, and sponsors cannot buy a place among the "
    "papers or change which papers you get. We do not track whether you click. If you click, you visit the sponsor's own website, "
    "which has its own privacy policy. The link in every sponsored message lets you hide them, and you can turn them back on from the same page.</p>")

_ADS_EXPLAINER = (
    "<p>{brand} is free to read. Some emails carry one clearly labelled sponsored message after the papers, to help cover the running costs.</p>"
    "<p><b>How it's chosen.</b> Only by topic: a sponsor asks to appear alongside certain subjects, and we show it when one of your alerts is about that subject. "
    "Sponsors never receive your email address, your name or what you read, they can't buy a place among the papers, and they can't change which papers you get.</p>"
    "<p><b>If you click,</b> you go to the sponsor's own website, which has its own privacy policy. We don't track whether you click.</p>")


def create_app(cfg: Config | None = None, mailer=None) -> Flask:
    cfg = cfg or Config.from_env()
    if cfg.mailer != "console" and cfg.problems():
        raise RuntimeError("Not ready to send real email:\n- " + "\n- ".join(cfg.problems()))
    app = Flask(__name__)

    def page(title, body, tick=False):
        return render_simple_page(cfg.brand, title, body, tick, cfg.logo_text())

    if cfg.trust_proxy:
        # Behind the host's HTTPS proxy every request arrives from the proxy; believe its one forwarded address
        # so that rate limits apply per visitor and not to everyone at once.
        from werkzeug.middleware.proxy_fix import ProxyFix
        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)
    app.config["MAX_CONTENT_LENGTH"] = 64 * 1024
    mailer = mailer or make_mailer(cfg)
    app.margin_mailer = mailer
    hits: dict[str, list[float]] = defaultdict(list)   # tiny in-memory rate limiter; use Redis behind many workers

    def conn():
        if "db" not in g:
            g.db = db.connect(cfg.db_path)
        return g.db

    @app.teardown_appcontext
    def close(_):
        c = g.pop("db", None)
        if c:
            c.close()

    @app.after_request
    def headers(r):
        if cfg.allowed_origin:      # only needed if the page is hosted somewhere other than this app
            r.headers["Access-Control-Allow-Origin"] = cfg.allowed_origin
            r.headers["Access-Control-Allow-Headers"] = "Content-Type, Authorization"
            r.headers["Access-Control-Allow-Methods"] = "GET, POST, PATCH, DELETE, OPTIONS"
        r.headers["X-Content-Type-Options"] = "nosniff"
        r.headers["X-Frame-Options"] = "DENY"
        r.headers["Referrer-Policy"] = "no-referrer"          # signed links must never leak in a Referer header
        if request.path.startswith(("/manage", "/confirm", "/unsubscribe", "/f/", "/api/manage")):
            r.headers["Cache-Control"] = "no-store"
        if cfg.base_url.startswith("https://"):
            r.headers["Strict-Transport-Security"] = "max-age=31536000"
        return r

    @app.errorhandler(sqlite3.OperationalError)
    def storage_problem(e):                          # e.g. a full disk: say so plainly instead of a bare "Internal Server Error"
        app.logger.error("Database problem: %s", e)
        if request.path.startswith("/api/"):
            return jsonify(error="We can’t save right now. Please try again in a little while."), 503
        return page("We can’t save that right now", "<p>Something on our side is stopping changes from being saved. "
                    "Nothing you did is wrong. Please try again in a little while.</p>"), 503

    @app.errorhandler(BadInput)
    def bad(e):
        return jsonify(error=str(e)), 400

    def limited(key, n, per):
        now = time.time()
        hits[key] = [t for t in hits[key] if now - t < per]
        if len(hits[key]) >= n:
            return True
        hits[key].append(now)
        return False

    web_dir = os.path.join(os.path.dirname(__file__), "web")
    outbox = os.path.abspath(cfg.outbox_dir)

    def render_page(name, extra=None):
        """Serve a page from web/, filling in the product name so a rename is one setting (MARGIN_BRAND)."""
        text = open(os.path.join(web_dir, name), encoding="utf-8").read()
        js_safe = json.dumps(cfg.brand)[1:-1].replace("'", "\\'").replace("<", "\\u003c")
        values = {"{{BRAND}}": H.escape(cfg.brand), "{{HEADER}}": H.escape(cfg.logo_text()), "{{BRAND_JS}}": js_safe,
                  "{{FROM_ADDR}}": H.escape(parseaddr(cfg.from_addr)[1]), "{{CONTACT}}": H.escape(cfg.contact_email),
                  **(extra or {})}
        for k, v in values.items():
            text = text.replace(k, v)
        return Response(text, mimetype="text/html")

    @app.get("/")
    def home():
        return render_page("index.html")

    # ---- starter topics: ready-made alerts, one click to create, easy to share ----
    topic_list = topic_data.load()
    topic_cache: dict = {}                              # slug -> (when, preview), so search engines and visitors don't re-run searches

    def topic_url(t, freq=None):
        return "/?" + topic_data.share_query(t["include"], t["exclude"], freq)

    def topic_preview(t):
        hit = topic_cache.get(t["slug"])
        if hit and time.time() - hit[0] < 3600:
            return hit[1]
        spec = AlertSpec.build(0, t["include"], t["exclude"])
        res = db.preview(conn(), spec, days=30, limit=5)
        topic_cache[t["slug"]] = (time.time(), res)
        return res

    _TOPIC_CSS = """
.grp{font:600 12px var(--sans);letter-spacing:.07em;text-transform:uppercase;color:var(--mute);margin:26px 0 10px}
.tcard{display:grid;grid-template-columns:1fr auto;gap:14px;align-items:center}
@media(max-width:520px){.tcard{grid-template-columns:1fr}.tcard .btn{justify-self:start}}
.tcard h2 a{color:var(--ink)}
.tcard p{margin:4px 0 0;max-width:none;font-size:14px}
.tcard .btn{padding:9px 16px;font-size:14px;white-space:nowrap}
.cta{margin:6px 0 22px}
.tp{margin:0 0 10px;padding:0 0 10px;border-bottom:1px solid var(--line)}
.tp:last-child{border:0;margin:0;padding:0}
.tp a{font:600 16px/1.3 var(--serif);color:var(--accent);text-decoration:none}
.tp div{font-size:12.5px;color:var(--mute);margin-top:2px}
"""

    @app.get("/topics")
    def topics_index():
        if not topic_list:
            return page("No topics yet", "<p>Check back soon.</p>"), 404
        out, group = [], None
        for t in topic_list:
            if t["group"] != group:
                group = t["group"]
                out.append(f'<div class="grp">{H.escape(group)}</div>')
            out.append(f'<article class="paper tcard"><div><h2><a href="/topics/{t["slug"]}">{H.escape(t["title"])}</a></h2>'
                       f'<p>{H.escape(t["blurb"])}</p></div><a class="btn" href="{H.escape(topic_url(t))}">Get alerts</a></article>')
        return list_page("Starter topics", "A few ready-made examples to get you started. Margin works for any field, so you can tweak one before you subscribe, or "
                         "<a href=\"/\">build your own</a>. Every alert is free and has a one-click unsubscribe.",
                         "".join(out), css=_TOPIC_CSS, index_url=f"{cfg.base_url}/topics",
                         desc=f"Ready-made research alerts from {cfg.brand}: new papers by email on topics from tendinopathy and strength training "
                              "to gene editing and machine learning. Or build your own for any field.")

    @app.get("/topics/<slug>")
    def topic_page(slug):
        t = next((x for x in topic_list if x["slug"] == slug), None)
        if not t:
            return page("Topic not found", "<p>That starter topic doesn’t exist. <a href='/topics'>See all topics</a>.</p>"), 404
        res = topic_preview(t)
        papers = "".join(
            f'<div class="tp"><a href="{H.escape(p["url"] or "#")}" rel="noopener">{H.escape(p["title"])}</a>'
            f'<div>{H.escape(" · ".join(x for x in [p["venue"], p["published"]] if x))}</div></div>' for p in res["papers"])
        n = res["count"]
        recent = (f'<div class="paper"><b>New in the last 30 days: {n:,}{"+" if res["capped"] else ""} {"paper" if n == 1 else "papers"}</b>'
                  f'<div style="margin-top:12px">{papers}</div></div>') if n else ""
        more = "".join(f'<a href="/topics/{x["slug"]}">{H.escape(x["title"])}</a>' for x in topic_list
                       if x["group"] == t["group"] and x["slug"] != slug)
        terms = ", ".join(t["include"])
        cta = f'<div class="cta"><a class="btn" href="{H.escape(topic_url(t))}">Get alerts on this topic</a></div>'
        return list_page(t["title"], H.escape(t["blurb"]) + f" We search for: <i>{H.escape(terms)}</i>. You can change this before you subscribe.",
                         cta + recent, tools=("<a href='/topics'>All topics</a>" + more), css=_TOPIC_CSS,
                         index_url=f"{cfg.base_url}/topics/{slug}",
                         desc=f"{t['blurb']} Free email alerts for new research on {t['title'].lower()}, from {cfg.brand}.")

    @app.get("/sitemap.xml")
    def sitemap():
        urls = [f"{cfg.base_url}/", f"{cfg.base_url}/topics", f"{cfg.base_url}/sources"] + [f"{cfg.base_url}/topics/{t['slug']}" for t in topic_list]
        body = "".join(f"<url><loc>{H.escape(u)}</loc></url>" for u in urls)
        return Response('<?xml version="1.0" encoding="UTF-8"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">' + body + "</urlset>",
                        mimetype="application/xml")

    @app.get("/robots.txt")
    def robots():
        private = "".join(f"Disallow: /{p}\n" for p in ("f/", "s/", "all/", "saved/", "ml/", "ads/", "manage", "confirm", "unsubscribe", "api/", "outbox"))
        return Response(f"User-agent: *\nAllow: /\n{private}Sitemap: {cfg.base_url}/sitemap.xml\n", mimetype="text/plain")

    @app.get("/favicon.svg")
    @app.get("/favicon.ico")
    @app.get("/apple-touch-icon.png")
    def icons():
        resp = send_from_directory(web_dir, request.path.lstrip("/"))
        resp.headers["Cache-Control"] = "public, max-age=86400"
        return resp

    @app.get("/manage")
    def manage_page():
        return render_page("manage.html")

    @app.get("/sources")
    def sources():
        return render_page("sources.html")

    @app.get("/privacy")
    def privacy():
        return render_page("privacy.html", {"{{PROVIDERS}}": H.escape(cfg.providers) if cfg.providers else
                                            "<b>[Name your hosting and email providers here, and where they process data.]</b>",
                                            "{{OPERATOR}}": H.escape(cfg.operator or "[your name or organisation]"),
                     "{{ADS}}": _ADS_PRIVACY if cfg.ads_enabled else "",
                     "{{RETENTION}}": str(cfg.paper_retention_days),
                     "{{UNFILLED}}": "" if (cfg.operator and cfg.providers) else
                         "<p style='background:#FFF6DD;border:1px solid #E8C766;padding:12px;border-radius:8px'><b>Not ready to publish:</b> "
                         "set MARGIN_OPERATOR, MARGIN_CONTACT_EMAIL and MARGIN_PROVIDERS, and review every section against what you actually do.</p>"})

    if cfg.mailer == "console":
        # Development only: lets you read the emails the app would have sent.
        @app.get("/dev/outbox")
        def dev_outbox():
            files = sorted((f for f in os.listdir(outbox) if f.endswith(".html")),
                           key=lambda f: os.path.getmtime(os.path.join(outbox, f)), reverse=True) if os.path.isdir(outbox) else []
            items = "".join(f"<li><a href='/dev/outbox/{quote(f)}'>{H.escape(f)}</a></li>" for f in files[:30])
            return page("Dev outbox", f"<p>Newest first. Open the latest to find your confirmation link.</p><ul>{items or '<li>No emails yet.</li>'}</ul>")

        @app.get("/dev/outbox/<path:name>")
        def dev_email(name):
            return send_from_directory(outbox, name)

    @app.route("/api/<path:_>", methods=["OPTIONS"])
    def options(_):
        return ("", 204)

    @app.get("/api/health")
    def health():
        n = conn().execute("SELECT COUNT(*) c FROM papers").fetchone()["c"]
        return jsonify(ok=True, papers=n)

    @app.get("/api/stats")
    def stats():
        """What the 'papers indexed' line on the home page describes: how many recent papers we hold, since when, and how fresh."""
        c = conn()
        cutoff = (db.now_dt() - timedelta(days=cfg.paper_retention_days)).date().isoformat()
        n = c.execute("SELECT COUNT(*) c FROM papers").fetchone()["c"]
        since = c.execute("SELECT MIN(published) m FROM papers WHERE published>=?", (cutoff,)).fetchone()["m"]
        updated = c.execute("SELECT MAX(value) m FROM state WHERE substr(key,1,12)='last_ingest_'").fetchone()["m"]
        return jsonify(papers=n, since=since, updated=updated, every_hours=cfg.ingest_every_hours, keep_days=cfg.paper_retention_days)

    author_slots = threading.BoundedSemaphore(3)       # at most 3 author lookups in flight, so a slow OpenAlex can never tie up the whole site
    author_cache: dict = {}                            # typed text -> (when, people), so repeat searches don't spend OpenAlex credits

    @app.get("/api/authors")
    def author_lookup():
        q = " ".join(request.args.get("q", "").split())[:60]
        if len(q) < 3:
            return jsonify(results=[])
        if limited("au:" + (request.remote_addr or ""), 60, 60):
            return jsonify(error="Too many requests"), 429
        key = q.lower()
        hit = author_cache.get(key)
        if hit and time.time() - hit[0] < 3600:
            return jsonify(results=hit[1])
        if not author_slots.acquire(blocking=False):
            return jsonify(results=[], unavailable=True)
        try:
            found = search_authors(q, cfg.contact_email, cfg.openalex_api_key)
        except Exception as exc:                       # the page still works for topics if author search is down
            app.logger.warning("Author search failed (%s: %s)", type(exc).__name__, exc)
            return jsonify(results=[], unavailable=True)
        finally:
            author_slots.release()
        if len(author_cache) > 500:
            author_cache.clear()
        author_cache[key] = (time.time(), found)
        return jsonify(results=found)

    @app.post("/api/preview")
    def preview():
        if limited("pv:" + (request.remote_addr or ""), 120, 60):
            return jsonify(error="Too many requests"), 429
        a = clean_alert(request.get_json(force=True, silent=True) or {})
        spec = AlertSpec.build(0, a["include"], a["exclude"], a["sources"], a["oa_only"], a["preprints"], authors=a["authors"])
        return jsonify(db.preview(conn(), spec))

    @app.post("/api/subscribe")
    def subscribe():
        if limited("sub:" + (request.remote_addr or ""), 5, 3600):
            return jsonify(error="Too many sign-ups from this address. Try again later."), 429
        d = request.get_json(force=True, silent=True) or {}
        email = str(d.get("email", "")).strip().lower()
        if not EMAIL_RE.match(email) or len(email) > 254:
            raise BadInput("Enter a valid email address.")
        a = clean_alert(d.get("alert") or d)
        c = conn()
        c.execute("INSERT OR IGNORE INTO subscribers(email,created_at) VALUES(?,?)", (email, db.now_iso()))
        sub = c.execute("SELECT * FROM subscribers WHERE email=?", (email,)).fetchone()
        if c.execute("SELECT COUNT(*) c FROM alerts WHERE subscriber_id=?", (sub["id"],)).fetchone()["c"] >= cfg.max_alerts_per_subscriber:
            raise BadInput("This address already has the maximum number of alerts.")
        cur = c.execute(
            """INSERT INTO alerts(subscriber_id,name,include,exclude,authors,sources,oa_only,preprints,frequency,status,created_at)
               VALUES(?,?,?,?,?,?,?,?,?, 'pending', ?)""",
            (sub["id"], a["name"], json.dumps(a["include"]), json.dumps(a["exclude"]), json.dumps(a["authors"]), json.dumps(a["sources"]),
             int(a["oa_only"]), int(a["preprints"]), a["frequency"], db.now_iso()))
        c.commit()
        url = f"{cfg.base_url}/confirm/{link(cfg, 'confirm', s=sub['id'], a=cur.lastrowid)}"
        subject, body, text = confirm_email(cfg, a['name'], a['frequency'], url)
        try:
            mailer.send(email, subject, body, text)
        except Exception as exc:                      # most often a wrong email-provider setting: say so in the log, kindly to the visitor
            app.logger.error("Could not send the confirmation email (%s: %s). Check the SMTP_* and MARGIN_FROM settings.", type(exc).__name__, exc)
            c.execute("DELETE FROM alerts WHERE id=?", (cur.lastrowid,))
            c.commit()
            return jsonify(error="We couldn’t send your confirmation email just now. Please try again in a few minutes."), 503
        # Same response whether or not the address already existed, so nobody can probe who is subscribed.
        return jsonify(status="check_your_inbox"), 202

    @app.get("/confirm/<token>")
    def confirm(token):
        p = tokens.verify(token, cfg.secret, "confirm")
        if not p:
            return page("This link has expired", "<p>Confirmation links work for 7 days. You can set up the alert again in a minute.</p>"
                        f"<a class='btn' href='/'>Create an alert</a>"), 400
        c = conn()
        c.execute("""UPDATE subscribers SET confirmed_at=COALESCE(confirmed_at,?), consent_text=COALESCE(consent_text,?),
                     unsubscribed_at=NULL WHERE id=?""", (db.now_iso(), CONSENT, p["s"]))
        c.execute("UPDATE alerts SET status='active', activated_at=COALESCE(activated_at,?) WHERE id=? AND subscriber_id=?",
                  (db.now_iso(), p["a"], p["s"]))
        c.commit()
        manage = f"{cfg.frontend_url}/manage?t={link(cfg, 'manage', s=p['s'])}"
        al = c.execute("SELECT name, frequency FROM alerts WHERE id=? AND subscriber_id=?", (p["a"], p["s"])).fetchone()
        what = (f"<div class='chip'>{H.escape(al['name'])}</div><p>You’ll get {H.escape(when_text(cfg, al['frequency']))}.</p>"
                if al else "<p>Your alert is active.</p>")
        return page("You’re subscribed", what +
                    "<p>We only send papers that appear from now on, so you’ll hear from us when something new matches. "
                    "You can change or pause this alert any time.</p>"
                    f"<a class='btn' href='{H.escape(manage)}'>Manage your alerts</a>"
                    "<p class='more'><a href='/'>Create another alert</a></p>", tick=True)

    @app.route("/unsubscribe/<token>", methods=["GET", "POST"])
    def unsubscribe(token):
        p = tokens.verify(token, cfg.secret, "unsub")
        if not p:
            return page("This link has expired", "<p>Use the link in a more recent email, or create a fresh alert.</p>"
                        "<a class='btn' href='/'>Back to the home page</a>"), 400
        if request.method == "POST":
            conn().execute("UPDATE subscribers SET unsubscribed_at=? WHERE id=?", (db.now_iso(), p["s"]))
            conn().commit()
            return page("You’ve been unsubscribed", "<p>No more emails will be sent to this address. Sorry to see you go.</p>"
                        "<p class='more'>Changed your mind? <a href='/'>Create a new alert</a></p>", tick=True)
        return page("Unsubscribe?", "<p>This stops every alert on this email address. You can always sign up again later.</p>"
                                    "<form method=post><button class='btn'>Yes, unsubscribe me from all alerts</button></form>"
                                    "<p class='more'><a href='/'>No, keep my alerts</a></p>")

    @app.route("/ads/<token>", methods=["GET", "POST"])
    def ads_choice(token):
        p = tokens.verify(token, cfg.secret, "ads")
        row = conn().execute("SELECT ads_off FROM subscribers WHERE id=?", (p["s"],)).fetchone() if p else None
        if not row:
            return page("This link has expired", "<p>Use the link in a more recent email.</p>"
                        "<a class='btn' href='/'>Back to the home page</a>"), 400
        off = bool(row["ads_off"])
        if request.method == "POST":
            off = request.form.get("off") == "1"
            conn().execute("UPDATE subscribers SET ads_off=? WHERE id=?", (int(off), p["s"]))
            conn().commit()
        explain = _ADS_EXPLAINER.format(brand=H.escape(cfg.brand))
        if off:
            return page("Sponsored messages are hidden", explain + "<form method=post><input type=hidden name=off value=0>"
                        "<button class='btn'>Show them again</button></form>", tick=request.method == "POST")
        return page("Why am I seeing this?", explain + "<form method=post><input type=hidden name=off value=1>"
                    "<button class='btn'>Hide sponsored messages</button></form>")

    def list_page(title, lead, items, tools="", css="", script="", index_url="", desc=""):
        return render_list_page(cfg.brand, title, lead, items, cfg.logo_text(), tools, css, script, index_url, desc)

    def batch_alert(token):
        """(token payload, alert row) for a valid 'all' link, else (None, None)."""
        p = tokens.verify(token or "", cfg.secret, "all")
        alert = conn().execute("SELECT * FROM alerts WHERE id=?", (p["a"],)).fetchone() if p else None
        return (p, alert) if alert else (None, None)

    @app.get("/all/<token>")
    def see_all(token):
        p, alert = batch_alert(token)
        c = conn()
        if not alert:
            return page("This link has expired", "<p>Use the link in a more recent email.</p>"
                        "<a class='btn' href='/'>Back to the home page</a>"), 400
        rows = c.execute("""SELECT p.*, m.score, m.via FROM matches m JOIN papers p ON p.id=m.paper_id
                            WHERE m.alert_id=? AND m.sent_at=? ORDER BY m.score DESC, p.published DESC LIMIT 300""",
                         (alert["id"], p["b"])).fetchall()
        title = f"Papers for “{alert['name']}”"
        if not rows:
            return list_page(title, "These papers are no longer stored. Papers are kept for a limited time unless you save them.", "")
        rows = rerank(c, alert, rows)                                     # same order as the email
        votes = {v["paper_id"]: v["value"] for v in latest_feedback(c, alert["id"])}
        saved_ids = {r[0] for r in c.execute("SELECT paper_id FROM saved WHERE subscriber_id=?", (alert["subscriber_id"],))}
        cards = []
        for r in rows:
            v = votes.get(r["id"], "")
            btn = lambda val, label, quiet="": (f'<button type="button" class="rate{quiet}" data-v="{val}" data-p="{r["id"]}" '
                                                f'aria-pressed="{"true" if v == val else "false"}">{label}</button>')
            sv = r["id"] in saved_ids
            cards.append(paper_card(r, btn("up", "Good match") + btn("down", "Poor match") +
                                    f'<button type="button" class="rate" data-v="save" data-p="{r["id"]}" aria-pressed="{"true" if sv else "false"}">'
                                    f'{"Saved" if sv else "Save"}</button>').replace('<article class="paper"', f'<article class="paper" id="p{r["id"]}"', 1))
        saved = f"/saved/{link(cfg, 'saved', s=alert['subscriber_id'])}"
        n = len(rows)
        lead = (f"{n} {'paper' if n == 1 else 'papers'} from one email, best matches first. "
                "Tap Good match, Poor match or Save and it’s recorded straight away, so you can go down the list.")
        suggest = suggest_leave_out(c, alert)
        box = '<div class="suggest" id="suggest" hidden></div>'
        data = json.dumps({"t": token, "suggest": suggest}).replace("<", "\\u003c")
        script = f'<script id="rdata" type="application/json">{data}</script><script>{_RATE_JS}</script>'
        return list_page(title, lead, box + "".join(cards), f'<a href="{saved}">Your saved papers</a>', _RATE_CSS, script)

    def _in_batch(c, p, pid):
        return c.execute("SELECT 1 FROM matches WHERE alert_id=? AND paper_id=? AND sent_at=?", (p["a"], pid, p["b"])).fetchone()

    @app.post("/api/rate")
    def rate_paper():
        if limited("rt:" + (request.remote_addr or ""), 300, 60):
            return jsonify(error="Too many requests"), 429
        d = request.get_json(force=True, silent=True) or {}
        p, alert = batch_alert(d.get("t"))
        c = conn()
        try:
            pid = int(d.get("p"))
        except (TypeError, ValueError):
            pid = 0
        act = d.get("v")
        if not alert or act not in ("up", "down", "none", "save", "unsave") or not _in_batch(c, p, pid):
            return jsonify(error="This link has expired. Use the link in a more recent email."), 400
        if act in ("save", "unsave"):
            if act == "save":
                c.execute("INSERT OR IGNORE INTO saved(subscriber_id, paper_id, created_at) VALUES(?,?,?)",
                          (alert["subscriber_id"], pid, db.now_iso()))
            else:
                c.execute("DELETE FROM saved WHERE subscriber_id=? AND paper_id=?", (alert["subscriber_id"], pid))
            c.commit()
            return jsonify(ok=True, v=act)
        c.execute("DELETE FROM feedback WHERE alert_id=? AND paper_id=?", (alert["id"], pid))       # one vote per paper: the latest wins
        if act != "none":
            c.execute("INSERT INTO feedback(alert_id,paper_id,value,created_at) VALUES(?,?,?,?)", (alert["id"], pid, act, db.now_iso()))
        c.commit()
        return jsonify(ok=True, v=act, suggest=suggest_leave_out(c, alert))

    @app.post("/api/rate/leave-out")
    def rate_leave_out():
        if limited("lo:" + (request.remote_addr or ""), 60, 60):
            return jsonify(error="Too many requests"), 429
        d = request.get_json(force=True, silent=True) or {}
        p, alert = batch_alert(d.get("t"))
        c = conn()
        term = str(d.get("term", "")).strip().lower()
        if not alert or term not in suggest_leave_out(c, alert):                  # only words we actually suggested
            return jsonify(error="That word can’t be added from here. Use Edit on your manage page."), 400
        ex = json.loads(alert["exclude"])
        if term not in [x.lower() for x in ex]:
            if len(ex) >= 20:
                return jsonify(error="This alert already has 20 leave-out terms."), 400
            ex.append(term)
            c.execute("UPDATE alerts SET exclude=? WHERE id=?", (json.dumps(ex), alert["id"]))
            for r in c.execute("""SELECT m.paper_id, pp.title, pp.abstract FROM matches m JOIN papers pp ON pp.id=m.paper_id
                                  WHERE m.alert_id=? AND m.sent_at IS NULL""", (alert["id"],)).fetchall():
                if term in doc_tokens(r["title"], r["abstract"]):                   # drop only queued papers that contain it
                    c.execute("DELETE FROM matches WHERE alert_id=? AND paper_id=?", (alert["id"], r["paper_id"]))
            c.commit()
        return jsonify(ok=True, exclude=ex)

    @app.route("/ml/<token>", methods=["GET", "POST"])
    def suggestions_choice(token):
        p = tokens.verify(token, cfg.secret, "ml")
        c = conn()
        row = c.execute("SELECT * FROM alerts WHERE id=?", (p["a"],)).fetchone() if p else None
        if not row:
            return page("This link has expired", "<p>Use the link in a more recent email.</p>"
                        "<a class='btn' href='/'>Back to the home page</a>"), 400
        off = bool(row["suggest_off"])
        if request.method == "POST":
            off = request.form.get("off") == "1"
            c.execute("UPDATE alerts SET suggest_off=? WHERE id=?", (int(off), row["id"]))
            c.commit()
        what = ("<p>Emails include up to three papers that don’t match your search terms but are similar to ones you rated “Good match”. "
                f"This setting only applies to the alert “{H.escape(row['name'])}”.</p>")
        if off:
            return page("Suggestions are off", what + "<form method=post><input type=hidden name=off value=0>"
                        "<button class='btn'>Turn them back on</button></form>", tick=request.method == "POST")
        return page("“You might also like”", what + "<form method=post><input type=hidden name=off value=1>"
                    "<button class='btn'>Stop these suggestions</button></form>", tick=request.method == "POST")

    @app.get("/s/<token>")
    def save_paper(token):
        p = tokens.verify(token, cfg.secret, "save")
        c = conn()
        ok = p and c.execute("SELECT 1 FROM subscribers WHERE id=?", (p["s"],)).fetchone() \
            and c.execute("SELECT 1 FROM papers WHERE id=?", (p["p"],)).fetchone()
        if not ok:
            return page("This link has expired", "<p>The paper may no longer be stored. Use the link in a more recent email.</p>"), 400
        c.execute("INSERT OR IGNORE INTO saved(subscriber_id, paper_id, created_at) VALUES(?,?,?)", (p["s"], p["p"], db.now_iso()))
        c.commit()
        saved = f"/saved/{link(cfg, 'saved', s=p['s'])}"
        return page("Saved", "<p>This paper is in your saved list. You can find it, export it to a reference manager, or remove it there.</p>"
                             f"<a class='btn' href='{H.escape(saved)}'>View saved papers</a>", tick=True)

    @app.route("/saved/<token>", methods=["GET", "POST"])
    def saved_list(token):
        p = tokens.verify(token, cfg.secret, "saved")
        c = conn()
        if not p or not c.execute("SELECT 1 FROM subscribers WHERE id=?", (p["s"],)).fetchone():
            return page("This link has expired", "<p>Use the link in a more recent email.</p>"), 400
        if request.method == "POST":
            try:
                c.execute("DELETE FROM saved WHERE subscriber_id=? AND paper_id=?", (p["s"], int(request.form.get("p", ""))))
                c.commit()
            except ValueError:
                pass
            return Response(status=303, headers={"Location": f"/saved/{token}"})
        rows = c.execute("""SELECT p.* FROM saved s JOIN papers p ON p.id=s.paper_id
                            WHERE s.subscriber_id=? ORDER BY s.created_at DESC, p.id DESC""", (p["s"],)).fetchall()
        fmt = request.args.get("format")
        if fmt in ("ris", "csv"):
            body, mime = (export_ris(rows), "application/x-research-info-systems") if fmt == "ris" else (export_csv(rows), "text/csv")
            return Response(body, mimetype=mime, headers={"Content-Disposition": f"attachment; filename=saved-papers.{fmt}"})
        if not rows:
            return list_page("Saved papers", "Papers you save from your emails appear here.",
                             "<div class='empty'>Nothing saved yet. Choose “Save” under a paper in any digest.</div>")
        cards = [paper_card(r, f'<form method="post"><input type="hidden" name="p" value="{r["id"]}">'
                               f'<button class="quiet" type="submit">Remove</button></form>') for r in rows]
        n = len(rows)
        return list_page("Saved papers", f"{n} saved. They are kept until you remove them.", "".join(cards),
                         f'Export: <a href="?format=ris">RIS (Zotero, EndNote, Mendeley)</a><a href="?format=csv">CSV (Excel)</a>')

    @app.get("/f/<token>")
    def feedback(token):
        p = tokens.verify(token, cfg.secret, "fb")
        if not p or p.get("v") not in ("up", "down"):
            return page("This link has expired", ""), 400
        c = conn()
        alert = c.execute("SELECT * FROM alerts WHERE id=?", (p["a"],)).fetchone()
        if not alert:
            return page("This alert no longer exists", "<p>Nothing was recorded.</p>"), 404
        # One vote per paper per alert: a later click replaces an earlier one.
        c.execute("DELETE FROM feedback WHERE alert_id=? AND paper_id=?", (p["a"], p["p"]))
        c.execute("INSERT INTO feedback(alert_id,paper_id,value,created_at) VALUES(?,?,?,?)",
                  (p["a"], p["p"], p["v"], db.now_iso()))
        c.commit()
        m = c.execute("SELECT sent_at FROM matches WHERE alert_id=? AND paper_id=? AND sent_at IS NOT NULL", (p["a"], p["p"])).fetchone()
        if m:          # open the web version of this email, so the rest can be rated without going back and forth
            return Response(status=303, headers={"Location": f"/all/{link(cfg, 'all', a=p['a'], b=m['sent_at'])}?r={p['p']}"})
        manage = f"{cfg.frontend_url}/manage?t={link(cfg, 'manage', s=alert['subscriber_id'])}"
        if p["v"] == "up":
            return page("Thanks", "<p>We’ll rank papers like this one higher in your next digests.</p>", tick=True)
        return page("Thanks", "<p>We’ll rank papers like this one lower in your next digests.</p>"
                              f"<p>Want to block a topic completely? <a href='{H.escape(manage)}'>Add a “leave out” term</a>.</p>", tick=True)

    def manage_sub():
        auth = request.headers.get("Authorization", "")
        p = tokens.verify(auth.removeprefix("Bearer ").strip(), cfg.secret, "manage")
        if not p:
            return None
        return conn().execute("SELECT * FROM subscribers WHERE id=?", (p["s"],)).fetchone()

    def alert_json(r):
        return {"id": r["id"], "name": r["name"], "include": json.loads(r["include"]), "exclude": json.loads(r["exclude"]),
                "authors": json.loads(r["authors"]), "sources": json.loads(r["sources"]), "oa_only": bool(r["oa_only"]), "preprints": bool(r["preprints"]),
                "frequency": r["frequency"], "status": r["status"]}

    @app.get("/api/manage")
    def manage_list():
        sub = manage_sub()
        if not sub:
            return jsonify(error="Invalid or expired link"), 401
        rows = conn().execute("SELECT * FROM alerts WHERE subscriber_id=? ORDER BY id", (sub["id"],)).fetchall()
        return jsonify(email=sub["email"], unsubscribed=bool(sub["unsubscribed_at"]), alerts=[alert_json(r) for r in rows],
                       saved_url=f"/saved/{link(cfg, 'saved', s=sub['id'])}")

    @app.post("/api/manage/unsubscribe")
    def manage_unsubscribe():
        sub = manage_sub()
        if not sub:
            return jsonify(error="Invalid or expired link"), 401
        conn().execute("UPDATE subscribers SET unsubscribed_at=? WHERE id=?", (db.now_iso(), sub["id"]))
        conn().commit()
        return jsonify(ok=True)

    @app.delete("/api/manage")
    def manage_delete_account():
        """Right to erasure: removes the subscriber, every alert, every queued match and their feedback."""
        sub = manage_sub()
        if not sub:
            return jsonify(error="Invalid or expired link"), 401
        c = conn()
        c.execute("DELETE FROM feedback WHERE alert_id IN (SELECT id FROM alerts WHERE subscriber_id=?)", (sub["id"],))
        c.execute("DELETE FROM subscribers WHERE id=?", (sub["id"],))   # cascades to alerts and matches
        c.commit()
        return ("", 204)

    @app.route("/api/manage/alerts/<int:aid>", methods=["PATCH", "DELETE"])
    def manage_alert(aid):
        sub = manage_sub()
        if not sub:
            return jsonify(error="Invalid or expired link"), 401
        c = conn()
        row = c.execute("SELECT * FROM alerts WHERE id=? AND subscriber_id=?", (aid, sub["id"])).fetchone()
        if not row:
            return jsonify(error="Not found"), 404
        if request.method == "DELETE":
            c.execute("DELETE FROM alerts WHERE id=?", (aid,))
            c.commit()
            return ("", 204)
        d = request.get_json(force=True, silent=True) or {}
        upd = clean_alert(d, partial=True)
        if "status" in d:
            if d["status"] not in ("active", "paused") or row["status"] == "pending":
                raise BadInput("Status can only switch between active and paused.")
            upd["status"] = d["status"]
        new_inc, new_ppl = upd.get("include", json.loads(row["include"])), upd.get("authors", json.loads(row["authors"]))
        if not new_inc and not new_ppl:
            raise BadInput("An alert needs a topic or an author to follow.")
        changed_query = any(k in upd for k in ("include", "exclude", "authors", "sources", "oa_only", "preprints"))
        if "name" not in upd and (upd.get("include", new_inc) != json.loads(row["include"]) or upd.get("authors", new_ppl) != json.loads(row["authors"])):
            upd["name"] = default_name(new_inc, new_ppl)   # keep a custom name unless the topics or authors themselves changed
        for k in ("include", "exclude", "authors", "sources"):
            if k in upd:
                upd[k] = json.dumps(upd[k])
        for k in ("oa_only", "preprints"):
            if k in upd:
                upd[k] = int(upd[k])
        if changed_query:
            # Papers queued under the old settings must not go out under the new ones.
            c.execute("DELETE FROM matches WHERE alert_id=? AND sent_at IS NULL", (aid,))
        if upd:
            c.execute(f"UPDATE alerts SET {','.join(k + '=?' for k in upd)} WHERE id=?", (*upd.values(), aid))
            c.commit()
        return jsonify(alert_json(c.execute("SELECT * FROM alerts WHERE id=?", (aid,)).fetchone()))

    return app

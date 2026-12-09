import json
import json
import os
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone

from margin import db, digest, tokens
from margin.api import create_app
from margin.config import Config
from margin.demo_data import PAPERS
from margin.mailer import ConsoleMailer
from margin.matcher import AlertSpec, Matcher
from margin.sources import arxiv, europepmc, openalex, pubmed


def paper(title, abstract="", source="openalex", oa=False, pre=False):
    return {"title": title, "abstract": abstract, "source": source, "is_oa": oa, "is_preprint": pre}


def hit(spec, p):
    return bool(Matcher([spec]).match(p))


class MatcherTests(unittest.TestCase):
    def test_words_phrases_and_excludes(self):
        p = paper("Base editing with CRISPR", "A review of delivery methods.")
        self.assertTrue(hit(AlertSpec.build(1, ["crispr"]), p))
        self.assertTrue(hit(AlertSpec.build(1, ["editing base"]), p))          # all words, any order
        self.assertTrue(hit(AlertSpec.build(1, ['"base editing"']), p))
        self.assertFalse(hit(AlertSpec.build(1, ['"editing base"']), p))       # phrase keeps order
        self.assertFalse(hit(AlertSpec.build(1, ["crispr"], exclude=["review"]), p))
        self.assertTrue(hit(AlertSpec.build(1, ["\u201cbase editing\u201d"]), p))  # curly quotes

    def test_and_or_and_brackets(self):
        p = paper("Tumour immunotherapy in mice", "We study cancer and rehabilitation.")
        h = lambda q, **kw: hit(AlertSpec.build(1, [q], **kw), p)
        self.assertTrue(h("tumour AND immunotherapy"))
        self.assertFalse(h("tumour AND zebrafish"))
        self.assertTrue(h("zebrafish OR tumour"))
        self.assertFalse(h("zebrafish OR newt"))
        self.assertTrue(h("tumour and immunotherapy"))                    # any case
        self.assertTrue(h("(zebrafish OR tumour) AND immunotherapy"))
        self.assertFalse(h("(zebrafish OR newt) AND immunotherapy"))
        self.assertTrue(h("zebrafish AND newt OR tumour"))                # AND binds tighter than OR
        self.assertFalse(h("zebrafish AND (newt OR tumour)"))
        self.assertTrue(h('"cancer and rehabilitation" OR zebrafish'))    # inside quotes they are ordinary words
        self.assertTrue(h("tumour AND"))                                  # dangling and stray symbols are forgiven
        self.assertTrue(h("OR tumour"))
        self.assertTrue(h("((tumour"))
        self.assertTrue(h("tumour))"))
        self.assertTrue(h("tumour OR OR zebrafish"))
        self.assertTrue(AlertSpec.build(1, ["AND", "OR", "( )"]).include == [])  # nothing searchable
        self.assertFalse(h("tumour", exclude=["zebrafish OR immunotherapy"]))   # leave-out takes OR too
        self.assertTrue(h("tumour", exclude=["zebrafish OR newt"]))
        self.assertTrue(h("tumour", exclude=["zebrafish AND immunotherapy"]))

    def test_or_term_is_indexed_under_every_branch_and_counted_once(self):
        spec = AlertSpec.build(1, ["tumour OR cancer"])
        self.assertEqual(len(Matcher([spec]).match(paper("Cancer and tumour", ""))), 1)
        self.assertEqual(len(Matcher([spec]).match(paper("Only cancer here", ""))), 1)
        self.assertEqual(len(Matcher([spec]).match(paper("Neither", ""))), 0)
        self.assertEqual(Matcher([spec]).match(paper("Cancer and tumour", ""))[0][1], 3)   # one term, title hit

    def test_accents_and_case(self):
        self.assertTrue(hit(AlertSpec.build(1, ["Pérez"]), paper("Work by perez et al")))

    def test_phrase_cannot_straddle_title_and_abstract(self):
        self.assertFalse(hit(AlertSpec.build(1, ['"gene therapy"']), paper("A study of gene", "therapy outcomes")))

    def test_filters(self):
        p = paper("CRISPR", source="arxiv", oa=False, pre=True)
        self.assertFalse(hit(AlertSpec.build(1, ["crispr"], sources=["pubmed"]), p))
        self.assertFalse(hit(AlertSpec.build(1, ["crispr"], oa_only=True), p))
        self.assertFalse(hit(AlertSpec.build(1, ["crispr"], preprints=False), p))
        self.assertTrue(hit(AlertSpec.build(1, ["crispr"]), p))

    def test_title_hits_rank_higher(self):
        m = Matcher([AlertSpec.build(1, ["crispr"])])
        t = m.match(paper("CRISPR trial"))[0][1]
        a = m.match(paper("A trial", "uses crispr"))[0][1]
        self.assertGreater(t, a)

    def test_many_alerts_only_candidates_tested(self):
        alerts = [AlertSpec.build(i, [f"topic{i}"]) for i in range(5000)] + [AlertSpec.build(9999, ["crispr"])]
        res = Matcher(alerts).match(paper("CRISPR news"))
        self.assertEqual([a.id for a, _ in res], [9999])


class SourceTests(unittest.TestCase):
    def test_openalex(self):
        w = {"id": "https://openalex.org/W1", "doi": "https://doi.org/10.1/X", "display_name": "T", "publication_date": "2026-10-01",
             "type": "preprint", "open_access": {"is_oa": True},
             "primary_location": {"source": {"display_name": "bioRxiv"}},
             "authorships": [{"author": {"display_name": "A B"}}],
             "abstract_inverted_index": {"hello": [0], "world": [1], "again": [2]}}
        p = openalex.normalise(w)
        self.assertEqual((p["abstract"], p["source"], p["is_preprint"], p["source_id"]), ("hello world again", "biorxiv", True, "W1"))

    def test_openalex_paging(self):
        pages = [{"results": [{"id": "https://openalex.org/W1", "display_name": "A", "publication_date": "2026-10-01"}],
                  "meta": {"next_cursor": "c2"}},
                 {"results": [{"id": "https://openalex.org/W2", "display_name": "B", "publication_date": "2026-10-01"}], "meta": {"next_cursor": None}}]
        it = iter(pages)
        got = list(openalex.fetch(date(2026, 10, 1), "a@b.c", http=lambda *a, **k: json.dumps(next(it)).encode()))
        self.assertEqual([p["source_id"] for p in got], ["W1", "W2"])

    def test_arxiv(self):
        xml = b"""<feed xmlns="http://www.w3.org/2005/Atom"><entry><id>http://arxiv.org/abs/2610.01234v2</id>
        <published>2026-10-28T10:00:00Z</published><title>Deep\n  nets</title><summary> Some  abstract. </summary>
        <author><name>Ada L</name></author></entry></feed>"""
        p = arxiv.parse(xml)[0]
        self.assertEqual((p["source_id"], p["title"], p["doi"], p["published"]),
                         ("2610.01234", "Deep nets", "10.48550/arxiv.2610.01234", "2026-10-28"))

    def test_pubmed(self):
        xml = b"""<PubmedArticleSet><PubmedArticle><MedlineCitation><PMID>123</PMID><Article>
        <Journal><Title>J Test</Title></Journal><ArticleTitle>A <i>fine</i> title</ArticleTitle>
        <Abstract><AbstractText Label="A">First.</AbstractText><AbstractText>Second.</AbstractText></Abstract>
        <AuthorList><Author><LastName>Smith</LastName><Initials>J</Initials></Author></AuthorList>
        <ArticleDate><Year>2026</Year><Month>10</Month><Day>5</Day></ArticleDate></Article></MedlineCitation>
        <PubmedData><ArticleIdList><ArticleId IdType="doi">10.1/abc</ArticleId><ArticleId IdType="pmc">PMC1</ArticleId></ArticleIdList></PubmedData>
        </PubmedArticle></PubmedArticleSet>"""
        p = pubmed.parse(xml)[0]
        self.assertEqual((p["title"], p["abstract"], p["authors"], p["published"], p["is_oa"], p["doi"]),
                         ("A fine title", "First. Second.", ["Smith J"], "2026-10-05", True, "10.1/abc"))


class TokenTests(unittest.TestCase):
    def test_roundtrip_tamper_expiry(self):
        t = tokens.sign({"t": "x", "s": 1}, "k")
        self.assertEqual(tokens.verify(t, "k", "x")["s"], 1)
        self.assertIsNone(tokens.verify(t, "other", "x"))
        self.assertIsNone(tokens.verify(t, "k", "y"))
        self.assertIsNone(tokens.verify(t[:-2] + "AA", "k", "x"))
        self.assertIsNone(tokens.verify(tokens.sign({"t": "x"}, "k", ttl=-5), "k", "x"))


def next_monday_8am():
    now = db.now_dt()
    return (now + timedelta(days=(7 - now.weekday()) % 7 or 7)).replace(hour=8, minute=0, second=0, microsecond=0)


class PipelineTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = Config(db_path=os.path.join(self.tmp.name, "t.db"), outbox_dir=self.tmp.name, secret="s3cret")
        self.mailer = ConsoleMailer(self.cfg)
        self.app = create_app(self.cfg, self.mailer)
        self.client = self.app.test_client()
        self.conn = db.connect(self.cfg.db_path)

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def subscribe(self, email="a@b.co", **alert):
        body = {"email": email, "alert": {"include": ["crispr"], "exclude": ["review"], "frequency": "weekly", **alert}}
        r = self.client.post("/api/subscribe", json=body)
        self.assertEqual(r.status_code, 202)
        return r

    def confirm_last(self):
        import re
        url = re.search(r"/confirm/(\S+)", self.mailer.sent[-1]["text"]).group(1)
        return self.client.get(f"/confirm/{url}")

    def test_dedupe_merges_preprint_into_published_version(self):
        pre = dict(PAPERS[1])
        pub = dict(pre, source="openalex", source_id="W7", is_preprint=False, venue="Nature", doi=pre["doi"].upper())
        id1, new1 = db.upsert_paper(self.conn, pre)
        id2, new2 = db.upsert_paper(self.conn, pub)
        self.assertEqual((id1, new1, new2), (id2, True, False))
        row = self.conn.execute("SELECT venue,is_preprint FROM papers WHERE id=?", (id1,)).fetchone()
        self.assertEqual((row["venue"], row["is_preprint"]), ("Nature", 0))

    def test_preview_uses_fts_and_exact_rules(self):
        for p in PAPERS:
            db.upsert_paper(self.conn, p)
        self.conn.commit()
        r = self.client.post("/api/preview", json={"include": ["CRISPR"], "exclude": ["review"]}).get_json()
        self.assertEqual(r["count"], 2 + 0 + 1 - 0)          # prime editing, base editor, T cell screen
        self.assertTrue(all("review" not in (p["title"] + p["abstract"]).lower() for p in r["papers"]))
        r = self.client.post("/api/preview", json={"include": ["CRISPR"], "oa_only": True}).get_json()
        self.assertEqual({p["source"] for p in r["papers"]} <= {"pubmed", "biorxiv"}, True)
        self.assertEqual(self.client.post("/api/preview", json={"include": []}).status_code, 400)

    def test_full_flow_double_optin_digest_unsubscribe(self):
        self.subscribe()
        self.assertIn("Confirm", self.mailer.sent[-1]["subject"])
        # nothing is sent to an unconfirmed address
        for p in PAPERS:
            db.upsert_paper(self.conn, p)
        self.conn.commit()
        self.assertEqual(db.run_matching(self.conn), 0)
        mon = next_monday_8am()
        self.assertEqual(self.confirm_last().status_code, 200)
        # a weekly alert does not send the moment it is confirmed
        self.assertEqual(digest.send_due(self.conn, self.cfg, self.mailer), 0)
        # papers that arrived before confirmation are not back-filled; new ones are matched
        n_before = len(self.mailer.sent)
        db.upsert_paper(self.conn, dict(PAPERS[0], source_id="new1", doi="10.1000/new1", title="Another CRISPR advance"))
        self.conn.commit()
        self.assertEqual(db.run_matching(self.conn), 1)
        self.assertEqual(db.run_matching(self.conn), 0)       # idempotent
        self.assertEqual(digest.send_due(self.conn, self.cfg, self.mailer, now=mon), 1)
        mail = self.mailer.sent[-1]
        self.assertEqual(len(self.mailer.sent), n_before + 1)
        self.assertIn("Another CRISPR advance", mail["html"])
        self.assertEqual(mail["headers"]["List-Unsubscribe-Post"], "List-Unsubscribe=One-Click")
        # not due again until a week has passed, and nothing pending anyway
        self.assertEqual(digest.send_due(self.conn, self.cfg, self.mailer, now=mon), 0)
        # one-click unsubscribe
        import re
        unsub = re.search(r"/unsubscribe/(\S+)", mail["text"]).group(1)
        self.assertEqual(self.client.get(f"/unsubscribe/{unsub}").status_code, 200)
        self.assertIsNone(self.conn.execute("SELECT unsubscribed_at FROM subscribers").fetchone()[0])  # GET does nothing
        self.assertEqual(self.client.post(f"/unsubscribe/{unsub}").status_code, 200)
        db.upsert_paper(self.conn, dict(PAPERS[0], source_id="new2", doi="10.1000/new2", title="Yet another CRISPR paper"))
        self.conn.commit()
        self.assertEqual(db.run_matching(self.conn), 0)

    def test_manage_and_validation(self):
        self.subscribe()
        self.confirm_last()
        tok = tokens.sign({"t": "manage", "s": 1}, "s3cret")
        h = {"Authorization": f"Bearer {tok}"}
        self.assertEqual(self.client.get("/api/manage").status_code, 401)
        alerts = self.client.get("/api/manage", headers=h).get_json()["alerts"]
        self.assertEqual(alerts[0]["status"], "active")
        r = self.client.patch(f"/api/manage/alerts/{alerts[0]['id']}", headers=h, json={"status": "paused", "frequency": "daily"})
        self.assertEqual((r.get_json()["status"], r.get_json()["frequency"]), ("paused", "daily"))
        self.assertEqual(self.client.delete(f"/api/manage/alerts/{alerts[0]['id']}", headers=h).status_code, 204)
        bad = self.client.post("/api/subscribe", json={"email": "nope", "alert": {"include": ["x"]}})
        self.assertEqual(bad.status_code, 400)
        bad = self.client.post("/api/subscribe", json={"email": "a@b.co", "alert": {"include": ["x"], "frequency": "hourly"}})
        self.assertEqual(bad.status_code, 400)

    def test_page_and_dev_outbox(self):
        r = self.client.get("/")
        self.assertEqual(r.status_code, 200)
        self.assertIn(b"/api/preview", r.data)
        self.subscribe()
        r = self.client.get("/dev/outbox")
        self.assertEqual(r.status_code, 200)
        import re
        href = re.search(r"href='(/dev/outbox/[^']+)'", r.get_data(as_text=True)).group(1)
        self.assertIn(b"Confirm my alert", self.client.get(href).data)

    def test_manage_page_edit_resets_queue_unsubscribe_and_erase(self):
        self.subscribe()
        self.confirm_last()
        tok = tokens.sign({"t": "manage", "s": 1}, "s3cret")
        h = {"Authorization": f"Bearer {tok}"}
        self.assertEqual(self.client.get("/manage").status_code, 200)
        self.assertIn(b"/api/manage", self.client.get("/manage").data)
        # a queued match must be dropped when the alert's query changes
        db.upsert_paper(self.conn, dict(PAPERS[0], source_id="n1", doi="10.1000/n1", title="Fresh CRISPR result"))
        self.conn.commit()
        self.assertEqual(db.run_matching(self.conn), 1)
        r = self.client.patch("/api/manage/alerts/1", headers=h, json={"include": ["prime editing"], "frequency": "daily"})
        j = r.get_json()
        self.assertEqual((j["include"], j["name"], j["frequency"]), (["prime editing"], "prime editing", "daily"))
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM matches").fetchone()[0], 0)
        # another subscriber's alert is out of reach
        self.subscribe("other@b.co")
        self.confirm_last()
        self.assertEqual(self.client.patch("/api/manage/alerts/2", headers=h, json={"status": "paused"}).status_code, 404)
        # unsubscribe from the page
        self.assertEqual(self.client.post("/api/manage/unsubscribe", headers=h).status_code, 200)
        self.assertTrue(self.client.get("/api/manage", headers=h).get_json()["unsubscribed"])
        self.assertEqual(self.client.post("/api/manage/unsubscribe").status_code, 401)
        # erase everything
        self.client.get(f"/f/{tokens.sign({'t': 'fb', 'a': 1, 'p': 1, 'v': 'up'}, 's3cret')}")
        self.assertEqual(self.client.delete("/api/manage", headers=h).status_code, 204)
        for table in ("alerts", "feedback"):
            self.assertEqual(self.conn.execute(f"SELECT COUNT(*) FROM {table} WHERE {'subscriber_id' if table=='alerts' else 'alert_id'}=1").fetchone()[0], 0)
        self.assertIsNone(self.conn.execute("SELECT id FROM subscribers WHERE id=1").fetchone())
        self.assertEqual(self.client.get("/api/manage", headers=h).status_code, 401)   # the old link no longer works

    def test_openalex_key_budget_and_refusals(self):
        import urllib.error
        seen = []
        def ok(url, params=None, **k):
            seen.append(params)
            return json.dumps({"results": [{"id": "https://openalex.org/W%d" % len(seen), "display_name": "T",
                                            "publication_date": "2026-11-01"}], "meta": {"next_cursor": "more"}}).encode()
        got = list(openalex.fetch(date(2026, 11, 1), "a@b.c", "KEY123", max_pages=3, http=ok))
        self.assertEqual(len(got), 3)                                  # the page cap stops an unbounded crawl
        self.assertTrue(all(p["api_key"] == "KEY123" for p in seen))
        self.assertTrue(all(p["sort"] == "publication_date:desc" for p in seen))
        self.assertNotIn("api_key", (lambda: (seen.clear(), list(openalex.fetch(date(2026, 11, 1), "a@b.c", "", 1, ok)), seen[0])[2])())
        def refuse(code):
            def f(*a, **k):
                raise urllib.error.HTTPError("u", code, "x", {}, None)
            return f
        for code, word in ((403, "verification"), (429, "midnight"), (401, "OPENALEX_API_KEY")):
            with self.assertRaises(RuntimeError) as cm:
                list(openalex.fetch(date(2026, 11, 1), "a@b.c", "k", http=refuse(code)))
            self.assertIn(word, str(cm.exception))
        # a refusal is reported, saved papers are kept, and other sources still run
        from margin.ingest import run_ingest
        def two_then_refuse():
            yield dict(PAPERS[0], source_id="oa1", doi="10.1/oa1", source="openalex")
            raise RuntimeError("budget used")
        stats = run_ingest(self.conn, self.cfg, fetch_map={"openalex": two_then_refuse, "arxiv": lambda: iter([PAPERS[2]])})
        self.assertEqual((stats["openalex"]["new"], stats["arxiv"]["new"]), (1, 1))
        self.assertIn("openalex", stats["_errors"])

    def test_preview_understands_and_or_and_brackets(self):
        for p in PAPERS:
            db.upsert_paper(self.conn, p)
        self.conn.commit()
        count = lambda q, **kw: self.client.post("/api/preview", json={"include": [q], **kw}).get_json()["count"]
        crispr, editing = count("CRISPR"), count("editing")
        self.assertGreater(crispr, 0)
        self.assertEqual(count("CRISPR AND editing"), count("CRISPR editing"))
        self.assertEqual(count("crispr OR zzznotaword"), crispr)
        self.assertEqual(count("zzznotaword AND crispr"), 0)
        self.assertEqual(count("CRISPR OR editing"), count("(CRISPR) OR (editing)"))
        self.assertGreaterEqual(count("CRISPR OR editing"), max(crispr, editing))
        self.assertEqual(count("(zzznotaword OR crispr) AND editing"), count("crispr AND editing"))
        self.assertEqual(count("CRISPR", exclude=["editing OR zzznotaword"]), count("CRISPR", exclude=["editing"]))
        self.assertEqual(self.client.post("/api/preview", json={"include": ["AND"]}).status_code, 400)

    def test_confirmation_email_and_landing_page_are_branded(self):
        self.subscribe(include=["(stroke OR <b>x</b>) AND rehab"], exclude=[], frequency="weekly")
        mail = self.mailer.sent[-1]
        self.assertIn("Confirm my alert", mail["html"])
        self.assertIn("Button not working?", mail["html"])
        self.assertNotIn("<b>x</b>", mail["html"])                          # the alert name is escaped
        self.assertIn("&lt;b&gt;x&lt;/b&gt;", mail["html"])
        self.assertIn("Monday", mail["html"])
        self.assertIn("/confirm/", mail["text"])
        r = self.confirm_last()
        page = r.get_data(as_text=True)
        self.assertEqual(r.status_code, 200)
        self.assertIn("You’re subscribed", page)
        self.assertIn("Monday", page)
        self.assertIn("&lt;b&gt;x&lt;/b&gt;", page)                          # escaped on the page too
        self.assertIn("Instrument+Sans", page)                              # same fonts as the home page
        bad = self.client.get("/confirm/not-a-real-token")
        self.assertEqual(bad.status_code, 400)
        self.assertIn("Create an alert", bad.get_data(as_text=True))

    def test_when_wording_for_each_frequency(self):
        from margin.digest import when_text
        cfg = Config()
        self.assertIn("shortly after", when_text(cfg, "instant"))
        self.assertIn("each morning", when_text(cfg, "daily"))
        self.assertIn("Monday", when_text(cfg, "weekly"))

    def test_and_or_alert_can_be_subscribed(self):
        self.subscribe(include=["(zzznotaword OR crispr) AND editing"], exclude=[])
        self.assertTrue(self.mailer.sent)

    def test_preview_says_when_a_broad_search_was_cut_short(self):
        self.conn.executemany("INSERT INTO papers(doi,source,source_id,title,abstract,authors,venue,published,url,is_oa,is_preprint,ingested_at) "
                              "VALUES(?,?,?,?,?,'[]','J',?,'u',0,0,'x')",
                              [(f"10.2/{i}", "pubmed", f"b{i}", "zzbroad finding", "text", db.now_dt().date().isoformat()) for i in range(2005)])
        self.conn.commit()
        r = self.client.post("/api/preview", json={"include": ["zzbroad"]}).get_json()
        self.assertEqual((r["count"], r["capped"]), (2000, True))
        r = self.client.post("/api/preview", json={"include": ["zzbroad finding"], "exclude": ["text"]}).get_json()
        self.assertEqual(r["capped"], True)                              # still truncated before the exclude was applied
        self.assertFalse(self.client.post("/api/preview", json={"include": ["nonexistentword"]}).get_json()["capped"])

    def test_schedule_is_fixed_not_drifting(self):
        cfg = self.cfg
        mk = lambda freq, last=None, act="2026-11-09T10:00:00+00:00": {"frequency": freq, "last_sent_at": last, "activated_at": act, "created_at": act}
        D = lambda s: datetime.fromisoformat(s).replace(tzinfo=timezone.utc)
        # 2026-11-09 is a Monday. Weekly alert activated Mon 10:00 must wait for the NEXT Monday 07:00.
        w = mk("weekly")
        self.assertFalse(digest.is_due(w, D("2026-11-09T11:00:00"), cfg))
        self.assertFalse(digest.is_due(w, D("2026-11-15T23:00:00"), cfg))          # Sunday: not yet
        self.assertFalse(digest.is_due(w, D("2026-11-16T06:59:00"), cfg))          # Monday before 07:00
        self.assertTrue(digest.is_due(w, D("2026-11-16T07:00:00"), cfg))
        sent = mk("weekly", last="2026-11-16T07:30:00+00:00")                       # sent a little late: no drift
        self.assertFalse(digest.is_due(sent, D("2026-11-22T12:00:00"), cfg))
        self.assertTrue(digest.is_due(sent, D("2026-11-23T07:00:00"), cfg))
        d = mk("daily", last="2026-11-10T07:05:00+00:00")
        self.assertFalse(digest.is_due(d, D("2026-11-10T20:00:00"), cfg))
        self.assertTrue(digest.is_due(d, D("2026-11-11T07:00:00"), cfg))
        self.assertTrue(digest.is_due(mk("instant", last="2026-11-10T07:05:00+00:00"), D("2026-11-10T07:06:00"), cfg))
        self.assertTrue(digest.is_due(w, D("2026-11-10T01:00:00"), cfg, force=True))
        # a down worker misses Monday; the digest still goes out as soon as it is back
        self.assertTrue(digest.is_due(sent, D("2026-11-25T15:00:00"), cfg))

    def test_cleanup_and_backup(self):
        import glob
        self.subscribe("stale@b.co")                       # never confirmed
        self.conn.execute("UPDATE subscribers SET created_at='2020-01-01T00:00:00+00:00'")
        old, _ = db.upsert_paper(self.conn, dict(PAPERS[0], source_id="o", doi="10.1/o", published="2020-01-01"))
        kept, _ = db.upsert_paper(self.conn, dict(PAPERS[1], source_id="k", doi="10.1/k", published="2020-01-01"))
        self.conn.execute("INSERT INTO feedback(alert_id,paper_id,value,created_at) VALUES(1,?,'up','x')", (kept,))
        fresh, _ = db.upsert_paper(self.conn, PAPERS[2])
        self.conn.commit()
        r = db.cleanup(self.conn, retention_days=120)
        self.assertEqual(r, {"unconfirmed_signups_removed": 1, "old_papers_removed": 1})
        ids = {x[0] for x in self.conn.execute("SELECT id FROM papers")}
        self.assertEqual(ids, {kept, fresh})               # old paper gone; one with feedback and the fresh one stay
        for i in range(4):
            path = db.backup(self.conn, os.path.join(self.tmp.name, "bk"), keep=2, now=db.now_dt() + timedelta(seconds=i))
        self.assertEqual(len(glob.glob(os.path.join(self.tmp.name, "bk", "margin-data-*.db"))), 2)
        snap = db.connect(path)                       # a backup holds people, alerts and feedback, not the whole paper corpus
        self.assertEqual(snap.execute("SELECT COUNT(*) FROM papers").fetchone()[0], 1)          # only the paper with feedback
        self.assertEqual(snap.execute("SELECT COUNT(*) FROM subscribers").fetchone()[0], self.conn.execute("SELECT COUNT(*) FROM subscribers").fetchone()[0])

    def test_production_checks_headers_proxy_and_privacy(self):
        bad = Config(mailer="smtp")
        self.assertGreaterEqual(len(bad.problems()), 4)
        with self.assertRaises(RuntimeError):
            create_app(Config(mailer="smtp", db_path=self.cfg.db_path))
        good = Config(mailer="smtp", secret="x" * 40, base_url="https://margin.example.org", from_addr="Margin <a@margin.example.org>",
                      contact_email="hello@margin.example.org", smtp_host="h", smtp_user="u", smtp_password="p", operator="Harry C",
                      providers="Render (hosting) and Resend (email)")
        self.assertEqual(good.problems(), [])
        r = self.client.get("/privacy")
        self.assertIn(b"Not ready to publish", r.data)      # unfilled template cannot go live unnoticed
        app = create_app(good, self.mailer)
        r = app.test_client().get("/privacy")
        self.assertIn(b"Harry C", r.data)
        self.assertNotIn(b"Not ready to publish", r.data)
        self.assertNotIn(b"{{", r.data)
        h = app.test_client().get("/manage").headers
        self.assertEqual((h["X-Frame-Options"], h["Referrer-Policy"], h["Cache-Control"]), ("DENY", "no-referrer", "no-store"))
        self.assertIn("Strict-Transport-Security", h)
        self.assertNotIn("Access-Control-Allow-Origin", h)
        # rate limit is per visitor behind a proxy, not shared by everyone
        from dataclasses import replace
        px = create_app(replace(self.cfg, trust_proxy=True), self.mailer).test_client()
        body = {"email": "a@b.co", "alert": {"include": ["x"]}}
        codes = [px.post("/api/subscribe", json=body, headers={"X-Forwarded-For": "1.1.1.1"}).status_code for _ in range(6)]
        self.assertEqual(codes[-1], 429)
        self.assertEqual(px.post("/api/subscribe", json=body, headers={"X-Forwarded-For": "2.2.2.2"}).status_code, 202)

    def test_each_source_has_its_own_lookback(self):
        from unittest import mock
        from margin.ingest import run_ingest, LOOKBACK_DAYS
        seen = {}
        def rec(name):
            return lambda since, *a, **k: (seen.__setitem__(name, since), iter([]))[1]
        today = db.now_dt().date()
        with mock.patch("margin.ingest.openalex.fetch", rec("openalex")), mock.patch("margin.ingest.arxiv.fetch", rec("arxiv")), \
             mock.patch("margin.ingest.pubmed.fetch", rec("pubmed")), mock.patch("margin.ingest.europepmc.fetch", rec("europepmc")):
            run_ingest(self.conn, self.cfg)
            self.assertEqual({k: (today - v).days for k, v in seen.items()}, LOOKBACK_DAYS)
            run_ingest(self.conn, self.cfg, days=5)                      # an explicit window applies to all
            self.assertEqual({(today - v).days for v in seen.values()}, {5})
        self.assertLess(LOOKBACK_DAYS["pubmed"] * 7000, 10000)          # a PubMed window must stay under its 10,000 cap

    def test_openalex_asks_for_reviews_too(self):
        seen = []
        def grab(url, params=None, **k):
            seen.append(params["filter"])
            return json.dumps({"results": [], "meta": {"next_cursor": None}}).encode()
        list(openalex.fetch(date(2026, 11, 1), "a@b.c", http=grab))
        self.assertIn("type:article|review|preprint", seen[0])
        self.assertIn("has_abstract:true", seen[0])

    def test_europepmc_parsing_paging_and_sources(self):
        rec = lambda i, **kw: {"id": f"PPR{i}", "source": "PPR", "doi": f"10.1234/x{i}", "title": f"Preprint {i}",
                               "abstractText": "<h4>Background</h4><p>Gait &amp; balance after <i>stroke</i>.</p>",
                               "authorString": "Smith J, Doe A.", "firstPublicationDate": "2026-11-15", "isOpenAccess": "Y",
                               "bookOrReportDetails": {"publisher": "Research Square"}, **kw}
        pages = [{"resultList": {"result": [rec(1), rec(2, doi="10.1101/2026.11.01.555"), rec(3, doi="10.48550/arXiv.2611.0001"),
                                            rec(4, abstractText=""), rec(5, title="")]}, "nextCursorMark": "AAA"},
                 {"resultList": {"result": [rec(6, doi=None)]}, "nextCursorMark": "AAA"}]      # same cursor back = the end
        calls, it = [], iter(pages)
        def http(url, params):
            calls.append(params)
            return json.dumps(next(it)).encode()
        got = list(europepmc.fetch(date(2026, 11, 14), http=http))
        self.assertEqual([p["source_id"] for p in got], ["PPR1", "PPR2", "PPR3", "PPR6"])   # no abstract / no title skipped
        self.assertEqual([p["source"] for p in got], ["europepmc", "biorxiv", "arxiv", "europepmc"])
        self.assertEqual(got[0]["abstract"], "Background Gait & balance after stroke.")
        self.assertEqual(europepmc.clean("H<sub>2</sub>O and <b>CO</b><sub>2</sub>"), "H2O and CO2")
        self.assertEqual(got[0]["authors"], ["Smith J", "Doe A"])
        self.assertTrue(got[0]["is_preprint"] and got[0]["is_oa"])
        self.assertEqual(got[0]["url"], "https://doi.org/10.1234/x1")
        self.assertEqual(got[3]["url"], "https://europepmc.org/article/PPR/PPR6")
        self.assertIn("SRC:PPR", calls[0]["query"])
        self.assertIn("FIRST_PDATE:[2026-11-14 TO", calls[0]["query"])
        self.assertEqual((calls[0]["cursorMark"], calls[1]["cursorMark"], calls[0]["resultType"]), ("*", "AAA", "core"))
        self.assertEqual(list(europepmc.fetch(date(2026, 11, 14), http=lambda *a, **k: b'{"hitCount":0}')), [])

    def test_europepmc_preprint_merges_with_the_openalex_copy(self):
        oa = dict(PAPERS[1], source="biorxiv", source_id="W9", doi="10.1101/2026.11.01.555", abstract="short")
        ep = dict(PAPERS[1], source="biorxiv", source_id="PPR2", doi="10.1101/2026.11.01.555")
        id1, new1 = db.upsert_paper(self.conn, oa)
        id2, new2 = db.upsert_paper(self.conn, ep)
        self.assertEqual((id1, new1, new2), (id2, True, False))

    def test_other_preprints_is_a_valid_source_and_existing_alerts_are_migrated(self):
        self.assertEqual(self.client.post("/api/preview", json={"include": ["crispr"], "sources": ["europepmc"]}).status_code, 200)
        self.assertEqual(self.client.post("/api/preview", json={"include": ["crispr"], "sources": ["nonsense"]}).status_code, 400)
        old = ["openalex", "pubmed", "arxiv", "biorxiv"]
        mk = lambda name, srcs: self.conn.execute(
            "INSERT INTO subscribers(email,created_at) VALUES(?,?)", (name, db.now_iso())).lastrowid
        sid = mk("m@x.co", None)
        ins = lambda srcs: self.conn.execute(
            "INSERT INTO alerts(subscriber_id,name,include,exclude,sources,oa_only,preprints,frequency,status,created_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?)", (sid, "a", '["x"]', "[]", json.dumps(srcs), 0, 1, "daily", "active", db.now_iso())).lastrowid
        everything, narrowed = ins(sorted(old)), ins(["pubmed"])
        self.conn.execute("DELETE FROM state WHERE key='migrated_europepmc_source'")
        self.conn.commit()
        db._migrate(self.conn)
        get = lambda i: json.loads(self.conn.execute("SELECT sources FROM alerts WHERE id=?", (i,)).fetchone()[0])
        self.assertEqual(get(everything), sorted(old + ["europepmc"]))       # watched everything -> now includes the new source
        self.assertEqual(get(narrowed), ["pubmed"])                          # someone's own choice is left alone
        later = ins(sorted(old))
        db._migrate(self.conn)                                               # runs once only
        self.assertEqual(get(later), sorted(old))

    def test_other_preprints_reach_alerts_that_watch_it(self):
        pre = dict(PAPERS[1], source="europepmc", source_id="PPR1", doi="10.31234/osf.io/abc", is_preprint=True)
        self.assertTrue(hit(AlertSpec.build(1, [pre["title"].split()[0]], sources=["europepmc"]), pre))
        self.assertFalse(hit(AlertSpec.build(1, [pre["title"].split()[0]], sources=["pubmed"]), pre))
        self.assertFalse(hit(AlertSpec.build(1, [pre["title"].split()[0]], sources=["europepmc"], preprints=False), pre))

    def test_late_arrivals_are_counted_and_the_first_run_is_a_baseline(self):
        from margin.ingest import run_ingest, LOOKBACK_DAYS
        self.assertEqual(LOOKBACK_DAYS["openalex"], 7)
        today = db.now_dt().date()
        mk = lambda i, age: dict(PAPERS[0], source="openalex", source_id=f"late{i}", doi=f"10.9/late{i}",
                                 title=f"Late test {i}", published=(today - timedelta(days=age)).isoformat())
        batch = lambda ids: {"openalex": lambda: iter([mk(i, a) for i, a in ids])}
        s1 = run_ingest(self.conn, self.cfg, fetch_map=batch([(1, 0), (2, 5), (3, 6)]))
        self.assertEqual((s1["openalex"]["new"], s1["openalex"]["late"]), (3, 2))     # papers older than 3 days when first seen
        self.assertIsNone(db.get_state(self.conn, "late_openalex_late_total"))         # first run is a baseline: not counted
        s2 = run_ingest(self.conn, self.cfg, fetch_map=batch([(1, 0), (4, 1), (5, 4), (6, 3)]))   # 1 already known
        self.assertEqual((s2["openalex"]["new"], s2["openalex"]["late"]), (3, 1))     # age 4 is late, age 3 is not
        self.assertEqual((db.get_state(self.conn, "late_openalex_new_total"), db.get_state(self.conn, "late_openalex_late_total")), ("3", "1"))
        s3 = run_ingest(self.conn, self.cfg, fetch_map={"pubmed": lambda: iter([dict(PAPERS[0], source_id="pm9", doi="10.9/pm9", published="2020-01-01")])})
        self.assertNotIn("late", s3["pubmed"])                                        # only OpenAlex is measured
        bad = run_ingest(self.conn, self.cfg, fetch_map={"openalex": lambda: iter([dict(mk(9, 0), published="not-a-date")])})
        self.assertEqual(bad["openalex"]["late"], 0)                                  # an odd date never breaks the run

    def test_worker_tick_timers(self):
        from dataclasses import replace
        from margin import worker
        cfg = replace(self.cfg, backup_dir=os.path.join(self.tmp.name, "bk"))
        calls = []
        fm = {"arxiv": lambda: (calls.append(1), iter([]))[1]}
        t0 = db.now_dt()
        r1 = worker.tick(self.conn, cfg, self.mailer, now=t0, fetch_map=fm)
        self.assertEqual((len(calls), "backup" in r1), (1, True))              # first pass does everything
        r2 = worker.tick(self.conn, cfg, self.mailer, now=t0 + timedelta(minutes=15), fetch_map=fm)
        self.assertEqual((len(calls), "ingest" in r2, "backup" in r2), (1, False, False))   # heavy steps wait
        r3 = worker.tick(self.conn, cfg, self.mailer, now=t0 + timedelta(hours=cfg.ingest_every_hours, minutes=1), fetch_map=fm)
        self.assertEqual((len(calls), "backup" in r3), (2, False))

    def test_feedback_link_one_vote_per_paper_and_unknown_alert(self):
        self.subscribe()
        self.confirm_last()
        pid, _ = db.upsert_paper(self.conn, PAPERS[0])
        self.conn.commit()
        up = tokens.sign({"t": "fb", "a": 1, "p": pid, "v": "up"}, "s3cret")
        down = tokens.sign({"t": "fb", "a": 1, "p": pid, "v": "down"}, "s3cret")
        self.assertIn(b"higher", self.client.get(f"/f/{up}").data)
        r = self.client.get(f"/f/{down}")                      # changed their mind
        self.assertIn(b"lower", r.data)
        self.assertIn(b"/manage?t=", r.data)                   # offers a leave-out term
        rows = self.conn.execute("SELECT value FROM feedback WHERE alert_id=1 AND paper_id=?", (pid,)).fetchall()
        self.assertEqual([x["value"] for x in rows], ["down"])
        ghost = tokens.sign({"t": "fb", "a": 99, "p": pid, "v": "up"}, "s3cret")
        self.assertEqual(self.client.get(f"/f/{ghost}").status_code, 404)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM feedback").fetchone()[0], 1)

    def test_feedback_reorders_digest_but_never_hides(self):
        from margin import rank
        self.subscribe(include=["microbiome"], exclude=[])
        self.confirm_last()
        mk = lambda sid, title, abstract, day: db.upsert_paper(self.conn, dict(
            source="pubmed", source_id=sid, doi=f"10.1/{sid}", title=title, abstract=abstract, authors=["A B"],
            venue="J", published=day, url="u"))[0]
        liked = mk("l", "Gut microbiome shapes immunotherapy response in melanoma patients",
                   "Tumour response to checkpoint immunotherapy depends on gut bacteria in melanoma patients.", "2026-11-01")
        bad = mk("d", "Microbiome engineering for methane reduction in dairy cattle",
                 "Rumen bacteria and seaweed supplements lower methane emissions from dairy cattle.", "2026-11-01")
        like_new = mk("c1", "Microbiome profiles predict immunotherapy response in a melanoma cohort",
                      "Gut bacteria composition separates responders to checkpoint immunotherapy in melanoma.", "2026-11-02")
        bad_new = mk("c2", "Rumen microbiome shifts in dairy cattle fed seaweed",
                     "Seaweed supplements change bacteria in the cattle rumen and lower methane from dairy cows.", "2026-11-09")
        self.conn.commit()
        alert = self.conn.execute("SELECT * FROM alerts WHERE id=1").fetchone()
        rows = lambda: self.conn.execute("SELECT p.*, 3 AS score FROM papers p WHERE id IN (?,?) ORDER BY published DESC", (like_new, bad_new)).fetchall()
        order = lambda: [r["source_id"] for r in rank.rerank(self.conn, alert, rows())]
        self.assertEqual(order(), ["c2", "c1"])                 # no feedback: same keyword score, newest first
        for pid, v in ((liked, "up"), (bad, "down")):
            self.client.get("/f/" + tokens.sign({"t": "fb", "a": 1, "p": pid, "v": v}, "s3cret"))
        self.assertEqual(order(), ["c1", "c2"])                 # learned: liked-style paper now leads
        self.assertEqual(len(order()), 2)                       # and nothing was dropped

    def test_stats(self):
        from margin import rank
        self.subscribe()
        self.confirm_last()
        pid, _ = db.upsert_paper(self.conn, PAPERS[0])
        self.conn.execute("INSERT INTO matches(alert_id,paper_id,score,created_at,sent_at) VALUES(1,?,3,'x','y')", (pid,))
        self.conn.commit()
        self.client.get("/f/" + tokens.sign({"t": "fb", "a": 1, "p": pid, "v": "up"}, "s3cret"))
        s = rank.feedback_stats(self.conn)[0]
        self.assertEqual((s["sent"], s["up"], s["down"], s["relevant_rate"], s["response_rate"]), (1, 1, 0, 1.0, 1.0))

    def test_header_can_differ_from_the_product_name(self):
        from dataclasses import replace
        cfg = replace(self.cfg, brand="In The Margin", header="The Margin", operator="Op", contact_email="hi@x.org")
        mailer = ConsoleMailer(cfg)
        c = create_app(cfg, mailer).test_client()
        home, manage, privacy = (c.get(p).data.decode() for p in ("/", "/manage", "/privacy"))
        self.assertIn('<div class="logo"><i></i>The Margin</div>', home)
        self.assertIn('<i></i>The Margin</a>', manage)
        self.assertIn("← The Margin", privacy)
        self.assertIn("<title>In The Margin – research alerts</title>", home)           # the product name is unchanged elsewhere
        self.assertIn("In The Margin is run by Op", privacy)
        self.assertIn("In The Margin", c.get("/confirm/bad").data.decode())             # simple pages: title/product name kept...
        self.assertIn("<i></i>The Margin</a>", c.get("/confirm/bad").data.decode())     # ...logo uses the header
        c.post("/api/subscribe", json={"email": "a@b.co", "alert": {"include": ["x"], "exclude": [], "frequency": "weekly"}})
        self.assertIn("In The Margin", mailer.sent[-1]["subject"])
        plain = create_app(replace(self.cfg, brand="Plain"), ConsoleMailer(self.cfg)).test_client().get("/").data.decode()
        self.assertIn('<div class="logo"><i></i>Plain</div>', plain)                    # no header set: the brand is used

    def test_search_tips_are_tucked_away_and_signup_hints_at_junk_folder(self):
        home = self.client.get("/").data.decode()
        self.assertIn('<details class="tip"><summary>Search tips</summary>', home)
        self.assertIn("Published papers", home)                                   # sources are grouped, with one preprint switch
        self.assertIn("Include preprints from all preprint servers", home)
        self.assertIn("What’s a preprint?", home)
        for server in ("arXiv", "bioRxiv", "medRxiv", "SSRN", "Research Square", "PsyArXiv", "SportRxiv"):
            self.assertIn(server, home)
        self.assertNotIn("Other preprints", home)
        self.assertNotIn('value="arXiv"', home)                                   # no per-server preprint tick boxes any more
        manage = self.client.get("/manage").data.decode()
        self.assertIn("Include preprints from all preprint servers", manage)
        self.assertIn("What’s a preprint?", manage)
        self.assertIn("AND is applied before OR", home)
        self.assertIn("Press Enter after each topic, or pick an author from the list.", home)
        self.assertIn("junk or spam folder", home)
        from email.utils import parseaddr
        self.assertIn(parseaddr(self.cfg.from_addr)[1], home.split("junk or spam folder")[1][:200])

    def test_preprints_are_labelled_in_the_digest_email(self):
        pre = dict(PAPERS[1], source_id="L1", doi="10.1101/label.1", title="Labelled CRISPR preprint", is_preprint=True)
        pub = dict(PAPERS[0], source_id="L2", doi="10.1000/label.2", title="Labelled CRISPR journal paper", is_preprint=False)
        self.subscribe(include=["crispr"], exclude=[])
        self.confirm_last()
        for p in (pre, pub):
            db.upsert_paper(self.conn, p)
        self.conn.commit()
        db.run_matching(self.conn)
        digest.send_due(self.conn, self.cfg, self.mailer, now=next_monday_8am())
        mail = self.mailer.sent[-1]
        self.assertEqual(mail["html"].count("Preprint (not peer reviewed)"), 1)   # only the preprint carries the label
        self.assertEqual(mail["text"].count("Preprint (not peer reviewed)"), 1)

    def test_emails_carry_reply_to_and_a_message_id_on_our_own_domain(self):
        from dataclasses import replace
        from margin.mailer import build_message
        cfg = replace(self.cfg, brand="In The Margin", from_addr="In The Margin <alerts@inthemargin.uk>", contact_email="hello@inthemargin.uk")
        m = build_message(cfg, "a@b.co", "Hi", "<p>x</p>", "x")
        self.assertTrue(m["Message-ID"].endswith("@inthemargin.uk>"))
        self.assertEqual(m["Reply-To"], "In The Margin <hello@inthemargin.uk>")
        m2 = build_message(replace(cfg, contact_email="you@example.com"), "a@b.co", "Hi", "<p>x</p>", "x")
        self.assertIsNone(m2["Reply-To"])                                                # placeholder address: don't advertise it

    def test_brand_is_one_setting_everywhere_subscribers_look(self):
        import re
        from dataclasses import replace
        cfg = replace(self.cfg, brand="Test'Name", operator="Op Ltd", contact_email="hi@x.org")
        mailer = ConsoleMailer(cfg)
        c = create_app(cfg, mailer).test_client()
        for path in ("/", "/manage", "/privacy"):
            body = c.get(path).data.decode()
            self.assertNotIn("{{", body, path)
            self.assertNotIn("Margin", body, path)
            self.assertIn("Test", body, path)
        self.assertIn("From Test\\'Name", c.get("/").data.decode())      # inside a JS string, so the quote is escaped
        r = c.post("/api/subscribe", json={"email": "a@b.co", "alert": {"include": ["crispr"], "exclude": [], "frequency": "weekly"}})
        self.assertEqual(r.status_code, 202)
        self.assertIn("Test'Name", mailer.sent[-1]["subject"])
        self.assertNotIn("Margin", mailer.sent[-1]["subject"] + mailer.sent[-1]["text"] + mailer.sent[-1]["html"])
        c.get("/confirm/" + re.search(r"/confirm/(\S+)", mailer.sent[-1]["text"]).group(1))
        db.upsert_paper(self.conn, dict(PAPERS[0], source_id="b1", doi="10.1000/b1", title="Brand test CRISPR paper"))
        self.conn.commit()
        db.run_matching(self.conn)
        self.assertEqual(digest.send_due(self.conn, cfg, mailer, now=next_monday_8am()), 1)
        mail = mailer.sent[-1]
        self.assertIn("Test&#x27;Name", mail["html"])
        self.assertIn("Test'Name", mail["text"])
        self.assertNotIn("Margin", mail["html"] + mail["text"])

    def test_settings_typos_are_caught_or_tidied(self):
        from margin.config import _url
        self.assertEqual(_url(" HTTPS://alerts.onrender.com/ "), "https://alerts.onrender.com")
        base = dict(mailer="smtp", secret="x" * 40, base_url="https://a.org", contact_email="hi@a.org",
                    smtp_host="h", smtp_user="u", smtp_password="p", operator="O")
        for ok in ("Margin <alerts@a.org>", "alerts@a.org", "onboarding@resend.dev"):
            self.assertEqual(Config(**base, from_addr=ok).problems(), [], ok)
        for bad in ("Margin onboarding@resend.dev", "Margin <alerts@a.org", "alerts", "<>"):
            self.assertTrue(any("MARGIN_FROM" in x for x in Config(**base, from_addr=bad).problems()), bad)

    def test_failed_confirmation_email_gives_clear_message_and_leaves_nothing_pending(self):
        class Broken:
            def send(self, *a, **k):
                raise OSError("auth failed")
        c = create_app(self.cfg, Broken()).test_client()
        r = c.post("/api/subscribe", json={"email": "a@b.co", "alert": {"include": ["crispr"], "exclude": [], "frequency": "weekly"}})
        self.assertEqual(r.status_code, 503)
        self.assertIn("couldn", r.get_json()["error"])
        self.assertNotIn("auth failed", r.get_json()["error"])          # no internals shown to visitors
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM alerts").fetchone()[0], 0)

    def test_privacy_warning_until_providers_are_named(self):
        from dataclasses import replace
        c = create_app(replace(self.cfg, operator="Op", contact_email="hi@x.org", providers="Render <EU> and Resend"), self.mailer).test_client()
        body = c.get("/privacy").data.decode()
        self.assertIn("Render &lt;EU&gt; and Resend", body)            # escaped
        self.assertNotIn("Not ready to publish", body)
        c2 = create_app(replace(self.cfg, operator="Op", contact_email="hi@x.org"), self.mailer).test_client()
        self.assertIn("Not ready to publish", c2.get("/privacy").data.decode())

    def test_stats_describe_what_the_counter_counts(self):
        from datetime import timedelta
        today = db.now_dt().date()
        for i, (d, src) in enumerate([(today - timedelta(days=1), "arxiv"), (today - timedelta(days=3), "pubmed"), (today.replace(year=today.year - 5), "pubmed")]):
            db.upsert_paper(self.conn, dict(PAPERS[0], source=src, source_id=f"st{i}", doi=f"10.1000/st{i}", published=d.isoformat()))
        db.set_state(self.conn, "last_ingest_arxiv", db.now_iso())
        self.conn.commit()
        j = self.client.get("/api/stats").get_json()
        self.assertEqual(j["papers"], 3)
        self.assertEqual(j["since"], (today - timedelta(days=3)).isoformat())     # ignores the five-year-old record
        self.assertTrue(j["updated"].endswith("+00:00"))
        self.assertEqual((j["every_hours"], j["keep_days"]), (self.cfg.ingest_every_hours, self.cfg.paper_retention_days))
        home = self.client.get("/").data.decode()
        self.assertIn("/api/stats", home)
        self.assertNotIn("papers indexed", home)

    # ---- sponsored messages: off by default, relevant only, always labelled, easy to hide ----
    def _ad_setup(self, ads, **cfg_changes):
        import json
        from dataclasses import replace
        path = os.path.join(self.tmp.name, "ads.json")
        with open(path, "w") as f:
            json.dump(ads, f)
        self.cfg = replace(self.cfg, ads_file=path, **cfg_changes)
        self.mailer = ConsoleMailer(self.cfg)
        self.client = create_app(self.cfg, self.mailer).test_client()
        self.subscribe(include=["crispr"], exclude=[])
        self.confirm_last()
        db.upsert_paper(self.conn, dict(PAPERS[0], source_id="AD1", doi="10.1000/ad.1", title="An ad test CRISPR paper"))
        self.conn.commit()
        db.run_matching(self.conn)
        digest.send_due(self.conn, self.cfg, self.mailer, now=next_monday_8am())
        return self.mailer.sent[-1]

    AD = {"id": "a1", "sponsor": "AcmeSports Ltd", "title": "Gene editing kits for teaching labs", "body": "Free trial for universities.",
          "url": "https://example.org/kits?a=1&b=2", "keywords": ["crispr OR \"gene editing\""]}

    def test_no_ads_unless_the_switch_is_on(self):
        mail = self._ad_setup([self.AD])                              # ads_enabled defaults to False
        self.assertNotIn("Sponsored", mail["html"])
        self.assertNotIn("Sponsored", mail["text"])

    def test_a_relevant_ad_is_labelled_escaped_and_comes_after_the_papers(self):
        mail = self._ad_setup([self.AD], ads_enabled=True)
        h = mail["html"]
        self.assertIn("Sponsored", h)
        self.assertIn("Gene editing kits for teaching labs", h)
        self.assertIn("https://example.org/kits?a=1&amp;b=2", h)
        self.assertLess(h.index("An ad test CRISPR paper"), h.index("Sponsored"))
        self.assertLess(h.index("Sponsored"), h.index("Unsubscribe"))
        self.assertEqual(h.count("Sponsored"), 1)
        self.assertIn("-- Sponsored --", mail["text"])
        self.assertIn("Feedback</a>", h)

    def test_an_ad_on_another_topic_is_not_shown(self):
        mail = self._ad_setup([dict(self.AD, keywords=["tendinopathy"])], ads_enabled=True)
        self.assertNotIn("Sponsored", mail["html"])

    def test_ads_outside_their_dates_paused_or_unsafe_are_ignored(self):
        bad = [dict(self.AD, id="old", end="2020-01-01"), dict(self.AD, id="later", start="2999-01-01"),
               dict(self.AD, id="off", active=False), dict(self.AD, id="http", url="http://example.org"),
               dict(self.AD, id="nokw", keywords=[]), dict(self.AD, id="notitle", title=""), "junk", dict(self.AD, id="d", start="nope")]
        mail = self._ad_setup(bad, ads_enabled=True)
        self.assertNotIn("Sponsored", mail["html"])

    def test_a_broken_ads_file_never_stops_a_digest(self):
        from margin import ads as adsmod
        path = os.path.join(self.tmp.name, "broken.json")
        open(path, "w").write("{not json")
        self.assertEqual(adsmod.load(path), [])
        self.assertEqual(adsmod.load(os.path.join(self.tmp.name, "missing.json")), [])
        self.assertEqual(adsmod.load(), [])                           # the file that ships is an empty list

    def test_hiding_ads_is_one_click_and_reversible(self):
        import re
        mail = self._ad_setup([self.AD], ads_enabled=True)
        url = re.search(r'href="(http[^"]*/ads/[^"]+)"', mail["html"]).group(1)
        path = url.split(self.cfg.base_url)[1]
        page = self.client.get(path).data.decode()
        self.assertIn("Hide sponsored messages", page)
        self.assertIn("never receive your email address", page)
        self.assertEqual(self.conn.execute("SELECT ads_off FROM subscribers").fetchone()[0], 0)   # a GET changes nothing
        self.assertIn("Show them again", self.client.post(path, data={"off": "1"}).data.decode())
        self.assertEqual(self.conn.execute("SELECT ads_off FROM subscribers").fetchone()[0], 1)
        # the next digest for this person carries no ad
        db.upsert_paper(self.conn, dict(PAPERS[0], source_id="AD2", doi="10.1000/ad.2", title="Second ad test CRISPR paper"))
        self.conn.commit()
        db.run_matching(self.conn)
        self.conn.execute("UPDATE alerts SET last_sent_at=NULL")
        self.conn.commit()
        digest.send_due(self.conn, self.cfg, self.mailer, now=next_monday_8am() + timedelta(days=7))
        self.assertNotIn("Sponsored", self.mailer.sent[-1]["html"])
        self.client.post(path, data={"off": "0"})
        self.assertEqual(self.conn.execute("SELECT ads_off FROM subscribers").fetchone()[0], 0)
        self.assertEqual(self.client.get("/ads/not-a-token").status_code, 400)

    def test_the_privacy_page_mentions_sponsors_only_when_they_are_on(self):
        from dataclasses import replace
        off = self.client.get("/privacy").data.decode()
        on = create_app(replace(self.cfg, ads_enabled=True), self.mailer).test_client().get("/privacy").data.decode()
        self.assertNotIn("Sponsored messages", off)
        self.assertIn("Sponsored messages", on)
        self.assertNotIn("{{", on)

    def test_older_databases_gain_the_ads_column(self):
        import sqlite3
        path = os.path.join(self.tmp.name, "old.db")
        c = sqlite3.connect(path)
        c.execute("CREATE TABLE subscribers(id INTEGER PRIMARY KEY AUTOINCREMENT, email TEXT NOT NULL UNIQUE, created_at TEXT NOT NULL, "
                  "confirmed_at TEXT, consent_text TEXT, unsubscribed_at TEXT)")
        c.execute("INSERT INTO subscribers(email, created_at) VALUES('x@y.co','2026-01-01')")
        c.commit(); c.close()
        conn = db.connect(path)
        self.assertEqual(conn.execute("SELECT ads_off FROM subscribers").fetchone()[0], 0)
        conn.close()

    def test_feedback_links_are_on_the_site_and_in_the_email(self):
        from dataclasses import replace
        cfg = replace(self.cfg, contact_email="hello@inthemargin.uk")
        c = create_app(cfg, self.mailer).test_client()
        for path in ("/", "/manage"):
            self.assertIn("mailto:hello@inthemargin.uk?subject=Feedback", c.get(path).data.decode())
        self.subscribe(include=["crispr"], exclude=[])
        self.confirm_last()
        db.upsert_paper(self.conn, dict(PAPERS[0], source_id="FB1", doi="10.1000/fb.1", title="Feedback link CRISPR paper"))
        self.conn.commit()
        db.run_matching(self.conn)
        digest.send_due(self.conn, cfg, self.mailer, now=next_monday_8am())
        self.assertIn("mailto:hello@inthemargin.uk?subject=Feedback%20on%20Margin", self.mailer.sent[-1]["html"])


    # ---- English only ----
    def test_language_check_uses_tags_then_the_title_and_never_drops_english_on_thin_evidence(self):
        from margin.lang import is_english as en
        pt_title = "Efeitos do exercício físico na dor lombar em adultos: uma revisão sistemática"
        self.assertFalse(en("por", "Exercise and back pain", "An English abstract."))      # tagged Portuguese
        self.assertFalse(en("en", pt_title, "Aims: to review the effect of exercise on low back pain."))   # English abstract, Portuguese title
        self.assertTrue(en(["eng", "por"], "Exercise and low back pain in adults", "Both languages."))
        self.assertTrue(en("en-US", "Cells die in vitro", "Study."))
        self.assertTrue(en(None, "Short", "Tiny."))
        self.assertTrue(en(None, "Prime editing corrects a sickle cell mutation", "We compare CRISPR-based prime editors in stem cells."))
        self.assertFalse(en(None, "Eficacia del ejercicio", "El objetivo fue evaluar los efectos del ejercicio sobre el dolor lumbar en adultos mayores con una revisión de ensayos controlados."))
        self.assertFalse(en(None, "研究", "目的：评估运动对腰痛的影响。方法：随机对照试验。"))
        self.assertFalse(en(None, "Исследование", "Цель: оценить влияние упражнений на боль в пояснице."))

    def test_ingest_skips_papers_not_in_english_and_says_how_many(self):
        from margin.ingest import run_ingest
        ok = dict(PAPERS[0], source="openalex", source_id="en1", doi="10.1/en1", language="en")
        pt = dict(PAPERS[0], source="openalex", source_id="pt1", doi="10.1/pt1", language="pt", title="Edição de bases em células")
        pt2 = dict(PAPERS[0], source="openalex", source_id="pt2", doi="10.1/pt2", language="en",
                   title="Efeitos do exercício na dor lombar em adultos", abstract="Short English abstract.")
        stats = run_ingest(self.conn, self.cfg, fetch_map={"openalex": lambda: iter([ok, pt, pt2])})
        self.assertEqual((stats["openalex"]["seen"], stats["openalex"]["new"], stats["openalex"]["not_english"]), (3, 1, 2))
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM papers").fetchone()[0], 1)

    def test_sources_pass_their_language_tag_on(self):
        from margin.sources import europepmc, openalex, pubmed
        w = {"id": "https://openalex.org/W1", "display_name": "T", "publication_date": "2026-01-01", "language": "pt", "type": "article"}
        self.assertEqual(openalex.normalise(w)["language"], "pt")
        xml = (b"<PubmedArticleSet><PubmedArticle><MedlineCitation><PMID>1</PMID><Article><Journal><Title>J</Title></Journal>"
               b"<ArticleTitle>T</ArticleTitle><Abstract><AbstractText>A</AbstractText></Abstract><Language>por</Language><Language>eng</Language>"
               b"</Article></MedlineCitation><PubmedData><ArticleIdList/></PubmedData></PubmedArticle></PubmedArticleSet>")
        self.assertEqual(pubmed.parse(xml)[0]["language"], ["por", "eng"])
        r = {"id": "PPR1", "title": "T", "abstractText": "A", "firstPublicationDate": "2026-01-01", "language": "eng"}
        self.assertEqual(europepmc.normalise(r)["language"], "eng")

    # ---- wording ----
    def test_feedback_links_and_preprint_text_use_the_new_wording(self):
        self.subscribe(include=["crispr"], exclude=[])
        self.confirm_last()
        db.upsert_paper(self.conn, dict(PAPERS[0], source_id="W1", doi="10.1000/w.1", title="Wording CRISPR paper"))
        self.conn.commit()
        db.run_matching(self.conn)
        digest.send_due(self.conn, self.cfg, self.mailer, now=next_monday_8am())
        h = self.mailer.sent[-1]["html"]
        self.assertIn(">Good match</a>", h)
        self.assertIn(">Poor match</a>", h)
        self.assertNotIn("More like this", h)
        self.assertIn("How we find papers and use your ratings", h)
        for path in ("/", "/manage"):
            page = self.client.get(path).data.decode()
            self.assertIn("completed peer review at a journal", page)
            self.assertIn("provisional evidence", page)

    # ---- see all / save / saved list ----
    def _send_overflow_digest(self, n_papers=5, cap=2):
        from dataclasses import replace
        self.cfg = replace(self.cfg, max_per_alert=cap)
        self.mailer = ConsoleMailer(self.cfg)
        self.client = create_app(self.cfg, self.mailer).test_client()
        self.subscribe(include=["crispr"], exclude=[])
        self.confirm_last()
        for i in range(n_papers):
            db.upsert_paper(self.conn, dict(PAPERS[0], source_id=f"OV{i}", doi=f"10.1000/ov.{i}", title=f"Overflow CRISPR paper {i}"))
        self.conn.commit()
        db.run_matching(self.conn)
        digest.send_due(self.conn, self.cfg, self.mailer, now=next_monday_8am())
        return self.mailer.sent[-1]

    def _links(self, mail, prefix):
        import re
        return re.findall(r'href="%s(%s/[^"]+)"' % (re.escape(self.cfg.base_url), prefix), mail["html"])

    def test_the_email_links_to_every_paper_when_it_has_to_cut_the_list(self):
        mail = self._send_overflow_digest()
        self.assertIn("3 more matched this period", mail["html"])
        self.assertIn("See all 5 papers", mail["html"])
        self.assertIn("See all 5 papers:", mail["text"])
        (path,) = self._links(mail, "/all")
        page = self.client.get(path).data.decode()
        for i in range(5):
            self.assertIn(f"Overflow CRISPR paper {i}", page)
        self.assertIn("5 papers from one email", page)
        self.assertIn('data-v="save"', page)
        self.assertIn("Good match", page)
        self.assertEqual(len(self._links(mail, "/s")), 2)                  # a Save link under each emailed paper
        self.assertEqual(self.client.get("/all/not-a-token").status_code, 400)

    def test_saving_listing_removing_and_exporting_papers(self):
        mail = self._send_overflow_digest(n_papers=3, cap=3)
        self.assertNotIn("See all", mail["html"])                           # nothing was cut, so no extra link
        saves = self._links(mail, "/s")
        self.assertEqual(len(saves), 3)
        first = self.client.get(saves[0])
        self.assertIn("Saved", first.data.decode())
        self.client.get(saves[0])                                           # saving twice changes nothing
        self.client.get(saves[1])
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM saved").fetchone()[0], 2)
        (saved_path,) = set(self._links(mail, "/saved"))
        page = self.client.get(saved_path).data.decode()
        self.assertIn("2 saved", page)
        ris = self.client.get(saved_path + "?format=ris")
        self.assertIn("attachment", ris.headers["Content-Disposition"])
        self.assertIn("TY  - JOUR", ris.data.decode())
        self.assertIn("TI  - Overflow CRISPR paper", ris.data.decode())
        self.assertIn("Title,Authors", self.client.get(saved_path + "?format=csv").data.decode())
        pid = self.conn.execute("SELECT paper_id FROM saved LIMIT 1").fetchone()[0]
        self.assertEqual(self.client.post(saved_path, data={"p": str(pid)}).status_code, 303)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM saved").fetchone()[0], 1)
        self.assertEqual(self.client.get("/saved/nope").status_code, 400)

    def test_csv_export_defuses_formulas_and_escapes_html(self):
        from margin.api import export_csv
        row = {"title": "=HYPERLINK(\"http://x\")", "authors": '["A B"]', "venue": "+cmd", "published": "2026-01-01",
               "doi": "", "url": "", "is_preprint": 0}
        out = export_csv([row])
        self.assertIn("'=HYPERLINK", out)
        self.assertIn("'+cmd", out)
        mail = self._send_overflow_digest(n_papers=1, cap=1)
        self.conn.execute("UPDATE papers SET title='<script>alert(1)</script>'")
        self.conn.commit()
        (path,) = self._links(mail, "/s")
        self.client.get(path)
        (saved_path,) = set(self._links(mail, "/saved"))
        page = self.client.get(saved_path).data.decode()
        self.assertNotIn("<script>alert(1)", page)
        self.assertIn("&lt;script&gt;", page)

    def test_saved_papers_survive_cleanup_and_leave_with_the_person(self):
        mail = self._send_overflow_digest(n_papers=2, cap=2)
        saves = self._links(mail, "/s")
        self.client.get(saves[0])
        self.conn.execute("UPDATE papers SET published='2020-01-01'")
        self.conn.commit()
        removed = db.cleanup(self.conn, retention_days=35)
        self.assertEqual(removed["old_papers_removed"], 1)                  # the unsaved one is gone, the saved one stays
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM papers").fetchone()[0], 1)
        self.conn.execute("DELETE FROM subscribers")
        self.conn.commit()
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM saved").fetchone()[0], 0)

    def test_manage_api_and_privacy_page_know_about_saved_papers(self):
        mail = self._send_overflow_digest(n_papers=1, cap=1)
        import re
        token = re.search(r"/manage\?t=([^\"]+)", mail["html"]).group(1)
        j = self.client.get("/api/manage", headers={"Authorization": "Bearer " + token}).get_json()
        self.assertTrue(j["saved_url"].startswith("/saved/"))
        self.assertEqual(self.client.get(j["saved_url"]).status_code, 200)
        self.assertIn("Saved papers", self.client.get("/manage").data.decode())
        privacy = self.client.get("/privacy").data.decode()
        self.assertIn("The papers you save", privacy)
        self.assertIn("saved them", privacy)

    # ---- following authors ----
    JANE = {"id": "A5000001", "name": "Jane A. Smith", "hint": "University of Bath, UK"}

    def _follow(self, authors=None, include=(), **extra):
        """A confirmed, active alert that follows authors; returns its id."""
        self.subscribe(include=list(include), exclude=[], authors=authors if authors is not None else [self.JANE], **extra)
        self.confirm_last()
        return self.conn.execute("SELECT id FROM alerts ORDER BY id DESC").fetchone()[0]

    def _paper(self, i, **kw):
        base = dict(PAPERS[0], source_id=f"AU{i}", doi=f"10.1000/au.{i}", title=f"Unrelated paper number {i}", abstract="Nothing about the topic.")
        db.upsert_paper(self.conn, dict(base, **kw))
        self.conn.commit()

    def test_author_names_are_compared_loosely_but_not_carelessly(self):
        from margin import people
        p = people.parse
        self.assertEqual(p("Jane A. Smith"), ("smith", "ja"))
        self.assertEqual(p("Smith JA"), ("smith", "ja"))
        self.assertEqual(p("Smith, Jane"), ("smith", "j"))
        self.assertEqual(p("Zoë Müller-Ng"), ("mullerng", "z"))
        self.assertEqual(p("Jean-Pierre van der Berg"), ("berg", "jp"))
        self.assertEqual(p("van der Berg JP"), ("berg", "jp"))
        self.assertIsNone(p("Madonna"))
        self.assertIsNone(p(""))
        ok = people.same_person_maybe
        self.assertTrue(ok(p("Jane A. Smith"), p("Smith J")))
        self.assertTrue(ok(p("Jane A. Smith"), p("Smith JA")))
        self.assertFalse(ok(p("Jane A. Smith"), p("Smith JB")))       # a different middle initial is a different person
        self.assertFalse(ok(p("Jane A. Smith"), p("Smith K")))
        self.assertFalse(ok(p("Jane A. Smith"), p("Smyth J")))

    def test_openalex_gives_author_ids_and_author_search_is_parsed(self):
        from margin.sources import openalex
        w = {"id": "https://openalex.org/W1", "display_name": "T", "publication_date": "2026-01-01", "type": "article",
             "authorships": [{"author": {"id": "https://openalex.org/A5000001", "display_name": "Jane A. Smith"}},
                             {"author": {"id": None, "display_name": "No Id"}}]}
        got = openalex.normalise(w)
        self.assertEqual(got["author_ids"], ["A5000001"])
        self.assertEqual(got["authors"], ["Jane A. Smith", "No Id"])
        seen = {}
        def fake(url, params=None, **kw):
            seen.update(url=url, params=params)
            return json.dumps({"results": [{"id": "https://openalex.org/A5000001", "display_name": "Jane A. Smith", "hint": "Bath, UK", "works_count": 42},
                                           {"id": "https://openalex.org/I123", "display_name": "An institution"}, {"id": "bad"}]}).encode()
        out = openalex.search_authors("jane smith", "me@x.org", "KEY", http=fake)
        self.assertEqual(out, [{"id": "A5000001", "name": "Jane A. Smith", "hint": "Bath, UK", "works": 42}])
        self.assertTrue(seen["url"].endswith("/autocomplete/authors"))
        self.assertEqual((seen["params"]["q"], seen["params"]["api_key"]), ("jane smith", "KEY"))

    def test_an_exact_author_match_arrives_even_with_no_topic_and_is_labelled(self):
        aid = self._follow()
        self._paper(1, author_ids=["A5000001", "A9"], authors=["Jane A. Smith", "Bo Li"])
        self._paper(2, author_ids=["A777"], authors=["Someone Else"])
        self.assertEqual(db.run_matching(self.conn), 1)
        row = self.conn.execute("SELECT * FROM matches").fetchone()
        self.assertEqual((row["alert_id"], row["score"], row["via"]), (aid, db.AUTHOR_SCORE, "id:Jane A. Smith"))
        digest.send_due(self.conn, self.cfg, self.mailer, now=next_monday_8am())
        self.assertIn("By Jane A. Smith", self.mailer.sent[-1]["html"])
        self.assertNotIn("Possible match", self.mailer.sent[-1]["html"])

    def test_without_ids_the_name_is_a_possible_match_and_with_ids_it_is_not_used(self):
        self._follow()
        self._paper(1, authors=["Smith J", "Bo Li"])                                    # no IDs (e.g. PubMed): name fallback
        self._paper(2, authors=["Smith J"], author_ids=["A999"])                         # has IDs, none is Jane: the name is ignored
        self._paper(3, authors=["Smith K"])                                              # different initial
        self.assertEqual(db.run_matching(self.conn), 1)
        self.assertEqual(self.conn.execute("SELECT via FROM matches").fetchone()[0], "name:Jane A. Smith")
        digest.send_due(self.conn, self.cfg, self.mailer, now=next_monday_8am())
        self.assertIn("Possible match: by Jane A. Smith", self.mailer.sent[-1]["html"])

    def test_author_matches_obey_filters_but_not_leave_out_words(self):
        self._follow(include=[], sources=["pubmed"])                                     # only PubMed papers wanted
        self._paper(1, author_ids=["A5000001"], source="openalex")                       # wrong source: skipped
        self._paper(2, author_ids=["A5000001"], source="pubmed")
        self.assertEqual(db.run_matching(self.conn), 1)
        self.conn.execute("DELETE FROM matches"); self.conn.execute("UPDATE alerts SET exclude='[\"unrelated\"]', sources='[]'")
        self.conn.execute("UPDATE state SET value='0' WHERE key='matcher_last_paper_id'"); self.conn.commit()
        self.assertEqual(db.run_matching(self.conn), 2)                                  # "unrelated" is in both titles; authors still arrive

    def test_a_paper_matching_topic_and_author_is_one_match_with_the_author_label(self):
        self._follow(include=["crispr"])
        self._paper(1, title="A CRISPR paper", abstract="CRISPR editing", author_ids=["A5000001"])
        self.assertEqual(db.run_matching(self.conn), 1)
        row = self.conn.execute("SELECT score, via FROM matches").fetchone()
        self.assertEqual(row["via"], "id:Jane A. Smith")
        self.assertNotEqual(row["score"], db.AUTHOR_SCORE)                               # the topic score is kept

    def test_alerts_follow_only_papers_that_arrive_after_they_start(self):
        self._paper(1, author_ids=["A5000001"])
        self.conn.execute("UPDATE papers SET ingested_at='2000-01-01T00:00:00'"); self.conn.commit()
        self._follow()
        self.assertEqual(db.run_matching(self.conn), 0)

    def test_signing_up_to_follow_an_author_and_the_rules_around_it(self):
        r = self.client.post("/api/subscribe", json={"email": "a@b.co", "alert": {"include": [], "authors": []}})
        self.assertEqual(r.status_code, 400)                                             # needs a topic or an author
        bad = self.client.post("/api/subscribe", json={"email": "a@b.co", "alert": {"include": [], "authors": [{"id": "../x", "name": "Eve"}]}})
        self.assertEqual(bad.status_code, 400)
        many = [{"id": f"A{1000 + i}", "name": f"P {i}"} for i in range(11)]
        self.assertEqual(self.client.post("/api/subscribe", json={"email": "a@b.co", "alert": {"include": [], "authors": many}}).status_code, 400)
        aid = self._follow(authors=[self.JANE, self.JANE])                               # duplicates collapse
        row = self.conn.execute("SELECT name, authors FROM alerts WHERE id=?", (aid,)).fetchone()
        self.assertEqual(row["name"], "By Jane A. Smith")
        self.assertEqual(len(json.loads(row["authors"])), 1)

    def test_editing_authors_in_manage_and_the_alert_must_keep_something_to_follow(self):
        import re
        aid = self._follow(include=["crispr"])
        token = re.search(r"/manage\?t=([^\"&]+)", digest.confirm_email and self._manage_link())
        h = {"Authorization": "Bearer " + token.group(1)}
        got = self.client.get("/api/manage", headers=h).get_json()["alerts"][0]
        self.assertEqual(got["authors"][0]["id"], "A5000001")
        url = f"/api/manage/alerts/{aid}"
        self.assertEqual(self.client.patch(url, json={"authors": []}, headers=h).status_code, 200)       # topics remain
        self.assertEqual(self.client.patch(url, json={"include": []}, headers=h).status_code, 400)       # nothing left to follow
        out = self.client.patch(url, json={"include": [], "authors": [self.JANE]}, headers=h).get_json()
        self.assertEqual((out["include"], out["name"]), ([], "By Jane A. Smith"))

    def _manage_link(self):
        from margin.digest import link
        return f"/manage?t={link(self.cfg, 'manage', s=1)}"

    def test_author_search_endpoint_validates_caches_and_degrades(self):
        import margin.api as api
        calls = []
        def fake(q, mailto, key):
            calls.append(q)
            return [{"id": "A5000001", "name": "Jane A. Smith", "hint": "Bath", "works": 3}]
        real = api.search_authors
        api.search_authors = fake
        try:
            self.assertEqual(self.client.get("/api/authors?q=ja").get_json()["results"], [])        # too short: no OpenAlex call
            self.assertEqual(calls, [])
            first = self.client.get("/api/authors?q=Jane%20Smith").get_json()
            self.client.get("/api/authors?q=jane%20smith")
            self.assertEqual(first["results"][0]["id"], "A5000001")
            self.assertEqual(len(calls), 1)                                                          # the repeat came from the cache
            def boom(*a):
                raise OSError("down")
            api.search_authors = boom
            r = self.client.get("/api/authors?q=someone%20new")
            self.assertEqual((r.status_code, r.get_json()["results"], r.get_json()["unavailable"]), (200, [], True))
        finally:
            api.search_authors = real

    def test_a_slow_author_search_cannot_use_up_every_web_thread(self):
        import threading, time
        import margin.api as api
        gate = threading.Event()
        real = api.search_authors
        api.search_authors = lambda q, m, k: (gate.wait(5), [])[1]
        try:
            ts = [threading.Thread(target=lambda i=i: self.app.test_client().get(f"/api/authors?q=slow{i}x")) for i in range(3)]
            [x.start() for x in ts]
            time.sleep(0.5)
            t0 = time.time()
            r = self.client.get("/api/authors?q=fourth%20one")             # all 3 slots busy: answered at once, not queued
            self.assertTrue(r.get_json()["unavailable"])
            self.assertLess(time.time() - t0, 1)
            self.assertEqual(self.client.get("/").status_code, 200)
        finally:
            gate.set(); [x.join() for x in ts]
            api.search_authors = real

    # ---- rating from the web version of an email ----
    def _rate_fixture(self, titles):
        """Send a digest holding these paper titles; returns (all-token, {title: paper id})."""
        self.subscribe(include=["crispr"], exclude=[])
        self.confirm_last()
        for i, title in enumerate(titles):
            db.upsert_paper(self.conn, dict(PAPERS[0], source_id=f"RT{i}", doi=f"10.1000/rt.{i}", title=title, abstract=title))
        self.conn.commit()
        db.run_matching(self.conn)
        digest.send_due(self.conn, self.cfg, self.mailer, now=next_monday_8am())
        sent = self.conn.execute("SELECT DISTINCT sent_at FROM matches WHERE sent_at IS NOT NULL").fetchone()[0]
        ids = {r["title"]: r["id"] for r in self.conn.execute("SELECT id, title FROM papers WHERE source_id LIKE 'RT%'")}
        return tokens.sign({"t": "all", "a": 1, "b": sent}, "s3cret"), ids

    def _rate(self, tok, pid, v):
        return self.client.post("/api/rate", json={"t": tok, "p": pid, "v": v})

    def test_an_email_rating_link_opens_the_web_version_of_that_email(self):
        tok, ids = self._rate_fixture(["CRISPR alpha", "CRISPR beta"])
        pid = ids["CRISPR alpha"]
        r = self.client.get("/f/" + tokens.sign({"t": "fb", "a": 1, "p": pid, "v": "up"}, "s3cret"))
        self.assertEqual(r.status_code, 303)
        self.assertRegex(r.headers["Location"], rf"^/all/[^?]+\?r={pid}$")
        page = self.client.get(r.headers["Location"]).data.decode()
        self.assertIn("CRISPR beta", page)                                   # the rest of the email is right there
        self.assertRegex(page, rf'data-v="up" data-p="{pid}" aria-pressed="true"')   # and the vote just given is already ticked

    def test_rating_in_the_page_records_changes_clears_and_saves(self):
        tok, ids = self._rate_fixture(["CRISPR alpha", "CRISPR beta"])
        a, b = ids["CRISPR alpha"], ids["CRISPR beta"]
        self.assertEqual(self._rate(tok, a, "up").get_json()["ok"], True)
        self._rate(tok, a, "down")                                            # changed their mind: still one vote
        self._rate(tok, b, "up")
        votes = {r["paper_id"]: r["value"] for r in self.conn.execute("SELECT paper_id, value FROM feedback")}
        self.assertEqual(votes, {a: "down", b: "up"})
        self._rate(tok, a, "none")                                            # tapping a ticked button again undoes it
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM feedback WHERE paper_id=?", (a,)).fetchone()[0], 0)
        self._rate(tok, b, "save")
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM saved WHERE paper_id=?", (b,)).fetchone()[0], 1)
        self._rate(tok, b, "unsave")
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM saved").fetchone()[0], 0)

    def test_rating_refuses_bad_tokens_foreign_papers_and_odd_values(self):
        tok, ids = self._rate_fixture(["CRISPR alpha"])
        pid = ids["CRISPR alpha"]
        other, _ = db.upsert_paper(self.conn, dict(PAPERS[0], source_id="ELSE", doi="10.1/else", title="Not in this email"))
        self.conn.commit()
        self.assertEqual(self._rate("junk", pid, "up").status_code, 400)
        self.assertEqual(self._rate(tok, other, "up").status_code, 400)       # a paper that was not in this email
        self.assertEqual(self._rate(tok, pid, "delete").status_code, 400)
        self.assertEqual(self._rate(tok, "abc", "up").status_code, 400)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM feedback").fetchone()[0], 0)

    def test_repeated_poor_matches_suggest_a_leave_out_word_and_one_tap_adds_it(self):
        tok, ids = self._rate_fixture(["CRISPR zebrafish embryos", "CRISPR zebrafish larvae", "CRISPR zebrafish genome",
                                       "CRISPR human therapy", "CRISPR maize trial", "CRISPR yeast screen", "CRISPR mouse model",
                                       "CRISPR rice yield", "CRISPR bacteria phage", "CRISPR plant roots"])
        for t in ("CRISPR zebrafish embryos", "CRISPR zebrafish larvae"):
            self.assertEqual(self._rate(tok, ids[t], "down").get_json()["suggest"], [])      # two ratings: too early to say
        out = self._rate(tok, ids["CRISPR zebrafish genome"], "down").get_json()
        self.assertEqual(out["suggest"], ["zebrafish"])
        self.assertNotIn("crispr", out["suggest"])                            # the alert's own term is never suggested
        self.assertEqual(self.client.post("/api/rate/leave-out", json={"t": tok, "term": "maize"}).status_code, 400)   # not a suggested word
        self.assertEqual(self.client.post("/api/rate/leave-out", json={"t": tok, "term": "zebrafish"}).status_code, 200)
        self.assertIn("zebrafish", json.loads(self.conn.execute("SELECT exclude FROM alerts WHERE id=1").fetchone()[0]))
        self.assertEqual(self.client.post("/api/rate/leave-out", json={"t": tok, "term": "zebrafish"}).status_code, 400)  # already done

    def test_a_word_in_a_good_match_or_in_nearly_everything_is_never_suggested(self):
        tok, ids = self._rate_fixture(["CRISPR zebrafish alpha", "CRISPR zebrafish beta", "CRISPR zebrafish gamma",
                                       "CRISPR zebrafish delta", "CRISPR other thing"])
        self._rate(tok, ids["CRISPR zebrafish delta"], "up")                  # they liked a zebrafish paper
        for t in ("CRISPR zebrafish alpha", "CRISPR zebrafish beta", "CRISPR zebrafish gamma"):
            out = self._rate(tok, ids[t], "down").get_json()
        self.assertEqual(out["suggest"], [])

    def test_the_web_version_shows_votes_already_given(self):
        tok, ids = self._rate_fixture(["CRISPR alpha"])
        self._rate(tok, ids["CRISPR alpha"], "down")
        page = self.client.get(f"/all/{tok}").data.decode()
        self.assertIn(f'data-v="down" data-p="{ids["CRISPR alpha"]}" aria-pressed="true"', page)
        self.assertIn('data-v="up" data-p="%d" aria-pressed="false"' % ids["CRISPR alpha"], page)

    # ---- backups and disk safety ----
    def _bk_fixture(self):
        pid, _ = db.upsert_paper(self.conn, PAPERS[0])
        for i in range(30):
            db.upsert_paper(self.conn, dict(PAPERS[0], source_id=f"BK{i}", doi=f"10.1/bk{i}", title=f"Filler {i}", abstract="word " * 300))
        self.conn.commit()
        self.subscribe()
        self.confirm_last()
        self.conn.execute("INSERT INTO feedback(alert_id,paper_id,value,created_at) VALUES(1,?,?,?)", (pid, "up", db.now_iso()))
        self.conn.commit()
        return pid, os.path.join(self.tmp.name, "bk2")

    def test_a_backup_keeps_people_and_rated_papers_and_nothing_else(self):
        pid, d = self._bk_fixture()
        path = db.backup(self.conn, d)
        self.assertEqual(os.listdir(d), [os.path.basename(path)])                           # just the snapshot: no temporary files left
        snap = db.connect(path)
        self.assertEqual(snap.execute("SELECT COUNT(*) FROM subscribers").fetchone()[0], 1)
        self.assertEqual(snap.execute("SELECT COUNT(*) FROM alerts").fetchone()[0], 1)
        self.assertEqual([r[0] for r in snap.execute("SELECT id FROM papers")], [pid])      # only the paper someone rated
        self.assertEqual(snap.execute("SELECT COUNT(*) FROM feedback").fetchone()[0], 1)
        self.assertEqual(snap.execute("SELECT COUNT(*) FROM papers_fts WHERE papers_fts MATCH 'crispr'").fetchone()[0] >= 0, True)

    def test_a_failed_backup_leaves_nothing_behind_and_old_leftovers_are_swept(self):
        pid, d = self._bk_fixture()
        os.makedirs(d, exist_ok=True)
        open(os.path.join(d, "margin-data-20000101-000000.db.partial"), "w").write("x")
        real = db._BACKUP_TABLES
        db._BACKUP_TABLES = ("subscribers", "no_such_table")
        try:
            with self.assertRaises(Exception):
                db.backup(self.conn, d)
        finally:
            db._BACKUP_TABLES = real
        self.assertEqual([f for f in os.listdir(d) if "margin-data" in f], [])              # nothing, not even the old partial file
        good = db.backup(self.conn, d)
        self.assertTrue(os.path.exists(good))

    def test_an_oversized_leftover_snapshot_is_removed_after_a_good_one(self):
        pid, d = self._bk_fixture()
        os.makedirs(d, exist_ok=True)
        big = os.path.join(d, "margin-data-20200101-000000.db")
        with open(big, "wb") as f:
            f.truncate(300_000_000)                                                          # sparse file: looks like a half-finished full copy
        db.backup(self.conn, d, now=db.now_dt())
        self.assertFalse(os.path.exists(big))

    def test_a_full_disk_gives_a_plain_message_not_a_server_error(self):
        import sqlite3 as sq
        self.subscribe()
        self.confirm_last()
        pid, _ = db.upsert_paper(self.conn, PAPERS[0])
        self.conn.commit()
        import margin.api as api
        real = api.db.now_iso
        def boom():
            raise sq.OperationalError("database or disk is full")
        api.db.now_iso = boom
        try:
            r = self.client.get("/f/" + tokens.sign({"t": "fb", "a": 1, "p": pid, "v": "up"}, "s3cret"))
        finally:
            api.db.now_iso = real
        self.assertEqual(r.status_code, 503)
        self.assertIn(b"right now", r.data)

    # ---- "You might also like" ----
    LIKED = ["Marathon runners lactate threshold endurance training aerobic adaptation oxygen uptake",
             "Marathon training volume lactate threshold endurance aerobic adaptation oxygen uptake economy",
             "Marathon pacing lactate threshold endurance training aerobic capacity oxygen uptake"]
    SIMILAR = "Cyclists lactate threshold endurance training aerobic adaptation oxygen uptake capacity"

    def _suggest_fixture(self, likes=3, **alert):
        self.subscribe(include=["marathon"], exclude=[], **alert)
        self.confirm_last()
        self.conn.execute("UPDATE alerts SET activated_at='2000-01-01T00:00:00+00:00'")
        ids = []
        for i, title in enumerate(self.LIKED):
            pid, _ = db.upsert_paper(self.conn, dict(PAPERS[0], source_id=f"L{i}", doi=f"10.1/l{i}", title=title, abstract=title))
            ids.append(pid)
        self.conn.commit()
        db.run_matching(self.conn)
        digest.send_due(self.conn, self.cfg, self.mailer, now=next_monday_8am())
        for pid in ids[:likes]:
            self.conn.execute("INSERT INTO feedback(alert_id,paper_id,value,created_at) VALUES(1,?,?,?)", (pid, "up", db.now_iso()))
        self.conn.commit()

    def _next_week(self, extra=()):
        db.upsert_paper(self.conn, dict(PAPERS[0], source_id="N1", doi="10.1/n1", title="Marathon fuelling strategies", abstract="Marathon fuelling"))
        db.upsert_paper(self.conn, dict(PAPERS[0], source_id="S1", doi="10.1/s1", title=self.SIMILAR, abstract=self.SIMILAR))
        db.upsert_paper(self.conn, dict(PAPERS[0], source_id="Z1", doi="10.1/z1", title="Zebrafish embryo gene editing", abstract="Zebrafish embryo gene editing screen"))
        for e in extra:
            db.upsert_paper(self.conn, e)
        self.conn.commit()
        db.run_matching(self.conn)
        digest.send_due(self.conn, self.cfg, self.mailer, now=next_monday_8am() + timedelta(days=7))
        return self.mailer.sent[-1]

    def test_after_a_few_good_matches_the_email_adds_similar_papers_that_missed_the_keywords(self):
        self._suggest_fixture()
        html = self._next_week()["html"]
        self.assertIn("You might also like", html)
        self.assertIn(self.SIMILAR, html)
        self.assertNotIn("Zebrafish embryo", html)                                          # unrelated papers are never offered
        row = self.conn.execute("SELECT via, sent_at FROM matches m JOIN papers p ON p.id=m.paper_id WHERE p.source_id='S1'").fetchone()
        self.assertEqual(row["via"], "like:")
        self.assertIsNotNone(row["sent_at"])                                                # stored, so the web version can show and rate it
        self.assertRegex(html, r"/ml/[^\"]+")
        self.assertEqual(db.run_matching(self.conn), 0)

    def test_a_suggestion_is_never_repeated_and_needs_three_good_matches(self):
        self._suggest_fixture()
        self._next_week()
        db.upsert_paper(self.conn, dict(PAPERS[0], source_id="N2", doi="10.1/n2", title="Marathon recovery", abstract="Marathon recovery"))
        self.conn.commit()
        db.run_matching(self.conn)
        digest.send_due(self.conn, self.cfg, self.mailer, now=next_monday_8am() + timedelta(days=14))
        self.assertNotIn(self.SIMILAR, self.mailer.sent[-1]["html"])                        # already offered once
        self.setUp()
        self._suggest_fixture(likes=2)                                                      # only two Good matches: not enough to go on
        self.assertNotIn("You might also like", self._next_week()["html"])

    def test_suggestions_respect_the_alert_settings_and_the_off_switch(self):
        self._suggest_fixture()
        self.conn.execute("UPDATE alerts SET exclude='[\"cyclists\"]'")                       # leave-out words still apply
        self.conn.commit()
        self.assertNotIn("You might also like", self._next_week()["html"])
        self.conn.execute("UPDATE alerts SET exclude='[]'")
        self.conn.commit()
        tok = tokens.sign({"t": "ml", "a": 1}, "s3cret")
        self.assertIn(b"Stop these suggestions", self.client.get(f"/ml/{tok}").data)
        self.assertEqual(self.conn.execute("SELECT suggest_off FROM alerts").fetchone()[0], 0)    # a GET changes nothing
        self.client.post(f"/ml/{tok}", data={"off": "1"})
        self.assertEqual(self.conn.execute("SELECT suggest_off FROM alerts").fetchone()[0], 1)
        db.upsert_paper(self.conn, dict(PAPERS[0], source_id="N3", doi="10.1/n3", title="Marathon altitude", abstract="Marathon altitude"))
        self.conn.commit()
        db.run_matching(self.conn)
        digest.send_due(self.conn, self.cfg, self.mailer, now=next_monday_8am() + timedelta(days=14))
        self.assertNotIn("You might also like", self.mailer.sent[-1]["html"])
        self.client.post(f"/ml/{tok}", data={"off": "0"})                                    # and it can be turned back on
        self.assertEqual(self.conn.execute("SELECT suggest_off FROM alerts").fetchone()[0], 0)
        self.assertEqual(self.client.get("/ml/junk").status_code, 400)

    def test_suggested_papers_appear_on_the_web_version_labelled_and_ratable(self):
        self._suggest_fixture()
        self._next_week()
        sent = self.conn.execute("SELECT sent_at FROM matches m JOIN papers p ON p.id=m.paper_id WHERE p.source_id='S1'").fetchone()[0]
        tok = tokens.sign({"t": "all", "a": 1, "b": sent}, "s3cret")
        page = self.client.get(f"/all/{tok}").data.decode()
        self.assertIn(self.SIMILAR, page)
        self.assertIn("Suggested: similar to papers you rated Good match", page)
        pid = self.conn.execute("SELECT id FROM papers WHERE source_id='S1'").fetchone()[0]
        self.assertEqual(self.client.post("/api/rate", json={"t": tok, "p": pid, "v": "up"}).status_code, 200)

    def test_suggestions_do_not_count_as_papers_matched_in_the_scorecard(self):
        from margin import rank
        self._suggest_fixture()
        self._next_week()
        before = rank.feedback_stats(self.conn)[0]["sent"]
        n = self.conn.execute("SELECT COUNT(*) FROM matches WHERE sent_at IS NOT NULL").fetchone()[0]
        self.assertEqual(before, n - 1)                                                      # everything sent except the one suggestion

    # ---- starter topics and share links ----
    def test_every_starter_topic_is_valid_and_finds_a_plausible_paper(self):
        from margin import topics
        T = topics.load()
        self.assertGreaterEqual(len(T), 20)
        self.assertEqual(len({t["slug"] for t in T}), len(T))
        samples = {"acl-injury-rehabilitation": "Return to sport after anterior cruciate ligament reconstruction",
                   "tendinopathy": "Loading programmes for Achilles tendinopathy",
                   "low-back-pain": "Exercise therapy for chronic low back pain",
                   "concussion-in-sport": "Sport-related concussion recovery in adolescents",
                   "resistance-training": "Resistance training and muscle hypertrophy in older adults",
                   "high-intensity-interval-training": "HIIT versus continuous training for fitness",
                   "physical-activity-mental-health": "Physical activity and depression in adolescents",
                   "sedentary-behaviour": "Sedentary behaviour and mortality",
                   "female-athlete-health": "The menstrual cycle and performance in female athletes"}
        for tp in T:
            spec = AlertSpec.build(1, tp["include"], tp["exclude"])
            self.assertEqual(len(spec.include), len(tp["include"]), tp["slug"])        # every term is understood
            if tp["slug"] in samples:
                paper = {"title": samples[tp["slug"]], "abstract": "", "source": "pubmed", "is_oa": 1, "is_preprint": 0}
                self.assertTrue(Matcher([spec]).match(paper), tp["slug"])
            self.assertFalse(Matcher([spec]).match({"title": "Protein folding in yeast", "abstract": "", "source": "pubmed", "is_oa": 1, "is_preprint": 0}), tp["slug"])

    def test_topics_pages_sitemap_and_robots(self):
        from urllib.parse import urlparse, parse_qs
        r = self.client.get("/topics")
        self.assertEqual(r.status_code, 200)
        page = r.data.decode()
        self.assertIn("Tendinopathy", page)
        self.assertNotIn('content="noindex"', page)                                         # topic pages are meant to be found
        self.assertIn('rel="canonical"', page)
        self.assertIn("/?t=", page)
        t = self.client.get("/topics/tendinopathy")
        self.assertEqual(t.status_code, 200)
        self.assertIn("Get alerts on this topic", t.data.decode())
        self.assertEqual(self.client.get("/topics/not-a-topic").status_code, 404)
        self.assertEqual(self.client.get("/topics/..%2f..%2fetc").status_code, 404)
        sm = self.client.get("/sitemap.xml").data.decode()
        self.assertIn("/topics/tendinopathy", sm)
        self.assertEqual(self.client.get("/sitemap.xml").mimetype, "application/xml")
        robots = self.client.get("/robots.txt").data.decode()
        for path in ("/f/", "/manage", "/all/", "/saved/", "/api/"):
            self.assertIn("Disallow: " + path, robots)
        self.assertIn("Sitemap:", robots)

    def test_a_topic_page_shows_recent_papers_when_there_are_some(self):
        db.upsert_paper(self.conn, dict(PAPERS[0], source_id="TP1", doi="10.1/tp1", title="Eccentric loading for Achilles tendinopathy",
                                        abstract="tendinopathy trial", published=db.now_dt().date().isoformat()))
        self.conn.commit()
        page = self.client.get("/topics/tendinopathy").data.decode()
        self.assertIn("New in the last 30 days: 1 paper", page)
        self.assertIn("Eccentric loading for Achilles tendinopathy", page)

    def test_share_links_carry_only_the_search_and_open_the_form_prefilled(self):
        from margin import topics
        q = topics.share_query(['"Achilles tendon" AND pain', "tendinopathy"], ["review"], "daily")
        self.assertEqual(q, "t=%22Achilles+tendon%22+AND+pain&t=tendinopathy&x=review&f=daily")
        self.assertEqual(topics.share_query(["a"] * 30), "&".join(["t=a"] * 10))           # capped
        self.assertNotIn("f=", topics.share_query(["a"], frequency="hourly"))               # unknown values dropped
        self.subscribe(include=["marathon"], exclude=["review"], frequency="weekly")
        self.confirm_last()
        self.conn.execute("UPDATE alerts SET activated_at='2000-01-01T00:00:00+00:00'")
        db.upsert_paper(self.conn, dict(PAPERS[0], source_id="SH1", doi="10.1/sh1", title="Marathon pacing", abstract="Marathon pacing"))
        self.conn.commit()
        db.run_matching(self.conn)
        digest.send_due(self.conn, self.cfg, self.mailer, now=next_monday_8am())
        mail = self.mailer.sent[-1]
        self.assertIn("Know a colleague who", mail["html"])
        self.assertIn("/?t=marathon&amp;x=review&amp;f=weekly", mail["html"])
        self.assertIn("/?t=marathon&x=review&f=weekly", mail["text"])
        shared = [l for l in mail["text"].splitlines() if l.startswith("Share")][0]
        self.assertNotIn("@", shared)                                                       # nothing about the subscriber
        self.assertNotIn("/manage", shared)
        home = self.client.get("/").data.decode()
        self.assertIn('property="og:title"', home)
        self.assertIn('new URLSearchParams(location.search)', home)
        self.assertIn('id="share"', home)

    def test_the_public_pages_do_not_present_margin_as_one_field_only(self):
        home = self.client.get("/").data.decode()
        self.assertNotIn("movement science", home)
        self.assertIn("ready-made example topics", home)
        topics_page = self.client.get("/topics").data.decode()
        self.assertIn("works for any field", topics_page)
        self.assertNotIn("health and movement science", topics_page)
        self.assertIn("Other fields", topics_page)

    def test_a_read_timeout_from_a_source_is_retried_instead_of_aborting_the_pull(self):
        import io, urllib.request
        from unittest import mock
        from margin.sources import http as sh

        class Reply(io.BytesIO):
            def __enter__(self): return self
            def __exit__(self, *a): return False

        calls = []
        def flaky(req, timeout=None):
            calls.append(1)
            if len(calls) < 3:
                raise TimeoutError("The read operation timed out")
            return Reply(b"ok")
        with mock.patch.object(urllib.request, "urlopen", flaky), mock.patch.object(sh.time, "sleep", lambda s: None):
            self.assertEqual(sh.get("https://example.org/x"), b"ok")
        self.assertEqual(len(calls), 3)
        calls.clear()
        def always(req, timeout=None):
            calls.append(1)
            raise TimeoutError("The read operation timed out")
        with mock.patch.object(urllib.request, "urlopen", always), mock.patch.object(sh.time, "sleep", lambda s: None):
            with self.assertRaises(TimeoutError):
                sh.get("https://example.org/x", retries=3)                      # still gives up eventually, and says why
        self.assertEqual(len(calls), 3)

    def test_the_site_has_an_icon_on_every_kind_of_page(self):
        for path, mime in (("/favicon.svg", "image/svg+xml"), ("/favicon.ico", "image/vnd.microsoft.icon"), ("/apple-touch-icon.png", "image/png")):
            r = self.client.get(path)
            self.assertEqual(r.status_code, 200, path)
            self.assertIn(r.mimetype, (mime, "image/x-icon"), path)
            self.assertIn("max-age", r.headers["Cache-Control"])
            self.assertGreater(len(r.data), 200)
        self.assertEqual(self.client.get("/favicon.ico").data[:4], b"\x00\x00\x01\x00")          # a real .ico file
        self.assertEqual(self.client.get("/apple-touch-icon.png").data[:8], b"\x89PNG\r\n\x1a\n")
        for path in ("/", "/manage", "/privacy", "/topics", "/topics/tendinopathy", "/unsubscribe/junk", "/all/junk"):
            page = self.client.get(path).data.decode()
            self.assertIn('rel="icon" href="/favicon.svg"', page, path)
            self.assertIn('rel="apple-touch-icon"', page, path)

    def test_preview_includes_papers_by_followed_authors(self):
        self._paper(1, author_ids=["A5000001"], published=db.now_dt().date().isoformat())
        self._paper(2, author_ids=["A1"], published=db.now_dt().date().isoformat())
        r = self.client.post("/api/preview", json={"include": [], "authors": [self.JANE]}).get_json()
        self.assertEqual(r["count"], 1)
        self.assertEqual(r["papers"][0]["by"], "Jane A. Smith")

    def test_the_same_paper_seen_later_by_openalex_gains_its_author_ids(self):
        pubmed = dict(PAPERS[0], source="pubmed", source_id="P1", doi="10.1000/m.1")
        oa = dict(PAPERS[0], source="openalex", source_id="W1", doi="10.1000/M.1", author_ids=["A5000001"])
        pid, _ = db.upsert_paper(self.conn, pubmed)
        db.upsert_paper(self.conn, oa)
        self.assertEqual(self.conn.execute("SELECT author_ids FROM papers WHERE id=?", (pid,)).fetchone()[0], '["A5000001"]')

    def test_older_databases_gain_the_author_columns(self):
        import sqlite3
        path = os.path.join(self.tmp.name, "older.db")
        c = sqlite3.connect(path)
        c.executescript("CREATE TABLE subscribers(id INTEGER PRIMARY KEY, email TEXT, created_at TEXT, confirmed_at TEXT, consent_text TEXT, unsubscribed_at TEXT);"
                        "CREATE TABLE papers(id INTEGER PRIMARY KEY, doi TEXT, source TEXT, source_id TEXT, title TEXT, abstract TEXT, authors TEXT, venue TEXT, published TEXT, url TEXT, is_oa INT, is_preprint INT, ingested_at TEXT);"
                        "CREATE TABLE alerts(id INTEGER PRIMARY KEY, subscriber_id INT, name TEXT, include TEXT, exclude TEXT, sources TEXT, oa_only INT, preprints INT, frequency TEXT, status TEXT, created_at TEXT, activated_at TEXT, last_sent_at TEXT);"
                        "CREATE TABLE matches(alert_id INT, paper_id INT, score INT, created_at TEXT, sent_at TEXT, PRIMARY KEY(alert_id, paper_id));")
        c.commit(); c.close()
        conn = db.connect(path)
        for table, col in (("papers", "author_ids"), ("alerts", "authors"), ("matches", "via"), ("subscribers", "ads_off")):
            self.assertIn(col, {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")})
        conn.close()

    def test_the_sign_up_and_manage_pages_offer_author_search(self):
        for path in ("/", "/manage"):
            page = self.client.get(path).data.decode()
            self.assertIn("/api/authors?q=", page)
            self.assertIn("Stop following", page)
        self.assertIn("Pick an author, or search a topic / keyword", self.client.get("/").data.decode())

    def test_default_emails_show_at_most_ten_papers_per_alert(self):
        self.assertEqual(self.cfg.max_per_alert, 10)

class HighlightTests(unittest.TestCase):
    def test_whole_words_only_and_no_markup_damage(self):
        from margin import digest as d
        out = d._highlight("chronic low back pain; BFRT allows low-load exercise, blood flow", {"low", "back", "pain"})
        self.assertIn("allows low-load", out.replace('<span style="background:#FFE98A">low</span>', "low"))
        self.assertNotIn("al<span", out)
        self.assertNotIn("fl<span", out)
        self.assertEqual(out.count("<span"), 4)          # low, back, pain, and the hyphenated 'low'
        self.assertEqual(out.count("background"), out.count("<span"))   # 'back' never marked inside 'background'


class SourcesPageTests(unittest.TestCase):
    def test_sources_page_has_credits_and_is_in_the_sitemap(self):
        from margin.api import create_app
        from margin.config import Config
        import tempfile, os
        d = tempfile.mkdtemp()
        app = create_app(Config(db_path=os.path.join(d, "t.db"), base_url="https://x.test", operator="Op", contact_email="a@b.test"))
        c = app.test_client()
        body = c.get("/sources").data.decode()
        for needle in ("OpenAlex", "PubMed", "National Library of Medicine", "Europe PMC", "Thank you to arXiv for use of its open access interoperability", "not endorsed"):
            self.assertIn(needle, body)
        self.assertIn("https://x.test/sources", c.get("/sitemap.xml").data.decode())


if __name__ == "__main__":
    unittest.main()

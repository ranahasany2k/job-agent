"""End-to-end run: source -> dedup/persist -> pick best new companies -> research -> debate -> draft.
Never sends email. Usage:
    python -m outreach.pipeline run --max-new 8
    python -m outreach.pipeline run --sources yc,hn_launch --max-new 3 --min-fit 50
    python -m outreach.pipeline source-only
"""
from __future__ import annotations

import argparse
import io
import logging
import sys
import traceback
from concurrent.futures import ThreadPoolExecutor, as_completed

from . import db, followups, research, sources
from .agents import grounding_flags, run_debate, signature
from .llm import available_backend
from .settings import LLM_WORKERS, LOG_DIR

log = logging.getLogger("outreach.pipeline")

# Companies pitched by the legacy (v1) system: never pitch them again automatically.
LEGACY_CONTACTED = {
    "textsidekick.com": "Sidekick", "alfred.co.uk": "Alfred", "gettireswing.com": "Tire Swing",
    "pingdream.com": "Dream", "kita.ai": "Kita",
}


def _setup_logging(buf: io.StringIO) -> None:
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s", "%H:%M:%S")
    for h in (logging.StreamHandler(sys.stdout), logging.StreamHandler(buf),
              logging.FileHandler(LOG_DIR / "pipeline.log", encoding="utf-8")):
        h.setFormatter(fmt)
        root.addHandler(h)


def seed_legacy() -> None:
    for dom, name in LEGACY_CONTACTED.items():
        cid, new = db.upsert_company({"source": "legacy_v1", "name": name, "website": f"https://{dom}", "fit_score": 0})
        if new:
            db.set_status(cid, "do_not_contact", "already pitched by legacy v1 system")


def process_company(cid: int) -> str:
    company = db.get_company(cid)
    assert company is not None
    name = company["name"]
    try:
        log.info("researching %s (%s)", name, company.get("website"))
        res = research.research_site(company["website"])
        with db.connect() as c:
            c.execute("DELETE FROM debate_turns WHERE company_id=?", (cid,))
            c.execute(
                """INSERT OR REPLACE INTO research (company_id, fetched_at, site_ok, site_summary, site_issues, emails, error)
                   VALUES (?,?,?,?,?,?,?)""",
                (cid, db.now(), int(res["site_ok"]), db.jdump(res["summary"]), db.jdump(res["issues"]),
                 db.jdump(res["emails"]), res["error"]),
            )
        if not res["site_ok"]:
            db.set_status(cid, "skipped", f"site research failed: {res['error']}")
            return "skipped"
        db.set_status(cid, "researched")

        def on_turn(rnd: int, speaker: str, content: dict) -> None:
            with db.connect() as c:
                c.execute("INSERT INTO debate_turns (company_id, round, speaker, content, created_at) VALUES (?,?,?,?,?)",
                          (cid, rnd, speaker, db.jdump(content), db.now()))

        out = run_debate(company, res, on_turn)
        with db.connect() as c:
            c.execute("UPDATE research SET analysis=? WHERE company_id=?", (db.jdump(out["analysis"]), cid))
        if out["draft"] is None:
            db.set_status(cid, "skipped", "analyst: " + str(out["analysis"].get("skip_reason") or "not a fit")[:200])
            return "skipped"
        if followups.li_pitch_pending(cid):
            db.set_status(cid, "researched", "LinkedIn pitch pending; no email pitch drafted")
            return "skipped"
        d = out["draft"]
        body = (d.get("body") or "").rstrip() + "\n\nBest regards,\n" + signature()
        flags = grounding_flags(d.get("body") or "", d.get("subject") or "", company, res)
        recipient = res["emails"][0] if res["emails"] else None
        with db.connect() as c:
            c.execute("DELETE FROM drafts WHERE company_id=? AND status='draft'", (cid,))
            c.execute(
                """INSERT INTO drafts (company_id, recipient, subject, body, critic_score, grounding_flags, llm_backend,
                   status, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)""",
                (cid, recipient, d.get("subject"), body, out["critic_score"], db.jdump(flags), out["backend"], "draft",
                 db.now(), db.now()),
            )
        db.set_status(cid, "drafted" if recipient else "needs_contact",
                      None if recipient else "no public email found; add a recipient in the dashboard")
        log.info("drafted %s (critic=%s, flags=%d, recipient=%s)", name, out["critic_score"], len(flags), recipient or "-")
        return "drafted"
    except Exception as e:
        log.error("error processing %s: %s\n%s", name, e, traceback.format_exc())
        db.set_status(cid, "error", f"{type(e).__name__}: {e}"[:300])
        return "error"


def run(source_names: list[str] | None, max_new: int, min_fit: int, do_research: bool = True) -> dict:
    db.init_db()
    buf = io.StringIO()
    _setup_logging(buf)
    with db.connect() as c:
        # Release companies left 'processing' by a crashed run (older than 2h), and mark such runs as aborted.
        c.execute("UPDATE runs SET status='aborted' WHERE status='running' AND started_at < strftime('%Y-%m-%dT%H:%M:%S', 'now', '-2 hours')")
        c.execute("""UPDATE companies SET status='new', status_note='released after stale run' WHERE status='processing'
                     AND updated_at < strftime('%Y-%m-%dT%H:%M:%S', 'now', '-2 hours')""")
        run_id = c.execute("INSERT INTO runs (started_at, status) VALUES (?, 'running')", (db.now(),)).lastrowid
    stats: dict = {"llm_backend": available_backend()}
    status = "ok"
    try:
        seed_legacy()
        with db.connect() as c:
            sources.KNOWN_SLUGS.update(db.slugify(r[0]) for r in c.execute("SELECT name FROM companies"))
        leads, src_stats = sources.collect(source_names)
        stats["sources"] = src_stats
        new_count = 0
        for lead in leads:
            try:
                _, is_new = db.upsert_company(lead)
                new_count += int(is_new)
            except Exception as e:
                log.warning("could not store lead %s: %s", lead.get("name"), e)
        stats["leads_seen"] = len(leads)
        stats["new_companies"] = new_count
        log.info("sourced %d leads, %d new companies", len(leads), new_count)

        if do_research and max_new > 0:
            with db.connect() as c:  # select + claim atomically so concurrent runs never pick the same company
                rows = c.execute(
                    """SELECT id FROM companies WHERE status='new' AND website IS NOT NULL AND website<>''
                       AND fit_score>=? ORDER BY fit_score DESC, COALESCE(launched_at,'') DESC LIMIT ?""",
                    (min_fit, max_new),
                ).fetchall()
                ids = [r["id"] for r in rows]
                c.executemany("UPDATE companies SET status='processing', status_note=?, updated_at=? WHERE id=?",
                              [(f"run {run_id}", db.now(), i) for i in ids])
            log.info("processing %d companies (fit >= %d) with %d workers", len(ids), min_fit, LLM_WORKERS)
            results: dict[str, int] = {}
            with ThreadPoolExecutor(max_workers=max(1, LLM_WORKERS)) as ex:
                for fut in as_completed([ex.submit(process_company, i) for i in ids]):
                    r = fut.result()
                    results[r] = results.get(r, 0) + 1
            stats["processed"] = results
    except Exception as e:
        status = "error"
        stats["error"] = f"{type(e).__name__}: {e}"
        log.error("run failed: %s\n%s", e, traceback.format_exc())
    finally:
        with db.connect() as c:
            c.execute("UPDATE runs SET finished_at=?, status=?, stats=?, log=? WHERE id=?",
                      (db.now(), status, db.jdump(stats), buf.getvalue()[-20000:], run_id))
    log.info("run %s finished: %s", run_id, stats)
    return stats


def ran_today() -> bool:
    """True if a run started today (local time) that finished ok or is still running."""
    from datetime import datetime
    db.init_db()
    today = datetime.now().astimezone().date()
    with db.connect() as c:
        rows = c.execute("SELECT started_at FROM runs WHERE status IN ('ok','running') ORDER BY id DESC LIMIT 20").fetchall()
    for (ts,) in rows:
        try:
            if datetime.fromisoformat(ts).astimezone().date() == today:
                return True
        except (TypeError, ValueError):
            continue
    return False


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="outreach.pipeline")
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run", help="source + research + debate + draft (never sends)")
    r.add_argument("--sources", default="all", help="comma list: " + ",".join(sources.SOURCES))
    r.add_argument("--max-new", type=int, default=8, help="max new companies to research per run")
    r.add_argument("--min-fit", type=int, default=45)
    r.add_argument("--once-per-day", action="store_true", help="skip if a run already happened today (scheduled use)")
    s = sub.add_parser("source-only", help="only discover + store companies")
    s.add_argument("--sources", default="all")
    a = ap.parse_args(argv)
    names = None if a.sources == "all" else [x.strip() for x in a.sources.split(",") if x.strip()]
    if a.cmd == "run" and a.once_per_day and ran_today():
        print("outreach: already ran today, skipping")
        return 0
    if a.cmd == "run":
        st = run(names, a.max_new, a.min_fit)
    else:
        st = run(names, 0, 100, do_research=False)
    return 0 if "error" not in st else 1


if __name__ == "__main__":
    sys.exit(main())

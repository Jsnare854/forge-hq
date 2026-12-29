"""Command line entry points used by the GitHub Actions workflow.

  python -m forge draft [--seed "..."]         agents research, design, illustrate and create Printify drafts
  python -m forge file-issues                   turn new drafts into approval issues
  python -m forge publish --issue N --actor U   publish one approved issue to Etsy
  python -m forge cleanup --issue N             remove the Printify draft of a rejected (closed) issue
  python -m forge check                         verify Printify, Etsy, Claude and Ideogram setup
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import sys

from . import compliance
from .config import ROOT, load_config, secret
from .spec import SHIRTS, format_issue, parse_issue, phrase

DRAFTS = ROOT / "drafts"
PENDING = DRAFTS / "pending.json"


def summary(text: str):
    print(text)
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a", encoding="utf-8") as f:
            f.write(text + "\n")


def _slug(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")[:40] or "design"


def next_seed(cfg: dict, hist=None) -> str:
    path = ROOT / cfg["drafting"].get("seeds_file", "seeds.txt")
    seeds = [l.strip() for l in path.read_text(encoding="utf-8").splitlines() if l.strip() and not l.startswith("#")]
    if not seeds:
        raise SystemExit("seeds.txt is empty. Add at least one seed idea.")
    if hist is not None:
        return hist.next_seed(seeds)
    return seeds[dt.date.today().toordinal() % len(seeds)]


# ---------------- draft ----------------

MAX_BLEND = 0.30  # reject art when more than this share of it disappears into the fabric (navy text on black is ~37%)


def make_artwork(L: dict, cfg: dict, ideogram, review_fn, log=print) -> tuple[bytes, bytes]:
    """Returns (print_png, preview_png). Illustrated designs go through Ideogram + Art Director,
    falling back to the typography renderer if no candidate passes."""
    from .illustrator import best_shirt, build_prompt, preview, to_print_canvas
    from .spec import luminance
    from .render import render_mockup, render_print

    icfg = cfg.get("illustrator", {})
    if L.get("mode") == "illustrated" and ideogram:
        expected = " ".join(l["text"] for l in L["spec"]["lines"])
        prompt = build_prompt(L.get("art_prompt", ""), L["spec"]["lines"], L["spec"]["shirt"])
        for attempt in range(int(icfg.get("attempts", 2))):
            try:
                imgs = ideogram.generate(prompt, n=int(icfg.get("candidates", 2)), speed=icfg.get("speed", "DEFAULT"), upscale=icfg.get("upscale", "X2"))
            except Exception as e:
                if getattr(e, "fatal", False):
                    raise
                log(f"  ILLUSTRATOR failed: {e}")
                L["art_failure"] = f"Illustrator error: {str(e)[:200]}"
                break
            if not imgs:
                continue
            # Judge each image on the fabric it actually works on, not the one the Designer imagined.
            fits = [best_shirt(i, L["spec"]["shirt"], SHIRTS) for i in imgs]
            previews = [preview(i, SHIRTS[f[0]]) for i, f in zip(imgs, fits)]
            for n_, (shirt_, weak_) in enumerate(fits):
                log(f"  CONTRAST option {n_}: best on {shirt_} ({weak_:.0%} of the art blends in)")
            try:
                verdict = review_fn(previews, expected, L["niche"])
            except Exception as e:
                log(f"  ART DIRECTOR failed: {e}")
                verdict = {"best": None, "scores": [], "notes": str(e)}
            log(f"  ART DIRECTOR scores {verdict['scores']} → {'option ' + str(verdict['best']) if verdict['best'] is not None else 'rejected'} ({verdict['notes']})")
            best = verdict["best"]
            if best is not None and fits[best][1] > MAX_BLEND:
                log(f"  CONTRAST rejected option {best}: {fits[best][1]:.0%} of the art blends into the fabric")
                best = None
            if best is not None:
                verdict["best"] = best
                shirt_ = fits[best][0]
                L["spec"]["shirt"] = shirt_
                L["spec"]["ink"] = "#f4f4f1" if luminance(SHIRTS[shirt_]) < 0.5 else "#1a1a1a"
                L["art_notes"] = f"Art Director: {verdict['notes']} (scores {verdict['scores']})"
                return to_print_canvas(imgs[verdict["best"]]), previews[verdict["best"]]
        if icfg.get("require_art", True):
            return None, None
        L["mode"] = "type"
        L.setdefault("flags", []).append({"bad": False, "kind": "art", "msg": "Illustrations didn't pass the Art Director, so this uses a typography layout instead."})
    return render_print(L["spec"]), render_mockup(L["spec"])


def crew_log(text: str, gh=None):
    """Append a line to the pinned 'Crew log' issue so you can see every scheduled run at a glance."""
    try:
        from .github_queue import GitHub
        gh = gh or GitHub()
        gh.crew_log(text)
    except SystemExit:
        pass
    except Exception as e:
        print(f"(crew log not updated: {e})")


def _shop_name(cfg, pf) -> str:
    name = (cfg["drafting"].get("etsy_shop_name") or "").strip()
    if name or not pf:
        return name
    try:
        from .printify import pick_shop
        return str(pick_shop(pf.shops(), cfg["printify"].get("shop_id")).get("title", ""))
    except Exception:
        return ""


SECRETS_PATH = "Settings → Secrets and variables → Actions"


def claude_problem(e: Exception) -> str:
    """Plain-English fix for Claude API errors that stop every run (bad key, no credits, retired model); '' otherwise."""
    if "anthropic" not in type(e).__module__:
        return ""
    status, text = getattr(e, "status_code", None), str(e).lower()
    if status in (401, 403):
        return (f"Anthropic rejected ANTHROPIC_API_KEY ({status}). Make a new key at console.anthropic.com → API Keys, "
                f"then paste it into the ANTHROPIC_API_KEY secret on GitHub ({SECRETS_PATH}).")
    if status == 400 and "credit balance" in text:
        return "the Anthropic account is out of credits. Add credits at console.anthropic.com → Billing."
    if status == 404 and "model" in text:
        return "the Claude model in config.yaml (`model`) isn't available to this key. Change it to a current model."
    return ""


def _labels(issue: dict) -> set:
    return {l["name"] if isinstance(l, dict) else l for l in issue.get("labels", [])}


def _illustrator_on(cfg) -> bool:
    return bool(cfg.get("illustrator", {}).get("enabled", True))


def _illustrator(cfg):
    """The Ideogram client, or False when the illustrator is off: illustrator.enabled is false, or no IDEOGRAM_API_KEY."""
    if not _illustrator_on(cfg):
        return False
    key = secret("IDEOGRAM_API_KEY", required=False)
    if not key:
        return False
    from .illustrator import Ideogram
    return Ideogram(key)


def find_etsy_shop(pf, etsy, shop_id, max_pages: int = 20) -> dict:
    """Find the real Etsy shop through a product Printify has already published there.

    The Printify store title (e.g. "My new store") is not the Etsy shop name, so guessing from it can read
    someone else's shop. A published product carries its Etsy listing ID, and the listing names its shop.
    Returns what could be read: products, published, listing_id, listing_url, listing_state, shop_name, ..."""
    found = {"products": 0, "published": 0}
    first = None
    for page in range(1, max_pages + 1):
        data = pf.products(shop_id, page=page, limit=50) or {}
        items = data.get("data") or []
        found["products"] += len(items)
        for p in items:
            ext = p.get("external") or {}
            lid = str(ext.get("id") or "")
            if not lid.isdigit():
                m = re.search(r"/listing/(\d+)", str(ext.get("handle") or ""))
                lid = m.group(1) if m else ""
            if lid:
                found["published"] += 1
                first = first or (lid, ext.get("handle"), p.get("title"))
        if not items or page >= int(data.get("last_page") or 1):
            break
    if not first:
        return found
    lid, handle, title = first
    found.update(listing_id=lid, listing_title=title,
                 listing_url=handle if str(handle or "").startswith("http") else f"https://www.etsy.com/listing/{lid}")
    try:
        listing = etsy.listing(lid)
        found["listing_state"] = listing.get("state")
        if listing.get("shop_id"):
            shop = etsy.shop(listing["shop_id"])
            found.update(shop_name=shop.get("shop_name"), shop_url=shop.get("url"),
                         active_listings=shop.get("listing_active_count"), sales=shop.get("transaction_sold_count"))
    except Exception as e:
        found["error"] = str(e)[:200]
    return found


def cmd_draft(args, cfg, ask=None, etsy=None, ideogram=None, review_fn=None, pf=None, gh=None) -> list[dict]:
    from .agents import run_pipeline
    from .performance import compact as perf_compact, shop_performance
    from .artdirector import review
    from .etsy import Etsy
    from .printify import Printify, create_draft, mockup_urls, resolve_catalog
    from .products import adapt, profiles

    # Start every run with an empty queue file. The workflow commits drafts/ after this step, so the reset is
    # saved even when the run stops early, and old drafts can never be filed twice.
    DRAFTS.mkdir(parents=True, exist_ok=True)
    PENDING.write_text("[]")
    if getattr(args, "auto", False):
        limit = int(cfg["drafting"].get("max_pending_drafts", 15))
        try:
            from .github_queue import GitHub
            waiting = (gh or GitHub()).count_open("draft")
        except Exception as e:
            waiting = 0
            print(f"Couldn't count waiting drafts ({e}); running anyway.")
        if waiting >= limit:
            msg = f"⏸️ Paused: {waiting} drafts are already waiting for you (limit {limit}). Approve or close some and the crew picks back up next run."
            summary(msg)
            crew_log(msg, gh)
            return []
    from .history import History, similar
    hist = History(DRAFTS / "history.json")
    seed = (getattr(args, "seed", "") or "").strip() or next_seed(cfg, hist)
    if etsy is None:
        key = secret("ETSY_API_KEY", required=False)
        etsy = Etsy(key) if key else False
    if ideogram is None:
        ideogram = _illustrator(cfg)
    cfg["drafting"]["illustrated"] = bool(ideogram)
    if not ideogram and cfg.get("illustrator", {}).get("require_art", True):
        if not _illustrator_on(cfg):
            msg = ("🛑 Not drafting: illustrator.enabled is false in config.yaml while require_art is on. "
                   "Set require_art to false for typography-only designs, or turn the illustrator back on.")
        else:
            msg = ("🛑 Not drafting: the illustrator is off because IDEOGRAM_API_KEY isn't reaching the crew. "
                   "Check the secret exists (Settings → Secrets → Actions) and that forge.yml passes it to the draft job. "
                   "No plain-text designs get filed while require_art is on.")
        summary(msg)
        crew_log(msg, gh)
        return []
    if review_fn is None:
        review_fn = lambda prev, text, niche: review(prev, text, niche, cfg["model"])
    if pf is None:
        tok = secret("PRINTIFY_API_TOKEN", required=False)
        pf = Printify(tok) if tok else False
    perf = shop_performance(etsy or None, _shop_name(cfg, pf)) if etsy else None
    kw = {"ask": ask} if ask else {}
    try:
        briefs, listings, report = run_pipeline(seed, cfg, etsy=etsy or None, perf_text=perf_compact(perf), history=hist, **kw)
    except Exception as e:
        hint = claude_problem(e)
        if not hint:
            raise
        msg = f"🛑 Stopped before drafting: {hint}"
        summary(msg)
        crew_log(msg, gh)
        raise SystemExit(1)

    profs = profiles(cfg)
    cats = {}
    if pf and cfg["printify"].get("draft_products", True):
        try:
            shops, bps = pf.shops(), pf.blueprints()
            for prof in profs:
                try:
                    cats[prof["key"]] = resolve_catalog(pf, cfg["printify"], prof, blueprints=bps, shops=shops)
                except Exception as e:
                    summary(f"⚠️ {prof.get('name', prof['key'])} skipped: {e}")
        except Exception as e:
            summary(f"⚠️ Printify drafts skipped: {e}")

    stamp = dt.datetime.utcnow().strftime("%Y%m%d-%H%M")
    DRAFTS.mkdir(parents=True, exist_ok=True)
    if report:
        (DRAFTS / f"radar-{stamp}.json").write_text(json.dumps({"seed": seed, "report": report}, indent=1))
    pending = []
    dropped = []
    fatal_stop = False
    for i, L in enumerate(listings, 1):
        did = f"{stamp}-{i:02d}-{_slug(phrase(L['spec']))}"
        print(f"DESIGN {i}/{len(listings)}  {L['niche']}: {phrase(L['spec'])}  [{L['mode']}]")
        if hist.is_repeat(phrase(L["spec"])) or any(similar(phrase(L["spec"]), phrase(o["spec"])) for o in listings[: i - 1] if o.get("draft_id")):
            print("  DROPPED: too similar to a design the crew already made.")
            dropped.append(phrase(L["spec"]))
            continue
        try:
            png, prev = make_artwork(L, cfg, ideogram, review_fn)
        except Exception as e:
            if not getattr(e, "fatal", False):
                raise
            hint = {402: "Ideogram is out of API credits. Add a payment method and credits on Ideogram's API page.",
                    401: "Ideogram rejected the API key. Check the IDEOGRAM_API_KEY secret.",
                    403: "Ideogram refused this key. Check the API key and account."}.get(e.status, str(e))
            msg = f"🛑 Stopped: {hint} ({e.status}). {len(pending)} designs were finished before this."
            summary(msg)
            crew_log(msg, gh)
            fatal_stop = True
            break
        if png is None:
            print(f"  DROPPED: {L.get('art_failure') or 'no artwork passed the Art Director'}, so this design isn't filed.")
            dropped.append(phrase(L["spec"]))
            continue
        folder = DRAFTS / did
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "print.png").write_bytes(png)
        (folder / "mockup.png").write_bytes(prev)
        L["draft_id"] = did
        L["products"] = {}
        image_id = None
        for prof in profs:
            key = prof["key"]
            PL = adapt(L, prof)
            entry = {"name": prof.get("name", key), "price": PL["price"], "on": True, "product_id": "", "mockups": [], "colors": []}
            if key in cats and L.get("risk") != "high":
                try:
                    res = create_draft(pf, cats[key], PL, image_id or png, prof, f"forge-{did}.png")
                    image_id = res["image_id"]
                    entry.update(product_id=res["product"]["id"], colors=res["colors"], mockups=mockup_urls(res["product"]))
                    print(f"  PRINTIFY {entry['name']}: draft {entry['product_id']} ({', '.join(res['colors']) or 'n/a'})")
                except Exception as e:
                    print(f"  PRINTIFY {entry['name']} failed: {e}")
            L["products"][key] = entry
        first = next((p for p in L["products"].values() if p["mockups"]), None)
        if first:
            L["mockups"] = first["mockups"]
        (folder / "listing.json").write_text(json.dumps(L, indent=2))
        pending.append(did)
        hist.add(seed, L["niche"], phrase(L["spec"]), L.get("art_style", ""))
    PENDING.write_text(json.dumps(pending, indent=2))
    hist.save()

    summary(f"## Forge HQ draft run\n**Seed:** {seed}  ·  **Live Etsy data:** {'yes' if etsy else 'no'}  ·  **Illustrator:** {'on' if ideogram else ('off in config.yaml (typography-only)' if not _illustrator_on(cfg) else 'off (add IDEOGRAM_API_KEY)')}\n")
    if report:
        summary("### Trend Radar\n| Search | Active listings | New with traction | Median price |\n|---|---|---|---|")
        for r in report:
            summary(f"| {r['query']} | {r['active_listings']:,} | {r['new_listings_with_traction']} | ${r['median_price']} |")
    if perf:
        summary(f"\n**Learning loop:** {perf['active']} live listings read from {perf['shop']}; {len(perf['winners'])} working, {len(perf['duds'])} not.")
    summary("\n### Opportunities picked\n| Niche | Demand | Low comp | Passion | Why |\n|---|---|---|---|---|")
    for b in briefs:
        summary(f"| {b['niche']} | {b.get('demand','')} | {b.get('competition','')} | {b.get('passion','')} | {b.get('why','')} |")
    kept = [L for L in listings if L.get("draft_id")]
    if fatal_stop:
        return kept
    summary(f"\n**{len(kept)} drafts** ready for review ({len(profs)} products each)." + (f" {len(dropped)} dropped (art failed review or too similar to earlier designs)." if dropped else ""))
    crew_log(f"✅ Drafted {len(kept)} designs × {len(profs)} products. Seed: {seed}." + (f" Dropped {len(dropped)} (art failed review or was a repeat)." if dropped else ""), gh)
    return kept


# ---------------- file issues ----------------

def _draft_id(body: str) -> str:
    m = re.search(r"<!-- forge:draft=(\S+) product=", body or "")
    return m.group(1) if m else ""


def close_duplicates(gh) -> int:
    """Earlier versions could file the same draft many times. Keep the oldest open copy, close the rest."""
    seen, closed = {}, 0
    for issue in sorted(gh.list_issues("open"), key=lambda i: i["number"]):
        did = _draft_id(issue.get("body", ""))
        if not did:
            continue
        if did in seen:
            gh.comment(issue["number"], f"Closing: duplicate of #{seen[did]} (a bug filed this draft more than once; it's fixed now).")
            gh.close(issue["number"])
            closed += 1
        else:
            seen[did] = issue["number"]
    return closed


def cmd_file_issues(args, cfg, gh=None):
    from .github_queue import GitHub

    gh = gh or GitHub()
    try:
        dupes = close_duplicates(gh)
        if dupes:
            summary(f"🧹 Closed {dupes} duplicate issues left by the old bug.")
    except Exception as e:
        print(f"(duplicate cleanup skipped: {e})")
    pending = json.loads(PENDING.read_text()) if PENDING.exists() else []
    if not pending:
        summary("No new drafts to file.")
        return 0
    try:
        already = {_draft_id(i.get("body", "")) for i in gh.list_issues("all")}
    except Exception:
        already = set()
    gh.ensure_labels()
    filed = 0
    for did in pending:
        if did in already:
            continue
        folder = DRAFTS / did
        if not (folder / "listing.json").exists():
            continue
        L = json.loads((folder / "listing.json").read_text())
        mocks = L.get("mockups") or [gh.raw_url(f"drafts/{did}/mockup.png")]
        title, body = format_issue(L, mocks, gh.raw_url(f"drafts/{did}/print.png"), did, L.get("product_id", ""))
        labels = ["draft"] + (["risk-high"] if L.get("risk") == "high" else [])
        issue = gh.create_issue(title, body, labels)
        filed += 1
        summary(f"- #{issue.get('number')} {title}")
    PENDING.write_text("[]")
    summary(f"\n**{filed} drafts are waiting for your approval** in the Issues tab.")
    return filed


# ---------------- publish ----------------

def cmd_publish(args, cfg, gh=None, pf=None) -> str:
    from .github_queue import GitHub
    from .printify import Printify, build_variants, create_draft, resolve_catalog
    from .render import render_print

    gh = gh or GitHub()
    n = int(args.issue)
    issue = gh.issue(n)
    labels = {l["name"] if isinstance(l, dict) else l for l in issue.get("labels", [])}

    if "published" in labels:
        return "already-published"
    if "approved" not in labels:
        return "not-approved"
    if args.actor and args.actor.lower() != gh.owner.lower() and not getattr(args, "force", False):
        gh.comment(n, f"Only @{gh.owner} can approve publishing. @{args.actor}'s label was ignored.")
        gh.remove_label(n, "approved")
        return "not-owner"
    if issue.get("state") == "closed":
        return "closed"

    listing = parse_issue(issue.get("body", ""))
    listing["description"] = compliance.ensure_disclosure(listing["description"])
    listing["tags"] = compliance.fix_tags(listing["tags"])
    stored = {}
    folder = DRAFTS / listing["draft_id"] if listing.get("draft_id") else None
    if folder and (folder / "listing.json").exists():
        stored = json.loads((folder / "listing.json").read_text())
        listing["evidence"] = stored.get("evidence", [])
    flags = compliance.check(listing)
    blockers = compliance.blocking(flags)
    risky = "risk-high" in labels or listing.get("risk") == "high"
    if (blockers or risky) and "override-risk" not in labels:
        reasons = "\n".join(f"- {f['msg']}" for f in blockers) or "- Marked high trademark risk by the Compliance agent."
        gh.comment(n, "⛔ **Not published.**\n" + reasons + "\n\nEdit the issue to fix it and re-add `approved`, "
                      "or add the `override-risk` label if you've checked it yourself (USPTO search) and want to publish anyway.")
        gh.remove_label(n, "approved")
        return "blocked"

    from .products import adapt, profiles

    pcfg = cfg["printify"]
    profs = {p["key"]: p for p in profiles(cfg)}
    fam = listing.get("products") or {}
    if not fam:  # issue made before product families: treat as a single tee
        fam = {"tee": {"on": True, "price": listing["price"], "product_id": listing.get("product_id", ""), "name": "T-Shirt"}}
    stored_fam = stored.get("products") or {}
    design_changed = bool(listing.get("mode") != "illustrated" and stored and stored.get("spec") != listing["spec"])
    results, failures, removed = [], [], []
    try:
        pf = pf or Printify(secret("PRINTIFY_API_TOKEN"))
        shops, bps = pf.shops(), pf.blueprints()
        png = None
        image_id = None
        shop_title = ""
        for key, item in fam.items():
            prof = profs.get(key) or {"key": key, "name": item.get("name", key)}
            pid = item.get("product_id") or ""
            try:
                cat = resolve_catalog(pf, pcfg, prof if key in profs else None, blueprints=bps, shops=shops)
                shop_id = cat["shop"]["id"]
                shop_title = cat["shop"].get("title", shop_id)
                if not item.get("on", True):
                    if pid:
                        pf.delete_product(shop_id, pid)
                        removed.append(prof.get("name", key))
                    continue
                PL = adapt(listing, prof)
                PL["price"] = float(item.get("price") or PL["price"])
                colors = (stored_fam.get(key) or {}).get("colors") or stored.get("colors") if key == "tee" else (stored_fam.get(key) or {}).get("colors")
                if pid and not design_changed:
                    from .printify import pick_colors
                    colors = colors if colors is not None else pick_colors(cat["variants"], PL["spec"], prof)
                    rows = build_variants(cat["variants"], colors, prof.get("sizes"), PL["price"], prof.get("upcharge_cents") or {})
                    upd = {"title": PL["title"], "description": PL["description"], "tags": PL["tags"], "variants": rows}
                    from .printify import refit_print_areas
                    areas = refit_print_areas(pf, shop_id, pid, cat, rows, prof)
                    if areas:
                        upd["print_areas"] = areas
                    pf.update_product(shop_id, pid, upd)
                else:
                    if pid:
                        try:
                            pf.delete_product(shop_id, pid)
                        except Exception:
                            pass
                    if image_id is None and png is None:
                        if listing.get("mode") == "illustrated" and folder and (folder / "print.png").exists():
                            png = (folder / "print.png").read_bytes()
                        else:
                            png = render_print(listing["spec"])
                    res = create_draft(pf, cat, PL, image_id or png, prof, f"forge-{n}-{_slug(phrase(listing['spec']))}.png")
                    image_id, pid, colors = res["image_id"], res["product"]["id"], res["colors"]
                if pcfg.get("publish_to_etsy", True):
                    pf.publish(shop_id, pid)
                results.append((prof.get("name", key), pid, PL["price"], colors or [], cat["prov"].get("title")))
            except Exception as e:
                failures.append((prof.get("name", key), str(e)))
        if not results and failures:
            raise RuntimeError("; ".join(f"{name}: {err}" for name, err in failures))
    except Exception as e:
        gh.comment(n, f"❌ **Publishing failed.** Nothing was listed on Etsy.\n\n```\n{str(e)[:1500]}\n```\nFix the problem and re-add the `approved` label to retry.")
        gh.remove_label(n, "approved")
        gh.add_labels(n, ["publish-failed"])
        raise

    published = pcfg.get("publish_to_etsy", True)
    lines = [f"- **{name}**: ${price:.2f}, {', '.join(colors) or 'standard'} (Printify `{pid}`, {prov})" for name, pid, price, colors, prov in results]
    msg = [f"✅ **{'Sent to Etsy' if published else 'Created in Printify (not published)'}**: {len(results)} listing{'s' if len(results) != 1 else ''} in **{shop_title}**", "", *lines]
    if removed:
        msg.append(f"\nRemoved unticked drafts: {', '.join(removed)}")
    if failures:
        msg.append("\n⚠️ Some products failed and were NOT listed:\n" + "\n".join(f"- {name}: `{err[:300]}`" for name, err in failures))
        msg.append("Re-add `approved` to retry just those (listed ones won't duplicate).")
    msg.append("\n" + ("Printify takes a minute or two to push each one to Etsy. Check **Etsy → Shop Manager → Listings**." if published else "Open Printify → My products to review and publish."))
    gh.comment(n, "\n".join(msg))
    gh.remove_label(n, "publish-failed")
    if failures:
        gh.remove_label(n, "approved")
        gh.add_labels(n, ["publish-failed"])
        return "partial"
    gh.add_labels(n, ["published"])
    gh.close(n)
    return "published" if published else "created"


# ---------------- cleanup ----------------

def cmd_cleanup(args, cfg, gh=None, pf=None) -> str:
    from .github_queue import GitHub
    from .printify import Printify, pick_shop

    gh = gh or GitHub()
    n = int(args.issue)
    issue = gh.issue(n)
    labels = {l["name"] if isinstance(l, dict) else l for l in issue.get("labels", [])}
    if "published" in labels or issue.get("state") != "closed":
        return "skip"
    try:
        listing = parse_issue(issue.get("body", ""))
    except ValueError:
        return "skip"
    did = listing.get("draft_id")
    if did:
        try:
            if any(_draft_id(i.get("body", "")) == did for i in gh.list_issues("open") if i["number"] != n):
                return "duplicate"  # another open issue still uses these Printify drafts
        except Exception:
            pass
        try:
            # A copy of an approved design shares its Printify products. Deleting them took the shop's only
            # live shirt down in Sept 2026, so a published copy anywhere means hands off.
            if any(_draft_id(i.get("body", "")) == did and "published" in _labels(i)
                   for i in gh.list_issues("all", label="published") if i["number"] != n):
                return "published-copy"
        except Exception:
            pass
    pids = [p.get("product_id") for p in (listing.get("products") or {}).values() if p.get("product_id")]
    if not pids and listing.get("product_id"):
        pids = [listing["product_id"]]
    if not pids:
        return "nothing"
    pf = pf or Printify(secret("PRINTIFY_API_TOKEN"))
    shop = pick_shop(pf.shops(), cfg["printify"].get("shop_id"))
    gone = kept = 0
    for pid in pids:
        try:
            prod = pf.product(shop["id"], pid) or {}
            ext = prod.get("external") or {}
            if ext.get("id") or ext.get("handle") or prod.get("is_locked"):
                print(f"Kept {pid}: Printify shows it as published or publishing.")
                kept += 1
                continue
        except Exception:
            pass  # gone or unreadable: the delete below reports it
        try:
            pf.delete_product(shop["id"], pid)
            gone += 1
        except Exception as e:
            print(f"Delete failed for {pid} (may already be gone): {e}")
    note = f" Kept {kept} that Printify shows as published." if kept else ""
    gh.comment(n, f"🗑️ Rejected. {gone} unpublished Printify draft{'s' if gone != 1 else ''} deleted.{note}")
    return "deleted" if gone else ("kept-published" if kept else "failed")


# ---------------- weekly report ----------------

def cmd_report(args, cfg, etsy=None, pf=None, gh=None) -> str:
    from .etsy import Etsy
    from .github_queue import GitHub
    from .performance import report_markdown, shop_performance
    from .printify import Printify

    if etsy is None:
        key = secret("ETSY_API_KEY", required=False)
        etsy = Etsy(key) if key else None
    if not etsy:
        summary("No ETSY_API_KEY, so there's no report.")
        return "no-key"
    if pf is None:
        tok = secret("PRINTIFY_API_TOKEN", required=False)
        pf = Printify(tok) if tok else None
    perf = shop_performance(etsy, _shop_name(cfg, pf))
    if not perf:
        summary("Couldn't read your shop. Set drafting.etsy_shop_name in config.yaml to your exact Etsy shop name.")
        return "no-shop"
    md = report_markdown(perf)
    gh = gh or GitHub()
    gh.ensure_labels()
    gh.create_issue(f"Weekly shop report: {dt.date.today():%b %d}", md, ["report"])
    summary(md)
    return "filed"


# ---------------- check ----------------

def cmd_check(args, cfg, pf=None, etsy=None):
    from .etsy import Etsy
    from .printify import Printify, pick_blueprint, pick_provider, pick_shop

    pcfg = cfg["printify"]
    summary("## Forge HQ setup check\n")
    ok = True
    shop = None
    try:
        pf = pf or Printify(secret("PRINTIFY_API_TOKEN"))
        shops = pf.shops()
        summary("**Printify shops**\n\n| ID | Name | Channel |\n|---|---|---|")
        for s in shops:
            summary(f"| {s.get('id')} | {s.get('title')} | {s.get('sales_channel')} |")
        shop = pick_shop(shops, pcfg.get("shop_id"))
        bp = pick_blueprint(pf.blueprints(), pcfg.get("blueprint_brand", "Bella+Canvas"), pcfg.get("blueprint_model", "3001"), pcfg.get("blueprint_id"))
        provs = pf.providers(bp["id"])
        prov = pick_provider(provs, pcfg.get("preferred_providers", []), pcfg.get("print_provider_id"))
        summary(f"\n✅ **Using shop:** {shop.get('title')} (`{shop['id']}`)")
        summary(f"**Blank:** {bp.get('title')} (blueprint `{bp['id']}`)")
        summary(f"**Print provider:** {prov.get('title')} (`{prov['id']}`)\n")
        colors = sorted({(v.get('options') or {}).get('color') or str(v.get('title', '')).split('/')[0].strip() for v in pf.variants(bp['id'], prov['id'])})
        summary(f"Colors this provider offers: {', '.join(c for c in colors if c)}")
        from .printify import resolve_catalog
        from .products import profiles
        summary("\n**Product family**\n\n| Product | Blank | Provider |\n|---|---|---|")
        bps = pf.blueprints()
        for prof in profiles(cfg):
            try:
                c = resolve_catalog(pf, pcfg, prof, blueprints=bps, shops=shops)
                summary(f"| ✅ {prof.get('name')} | {c['bp'].get('title')} (`{c['bp']['id']}`) | {c['prov'].get('title')} (`{c['prov']['id']}`) |")
            except Exception as e:
                ok = False
                summary(f"| ❌ {prof.get('name')} | {e} | |")
    except SystemExit as e:
        ok = False
        summary(f"❌ {e}")
    except Exception as e:
        ok = False
        summary(f"❌ Printify check failed: {e}")

    key = secret("ETSY_API_KEY", required=False)
    if key or etsy:
        try:
            st = (etsy or Etsy(key)).search_stats("fishing shirt", limit=5)
            summary(f"\n✅ Etsy live data works: 'fishing shirt' has {st['active_listings']:,} active listings.")
        except Exception as e:
            summary(f"\n⚠️ Etsy API key is set but the test search failed: {e}")
    else:
        summary("\n⚠️ No ETSY_API_KEY. The Trend Radar is off; drafts use Claude's judgment only.")
    if shop and (key or etsy):
        try:
            f = find_etsy_shop(pf, etsy or Etsy(key), shop["id"])
            summary(f"\n**Your Etsy shop**\n\nPrintify products: {f['products']} · published to Etsy: {f['published']}")
            if f.get("shop_name"):
                summary(f"✅ Etsy shop: **{f['shop_name']}** ({f.get('shop_url')}) · {f.get('active_listings')} active listings · {f.get('sales')} sales")
                if (cfg["drafting"].get("etsy_shop_name") or "").strip().lower() != str(f["shop_name"]).lower():
                    summary(f'➡️ Set `etsy_shop_name: "{f["shop_name"]}"` in config.yaml so the weekly report and learning loop read this shop.')
            if f.get("listing_id"):
                summary(f"Published listing: {f.get('listing_url')} (state: {f.get('listing_state') or 'unknown'})")
            if f.get("error"):
                summary(f"⚠️ Couldn't read that listing from Etsy ({f['error']}). Draft and inactive listings aren't public.")
            if not f.get("published"):
                summary("⚠️ No Printify product shows as published to Etsy, so the shop can't be identified from here.")
        except Exception as e:
            summary(f"\n⚠️ Couldn't look up your Etsy shop: {e}")
    akey = secret("ANTHROPIC_API_KEY", required=False)
    if not akey:
        ok = False
        summary("\n❌ ANTHROPIC_API_KEY is missing. The agents can't run without it.")
    else:
        try:
            import anthropic
            anthropic.Anthropic(api_key=akey).models.retrieve(cfg["model"])  # free: no tokens used
            summary(f"\n✅ Claude API key works, and the model `{cfg['model']}` is available.")
        except Exception as e:
            hint = claude_problem(e)
            if hint:
                ok = False
                summary(f"\n❌ Claude: {hint}")
            else:
                summary(f"\n⚠️ Couldn't confirm the Claude API key: {e}")
    if not _illustrator_on(cfg):
        summary("\nℹ️ Illustrator is off in config.yaml (illustrator.enabled: false): designs are typography-only, with no Ideogram cost.")
    else:
        summary("\n✅ Ideogram key is set: illustrated designs are on." if secret("IDEOGRAM_API_KEY", required=False) else "\n⚠️ No IDEOGRAM_API_KEY. Designs will be typography-only until you add it.")
    return 0 if ok else 1


def main(argv=None):
    ap = argparse.ArgumentParser(prog="forge")
    sub = ap.add_subparsers(dest="cmd", required=True)
    d = sub.add_parser("draft")
    d.add_argument("--seed", default="")
    d.add_argument("--auto", action="store_true", help="scheduled run: skip if too many drafts are waiting")
    sub.add_parser("file-issues")
    sub.add_parser("report")
    p = sub.add_parser("publish")
    p.add_argument("--issue", required=True)
    p.add_argument("--actor", default="")
    p.add_argument("--force", action="store_true")
    c = sub.add_parser("cleanup")
    c.add_argument("--issue", required=True)
    sub.add_parser("check")
    lg = sub.add_parser("log")
    lg.add_argument("--text", required=True)
    args = ap.parse_args(argv)
    cfg = load_config()
    if args.cmd == "draft":
        cmd_draft(args, cfg)
    elif args.cmd == "file-issues":
        cmd_file_issues(args, cfg)
    elif args.cmd == "publish":
        print("result:", cmd_publish(args, cfg))
    elif args.cmd == "cleanup":
        print("result:", cmd_cleanup(args, cfg))
    elif args.cmd == "report":
        print("result:", cmd_report(args, cfg))
    elif args.cmd == "log":
        crew_log(args.text)
    elif args.cmd == "check":
        return cmd_check(args, cfg)
    return 0


if __name__ == "__main__":
    sys.exit(main())

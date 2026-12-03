#!/usr/bin/env python3
"""
SEO Radar — surveillance hebdomadaire multi-sites (lecture seule).

Pour chaque site de sites.json :
  1. Search Console (API) : performances 28 j vs 28 j précédents, versions www / sans www regroupées
  2. Search Console (API) : indexation de chaque URL du sitemap (URL Inspection)
  3. Search Console (API) : état des sitemaps déclarés
  4. Tests en direct : codes HTTP, redirections, canonical, noindex
Puis un seul message Telegram, envoyé à chaque lancement, même sans alerte.

Ne modifie jamais un site.

Usage :
  python3 radar.py              # tous les sites, envoie sur Telegram
  python3 radar.py --dry-run    # affiche le message sans l'envoyer
  python3 radar.py --site batterie-start-and-stop
"""

import argparse
import html
import json
import os
import re
import sys
import traceback
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DATA_DIR = ROOT / "data"

# ── Seuils ────────────────────────────────────────────────────────
DATA_LAG_DAYS = 3            # la Search Console a ~2-3 jours de retard
WINDOW_DAYS = 28
MIN_IMPR_FOR_DROP = 200      # pas d'alerte de baisse en dessous de ce volume (28 j précédents)
MIN_CLICKS_FOR_DROP = 20
DROP_THRESHOLD = 0.30        # -30 %
MAX_INSPECTIONS = 60         # URL Inspection : 2 000 / jour / propriété, on reste large
OPPORTUNITY_POS = (4, 15)
OPPORTUNITY_MIN_IMPR = 100
OPPORTUNITY_MAX_CTR = 0.02
HTTP_TIMEOUT = 20
UA = "Mozilla/5.0 (compatible; SEO-Radar/1.0)"


# ── Utilitaires ───────────────────────────────────────────────────

def load_env(path):
    """Lit un fichier .env sans l'exécuter (mots de passe avec ! ; * acceptés)."""
    env = {}
    if path and Path(path).is_file():
        for line in Path(path).read_text().splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            env[k.strip()] = v.strip().strip('"').strip("'")
    return env


def path_key(url, canonical_host):
    """Regroupe http/https et www/sans www : renvoie le chemin si l'hôte est celui du site."""
    p = urllib.parse.urlsplit(url)
    host = (p.hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    if host != canonical_host:
        return None
    return p.path or "/"


def is_canonical_url(url, canonical_host):
    p = urllib.parse.urlsplit(url)
    return p.scheme == "https" and (p.hostname or "").lower() == canonical_host


def pct(a, b):
    return (a - b) / b if b else None


def fmt_pct(x):
    return "n/a" if x is None else f"{x:+.0%}".replace("%", " %")


def esc(s):
    return html.escape(str(s), quote=False)


# ── Tests HTTP en direct ──────────────────────────────────────────

class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


_opener = urllib.request.build_opener(_NoRedirect)


def fetch(url):
    """Une requête sans suivre les redirections. Renvoie (code, location, body)."""
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    try:
        with _opener.open(req, timeout=HTTP_TIMEOUT) as r:
            return r.status, r.headers.get("Location"), r.read(400_000).decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, e.headers.get("Location"), ""
    except Exception as e:  # DNS, timeout, TLS…
        return None, None, f"{type(e).__name__}: {e}"


def follow(url, max_hops=5):
    """Suit les redirections. Renvoie (code final, url finale, nb de sauts, body)."""
    hops = 0
    cur = url
    while True:
        code, loc, body = fetch(cur)
        if code in (301, 302, 303, 307, 308) and loc and hops < max_hops:
            cur = urllib.parse.urljoin(cur, loc)
            hops += 1
            continue
        return code, cur, hops, body


def sitemap_urls(sitemap_url):
    code, _, body = fetch(sitemap_url)
    if code != 200:
        raise RuntimeError(f"sitemap {sitemap_url} : HTTP {code}")
    return re.findall(r"<loc>\s*([^<\s]+)\s*</loc>", body)


def live_checks(site, urls):
    """Renvoie une liste de problèmes détectés en direct (texte court)."""
    host = site["canonical_host"]
    issues = []
    for u in urls:
        code, final, hops, body = follow(u)
        if code is None:
            issues.append(f"{u} : injoignable ({body[:80]})")
            continue
        if hops:
            issues.append(f"{u} : redirige ({hops} saut) vers {final} alors qu'elle est dans le sitemap")
        if code != 200:
            issues.append(f"{u} : HTTP {code}")
            continue
        m = re.search(r'<link[^>]+rel=["\']canonical["\'][^>]*>', body, re.I)
        href = re.search(r'href=["\']([^"\']+)', m.group(0)).group(1) if m else None
        if not href:
            issues.append(f"{u} : pas de canonical")
        elif href.rstrip("/") != final.rstrip("/"):
            issues.append(f"{u} : canonical vers {href}")
        if re.search(r'<meta[^>]+name=["\']robots["\'][^>]+noindex', body, re.I):
            issues.append(f"{u} : noindex")
    # Variantes : http, www, index.html → une seule 301 vers https sans www
    for variant in (f"http://{host}/", f"https://www.{host}/", f"http://www.{host}/", f"https://{host}/index.html"):
        code, final, hops, _ = follow(variant)
        if final.rstrip("/") != f"https://{host}" or code != 200:
            issues.append(f"{variant} → {final} (HTTP {code})")
        elif hops > 2:
            issues.append(f"{variant} : {hops} redirections en chaîne")
    return issues


# ── Search Console ────────────────────────────────────────────────

def gsc_service(creds_file):
    from google.oauth2 import service_account
    from googleapiclient.discovery import build
    creds = service_account.Credentials.from_service_account_file(
        creds_file, scopes=["https://www.googleapis.com/auth/webmasters.readonly"])
    return build("searchconsole", "v1", credentials=creds, cache_discovery=False)


def perf_by_path(svc, prop, host, start, end, dims=("page",)):
    rows = svc.searchanalytics().query(siteUrl=prop, body={
        "startDate": start.isoformat(), "endDate": end.isoformat(),
        "dimensions": list(dims), "rowLimit": 5000,
    }).execute().get("rows", [])
    out = {}
    for r in rows:
        page = r["keys"][0]
        key = path_key(page, host)
        if key is None:
            continue
        d = out.setdefault(key, {"clicks": 0, "impressions": 0, "pos_x_impr": 0.0,
                                 "canonical_impr": 0, "variants": set()})
        d["clicks"] += r["clicks"]
        d["impressions"] += r["impressions"]
        d["pos_x_impr"] += r["position"] * r["impressions"]
        d["variants"].add(page)
        if is_canonical_url(page, host):
            d["canonical_impr"] += r["impressions"]
    for d in out.values():
        d["position"] = d["pos_x_impr"] / d["impressions"] if d["impressions"] else None
        d["variants"] = sorted(d["variants"])
        del d["pos_x_impr"]
    return out


def totals(perf):
    c = sum(d["clicks"] for d in perf.values())
    i = sum(d["impressions"] for d in perf.values())
    pos = sum((d["position"] or 0) * d["impressions"] for d in perf.values()) / i if i else None
    return {"clicks": c, "impressions": i, "position": pos}


def inspect_urls(svc, prop, urls):
    res = {}
    for u in urls[:MAX_INSPECTIONS]:
        try:
            r = svc.urlInspection().index().inspect(
                body={"inspectionUrl": u, "siteUrl": prop}).execute()
            s = r.get("inspectionResult", {}).get("indexStatusResult", {})
            res[u] = {
                "verdict": s.get("verdict"),
                "coverage": s.get("coverageState"),
                "google_canonical": s.get("googleCanonical"),
                "user_canonical": s.get("userCanonical"),
                "last_crawl": s.get("lastCrawlTime"),
            }
        except Exception as e:
            res[u] = {"verdict": "ERROR", "coverage": f"{type(e).__name__}: {e}"[:120]}
    return res


def sitemaps_state(svc, prop, expected):
    items = svc.sitemaps().list(siteUrl=prop).execute().get("sitemap", [])
    issues = []
    paths = [s.get("path") for s in items]
    if expected not in paths:
        issues.append(f"sitemap attendu non déclaré : {expected}")
    for s in items:
        if s.get("path") != expected:
            issues.append(f"sitemap en trop déclaré : {s.get('path')}")
        if int(s.get("errors", 0) or 0):
            issues.append(f"{s.get('path')} : {s.get('errors')} erreur(s)")
        if int(s.get("warnings", 0) or 0):
            issues.append(f"{s.get('path')} : {s.get('warnings')} avertissement(s)")
    return issues


def short_name(path):
    """Nom lisible d'une page : /renault/batterie-start-and-stop-clio-4.html → batterie-start-and-stop-clio-4."""
    if path in ("", "/"):
        return "l'accueil"
    return path.rstrip("/").rsplit("/", 1)[-1].replace(".html", "")


def plain_summary(alerts, t_cur, t_prev, key_pages, track_migration, n_migrating, n_secondary, opps_raw):
    """Résumé « En bref » en français simple, par règles fixes (pas d'IA)."""
    out = []
    out.append("Tout va bien, rien à faire cette semaine." if not alerts
               else f"{len(alerts)} point(s) à regarder : voir les lignes ⚠️ plus haut.")
    dc, di = pct(t_cur["clicks"], t_prev["clicks"]), pct(t_cur["impressions"], t_prev["impressions"])
    trend = di if di is not None else dc
    if trend is None:
        out.append(f"Visites depuis Google : {t_cur['clicks']:.0f} en 4 semaines.")
    elif trend >= 0.10:
        out.append(f"Le trafic monte : {t_cur['clicks']:.0f} visites depuis Google en 4 semaines ({fmt_pct(dc)}), "
                   f"le site est vu plus souvent ({fmt_pct(di)}).")
    elif trend <= -0.10:
        out.append(f"Le trafic baisse : {t_cur['clicks']:.0f} visites depuis Google en 4 semaines ({fmt_pct(dc)}), "
                   f"le site est vu moins souvent ({fmt_pct(di)}).")
    else:
        out.append(f"Trafic stable : {t_cur['clicks']:.0f} visites depuis Google en 4 semaines.")
    if t_cur["position"]:
        page = int((t_cur["position"] - 1) // 10) + 1
        out.append(f"En moyenne, le site apparaît en page {page} de Google (position {t_cur['position']:.0f}).")
    best = max(key_pages.items(), key=lambda kv: kv[1]["clicks"], default=None)
    if best and best[1]["clicks"]:
        out.append(f"Page qui rapporte le plus : {short_name(best[0])} ({best[1]['clicks']:.0f} visites).")
    if track_migration:
        tot = sum(d["impressions"] for d in key_pages.values())
        good = sum((d["canonical_share"] or 0) * d["impressions"] for d in key_pages.values())
        if tot:
            share = good / tot
            msg = f"Changement d'adresse (www → sans www) : {share:.0%} des affichages des pages clés ont basculé"
            msg += " — c'est terminé." if share >= 0.9 else " — c'est lent, c'est normal, Google met plusieurs semaines."
            out.append(msg.replace("%", " %"))
        if n_migrating:
            out.append(f"{n_migrating} page(s) encore connue(s) de Google sous l'ancienne adresse www : normal pendant le changement.")
    if n_secondary:
        out.append(f"{n_secondary} page(s) secondaire(s) pas encore dans Google : pas urgent.")
    if opps_raw:
        kp, impr = opps_raw[0]
        out.append(f"Idée du mois : réécrire la description Google de {short_name(kp)} pour donner envie de cliquer "
                   f"(vue {impr:,.0f} fois".replace(",", " ") + ", peu cliquée).")
    return out


# ── Analyse d'un site ─────────────────────────────────────────────

def previous_snapshot(name):
    d = DATA_DIR / name
    files = sorted(d.glob("*.json")) if d.is_dir() else []
    return json.loads(files[-1].read_text()) if files else None


def analyse_site(site, svc, today, monthly):
    name, prop, host = site["name"], site["property"], site["canonical_host"]
    end = today - timedelta(days=DATA_LAG_DAYS)
    start = end - timedelta(days=WINDOW_DAYS - 1)
    p_end = start - timedelta(days=1)
    p_start = p_end - timedelta(days=WINDOW_DAYS - 1)

    alerts, info, opps, opps_raw = [], [], [], []
    snap = {"date": today.isoformat(), "period": [start.isoformat(), end.isoformat()]}

    # 1. Performances
    cur = perf_by_path(svc, prop, host, start, end)
    prev = perf_by_path(svc, prop, host, p_start, p_end)
    t_cur, t_prev = totals(cur), totals(prev)
    snap["totals"] = t_cur
    pos_txt = f"{t_cur['position']:.1f}" if t_cur["position"] else "n/a"
    impr_txt = f"{t_cur['impressions']:,.0f}".replace(",", " ")
    info.append(f"28 j : {t_cur['clicks']:.0f} clics ({fmt_pct(pct(t_cur['clicks'], t_prev['clicks']))}), "
                f"{impr_txt} impr. ({fmt_pct(pct(t_cur['impressions'], t_prev['impressions']))}), "
                f"position {pos_txt}")
    if t_prev["impressions"] >= MIN_IMPR_FOR_DROP and pct(t_cur["impressions"], t_prev["impressions"]) <= -DROP_THRESHOLD:
        alerts.append(f"Impressions du site en baisse : {t_prev['impressions']:.0f} → {t_cur['impressions']:.0f}")
    if t_prev["clicks"] >= MIN_CLICKS_FOR_DROP and pct(t_cur["clicks"], t_prev["clicks"]) <= -DROP_THRESHOLD:
        alerts.append(f"Clics du site en baisse : {t_prev['clicks']:.0f} → {t_cur['clicks']:.0f}")

    # Pages clés (www + sans www regroupées) et suivi de migration
    snap["key_pages"] = {}
    for kp in site.get("key_pages", []):
        c = cur.get(kp, {"clicks": 0, "impressions": 0, "canonical_impr": 0, "position": None})
        pv = prev.get(kp, {"clicks": 0, "impressions": 0})
        share = c["canonical_impr"] / c["impressions"] if c["impressions"] else None
        snap["key_pages"][kp] = {"clicks": c["clicks"], "impressions": c["impressions"],
                                 "position": c["position"], "canonical_share": share}
        line = f"{kp} : {c['clicks']:.0f} clics, {c['impressions']:.0f} impr."
        if c["position"]:
            line += f", pos. {c['position']:.1f}"
        if site.get("track_migration") and share is not None:
            line += f", {share:.0%} sur la bonne adresse".replace("%", " %")
        info.append(line)
        if pv["impressions"] >= MIN_IMPR_FOR_DROP and pct(c["impressions"], pv["impressions"]) <= -DROP_THRESHOLD:
            alerts.append(f"{kp} : impressions {pv['impressions']:.0f} → {c['impressions']:.0f}")

    # 2. Indexation des URL du sitemap
    urls = sitemap_urls(site["sitemap"])
    insp = inspect_urls(svc, prop, urls)
    not_indexed = {u: r for u, r in insp.items() if r.get("verdict") != "PASS"}
    snap["inspection"] = insp
    # Migration www → sans www : une URL sans www encore inconnue de Google mais indexée en www
    # n'est pas un problème, juste une migration pas encore finie.
    migrating = {}
    if site.get("track_migration") and not_indexed:
        www = {u: u.replace(f"://{host}", f"://www.{host}", 1) for u in not_indexed}
        insp_www = inspect_urls(svc, prop, list(www.values()))
        migrating = {u: insp_www[w] for u, w in www.items() if insp_www.get(w, {}).get("verdict") == "PASS"}
        snap["inspection_www"] = insp_www
        not_indexed = {u: r for u, r in not_indexed.items() if u not in migrating}
    txt = f"Sitemap : {len(urls)} URL, {len(urls) - len(not_indexed) - len(migrating)} indexées"
    if migrating:
        txt += f", {len(migrating)} encore indexée(s) en www (migration en cours, normal)"
    info.append(txt)
    old = previous_snapshot(name)
    n_secondary = 0
    old_ni = {u for u, r in (old or {}).get("inspection", {}).items() if r.get("verdict") != "PASS"}
    for u, r in not_indexed.items():
        path = urllib.parse.urlsplit(u).path
        is_new = old is not None and u not in old_ni
        line = f"Non indexée{' (nouveau)' if is_new else ''} : {path} — {r.get('coverage')}"
        # Alerte si c'est nouveau ou si c'est une page clé ; sinon simple rappel
        (alerts if is_new or path in site.get("key_pages", []) else info).append(line)
        if not is_new and path not in site.get("key_pages", []):
            n_secondary += 1
    for u, r in insp.items():
        gc, uc = r.get("google_canonical"), r.get("user_canonical")
        if gc and uc and gc != uc:
            alerts.append(f"Google choisit un autre canonical pour {urllib.parse.urlsplit(u).path} : {gc}")

    # 3. Sitemaps déclarés
    for s in sitemaps_state(svc, prop, site["sitemap"]):
        alerts.append(s)

    # 4. Tests en direct (URL du sitemap + pages hors sitemap qui doivent répondre, ex. page Google Ads)
    for s in live_checks(site, urls):
        alerts.append(f"En direct : {s}")
    for u in site.get("must_be_live", []):
        code, final, hops, _ = follow(u)
        if code != 200:
            alerts.append(f"En direct : {u} → HTTP {code} (page qui doit être en ligne)")

    # Rapport mensuel : pages à potentiel (idées, pas des ordres)
    if monthly:
        protected = set(site.get("protected_titles", []))
        for kp, d in cur.items():
            if (d["position"] and OPPORTUNITY_POS[0] <= d["position"] <= OPPORTUNITY_POS[1]
                    and d["impressions"] >= OPPORTUNITY_MIN_IMPR
                    and d["clicks"] / d["impressions"] < OPPORTUNITY_MAX_CTR):
                note = " — titre protégé : ne jouer que sur la meta description" if kp in protected else ""
                opps_raw.append((kp, d["impressions"]))
                opps.append(f"{kp} : pos. {d['position']:.1f}, {d['impressions']:.0f} impr., "
                            f"CTR {d['clicks'] / d['impressions']:.1%}{note}".replace("%", " %"))

    opps_raw.sort(key=lambda x: -x[1])
    snap["summary"] = plain_summary(alerts, t_cur, t_prev, snap["key_pages"], site.get("track_migration"),
                                    len(migrating), n_secondary, opps_raw)
    return alerts, info, opps, snap


# ── Message ───────────────────────────────────────────────────────

def build_message(results, today):
    n_alerts = sum(len(r["alerts"]) for r in results if "error" not in r)
    n_fail = sum(1 for r in results if "error" in r)
    head = "✅ RAS" if not n_alerts and not n_fail else f"⚠️ {n_alerts} alerte(s)" + (f", {n_fail} site(s) non contrôlé(s)" if n_fail else "")
    lines = [f"<b>SEO Radar — {today.strftime('%d/%m/%Y')}</b>  {head}"]
    for r in results:
        lines.append("")
        if "error" in r:
            lines.append(f"<b>{esc(r['name'])}</b> ❌ contrôle impossible")
            lines.append(esc(r["error"][:300]))
            continue
        lines.append(f"<b>{esc(r['name'])}</b> " + ("✅" if not r["alerts"] else "⚠️"))
        for a in r["alerts"]:
            lines.append(f"• {esc(a)}")
        for i in r["info"]:
            lines.append(f"  {esc(i)}")
        if r["opps"]:
            lines.append("<i>Pages à potentiel (idées du mois) :</i>")
            for o in r["opps"]:
                lines.append(f"  - {esc(o)}")
        if r.get("summary"):
            lines.append("")
            lines.append("<b>En bref</b>" + (f" ({esc(r['name'])})" if len(results) > 1 else ""))
            for x in r["summary"]:
                lines.append(f"• {esc(x)}")
    return "\n".join(lines)


def send_telegram(token, chat_id, text):
    chunks, buf = [], ""
    for line in text.split("\n"):  # limite Telegram : 4096 caractères
        if len(buf) + len(line) + 1 > 3800:
            chunks.append(buf)
            buf = ""
        buf += line + "\n"
    chunks.append(buf)
    for c in chunks:
        data = urllib.parse.urlencode({"chat_id": chat_id, "text": c, "parse_mode": "HTML",
                                       "disable_web_page_preview": "true"}).encode()
        urllib.request.urlopen(f"https://api.telegram.org/bot{token}/sendMessage", data=data, timeout=30).read()


# ── Main ──────────────────────────────────────────────────────────

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="affiche le message sans l'envoyer")
    ap.add_argument("--site", help="ne contrôler que ce site (champ name)")
    ap.add_argument("--monthly", action="store_true", help="forcer la section pages à potentiel")
    args = ap.parse_args()

    # .env du radar prioritaire : une variable TELEGRAM_* exportée sur le VPS (ex. par Tynlo)
    # ne doit pas détourner le message vers un autre bot.
    env = {**os.environ, **{k: v for k, v in load_env(ROOT / ".env").items() if v}}
    token, chat_id = env.get("TELEGRAM_BOT_TOKEN"), env.get("TELEGRAM_CHAT_ID")
    creds = env.get("GSC_CREDS", "/root/seo-autoresearch/.secrets/gsc_creds.json")
    today = date.today()
    monthly = args.monthly or today.day <= 7  # premier lancement du mois

    sites = json.loads((ROOT / "sites.json").read_text())
    if args.site:
        sites = [s for s in sites if s["name"] == args.site]

    results = []
    try:
        svc = gsc_service(creds)
    except Exception as e:
        svc = None
        err = f"Accès Search Console impossible : {type(e).__name__}: {e}"
    for site in sites:
        if svc is None:
            results.append({"name": site["name"], "error": err})
            continue
        try:
            alerts, info, opps, snap = analyse_site(site, svc, today, monthly)
            results.append({"name": site["name"], "alerts": alerts, "info": info, "opps": opps,
                            "summary": snap.get("summary", [])})
            out = DATA_DIR / site["name"]
            out.mkdir(parents=True, exist_ok=True)
            (out / f"{today.isoformat()}.json").write_text(json.dumps(snap, indent=2, ensure_ascii=False, default=list))
        except Exception as e:
            traceback.print_exc()
            results.append({"name": site["name"], "error": f"{type(e).__name__}: {e}"})

    msg = build_message(results, today)
    print(msg)
    if args.dry_run:
        return 0
    if not token or not chat_id:
        print("TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID manquants dans .env", file=sys.stderr)
        return 1
    send_telegram(token, chat_id, msg)
    return 0


if __name__ == "__main__":
    sys.exit(main())

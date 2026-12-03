# SEO Radar

Surveillance SEO hebdomadaire de plusieurs sites, **en lecture seule** : le radar ne modifie jamais un site.
Chaque semaine, un seul message Telegram, envoyé **même quand tout va bien** (« ✅ RAS »). S'il ne reçoit rien, c'est que le radar est en panne.

## Ce qu'il vérifie, pour chaque site de `sites.json`

| Vérification | Source | Alerte si… |
|---|---|---|
| Clics, impressions, position sur 28 j, comparés aux 28 j précédents | API Search Console | baisse ≥ 30 %, seulement au-delà de 200 impressions ou 20 clics sur la période précédente |
| Pages clés (`key_pages`), versions www et sans www regroupées | API Search Console | baisse ≥ 30 % (mêmes minimums) |
| Migration www → sans www (`track_migration`) | API Search Console | affiche la part des impressions déjà sur la bonne adresse |
| Indexation de chaque URL du sitemap | API Search Console (URL Inspection) | page non indexée **nouvelle**, ou page clé non indexée ; canonical choisi par Google différent. Avec `track_migration`, une URL non indexée est aussi inspectée en www : si la version www est indexée, elle compte « migration en cours », sans alerte |
| Sitemaps déclarés | API Search Console | sitemap attendu absent, sitemap en trop, erreurs |
| Tests en direct | requêtes HTTP | URL du sitemap ≠ 200, redirigée, sans canonical, en noindex ; http/www/index.html qui ne redirigent pas proprement ; page `must_be_live` hors ligne |
| Résumé « En bref » (à chaque lancement) | calculé à partir des lignes ci-dessus | rien : quelques phrases simples en fin de message (verdict, tendance, page qui rapporte le plus, avancée du changement d'adresse, idée du mois). Règles fixes, sans IA |
| Pages à potentiel (1ᵉʳ lancement du mois) | API Search Console | position 4–15, ≥ 100 impressions, CTR < 2 %. Ce sont des idées, pas des ordres. Les pages de `protected_titles` sont signalées « titre protégé ». |

Ce que l'API ne donne pas : le rapport global « Pages » de l'interface, les actions manuelles et la sécurité. Pour ça : le skill `controle-seo-batterie-start-and-stop` (contrôle complet par Claude), ou l'interface Search Console.

## Installation sur le VPS (une seule fois)

```bash
cd /root && git clone https://github.com/karim-abbes/seo-radar.git && cd seo-radar
cp .env.example .env && nano .env      # coller le jeton du bot et l'identifiant de conversation Telegram
pip3 install google-auth google-api-python-client --break-system-packages --quiet
python3 radar.py --dry-run             # test : affiche le message sans l'envoyer
python3 radar.py                       # test : envoie le message sur Telegram
crontab -e                             # ajouter la ligne ci-dessous
```

Ligne cron (lundi 7 h 00 UTC, soit 8 h à Paris en hiver) :

```
0 7 * * 1  cd /root/seo-radar && python3 radar.py >> data/cron.log 2>&1
```

Le compte de service Google est celui de Tynlo (`/root/seo-autoresearch/.secrets/gsc_creds.json`). Il doit être ajouté, en accès **Restreint**, dans chaque propriété Search Console surveillée (Paramètres → Utilisateurs et autorisations → Ajouter un utilisateur).

## Ajouter un site

1. Search Console du site : ajouter l'e-mail du compte de service en accès Restreint.
2. Ajouter un bloc dans `sites.json` (copier celui de batterie-start-and-stop).
3. `python3 radar.py --site <nom> --dry-run` pour vérifier.

## Fichiers

- `radar.py` : le script (Python 3, aucune autre dépendance que les bibliothèques Google).
- `sites.json` : les sites et leurs réglages.
- `.env` : jeton Telegram (jamais dans Git). Il passe avant les variables d'environnement du VPS : un `TELEGRAM_BOT_TOKEN` exporté par un autre projet (Tynlo) ne détourne plus le message.
- `data/<site>/<date>.json` : l'historique de chaque contrôle, qui sert à détecter ce qui est nouveau (jamais dans Git).

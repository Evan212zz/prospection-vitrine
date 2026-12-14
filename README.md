Je suis étudiant en 1ʳᵉ année de BTS SIO (option SISR) et j’ai monté ce projet pour automatiser ma recherche de stage de fin d’année sans envoyer de spam.
J’ai utilisé des agents IA (OpenCode + modèles locaux et cloud) pour générer une grande partie du code et des tests : mon rôle a été de découper le besoin, poser 
les règles de sécurité (validation humaine avant envoi, filtres RGPD, machine à états) et vérifier que tout tourne proprement.

# Prospection Stage — moteur de prospection B2B automatisé

Projet personnel de vitrine (Alex Martin). Un moteur complet qui transforme des
données publiques d'entreprises en candidatures de stage ciblées et envoyées
proprement : **sourcing → crawl → qualification LLM → revue humaine → envoi →
relances**. 100 % local (SQLite, aucun SaaS, aucun tracking), ~1 050 tests
unitaires, CLI `typer` + interface web FastAPI.

---

## 1. Le problème résolu

Trouver **100+ PME tech qualifiées** pour une candidature spontanée, sans
devenir un spammeur. Les annuaires génériques sont sales, les adresses e-mail
sont obsolètes, et un envoi massif non ciblé finit en blacklist.

Le moteur répond ça par quatre contraintes dures :

| Contrainte | Valeur |
|---|---|
| Ciblage | PME de 3 à 250 salariés, codes NAF 62 / 63 (édition, conseil, dev logiciel) |
| Hygiène e-mail | validation MX avant tout envoi, filtres poubelles, dédup SIREN/SIRET |
| Volume | quota **35 envois / jour**, délai aléatoire entre chaque message |
| Créneau | envois planifiés **mardi → jeudi, 8h–10h** (fenêtre de lecture réelle) |

Ajouté à ça : une revue humaine obligatoire avant l'envoi. Le moteur propose,
l'humain dispose.

---

## 2. Le pipeline

```
 SOURCING                     FIND URLS              CRAWL (4 pages)
 api_gouv (INSEE)    ┐        recherche du site    ┌─ /
 La Bonne Alternance ├──▶ officiel ───────────────▶├─ /contact
 radar Tavily        │   (domaine propre,          ├─ /mentions-legales
 radar GitHub orgs   ┘    annuaires rejetés)       └─ /recrutement
                                                  respect robots.txt
        │
        ▼
 PRÉ-FILTRE LEXICAL (Python, 0 jeton LLM) ──▶ aucun mot-clé info/logiciel/web ──▶ REFUSE
        │ texte retenu, lignes dédupliquées, contexte ≤ 2 500 caractères
        ▼
 QUALIFICATION LLM (JSON structuré : score 0-100, motif, accroche)
        │
        ▼
 MACHINE À ÉTATS (toute transition passe par db.transition())
        │
        ▼
 /review  — validation humaine (FastAPI, localhost)
        │
        ▼
 SENDER — vérif MX, quota journalier, delays aléatoires, pied de page opt-out
        │
        ▼
 imap_check — bounces, réponses, demandes d'opt-out ──▶ RELANCE / REPONDU / BOUNCE
```

### Machine à états

```
NOUVEAU ──▶ A_CRAWLER ──▶ CRAWLE ──▶ A_QUALIFIER ──▶ QUALIFIE
                                          │              │
                                          ▼              ▼ (revue humaine only)
                                       REFUSE      A_ENVOYER ──▶ ENVOYE
                                          │            │            │
                                (retry manuel)         │            ▼
                                          ▼            ▼        RELANCE ──▶ REPONDU
                                     A_CRAWLER    (J+7..J+10)

Terminaux stricts : REPONDU · BOUNCE · ERREUR_MX.
Réessayables : ERREUR_CRAWL et ERREUR_LLM retournent dans le flux,
REFUSE peut être relancé manuellement (décision humaine).
```

Aucune transition ne se fait par un `UPDATE prospects SET statut` artisanal :
tout passe par la fonction unique `prospection.db.transition()`, qui valide
l'arête, écrit l'historique et refuse les mouvements interdits.

---

## 3. Choix techniques assumés

### SQLite en WAL, et un seul point de passage

Base monofichier, `PRAGMA journal_mode=WAL`, `foreign_keys=ON` appliqués à
chaque connexion. Un hotfix a été nécessaire quand le crawl a commencé à tourner
en parallèle : erreurs `database is locked`. Correctif en trois temps —
`timeout=30.0` côté connexion, `PRAGMA busy_timeout=30000`, et surtout une règle
de conception : **jamais d'écriture SQLite pendant une attente réseau**. Les
lignes de crawl sont collectées en mémoire, commitées avant le fetch, et la
transition finale est écrite après le retour HTTP, le tout sérialisé par un
verrou `threading`. Un test dédié fait tourner 6 threads concurrents sans
qu'aucun ne reçoive d'erreur de verrouillage.

### Sobriété LLM

Le pré-filtre lexical est en Python pur : si le texte d'un site ne contient
aucun mot-clé informatique / logiciel / web, le prospect part en `REFUSE` à
**0 jeton LLM**. Pour ceux qui passent, les lignes sont dédupliquées et le
contexte transmis est plafonné à 2 500 caractères. Un run de qualification sur
un lot complet coûte quelques milliers de jetons, pas des centaines de milliers.

### Routage hybride du LLM

Chemin primaire : un modèle local Ollama, `http://localhost:11434/v1`, timeout
dur de 2 secondes, un seul appel, `response_format: json_object`. Si le modèle
local met plus de 2 secondes, lève une exception ou renvoie un JSON cassé, le
client bascule **automatiquement** sur la gateway distante. Le modèle réellement
servi est enregistré dans chaque ligne de qualification
(`qualifications.model`), ce qui rend le comportement observable et testable
plutôt que magique.

### RGPD côté B2B

- Opt-out traité automatiquement depuis IMAP : une demande d'arrêt stoppe les relances.
- Comptes protégés en écriture (KORALIX, NIMBUS.FR — fictifs) : jamais modifiés par un run.
- Pied de message systématique, mention de la source publique des données.
- Adresses poubelles filtrées (`dpo@`, `press@`, `newsletter@`, génériques).
- Domaines d'agrégateurs / annuaires bloqués : un domaine déjà porté par 2
  entreprises différentes est rejeté dynamiquement.
- Un CV n'est **jamais** stocké en base — la base contient des entreprises, pas des personnes.

### Revue humaine non court-circuitable

`QUALIFIE → A_ENVOYER` ne peut pas être franchi par le pipeline seul. Le lot
attend dans `/review`, trié, avec badge de domaine et e-mail manquant visible.

---

## 4. Installation

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -e .[dev]
Copy-Item .env.example .env      # remplir vos propres valeurs
```

## 5. Tests

```powershell
python -m pytest tests/ -q --tb=line
```

~1 050 tests : parsing, machine à états, concurrence SQLite, décodage e-mail
obfusqué (Cloudflare), filtres de sourcing, garde-fous d'envoi (mocks, aucun
SMTP réel — le défaut est partout `--dry-run`).

---

## 6. Démo (données fictives)

```powershell
python scripts/demo_seed.py
python -m uvicorn prospection.web.app:app --port 8000
```

Puis **http://localhost:8000/review** : 6 prospects fictifs (2 `NOUVEAU`,
2 `QUALIFIE`, 2 `A_ENVOYER`), prêts à être validés ou refusés dans l'interface.
Aucun envoi réel n'est possible sans activer explicitement des credentials.

---

## 7. Arborescence

```
src/prospection/
├── sourcing/     api_gouv, La Bonne Alternance, find_urls, radar Tavily / GitHub
├── crawl/        fetcher (robots.txt, 4 pages), extracteurs
├── llm/          client (routage hybride Ollama/gateway), prompts, qualification
├── mail/         mx_check, review, sender, imap_check, followups
├── web/          app FastAPI (/, /review, /prospects, /health)
├── db.py         schéma 8 tables, connect(), transition()
└── config.py     config.toml + .env (dataclasses typées)
scripts/          demo_seed + one-shots (tri annuaires, purge, backfills)
tests/            ~1 050 tests
```

---

## 8. Licence

Projet personnel, **usage démonstratif** uniquement. Pas de mise en production,
pas de redistribution commerciale. Les données de démo sont intégralement
fictives ; toute entreprise citée dans les tests est inventée.

"""Qualification & hyper-personnalisation LLM (Module 4).

Pour chaque prospect en statut ``CRAWLE`` (ou ``A_QUALIFIER`` en reprise) :

  1. Transition ``CRAWLE -> A_QUALIFIER`` (marquage "en cours de qualification").
  2. Lecture des fichiers Markdown des crawls ``OK`` (plafonné à ~3500 tokens,
     dédupliqué puis plafonné à 2500 caractères pour la sobriété LLM).
  2b. **Pré-filtre lexical** : si aucun mot-clé informatique/logiciel/web
      n'est détecté dans le contexte (``_contient_mot_cle_informatique``),
      le prospect est refusé (``REFUSE``) à 0 token, sans appel LLM.
  3. Construction du prompt (système anti-cliché + contexte entreprise).
  4. Appel LLM ``Qwen3.8_Flash-3`` en mode JSON strict (``client.chat_json``).
  5. Validation/sanitisation du JSON :
       * types contrôlés (pertinent 0/1, score 0-100, chaînes non vides),
       * remplacement de tout « Monsieur X / Madame Y » inventé par « Bonjour, »,
       * **objet** ramené au gabarit imposé (45 à 65 caractères) : un objet hors
         bornes est remplacé par ``OBJET_REPLI`` (repli propre, jamais d'exception
         ni d'``ERREUR_LLM`` — cf. :func:`_normaliser_objet`).
  6. Insertion dans la table ``qualifications`` (``json_raw`` contient l'objet
     complet : ``pertinent``, ``score_pertinence``, ``besoin_detecte``,
     ``objet``, ``corps_mail``, ``rationale``).
  7. Transition finale (machine à états) :
       * ``pertinent == 1`` ET ``score_pertinence >= 60``  -> ``QUALIFIE``
       * sinon                                            -> ``REFUSE`` (note = rationale)
       * pré-filtre lexical (aucun mot-clé IT)             -> ``REFUSE`` (0 token)
       * erreur LLM / JSON invalide                        -> ``ERREUR_LLM``

Sobriété LLM :
  * **Déduplication** : les lignes répétitives (menus, footers) sont
    supprimées via ``_dedupliquer_lignes`` avant envoi au LLM.
  * **Plafond caractères** : le contexte est plafonné à 2500 caractères
    (``MAX_CHARS_LLM``) en plus du plafond en tokens (3500).
  * **Pré-filtre lexical** : si aucun mot-clé informatique n'est trouvé, le
    prospect est refusé à 0 token (aucun appel LLM).

CLI Typer :
    python -m prospection.llm.qualify --limit 10
"""
from __future__ import annotations

import json
import logging
import re
from pathlib import Path
from typing import Any

import typer
from rich.console import Console
from rich.progress import (
    BarColumn,
    MofNCompleteColumn,
    Progress,
    SpinnerColumn,
    TextColumn,
    TimeElapsedColumn,
)
from rich.table import Table

from prospection.config import get_config
from prospection.crawl.extractors import (
    MAX_CHARS_LLM,
    _compter_tokens,
    _contient_mot_cle_informatique,
    _dedupliquer_lignes,
    _tronquer_caracteres,
    _tronquer_tokens,
)
from prospection.db import (
    STATUT_A_QUALIFIER,
    STATUT_CRAWLE,
    STATUT_ERREUR_LLM,
    STATUT_QUALIFIE,
    STATUT_REFUSE,
    connect,
    repercuter_score,
    transition,
)
from prospection.llm.client import LLMError, chat_json
from prospection.llm.prompts import (
    DOMAINE_ALIAS,
    DOMAINE_DEFAUT,
    OBJET_LONGUEUR_MAX,
    OBJET_LONGUEUR_MIN,
    OBJET_REPLI,
    SYSTEM_PROMPT,
    build_user_prompt,
    construire_objet,
    extraire_domaine,
    objet_dans_bornes,
)

logger = logging.getLogger("prospection.llm.qualify")
console = Console()

# Seuil de pertinence : pertinent == 1 ET score >= SEUIL_QUALIFIE => QUALIFIE.
SEUIL_QUALIFIE: int = 60


# ---------------------------------------------------------------------------
# Accès base de données : prospects à qualifier
# ---------------------------------------------------------------------------
def _prospects_a_qualifier(conn, limit: int) -> list[dict[str, Any]]:
    """Récupère les prospects ``CRAWLE`` (et ``A_QUALIFIER`` en reprise).

    Joint ``entreprises`` pour le nom, la ville et le ``site_url``. Ordonne par
    ``priorite DESC, id ASC`` puis applique ``LIMIT`` (comme le fetcher).
    """
    rows = conn.execute(
        """
        SELECT p.id            AS prospect_id,
               p.statut        AS statut,
               p.email_contact AS email_contact,
               e.id            AS entreprise_id,
               e.nom           AS nom,
               e.ville         AS ville,
               e.site_url      AS site_url,
               e.code_postal   AS code_postal,
               e.source        AS source,
               e.json_raw      AS json_raw
        FROM prospects p
        JOIN entreprises e ON e.id = p.entreprise_id
        WHERE p.statut IN (?, ?)
        ORDER BY p.priorite DESC, p.id ASC
        LIMIT ?
        """,
        (STATUT_CRAWLE, STATUT_A_QUALIFIER, limit),
    ).fetchall()
    return [dict(r) for r in rows]


# ---------------------------------------------------------------------------
# Lecture du contexte Markdown (pages crawlées OK)
# ---------------------------------------------------------------------------
def _lire_contexte_markdown(
    conn,
    prospect_id: int,
    root: Path,
    max_tokens: int,
    *,
    max_chars: int = MAX_CHARS_LLM,
) -> tuple[str, list[str]]:
    """Lit et concatène les Markdown des crawls ``OK`` d'un prospect.

    Chaque page est précédée d'un en-tête ``## Page {chemin}``. Le résultat est
    tronqué à ``max_tokens`` tokens (tiktoken cl100k_base, fallback char/4),
    puis dédupliqué (:func:`_dedupliquer_lignes`) et plafonné à ``max_chars``
    caractères (:func:`_tronquer_caracteres`) pour la sobriété LLM.

    Returns
    -------
    tuple[str, list[str]]
        ``(contexte_markdown, pages_lues)`` — pages_lues est la liste des
        ``page_path`` effectivement lus (pour le rapport).
    """
    rows = conn.execute(
        "SELECT page_path, markdown_path FROM crawls "
        "WHERE prospect_id = ? AND statut = 'OK' AND markdown_path IS NOT NULL "
        "ORDER BY id",
        (prospect_id,),
    ).fetchall()

    morceaux: list[str] = []
    pages_lues: list[str] = []
    total_tokens = 0

    for r in rows:
        page_path = r["page_path"] or "/"
        rel = r["markdown_path"]
        # Les chemins en base utilisent des backslashes Windows ; Path gère les deux.
        p = (root / rel) if not Path(rel).is_absolute() else Path(rel)
        try:
            contenu = p.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as e:
            logger.warning("Lecture markdown impossible (%s) : %s", p, e)
            continue
        if not contenu.strip():
            continue

        morceau = f"\n\n## Page {page_path}\n\n{contenu.strip()}\n"
        morceau_tokens = _compter_tokens(morceau)
        if total_tokens + morceau_tokens > max_tokens and morceaux:
            # On ajoute ce qui tient encore, puis on tronque globalement à la fin.
            reste = max_tokens - total_tokens
            if reste > 50:
                morceau = _tronquer_tokens(morceau, reste)
                morceaux.append(morceau)
                pages_lues.append(page_path)
            break
        morceaux.append(morceau)
        pages_lues.append(page_path)
        total_tokens += morceau_tokens

    contexte = "".join(morceaux).strip()
    # Sobriété LLM : déduplication des lignes répétitives (menus, footers).
    contexte = _dedupliquer_lignes(contexte)
    # Plafond en tokens (tiktoken) puis plafond en caractères (garde-fou strict).
    contexte = _tronquer_tokens(contexte, max_tokens)
    contexte = _tronquer_caracteres(contexte, max_chars)
    return contexte, pages_lues


# ---------------------------------------------------------------------------
# Fiche radar (entreprises.json_raw) : contexte de repli pour les sources web
# ---------------------------------------------------------------------------
def _fiche_radar_markdown(source: str | None, json_raw: str | None) -> str:
    """Met en forme le payload ``entreprises.json_raw`` d'une source radar.

    Utilisé quand le crawl n'a fourni aucun Markdown exploitable (site en
    erreur, bloqué 403, SSL cassé…) mais que la fiche radar (github_orgs,
    dork_radar ou ddg_dijon) contient déjà de la matière : organisation
    GitHub + langages, offre ATS + extrait, ou fiche meetup Dijon Developers
    Group (rôle + mention « Piste chaude »). Retourne ``""`` si le payload
    est absent/invalide ou si la source n'est pas un radar connu.
    """
    if not json_raw or not json_raw.strip():
        return ""
    try:
        data = json.loads(json_raw)
    except (json.JSONDecodeError, TypeError):
        return ""
    if not isinstance(data, dict):
        return ""

    src = str(data.get("source") or source or "").strip().lower()
    lignes: list[str] = []
    if src == "github_orgs":
        lignes.append(f"Organisation GitHub : {data.get('login') or data.get('nom') or ''}")
        if data.get("html_url"):
            lignes.append(f"Profil public : {data['html_url']}")
        langages = data.get("langages")
        if isinstance(langages, list) and langages:
            lignes.append(f"Langages des dépôts publics : {', '.join(str(x) for x in langages[:5])}")
        if data.get("public_repos") is not None:
            lignes.append(f"Dépôts publics : {data['public_repos']}")
        if data.get("blog"):
            lignes.append(f"Site web déclaré : {data['blog']}")
    elif src == "dork_radar":
        if data.get("query"):
            lignes.append(f"Requête de découverte : {data['query']}")
        if data.get("url_ats"):
            lignes.append(f"Offre/ATS détecté : {data['url_ats']}")
        if data.get("titre"):
            lignes.append(f"Titre de l'annonce : {data['titre']}")
        if data.get("extrait"):
            lignes.append(f"Extrait : {data['extrait']}")
    elif src == "ddg_dijon":
        # Fiche importée depuis la page du Dijon Developers Group (sponsors,
        # partenaires, sociétés des intervenants). La mention « Piste chaude »
        # est reprise telle quelle : elle doit servir d'accroche personnalisée.
        if data.get("role"):
            lignes.append(f"Rôle au Dijon Developers Group : {data['role']}")
        if data.get("contexte"):
            lignes.append(f"Contexte : {data['contexte']}")
        speakers = data.get("speakers")
        if isinstance(speakers, list) and speakers:
            lignes.append(f"Intervenant(s) du meetup : {', '.join(str(x) for x in speakers[:4])}")
        if data.get("lieu_verifie"):
            lignes.append(f"Implantation vérifiée : {data['lieu_verifie']}")
        if data.get("mention"):
            lignes.append(str(data["mention"]))
    else:
        return ""

    corps = "\n".join(ligne for ligne in lignes if ligne).strip()
    if not corps:
        return ""
    return _tronquer_caracteres(corps, 800)


# ---------------------------------------------------------------------------
# Validation & sanitisation du JSON LLM
# ---------------------------------------------------------------------------
def _valider_json(data: dict[str, Any]) -> dict[str, Any]:
    """Valide et normalise le dictionnaire JSON retourné par le LLM.

    Contrôles :
      * ``pertinent`` : int 0 ou 1 (booléen accepté et converti).
      * ``score_pertinence`` : int 0-100 (clampé).
      * ``rationale`` : toujours requis (str non vide).
      * ``besoin_detecte``, ``objet``, ``corps_mail`` : requis non vides
        seulement si ``pertinent == 1``. Quand ``pertinent == 0`` (refus),
        le LLM peut légitimement laisser ces champs vides — ce n'est plus
        une erreur JSON (sinon l'erreur de validation noierait le refus en
        ``ERREUR_LLM``, cf. prospect #66).

    Lève ``LLMError`` si un champ obligatoire est manquant ou invalide.
    """
    if not isinstance(data, dict):
        raise LLMError(f"JSON attendu comme objet, reçu : {type(data).__name__}")

    # pertinent : 0/1 (accepte booléen ou int)
    pertinent = data.get("pertinent")
    if isinstance(pertinent, bool):
        pertinent = int(pertinent)
    if pertinent not in (0, 1):
        raise LLMError(f"'pertinent' invalide : {pertinent!r} (attendu 0 ou 1)")

    # score_pertinence : int 0-100
    score = data.get("score_pertinence")
    try:
        score = int(score)
    except (TypeError, ValueError):
        raise LLMError(f"'score_pertinence' invalide : {score!r} (attendu int 0-100)")
    if score < 0 or score > 100:
        score = max(0, min(100, score))

    besoin = data.get("besoin_detecte")
    objet = data.get("objet")
    corps = data.get("corps_mail")
    rationale = data.get("rationale")

    # rationale : exigé dans tous les cas (justifie la décision).
    if not isinstance(rationale, str) or not rationale.strip():
        raise LLMError(f"'rationale' manquant ou vide : {rationale!r}")

    # champs email : exigés seulement si la candidature est pertinente.
    champs_email = (("besoin_detecte", besoin), ("objet", objet), ("corps_mail", corps))
    if pertinent == 1:
        for champ, val in champs_email:
            if not isinstance(val, str) or not val.strip():
                raise LLMError(f"'{champ}' manquant ou vide : {val!r}")

    def _propre(val: Any) -> str:
        return val.strip() if isinstance(val, str) else ""

    return {
        "pertinent": pertinent,
        "score_pertinence": score,
        "besoin_detecte": _propre(besoin),
        "objet": _propre(objet),
        "corps_mail": _propre(corps),
        "rationale": rationale.strip(),
    }


# Regex : remplace « Monsieur/Madame/Mademoiselle + Nom inventé » par « Bonjour, ».
# Capture les préfixes (Bonjour, Cher, Chère...) et un nom capitalized (1-3 mots).
_GREETING_NAME_RE = re.compile(
    r"(?:Bonjour\s+|Cher\s+|Chère\s+|Chers\s+|Chères\s+)?"
    r"(?:Monsieur|Madame|Mademoiselle)"
    r"\s+[A-ZÀ-Ÿ][A-Za-zà-ÿ\-]+(?:\s+[A-ZÀ-Ÿ][A-Za-zà-ÿ\-]+){0,2}"
    r"\s*[,:]?\s*",
    flags=re.UNICODE,
)


def _sanitiser_corps(corps: str) -> str:
    """Remplace tout « Monsieur X / Madame Y » inventé par « Bonjour, ».

    N'affecte que la première occurrence (le salut en début de corps). Les
    saluts génériques sans nom (« Monsieur, », « Madame, ») sont conservés.
    Nettoie aussi un éventuel « Bonjour, bonjour » résultant de la substitution.
    """
    if not corps:
        return corps
    corps = _GREETING_NAME_RE.sub("Bonjour, ", corps, count=1)
    # Collapser un double « Bonjour, bonjour » (ex. « Cher M. Dupont, bonjour. »)
    # en consommant une éventuelle ponctuation traînante (.,).
    corps = re.sub(r"Bonjour,\s*bonjour\b[.,]?", "Bonjour,", corps, flags=re.IGNORECASE, count=1)
    return corps


def _sanitiser_objet(objet: str | None) -> str | None:
    """Normalise l'objet : retire un éventuel préfixe 'Stage'/'Candidature'.

    Retourne ``None`` si ``objet`` est ``None`` ou vide après nettoyage.
    """
    if not objet:
        return objet
    o = objet.strip()
    # Si l'objet commence par "Stage" ou "Candidature" (+ séparateur), on retire.
    m = re.match(r"^(Stage|Candidature|Stage :|Candidature :)\s*[:\-]?\s*", o, re.IGNORECASE)
    if m:
        o = o[m.end():].strip()
    return o


def _domaine_libre(objet: str) -> str | None:
    """Cherche un mot-cé d'activité reconnu (``DOMAINE_ALIAS``) dans un objet libre.

    Utilisé quand le LLM n'a pas respecté le gabarit : plutôt que de jeter toute
    personnalisation, on récupère le mot-cé (« web », « .NET », « logiciel »…)
    pour reconstruire un objet conforme. Retourne ``None`` si rien n'est reconnu.
    """
    tokens = re.split(r"[^0-9a-zà-ÿ+#.]+", objet.casefold())
    for token in tokens:
        if not token:
            continue
        alias = DOMAINE_ALIAS.get(token)
        if alias:
            return alias
    return None


def _normaliser_objet(objet: str | None) -> tuple[str, bool]:
    """Ramène l'objet au gabarit imposé, entre 45 et 65 caractères.

    Règle de robustesse : **jamais d'exception**. Un objet du LLM absent, vide,
    hors bornes ou hors gabarit est remplacé par :data:`OBJET_REPLI` (objet
    standard dans les bornes), ce qui est tracé dans ``json_raw`` et la note de
    transition plutôt que de faire basculer le prospect en ``ERREUR_LLM``.

    Returns
    -------
    tuple[str, bool]
        ``(objet_final, repli_applique)`` — ``repli_applique`` vaut ``True``
        quand l'objet brut du LLM n'a pas pu être conservé tel quel.
    """
    brut = (objet or "").strip()
    if not brut:
        return OBJET_REPLI, True

    domaine = extraire_domaine(brut)
    conforme = domaine is not None
    if domaine is None:
        domaine = _domaine_libre(brut)

    candidat = construire_objet(domaine or DOMAINE_DEFAUT)
    if domaine and objet_dans_bornes(candidat):
        return candidat, not conforme
    return OBJET_REPLI, True


# ---------------------------------------------------------------------------
# Insertion en base
# ---------------------------------------------------------------------------
def _inserer_qualification(
    conn,
    prospect_id: int,
    model: str,
    score: int,
    recommande: int,
    argument: str,
    json_raw: str,
    tokens_in: int,
    tokens_out: int,
    *,
    commit: bool = False,
) -> None:
    """Insère une ligne dans la table ``qualifications``.

    ``json_raw`` contient l'objet JSON complet (pertinent, score_pertinence,
    besoin_detecte, objet, corps_mail, rationale).
    """
    conn.execute(
        """
        INSERT INTO qualifications
            (prospect_id, model, score, recommande, argument, json_raw, tokens_in, tokens_out)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (prospect_id, model, score, recommande, argument, json_raw, tokens_in, tokens_out),
    )
    # T3 : propagation du score LLM vers prospects.score (helper db.py,
    # meme connexion, meme transaction que l'insertion ci-dessus). Le helper
    # n'ecrit que la colonne score — la machine a etats reste verrouillee par
    # transition() (transition centralisee). Le commit reste sous le controle
    # de l'appelant (parametre ``commit`` de cette fonction).
    repercuter_score(prospect_id, score, conn, commit=False)
    if commit:
        conn.commit()


# ---------------------------------------------------------------------------
# Qualification d'un prospect
# ---------------------------------------------------------------------------
def qualifier_prospect(
    conn,
    prospect: dict[str, Any],
    entreprise: dict[str, Any],
    root: Path,
    max_input_tokens: int,
    *,
    model: str | None = None,
    temperature: float | None = None,
    max_tokens: int | None = None,
) -> dict[str, Any]:
    """Qualifie un prospect via le LLM et met à jour la base.

    Étapes :
      1. Transition ``CRAWLE -> A_QUALIFIER`` (commit, durable).
      2. Lecture du contexte Markdown (dédupliqué + plafonné à 2500 caractères).
      2b. **Pré-filtre lexical** : si aucun mot-clé informatique/logiciel/web
          n'est détecté dans le contexte, le prospect est refusé (REFUSE) à 0
          token, sans appel LLM (sobriété).
      3. Construction du prompt + appel LLM JSON (si pré-filtre OK).
      4. Validation/sanitisation du JSON.
      5. Insertion ``qualifications`` + transition finale (atomique).

    Returns
    -------
    dict
        ``{statut_final, score, pertinent, objet, corps_mail, besoin_detecte,
        rationale, model, tokens_in, tokens_out, pages_lues, erreur}``
    """
    prospect_id = prospect["id"]
    ancien_statut = prospect["statut"]

    # 1. Transition CRAWLE -> A_QUALIFIER (durable, commit).
    if ancien_statut == STATUT_CRAWLE:
        transition(conn, prospect_id, STATUT_A_QUALIFIER, commit=True)

    nom = entreprise.get("nom") or f"#{entreprise.get('entreprise_id')}"
    ville = entreprise.get("ville")
    email_contact = prospect.get("email_contact") or entreprise.get("email_contact")

    cfg = get_config()
    periode = cfg.profil.periode
    duree = cfg.profil.duree_semaines
    modele_qualif = model or cfg.llm.model_qualif

    # 2. Lecture du contexte Markdown (dédupliqué + plafonné à 2500 caractères).
    contexte, pages_lues = _lire_contexte_markdown(
        conn, prospect_id, root, max_input_tokens
    )

    # 2a. Repli radar : si le crawl a échoué (site 403/injoignable/SSL) mais
    # que la fiche json_raw (github_orgs/dork_radar) existe, elle sert de
    # contexte — le prospect n'est pas bloqué en ERREUR_CRAWL (cf. fetcher).
    fiche_radar = _fiche_radar_markdown(
        entreprise.get("source"), entreprise.get("json_raw")
    )
    if fiche_radar:
        if contexte:
            contexte = (
                _tronquer_caracteres(contexte, max(200, MAX_CHARS_LLM - len(fiche_radar)))
                + "\n\n## Fiche source (radar)\n\n"
                + fiche_radar
            )
        else:
            contexte = fiche_radar
            pages_lues = pages_lues + ["(fiche radar json_raw)"]

    # 2b. Pré-filtre lexical : si aucun mot-clé informatique/logiciel/web n'est
    # détecté dans le contexte, le prospect est refusé (REFUSE) à 0 token, sans
    # appel LLM (sobriété). Évite de consommer des tokens LLM pour des pages
    # sans rapport avec l'IT/logiciel/web.
    if contexte and not _contient_mot_cle_informatique(contexte):
        logger.info(
            "Pré-filtre lexical : prospect #%s refusé (aucun mot-clé informatique, 0 token)",
            prospect_id,
        )
        prefilter_rationale = (
            "Pré-filtre lexical : aucun mot-clé informatique/logiciel/web "
            "détecté dans le contexte crawlé."
        )
        prefilter_json = json.dumps(
            {
                "pertinent": 0,
                "score_pertinence": 0,
                "besoin_detecte": "",
                "objet": "",
                "corps_mail": "",
                "rationale": prefilter_rationale,
            },
            ensure_ascii=False,
        )
        try:
            _inserer_qualification(
                conn,
                prospect_id,
                model=modele_qualif,
                score=0,
                recommande=0,
                argument=prefilter_rationale,
                json_raw=prefilter_json,
                tokens_in=0,
                tokens_out=0,
                commit=False,
            )
            transition(
                conn,
                prospect_id,
                STATUT_REFUSE,
                note="pré-filtre lexical : aucun mot-clé informatique (0 token)",
                commit=False,
            )
            conn.commit()
        except Exception as e:
            conn.rollback()
            logger.error(
                "Pré-filtre lexical : échec insertion/transition pour #%s : %s",
                prospect_id,
                e,
            )
            try:
                transition(
                    conn,
                    prospect_id,
                    STATUT_ERREUR_LLM,
                    note=f"pré-filtre lexical: {e}",
                    commit=True,
                )
            except Exception as e2:
                logger.error(
                    "Transition ERREUR_LLM impossible pour #%s : %s", prospect_id, e2
                )
            return {
                "statut_final": STATUT_ERREUR_LLM,
                "score": 0,
                "pertinent": 0,
                "objet": None,
                "corps_mail": None,
                "besoin_detecte": None,
                "rationale": f"pré-filtre lexical (échec): {e}",
                "model": modele_qualif,
                "tokens_in": 0,
                "tokens_out": 0,
                "pages_lues": pages_lues,
                "erreur": str(e),
            }
        return {
            "statut_final": STATUT_REFUSE,
            "score": 0,
            "pertinent": 0,
            "objet": None,
            "corps_mail": None,
            "besoin_detecte": None,
            "rationale": prefilter_rationale,
            "model": modele_qualif,
            "tokens_in": 0,
            "tokens_out": 0,
            "pages_lues": pages_lues,
            "erreur": None,
        }

    user_prompt = build_user_prompt(
        entreprise_nom=nom,
        ville=ville,
        markdown_context=contexte,
        email_contact=email_contact,
        periode=periode,
        duree_semaines=duree,
        source=entreprise.get("source"),
        # Liens du candidat : transmis uniquement s'ils sont renseignés en
        # configuration (le LLM ne doit jamais en inventer).
        github_url=cfg.profil.github_url,
        portfolio_url=cfg.profil.portfolio_url,
    )

    # 3. Appel LLM JSON.
    try:
        result = chat_json(
            SYSTEM_PROMPT,
            user_prompt,
            model=model,
            temperature=temperature,
            max_tokens=max_tokens,
        )
    except LLMError as e:
        # Transition A_QUALIFIER -> ERREUR_LLM (autorisée par la machine à états).
        try:
            transition(
                conn,
                prospect_id,
                STATUT_ERREUR_LLM,
                note=f"LLM: {e}",
                commit=True,
            )
        except Exception as e2:
            logger.error("Transition ERREUR_LLM impossible pour #%s : %s", prospect_id, e2)
        return {
            "statut_final": STATUT_ERREUR_LLM,
            "score": None,
            "pertinent": None,
            "objet": None,
            "corps_mail": None,
            "besoin_detecte": None,
            "rationale": None,
            "model": modele_qualif,
            "tokens_in": 0,
            "tokens_out": 0,
            "pages_lues": pages_lues,
            "erreur": str(e),
        }

    # 4. Validation + sanitisation du JSON.
    try:
        data = _valider_json(result.json)
    except LLMError as e:
        try:
            transition(
                conn,
                prospect_id,
                STATUT_ERREUR_LLM,
                note=f"JSON invalide: {e}",
                commit=True,
            )
        except Exception as e2:
            logger.error("Transition ERREUR_LLM impossible pour #%s : %s", prospect_id, e2)
        return {
            "statut_final": STATUT_ERREUR_LLM,
            "score": None,
            "pertinent": None,
            "objet": None,
            "corps_mail": None,
            "besoin_detecte": None,
            "rationale": None,
            "model": result.model,
            "tokens_in": result.tokens_in,
            "tokens_out": result.tokens_out,
            "pages_lues": pages_lues,
            "erreur": f"JSON invalide: {e}",
        }

    # Sanitisation : noms inventés + objet.
    data["corps_mail"] = _sanitiser_corps(data["corps_mail"])
    data["objet"] = _sanitiser_objet(data["objet"])

    pertinent = data["pertinent"]
    score = data["score_pertinence"]

    # Objet : ramené au gabarit imposé (45 à 65 caractères) quand la candidature
    # est pertinente. Un refus garde un objet vide (aucune personnalisation à
    # envoyer). Le repli est tracé, jamais levé en exception.
    objet_replie = False
    if pertinent == 1:
        data["objet"], objet_replie = _normaliser_objet(data["objet"])
        if objet_replie:
            logger.info(
                "Objet hors bornes [%d-%d caractères] pour #%s : repli « %s »",
                OBJET_LONGUEUR_MIN,
                OBJET_LONGUEUR_MAX,
                prospect_id,
                data["objet"],
            )
    data["objet_replie"] = int(objet_replie)

    objet = data["objet"]
    corps = data["corps_mail"]
    besoin = data["besoin_detecte"]
    rationale = data["rationale"]

    # 5. Insertion qualification + transition finale (atomique).
    json_raw = json.dumps(data, ensure_ascii=False)
    try:
        _inserer_qualification(
            conn,
            prospect_id,
            model=result.model,
            score=score,
            recommande=pertinent,
            argument=rationale,
            json_raw=json_raw,
            tokens_in=result.tokens_in,
            tokens_out=result.tokens_out,
            commit=False,
        )

        if pertinent == 1 and score >= SEUIL_QUALIFIE:
            transition(
                conn,
                prospect_id,
                STATUT_QUALIFIE,
                note=(
                    f"score={score}/100 ; pertinent=1 ; {besoin[:80]}"
                    + (" ; objet standard (repli longueur)" if objet_replie else "")
                ),
                commit=False,
            )
            statut_final = STATUT_QUALIFIE
        else:
            transition(
                conn,
                prospect_id,
                STATUT_REFUSE,
                note=rationale[:200],
                commit=False,
            )
            statut_final = STATUT_REFUSE

        conn.commit()
    except Exception as e:
        conn.rollback()
        msg = f"échec insertion/transition : {type(e).__name__}: {e}"
        logger.exception("Échec qualification prospect #%s", prospect_id)
        try:
            transition(conn, prospect_id, STATUT_ERREUR_LLM, note=msg, commit=True)
        except Exception as e2:
            logger.error("Transition ERREUR_LLM impossible pour #%s : %s", prospect_id, e2)
        return {
            "statut_final": STATUT_ERREUR_LLM,
            "score": score,
            "pertinent": pertinent,
            "objet": objet,
            "corps_mail": corps,
            "besoin_detecte": besoin,
            "rationale": rationale,
            "model": result.model,
            "tokens_in": result.tokens_in,
            "tokens_out": result.tokens_out,
            "pages_lues": pages_lues,
            "erreur": msg,
        }

    return {
        "statut_final": statut_final,
        "score": score,
        "pertinent": pertinent,
        "objet": objet,
        "objet_replie": objet_replie,
        "corps_mail": corps,
        "besoin_detecte": besoin,
        "rationale": rationale,
        "model": result.model,
        "tokens_in": result.tokens_in,
        "tokens_out": result.tokens_out,
        "pages_lues": pages_lues,
        "erreur": None,
    }


# ---------------------------------------------------------------------------
# Boucle principale
# ---------------------------------------------------------------------------
def run_qualify(limit: int = 10) -> dict[str, Any]:
    """Qualifie jusqu'à ``limit`` prospects ``CRAWLE`` via le LLM.

    Returns
    -------
    dict
        Statistiques : ``traitees``, ``qualifies``, ``refuses``, ``erreurs``,
        ``tokens_in``, ``tokens_out``, ``detail``.
    """
    cfg = get_config()
    conn = connect(cfg.db_path)

    stats: dict[str, Any] = {
        "traitees": 0,
        "qualifies": 0,
        "refuses": 0,
        "erreurs": 0,
        "prefiltre_refuses": 0,
        "tokens_in": 0,
        "tokens_out": 0,
        "detail": [],
    }

    try:
        rows = _prospects_a_qualifier(conn, limit)
        if not rows:
            console.print(
                "[yellow]Aucun prospect à qualifier (statut CRAWLE ou A_QUALIFIER).[/yellow]"
            )
            return stats

        model = cfg.llm.model_qualif or cfg.env.model_fast
        max_input = cfg.llm.max_input_tokens

        # max_tokens pour la sortie LLM : le config.toml indique 600, mais Qwen3.8
        # active le mode "thinking" par défaut (bloc reasoning_content qui consomme
        # ~1300-1700 tokens avant le JSON final). On désactive le thinking via
        # client.chat_json(disable_thinking=True) et on porte max_tokens à 2000 en
        # filet de sécurité (couvre le cas où le thinking ne pourrait être désactivé).
        max_out = 2000

        # Chaîne de modèles réelle affichée dans le banner :
        # Ollama primaire (si actif) puis repli passerelle.
        if cfg.env.ollama_base_url:
            modele_affiche = (
                f"{cfg.env.ollama_model}@{cfg.env.ollama_base_url} "
                f"(timeout {cfg.env.ollama_timeout_sec}s) -> repli {model}"
            )
        else:
            modele_affiche = model

        console.print(
            f"\n[bold cyan]Qualification LLM[/bold cyan] — {len(rows)} prospect(s) — "
            f"modèle : {modele_affiche}\n"
            f"  Contexte max : {max_input} tokens/page — température : {cfg.llm.temperature}\n"
            f"  Sobriété : déduplication lignes + plafond {MAX_CHARS_LLM} caractères + "
            f"pré-filtre lexical (REFUSE à 0 token si aucun mot-clé IT)\n"
            f"  Objet : gabarit « Candidature stage <domaine> (6 sem. - mai/juin 2027) - "
            f"Alex Martin » ({OBJET_LONGUEUR_MIN}-{OBJET_LONGUEUR_MAX} caractères, "
            f"repli propre si hors bornes)\n"
            f"  Sortie max : {max_out} tokens (thinking désactivé) — "
            f"Seuil QUALIFIE : pertinent=1 ET score >= {SEUIL_QUALIFIE}"
        )

        with Progress(
            SpinnerColumn(),
            TextColumn("[progress.description]{task.description}"),
            BarColumn(),
            MofNCompleteColumn(),
            TimeElapsedColumn(),
            console=console,
            transient=False,
        ) as progress:
            task = progress.add_task("[green]Prospects qualifiés", total=len(rows))

            for row in rows:
                prospect = {
                    "id": row["prospect_id"],
                    "statut": row["statut"],
                    "email_contact": row["email_contact"],
                }
                entreprise = {
                    "entreprise_id": row["entreprise_id"],
                    "nom": row["nom"],
                    "ville": row["ville"],
                    "site_url": row["site_url"],
                    "code_postal": row["code_postal"],
                    "source": row["source"],
                    "json_raw": row["json_raw"],
                }
                nom = row["nom"] or f"#{row['entreprise_id']}"
                site = row["site_url"] or "(aucun)"
                progress.console.print(
                    f"  [cyan]#{row['prospect_id']}[/cyan] {nom[:40]:<40} {site[:35]}"
                )

                try:
                    result = qualifier_prospect(
                        conn,
                        prospect,
                        entreprise,
                        cfg.root,
                        max_input,
                        model=model,
                        temperature=cfg.llm.temperature,
                        max_tokens=max_out,
                    )
                except Exception as e:
                    # Sécurité : ne doit pas arriver (qualifier_prospect gère ses erreurs)
                    logger.exception("Exception non gérée prospect #%s", row["prospect_id"])
                    stats["traitees"] += 1
                    stats["erreurs"] += 1
                    stats["detail"].append({
                        "prospect_id": row["prospect_id"],
                        "nom": nom,
                        "statut": STATUT_ERREUR_LLM,
                        "score": None,
                        "objet": None,
                        "corps_mail": None,
                        "erreur": f"{type(e).__name__}: {e}",
                    })
                    progress.advance(task, 1)
                    continue

                stats["traitees"] += 1
                stats["tokens_in"] += result.get("tokens_in", 0)
                stats["tokens_out"] += result.get("tokens_out", 0)

                couleur = {
                    STATUT_QUALIFIE: "green",
                    STATUT_REFUSE: "yellow",
                    STATUT_ERREUR_LLM: "red",
                }.get(result["statut_final"], "white")

                # Détection du pré-filtre lexical (REFUSE à 0 token, sans appel LLM).
                est_prefiltre = (
                    result["statut_final"] == STATUT_REFUSE
                    and result.get("tokens_in", 0) == 0
                    and bool(result.get("rationale"))
                    and "pré-filtre lexical" in (result.get("rationale") or "").lower()
                )

                if result["statut_final"] == STATUT_QUALIFIE:
                    stats["qualifies"] += 1
                elif result["statut_final"] == STATUT_REFUSE:
                    stats["refuses"] += 1
                    if est_prefiltre:
                        stats["prefiltre_refuses"] += 1
                elif result["statut_final"] == STATUT_ERREUR_LLM:
                    stats["erreurs"] += 1

                # Affichage détaillé : score, objet, corps
                if result["erreur"]:
                    progress.console.print(
                        f"    -> [red]ERREUR_LLM[/red] {result['erreur']}"
                    )
                elif est_prefiltre:
                    # Pré-filtre lexical : refus à 0 token, aucun appel LLM.
                    progress.console.print(
                        f"    -> [{couleur}]{result['statut_final']:11}[/{couleur}] "
                        f"score=0/100 pertinent=NON tokens=0+0 "
                        f"[dim](pré-filtre lexical : aucun mot-clé informatique)[/dim]"
                    )
                else:
                    score = result["score"]
                    pert = "OUI" if result["pertinent"] == 1 else "NON"
                    progress.console.print(
                        f"    -> [{couleur}]{result['statut_final']:11}[/{couleur}] "
                        f"score={score}/100 pertinent={pert} "
                        f"tokens={result['tokens_in']}+{result['tokens_out']}"
                    )
                    progress.console.print(
                        f"       [bold]Objet[/bold] : {result['objet']}"
                    )
                    if result.get("objet_replie"):
                        progress.console.print(
                            f"       [dim](objet standard : objet LLM hors bornes "
                            f"{OBJET_LONGUEUR_MIN}-{OBJET_LONGUEUR_MAX} caractères)[/dim]"
                        )
                    progress.console.print(
                        f"       [bold]Corps[/bold] :\n"
                        f"{result['corps_mail']}"
                    )

                stats["detail"].append({
                    "prospect_id": row["prospect_id"],
                    "nom": nom,
                    "statut": result["statut_final"],
                    "score": result["score"],
                    "pertinent": result["pertinent"],
                    "objet": result["objet"],
                    "objet_replie": result.get("objet_replie", False),
                    "corps_mail": result["corps_mail"],
                    "besoin_detecte": result["besoin_detecte"],
                    "rationale": result["rationale"],
                    "tokens_in": result["tokens_in"],
                    "tokens_out": result["tokens_out"],
                    "pages_lues": result["pages_lues"],
                    "erreur": result["erreur"],
                })

                progress.advance(task, 1)

        _afficher_resume(stats)
        return stats
    finally:
        conn.close()


def _afficher_resume(stats: dict[str, Any]) -> None:
    """Affiche un tableau récapitulatif rich en fin de qualification."""
    table = Table(title="Qualification LLM — Résumé", show_lines=False)
    table.add_column("Métrique", style="cyan", no_wrap=True)
    table.add_column("Valeur", style="green", justify="right")
    table.add_row("Prospects traités", str(stats["traitees"]))
    table.add_row("QUALIFIE", str(stats["qualifies"]))
    table.add_row("REFUSE", str(stats["refuses"]))
    if stats.get("prefiltre_refuses", 0) > 0:
        table.add_row("  dont pré-filtre lexical", str(stats["prefiltre_refuses"]))
    table.add_row("ERREUR_LLM", str(stats["erreurs"]))
    table.add_row("Tokens entrée (total)", str(stats["tokens_in"]))
    table.add_row("Tokens sortie (total)", str(stats["tokens_out"]))

    console.print()
    console.print(table)

    # Détail par prospect
    detail = stats.get("detail", [])
    if detail:
        t2 = Table(title="Détail par prospect", show_lines=False)
        t2.add_column("ID", style="cyan", justify="right")
        t2.add_column("Entreprise", style="white")
        t2.add_column("Statut", style="yellow")
        t2.add_column("Score", justify="right")
        t2.add_column("Objet", style="green")
        for d in detail:
            couleur = {
                STATUT_QUALIFIE: "green",
                STATUT_REFUSE: "yellow",
                STATUT_ERREUR_LLM: "red",
            }.get(d["statut"], "white")
            score = str(d["score"]) if d["score"] is not None else "—"
            t2.add_row(
                str(d["prospect_id"]),
                (d["nom"] or "")[:35],
                f"[{couleur}]{d['statut']}[/{couleur}]",
                score,
                (d["objet"] or "—")[:60],
            )
        console.print(t2)

        # Corps des emails qualifiés
        qualifies = [d for d in detail if d["statut"] == STATUT_QUALIFIE and d["corps_mail"]]
        if qualifies:
            console.print()
            console.print("[bold green]=== Emails générés (QUALIFIE) ===[/bold green]")
            for d in qualifies:
                console.print()
                console.print(
                    f"[bold]#{d['prospect_id']} {d['nom'][:35]}[/bold] "
                    f"(score {d['score']}/100)"
                )
                console.print(f"[dim]Objet :[/dim] {d['objet']}")
                console.print(f"[dim]Besoin :[/dim] {d['besoin_detecte']}")
                console.print(f"[dim]Corps :[/dim]\n{d['corps_mail']}")

    console.print()


# ---------------------------------------------------------------------------
# CLI Typer
# ---------------------------------------------------------------------------
app = typer.Typer(
    add_completion=False,
    help="Qualification & hyper-personnalisation LLM des prospects crawlés.",
)


@app.command()
def run(
    limit: int = typer.Option(
        10,
        "--limit",
        help="Nombre maximum de prospects CRAWLE/A_QUALIFIER à qualifier.",
    ),
) -> None:
    """Qualifie les prospects CRAWLE via le LLM (Qwen3.8_Flash-3) en JSON strict."""
    stats = run_qualify(limit=limit)

    if stats["traitees"] == 0:
        raise typer.Exit(code=0)

    console.print(
        f"\n[bold green]{stats['qualifies']} qualifié(s)[/bold green] "
        f"({stats['traitees']} traité(s), "
        f"{stats['refuses']} refusé(s), "
        f"{stats['erreurs']} erreur(s))."
    )

    if stats["erreurs"] > 0 and stats["qualifies"] == 0:
        raise typer.Exit(code=1)


def main() -> None:
    """Point d'entrée pour ``python -m prospection.llm.qualify``."""
    app()


if __name__ == "__main__":
    main()

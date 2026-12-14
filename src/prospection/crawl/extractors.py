"""Extraction d'emails et nettoyage HTML -> Markdown léger (Module 2).

Responsabilités (aucune dépendance réseau, tout est purement CPU) :
  * :func:`extraire_emails` — extraction d'emails par regex, y compris les
    formes obfusquées (``[at]``, ``(at)``, ``{at}``, ``<at>``, ``AT``,
    ``AROBASE``, ``[dot]``, ``(dot)``, ``DOT``, ``POINT``), les liens
    ``mailto:`` et les liens d'e-mail protégé Cloudflare (``data-cfemail``,
    décodage XOR via :func:`decoder_cfemail`).
  * :func:`est_poubelle` — filtrage des adresses poubelle (``sentry``,
    ``wixpress``, ``example.com``, ``noreply``, ``no-reply``, domaines
    parasites de tiers, extensions d'image ``.webp``/``.png``/``.jpg``...).
  * :func:`classer_emails` — priorisation des emails (contact, info, rh,
    recrutement, stage, emploi... en tête).
  * :func:`score_email` — score de l'email candidat retenu après le crawl
    (``recrutement`` > ``jobs`` > ``rh`` > ``stage`` > ``carriere`` >
    ``contact`` > nominatif > autre, bonus si la page d'origine est une page
    de recrutement / stage / carrière).
  * :func:`html_vers_markdown` — nettoyage du HTML en Markdown léger
    (< 3500 tokens par défaut) pour le contexte LLM (Module 4). Inclut la
    déduplication des lignes répétitives (sobriété LLM).
  * :func:`empreinte_contenu` — SHA-256 du HTML brut (détection de changement
    entre deux crawls).

Sobriété LLM (Module 4) :
  * :func:`_dedupliquer_lignes` — supprime les lignes dupliquées (menus,
    footers répétés) pour réduire le bruit envoyé au LLM.
  * :func:`_tronquer_caracteres` — plafond strict en caractères (2500 par
    défaut), appliqué après la troncature en tokens.
  * :func:`_contient_mot_cle_informatique` — pré-filtre lexical : si aucun
    mot-clé informatique/logiciel/web n'est trouvé dans le contexte, le
    prospect est refusé (REFUSE) à 0 token, sans appel LLM.
  * :data:`MOTS_CLES_INFORMATIQUE` — liste des mots-clés IT/logiciel/web.

Le module est volontairement sans effet de bord et sans accès base de données
afin d'être testable isolément.
"""

from __future__ import annotations

import hashlib
import re
from html import unescape
from typing import Iterable
from urllib.parse import unquote

# ---------------------------------------------------------------------------
# Emails : regex et dés-obfuscation
# ---------------------------------------------------------------------------
# Email "classique" : user@domain.tld
_EMAIL_REGEX = re.compile(
    r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}",
    re.IGNORECASE,
)

# Liens mailto: (capture l'email, éventuellement URL-encodé avec %40 pour @)
# Forme 1 : mailto:user@domain.tld (déjà décodé par unescape des entités HTML)
_MAILTO_REGEX = re.compile(
    r"mailto:\s*([A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,})",
    re.IGNORECASE,
)
# Forme 2 : mailto:local%40domain.tld (URL-encodage : %40 = @, %2E = .)
# On capture large puis on décodera avec urllib.parse.unquote.
_MAILTO_ENCODED_REGEX = re.compile(
    r"mailto:\s*([A-Za-z0-9._%+\-]+%40[A-Za-z0-9.\-]+(?:%2E[A-Za-z]{2,}|\.[A-Za-z]{2,}))",
    re.IGNORECASE,
)

# Formes obfusquées : on capture 3 groupes (local, domaine, tld) puis on
# reconstruit l'email propre. Les séparateurs gérés :
#   @ : [at] (at) {at} <at> AT AROBASE AROBASE
#   . : [dot] (dot) {dot} <dot> DOT POINT  ou  .  (.) [.]
_OBFUSCATED_PATTERNS: list[re.Pattern[str]] = [
    # user [at] domain [dot] tld  (séparateurs entre crochets/parenthèses)
    re.compile(
        r"([A-Za-z0-9._%+\-]+)"                       # partie locale
        r"\s*[\[\(\{<]\s*at\s*[\]\)\}>]\s*"            # [at] / (at) / {at} / <at>
        r"([A-Za-z0-9.\-]+)"                          # domaine
        r"\s*[\[\(\{<]\s*dot\s*[\]\)\}>]\s*"           # [dot] / (dot) / {dot} / <dot>
        r"([A-Za-z]{2,})",                            # TLD
        re.IGNORECASE,
    ),
    # user [at] domain . tld  ( @[at] mais .  ou (.) ou [.])
    re.compile(
        r"([A-Za-z0-9._%+\-]+)"
        r"\s*[\[\(\{<]\s*at\s*[\]\)\}>]\s*"
        r"([A-Za-z0-9.\-]+)"
        r"(?:[\[\(\{<]\s*\.\s*[\]\)\}>]|\.)\s*"          # (.) ou [. ] ou .
        r"([A-Za-z]{2,})",
        re.IGNORECASE,
    ),
    # user AT domain DOT tld  (mots entiers séparés par espaces)
    re.compile(
        r"([A-Za-z0-9._%+\-]+)\s+AT\s+([A-Za-z0-9.\-]+)\s+DOT\s+([A-Za-z]{2,})",
        re.IGNORECASE,
    ),
    # user AROBASE domain POINT tld
    re.compile(
        r"([A-Za-z0-9._%+\-]+)\s+AROBASE\s+([A-Za-z0-9.\-]+)\s+POINT\s+([A-Za-z]{2,})",
        re.IGNORECASE,
    ),
    # user AROBASE domain DOT tld
    re.compile(
        r"([A-Za-z0-9._%+\-]+)\s+AROBASE\s+([A-Za-z0-9.\-]+)\s+DOT\s+([A-Za-z]{2,})",
        re.IGNORECASE,
    ),
    # user AT domain POINT tld
    re.compile(
        r"([A-Za-z0-9._%+\-]+)\s+AT\s+([A-Za-z0-9.\-]+)\s+POINT\s+([A-Za-z]{2,})",
        re.IGNORECASE,
    ),
]

# ---------------------------------------------------------------------------
# E-mails protégés Cloudflare (data-cfemail)
# ---------------------------------------------------------------------------
# Beaucoup de sites de PME sont derrière Cloudflare : l'e-mail est obfusqué
# dans un lien de la forme
#   <a href="/cdn-cgi/l/email-protection" class="__cf_email__"
#      data-cfemail="37524553445443524555...">[email&#160;protected]</a>
# La chaîne hexadécimale de l'attribut data-cfemail contient l'adresse
# chiffrée : le premier octet est la clé XOR, les suivants sont l'adresse
# XORée octet par octet avec cette clé (voir :func:`decoder_cfemail`).
_CFEMAIL_REGEX = re.compile(
    r'data-cfemail\s*=\s*["\']([0-9a-fA-F]+)["\']',
)


def decoder_cfemail(chaine_hex: str | None) -> str | None:
    """Décode la chaîne hexadécimale d'un lien e-mail protégé Cloudflare.

    Protocole : le premier octet est la clé XOR, les octets suivants sont
    l'adresse e-mail XORée octet par octet avec cette clé.

    Parameters
    ----------
    chaine_hex : str | None
        Valeur brute de l'attribut ``data-cfemail`` (hexadécimal, longueur
        paire, au moins 2 octets).

    Returns
    -------
    str | None
        Adresse décodée et normalisée (minuscules), ``None`` si la sortie
        n'est pas une adresse valide : entrée vide, hexadécimal invalide,
        longueur trop courte, caractères hors ASCII imprimables après
        décodage, ou regex e-mail non respectée.
    """
    if not chaine_hex:
        return None
    propre = chaine_hex.strip()
    # Minimum 2 octets (clé + 1 octet) et longueur paire.
    if len(propre) < 4 or len(propre) % 2:
        return None
    try:
        octets = bytes.fromhex(propre)
    except ValueError:
        return None
    cle = octets[0]
    corps = bytes(b ^ cle for b in octets[1:])
    # ASCII imprimable uniquement (0x20..0x7E) : sinon clé ou contenu invalide.
    if any(b < 0x20 or b > 0x7E for b in corps):
        return None
    adresse = _normaliser_email(corps.decode("ascii"))
    if not _est_valide(adresse):
        return None
    return adresse

# ---------------------------------------------------------------------------
# Adresses poubelle (domaines + parties locales)
# ---------------------------------------------------------------------------
# Domaines jetables (on compare le domaine lowercased).
POUBELLE_DOMAINS: frozenset[str] = frozenset({
    "example.com",
    "example.org",
    "example.net",
    "example.fr",
    "wixpress.com",
    "sentry.io",
    "sentry.com",
    "sentry.so",
    "yopmail.com",
    "mailinator.com",
    "temp-mail.org",
    "10minutemail.com",
    "guerrillamail.com",
    "discardmail.com",
    "trashmail.com",
    # Domaines parasites de tiers (radar web / annuaires / annuaire flags) :
    # les adresses qui les suivent ne proviennent jamais du site prospecte.
    "tavily.com",
    "doctrine.fr",
    "clustor.app",
    "map-france.com",
    "crwflags.com",
})

# Extensions de domaine considerees comme des images (faux emails issus de
# noms de fichiers, ex. logo.webp) : toute adresse dont le domaine se termine
# par l'une de ces extensions est rejetee.
_IMAGE_TLDS: frozenset[str] = frozenset({
    "webp", "png", "jpg", "jpeg", "gif", "svg",
})

# Adresses d'ingestion Sentry : cle publique (hash hexa) en partie locale +
# sous-domaine d'ingestion de forme o<numero>.ingest.sentry.io.
_SENTRY_INGEST_REGEX = re.compile(
    r"^[0-9a-f]{8,}@o\d+\.ingest\.sentry\.io$",
    re.IGNORECASE,
)

# Parties locales jetables (on compare la partie locale lowercased).
POUBELLE_LOCALPARTS: frozenset[str] = frozenset({
    "noreply",
    "no-reply",
    "donotreply",
    "do-not-reply",
    "ne-pas-repondre",
    "ne.pas.repondre",
    "sentry",
    "wixpress",
    "example",
    "test",
    "fake",
    "spam",
    "abuse",
    "postmaster",
    "webmaster",
    "root",
    "localhost",
    # Adresses parasites hors cible : RGPD/presse/placeholders.
    "dpo",
    "press",
    "presse",
    "rgpd",
    "privacy",
    "nom.nom",
    # Adresses fonctionnelles sans interlocuteur d'accueil (diffusion, comptabilite).
    "newsletter",
    "compta",
    "facturation",
})

# Sous-chaînes de parties locales considérées comme poubelle (ex. noreply-contact).
_POUBELLE_LOCAL_SUBSTRINGS: tuple[str, ...] = (
    "noreply",
    "no-reply",
    "donotreply",
    "do-not-reply",
    "ne-pas-repondre",
    "ne.pas.repondre",
)


# ---------------------------------------------------------------------------
# Normalisation et validation
# ---------------------------------------------------------------------------
def _normaliser_email(email: str) -> str:
    """Normalise un email : lower, strip, retire les points de fin."""
    e = email.strip().lower().rstrip(".")
    # Retire les espaces internes parasites (ex. "contact @ boite.fr" après dés-obf).
    e = e.replace(" ", "")
    return e


def _est_valide(email: str) -> bool:
    """Validation légère : local@domain.tld avec TLD >= 2 lettres."""
    return bool(_EMAIL_REGEX.fullmatch(email))


def est_poubelle(email: str) -> bool:
    """Indique si un email est une adresse poubelle (à filtrer).

    Règles (cumulatives) :
      * domaine dans :data:`POUBELLE_DOMAINS` (example.com, wixpress.com,
        sentry.io, tavily.com, doctrine.fr, clustor.app, map-france.com,
        crwflags.com...).
      * domaine se terminant par une extension d'image (:data:`_IMAGE_TLDS` :
        .webp, .png, .jpg, .jpeg, .gif, .svg — faux emails issus de noms de
        fichiers).
      * adresse d'ingestion Sentry (:data:`_SENTRY_INGEST_REGEX` : hash en
        partie locale + sous-domaine o<num>.ingest.sentry.io).
      * partie locale exacte dans :data:`POUBELLE_LOCALPARTS` (noreply, no-reply...).
      * partie locale contenant une sous-chaîne poubelle (noreply, no-reply...).
    """
    if "@" not in email:
        return True
    local, _, domain = email.partition("@")
    if domain in POUBELLE_DOMAINS:
        return True
    # Domaine qui se termine par une extension d'image (logo@acme.webp...).
    tld = domain.rsplit(".", 1)[-1] if "." in domain else domain
    if tld in _IMAGE_TLDS:
        return True
    # Cle publique d'ingestion Sentry (o<num>.ingest.sentry.io).
    if _SENTRY_INGEST_REGEX.match(f"{local}@{domain}"):
        return True
    if local in POUBELLE_LOCALPARTS:
        return True
    if any(bad in local for bad in _POUBELLE_LOCAL_SUBSTRINGS):
        return True
    return False


# ---------------------------------------------------------------------------
# Extraction
# ---------------------------------------------------------------------------
def extraire_emails(text: str | None) -> list[str]:
    """Extrait et dés-obfusque les emails d'un texte ou d'un HTML brut.

    Ordre de priorité (ordre de découverte conservé, dédupliqué) :
      1. Liens ``mailto:`` (haut confiance, déjà décodés).
      1bis. Liens d'e-mail protégé Cloudflare (``data-cfemail``, XOR).
      2. Emails obfusqués (``[at]``, ``(at)``, ``AT``, ``AROBASE`` + ``[dot]``...).
      3. Emails classiques (regex directe sur le texte décodé).

    Les adresses poubelle (:func:`est_poubelle`) sont filtrées.

    Returns
    -------
    list[str]
        Emails uniques, normalisés (lower), ordre de découverte, poubelle exclue.
    """
    if not text:
        return []
    # Décodage des entités HTML (&#64; -> @, &commat; -> , &amp; -> &, etc.)
    decoded = unescape(text)

    found: list[str] = []
    seen: set[str] = set()

    def _add(email: str) -> None:
        e = _normaliser_email(email)
        if not e or e in seen:
            return
        if not _est_valide(e):
            return
        if est_poubelle(e):
            return
        seen.add(e)
        found.append(e)

    # 1. Liens mailto: (avant tout, déjà décodés par unescape des entités HTML)
    for m in _MAILTO_REGEX.finditer(decoded):
        _add(m.group(1))
    # 1bis. Liens mailto: URL-encodés (mailto:local%40domain.tld -> local@domain.tld)
    for m in _MAILTO_ENCODED_REGEX.finditer(decoded):
        try:
            _add(unquote(m.group(1)))
        except Exception:
            _add(m.group(1).replace("%40", "@").replace("%2E", "."))

    # 1ter. Liens d'e-mail protégé Cloudflare (data-cfemail, clé XOR + octets)
    for m in _CFEMAIL_REGEX.finditer(decoded):
        adresse = decoder_cfemail(m.group(1))
        if adresse:
            _add(adresse)

    # 2. Emails obfusqués (par groupes local/domain/tld reconstruits)
    for pat in _OBFUSCATED_PATTERNS:
        for m in pat.finditer(decoded):
            local, domain, tld = m.group(1), m.group(2), m.group(3)
            _add(f"{local}@{domain}.{tld}")

    # 3. Emails classiques sur le texte décodé
    for m in _EMAIL_REGEX.finditer(decoded):
        _add(m.group(0))

    return found


def classer_emails(emails: Iterable[str]) -> list[str]:
    """Trie les emails par priorité métier (contact, info, rh, recrutement d'abord).

    Les emails non-prioritaires sont conservés à la fin, dans l'ordre d'origine.
    La liste en entrée doit déjà être dédupliquée.
    """
    pref_local = (
        "contact", "info", "rh", "recrutement", "recrut", "stage", "stages",
        "emploi", "emplois", "carriere", "carrieres", "accueil", "secretariat",
        "direction", "direction", "admin", "administration", "bureau", "office",
        "commercial", "dev", "developpement", "dsi", "informatique", "si",
    )

    def _score(email: str) -> int:
        local = email.split("@", 1)[0]
        # Match exact d'abord (score le plus bas)
        for i, p in enumerate(pref_local):
            if local == p:
                return i
        # Préfixe (ex. contact-entreprise, info.rh)
        for i, p in enumerate(pref_local):
            if local.startswith(p + "-") or local.startswith(p + ".") or local.startswith(p + "_"):
                return i + 100
        # Contient (ex. recrutement-lyon)
        for i, p in enumerate(pref_local):
            if p in local:
                return i + 200
        return 1000

    return sorted(emails, key=_score)


# ---------------------------------------------------------------------------
# Score de l'email candidat (choix de l'adresse retenue apres crawl)
# ---------------------------------------------------------------------------
# Ordre metier : plus le rang est bas, plus l'adresse est pertinente pour une
# demande de stage/alternance. Echelle par pas de 10 (le pas intermediaire 5 et 8
# distingue les variantes prefixees et par inclusion), ce qui garantit qu'une
# variante de ``recrutement`` reste devant un ``jobs`` exact, etc.
# Rang 70 = adresse nominative (prenom.nom@...), rang 80 = toute autre adresse.
_SCORE_LOCALPARTS: tuple[str, ...] = (
    "recrutement", "jobs", "rh", "stage", "carriere", "contact",
)
_SCORE_PAS: int = 10
_SCORE_RANG_PREFIXE: int = 5
_SCORE_RANG_INCLUSION: int = 8
_SCORE_RANG_NOMINATIF: int = 70
_SCORE_RANG_AUTRE: int = 80

# Bonus (vaut 1) quand l'email provient d'une page de recrutement : il ne sert
# que de departage, le rang de la partie locale reste premier. Le rang est donc
# multiplie par :data:`_SCORE_COEFF_RANG` pour laisser la place au departage.
_SCORE_BONUS_PAGE: int = 1
_SCORE_COEFF_RANG: int = 2

# Plus haut rang rencontre (:data:`_SCORE_RANG_AUTRE`) : sert a retourner un
# score croissant (plus eleve = meilleur) alors que les rangs sont decroissants.
_SCORE_RANG_MAX: int = _SCORE_RANG_AUTRE

# Separateurs consideres comme une adresse « nominative » (prenom.nom@,
# prenom-nom@, p.nom@). Le local doit avoir au moins deux segments de 2 lettres.
_NOMINATIF_REGEX = re.compile(r"^[a-z]{2,}[._\-][a-z._\-]+$")

# Segments d'URL indiquant une page de recrutement / stage / carriere.
_SCORE_MOTS_CLES_URL: tuple[str, ...] = ("recrutement", "stage", "carriere")


def _rang_local(local: str) -> int:
    """Rang metier de la partie locale (plus bas = plus pertinent).

    Match exact d'abord (``i * 10``), puis prefixe (``recrutement-lyon``), puis
    inclusion (``nous-recrutons``), puis adresse nominative, puis autre.
    """
    for i, p in enumerate(_SCORE_LOCALPARTS):
        if local == p:
            return i * _SCORE_PAS
    for i, p in enumerate(_SCORE_LOCALPARTS):
        if local.startswith((p + "-", p + ".", p + "_")):
            return i * _SCORE_PAS + _SCORE_RANG_PREFIXE
    for i, p in enumerate(_SCORE_LOCALPARTS):
        if p in local:
            return i * _SCORE_PAS + _SCORE_RANG_INCLUSION
    if _NOMINATIF_REGEX.match(local):
        return _SCORE_RANG_NOMINATIF
    return _SCORE_RANG_AUTRE


def score_email(email: str, page_url: str | None = None) -> int:
    """Score de pertinence d'un email candidat (plus eleve = meilleur).

    Barème (rang metier, :data:`_SCORE_LOCALPARTS`) :
    ``recrutement@`` > ``jobs@`` > ``rh@`` > ``stage@`` > ``carriere@`` >
    ``contact@`` > adresse nominative (``prenom.nom@``) > autre.

    Bonus de :data:`_SCORE_BONUS_PAGE` point si ``page_url`` contient un segment
    ``recrutement``, ``stage`` ou ``carriere`` (l'email a ete trouve sur une page
    dediee au recrutement : il vise plus probablement un interlocuteur RH). Ce
    bonus ne sert que de departage entre adresses de meme rang : il ne remonte
    jamais une adresse moins pertinente qu'une autre (le rang de la partie locale
    reste premier).

    Parameters
    ----------
    email : str
        Adresse e-mail (deja normalisee en general, la comparaison est lower).
    page_url : str | None
        URL de la page ou l'email a ete trouve. ``None`` ou vide : pas de bonus.

    Returns
    -------
    int
        Score ``>= 0`` (le plus eleve est retenu), ``-1`` si l'adresse est vide
        ou sans ``@``. A noter : contrairement a :func:`classer_emails` (tri
        croissant par rang), ici c'est le score le plus eleve qui est retenu.
    """
    if not email or "@" not in email:
        return -1
    local = email.split("@", 1)[0].strip().lower()
    score = _SCORE_COEFF_RANG * (_SCORE_RANG_MAX - _rang_local(local))
    if page_url:
        low = page_url.lower()
        if any(kw in low for kw in _SCORE_MOTS_CLES_URL):
            score += _SCORE_BONUS_PAGE
    return score


# ---------------------------------------------------------------------------
# HTML -> Markdown léger (< max_tokens)
# ---------------------------------------------------------------------------
# Tags retirés (tag + contenu) avant conversion markdownify : on garde le
# contenu utile (h1, p, a, ul, li, table...) et on jette le bruit.
_TAGS_A_RETIRER: list[str] = [
    "script", "style", "noscript", "iframe", "svg", "canvas",
    "nav", "footer", "header", "aside", "form", "button",
    "template", "meta", "link",
]


def _compter_tokens(text: str) -> int:
    """Compte les tokens via tiktoken (cl100k_base) avec fallback char/4."""
    try:
        import tiktoken

        enc = tiktoken.get_encoding("cl100k_base")
        return len(enc.encode(text))
    except Exception:
        return max(1, len(text) // 4)


def _tronquer_tokens(text: str, max_tokens: int) -> str:
    """Tronque le texte à ``max_tokens`` tokens (avec marqueur de tronquature)."""
    if _compter_tokens(text) <= max_tokens:
        return text
    try:
        import tiktoken

        enc = tiktoken.get_encoding("cl100k_base")
        tokens = enc.encode(text)
        return enc.decode(tokens[:max_tokens]).rstrip() + "\n\n…(contenu tronqué)"
    except Exception:
        # Fallback : ~4 caractères par token, coupure sur espace.
        char_limit = max_tokens * 4
        if len(text) <= char_limit:
            return text
        coupe = text[:char_limit].rsplit(" ", 1)[0]
        return coupe.rstrip() + "\n\n…(contenu tronqué)"


# ---------------------------------------------------------------------------
# Sobriété LLM : déduplication, plafond caractères, pré-filtre lexical
# ---------------------------------------------------------------------------
# Plafond en caractères du contexte envoyé au LLM (sobriété). Distinct du
# plafond en tokens (max_input_tokens = 3500) : 2500 caractères ≈ 600-800
# tokens, soit une réduction drastique du coût LLM par prospect.
MAX_CHARS_LLM: int = 2500


def _tronquer_caracteres(text: str, max_chars: int = MAX_CHARS_LLM) -> str:
    """Tronque le texte à ``max_chars`` caractères (avec marqueur de troncature).

    Contrairement à :func:`_tronquer_tokens` (basée sur tiktoken), cette
    fonction est une garde-fou simple et déterministe en caractères. Elle est
    appliquée **après** :func:`_tronquer_tokens` pour garantir un plafond
    strict en caractères (sobriété LLM).

    La coupure se fait sur un espace ou une fin de ligne si possible (évite de
    couper un mot en deux).
    """
    if not text or len(text) <= max_chars:
        return text
    # Cherche le dernier espace ou fin de ligne avant max_chars.
    coupe = text[:max_chars]
    dernier_sep = max(coupe.rfind(" "), coupe.rfind("\n"))
    if dernier_sep > max_chars * 0.7:
        coupe = coupe[:dernier_sep]
    return coupe.rstrip() + "\n\n…(contenu tronqué)"


def _dedupliquer_lignes(text: str) -> str:
    """Supprime les lignes dupliquées (exactes) d'un texte Markdown.

    Garde la première occurrence de chaque ligne significative, préserve
    l'ordre, et collapse les lignes vides consécutives (max 2). Les lignes
    très courtes (≤ 3 caractères) ou purement de ponctuation ne sont **pas**
    dédupliquées (pour préserver les séparateurs Markdown comme ``---`` ou
    les puces ``-``).

    But : réduire le bruit des crawls (menus de navigation, footers répétés
    sur chaque page) avant envoi au LLM (sobriété).
    """
    if not text:
        return text
    lines = text.splitlines()
    seen: set[str] = set()
    result: list[str] = []
    blank_run = 0
    for line in lines:
        stripped = line.strip()
        if not stripped:
            # Ligne vide : collapse (max 2 consécutives)
            if blank_run < 2:
                result.append(line)
            blank_run += 1
            continue
        blank_run = 0
        # Ne pas dédupliquer les lignes très courtes (séparateurs, puces).
        if len(stripped) <= 3:
            result.append(line)
            continue
        # Déduplication des lignes significatives (exactes).
        key = stripped
        if key in seen:
            continue
        seen.add(key)
        result.append(line)
    return "\n".join(result)


# ---------------------------------------------------------------------------
# Pré-filtre lexical : mot-clés informatique/logiciel/web
# ---------------------------------------------------------------------------
# Mots-clés indiquant qu'une page est pertinente pour une prospection stage en
# IT/logiciel/web. Si AUCUN de ces mots-clés n'est trouvé dans le contexte
# concaténé, le prospect est refusé (REFUSE) à 0 token sans appel LLM.
_MOTS_CLES_INFORMATIQUE: tuple[str, ...] = (
    # Informatique / IT général
    "informatique", "information technology", "ict",
    # Logiciel / Software / SaaS
    "logiciel", "logiciels", "software", "saas", "paas",
    # Développement / Dev
    "développement", "developpement", "développeur", "developpeur",
    "development", "developer", "programming", "programmation", "programation",
    "fullstack", "full-stack", "frontend", "front-end", "backend", "back-end",
    "coding", "code",
    # Langages & frameworks
    "python", "javascript", "typescript", "react", "angular", "vue",
    "nodejs", "node.js", "php", "ruby", "rust", "golang", "kotlin", "swift",
    "html", "css",
    # Web & API
    "web", "api", "graphql", "restful",
    # Cloud & DevOps
    "cloud", "aws", "azure", "devops", "docker", "kubernetes",
    "infrastructure", "ci/cd",
    # Data
    "database", "sql", "nosql", "mongodb", "postgresql", "mysql", "redis",
    "big data", "bigdata", "data science", "data engineer",
    # Sécurité
    "sécurité", "securite", "cybersécurité", "cybersecurite", "security",
    "cybersecurity", "cyber",
    # Réseau & système
    "réseau", "reseau", "network", "sysadmin", "système", "systeme",
    "linux", "serveur", "server", "hébergement", "hebergement",
    # IA / ML
    "intelligence artificielle", "machine learning", "deep learning",
    # Numérique / Digital
    "numérique", "numerique", "digital", "technologie", "technologies",
    # Mobile
    "mobile", "android", "application",
    # Stage / Alternance / Emploi
    "stage", "alternance", "apprentissage", "internship", "trainee",
    "emploi", "recrutement", "carrière", "carriere", "career",
    # Agilité
    "agile", "scrum",
    # Divers
    "startup", "plateforme", "platform", "dotnet",
)

# Précompilé : recherche case-insensitive avec frontières de mots.
# re.escape gère les caractères spéciaux (/, -, .) dans les mots-clés.
_MOTS_CLES_INFORMATIQUE_REGEX = re.compile(
    r"(?i)(" + "|".join(re.escape(k) for k in _MOTS_CLES_INFORMATIQUE) + r")",
)


def _contient_mot_cle_informatique(text: str | None) -> bool:
    """Vérifie si un texte contient au moins un mot-clé informatique/logiciel/web.

    Pré-filtre lexical : si aucun mot-clé n'est trouvé, la page n'est pas
    pertinente pour une prospection stage en IT et est refusée (REFUSE) à 0
    token, sans appel LLM (sobriété).

    Parameters
    ----------
    text : str | None
        Texte à analyser (Markdown concaténé des pages crawlées, ou tout autre
        texte). ``None`` ou chaîne vide retourne ``False``.

    Returns
    -------
    bool
        ``True`` si au moins un mot-clé informatique est présent, ``False`` sinon.
    """
    if not text:
        return False
    return bool(_MOTS_CLES_INFORMATIQUE_REGEX.search(text))


def _nettoyer_markdown(md: str) -> str:
    """Nettoyage post-conversion : lignes vides multiples, espaces trailing, ..."""
    # Lignes vides : max 2 consécutives
    md = re.sub(r"\n{3,}", "\n\n", md)
    # Espaces trailing par ligne
    md = "\n".join(line.rstrip() for line in md.splitlines())
    return md.strip() + "\n"


def html_vers_markdown(
    html: str | None,
    max_tokens: int = 3500,
    *,
    max_chars: int | None = None,
    dedup: bool = True,
) -> str:
    """Convertit du HTML en Markdown léger, tronqué à ``max_tokens`` tokens.

    Étapes :
      1. Suppression des tags de bruit (script, style, nav, footer, form...).
      2. Conversion via ``markdownify`` (heading_style ATX, autolinks).
      3. Nettoyage (lignes vides, espaces trailing).
      4. **Déduplication** des lignes répétitives (sobriété LLM).
      5. Troncature à ``max_tokens`` tokens (tiktoken cl100k_base, fallback char/4).
      6. Si ``max_chars`` est fourni, troncature finale à ``max_chars`` caractères.

    Parameters
    ----------
    html : str | None
        HTML brut (peut contenir des entités, du JS, du CSS...).
    max_tokens : int
        Plafond en tokens (défaut 3500, aligné sur ``config.llm.max_input_tokens``).
    max_chars : int | None
        Plafond en caractères (sobriété LLM). Si ``None``, pas de plafond en
        caractères. Si fourni, le Markdown est tronqué à ``max_chars``
        caractères après la troncature en tokens.
    dedup : bool
        Si ``True`` (défaut), les lignes dupliquées sont supprimées via
        :func:`_dedupliquer_lignes` (sobriété LLM).

    Returns
    -------
    str
        Markdown léger, tronqué si nécessaire. Chaîne vide si entrée vide.
    """
    if not html or not html.strip():
        return ""
    try:
        from bs4 import BeautifulSoup

        soup = BeautifulSoup(html, "lxml")
        for tag in soup(_TAGS_A_RETIRER):
            tag.decompose()
        corps = soup.body if soup.body else soup
        html_propre = str(corps)
    except Exception:
        # Fallback : regex brut pour retirer <script>...</script> et <style>...</style>
        html_propre = re.sub(
            r"<(script|style|noscript|iframe|svg|nav|footer|header|aside|form|button)[^>]*>.*?</\1>",
            "",
            html,
            flags=re.IGNORECASE | re.DOTALL,
        )

    try:
        from markdownify import markdownify as _md

        md = _md(
            html_propre,
            heading_style="ATX",
            autolinks=True,
            code_language="",
            escape_asterisks=False,
            escape_underscores=False,
            strip=["em", "i", "strong", "b"] if False else None,
        )
    except Exception:
        # Fallback ultime : on garde le texte brut décodé
        md = unescape(re.sub(r"<[^>]+>", " ", html_propre))
        md = re.sub(r"\s+", " ", md).strip()

    md = _nettoyer_markdown(md)
    if dedup:
        md = _dedupliquer_lignes(md)
    md = _tronquer_tokens(md, max_tokens)
    if max_chars is not None and max_chars > 0:
        md = _tronquer_caracteres(md, max_chars)
    return md


def empreinte_contenu(texte: str | None) -> str:
    """SHA-256 hexadécimal du texte (UTF-8). Retourne '' si entrée vide."""
    if not texte:
        return ""
    return hashlib.sha256(texte.encode("utf-8")).hexdigest()


__all__ = [
    "POUBELLE_DOMAINS",
    "POUBELLE_LOCALPARTS",
    "MAX_CHARS_LLM",
    "extraire_emails",
    "decoder_cfemail",
    "est_poubelle",
    "classer_emails",
    "score_email",
    "html_vers_markdown",
    "empreinte_contenu",
    "_compter_tokens",
    "_tronquer_tokens",
    "_tronquer_caracteres",
    "_dedupliquer_lignes",
    "_contient_mot_cle_informatique",
]

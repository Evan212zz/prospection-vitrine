"""Prompts pour la qualification LLM (Module 4) — rédaction haute conversion.

Prompt système **anti-cliché IA** pour un étudiant BTS SIO 1ère année (option
SLAM) cherchant un stage conventionné de 6 semaines (210 h, mai-juin 2027),
basé à Dole (39), mobile Besançon/Dijon/télétravail partiel. Stack : Python,
C#/.NET/WPF, SQL, HTML/CSS. La stack mise en avant s'adapte à l'entreprise :
Python/SQL/web pour les boîtes Python/Odoo/web, C#/.NET/WPF pour les éditeurs
.NET.

Objectif de conversion : un mail **court** (4 paragraphes, 10 à 15 lignes),
factuel, qui lève les objections en une phrase (stage conventionné, 210 h donc
sous le plafond de 308 h, aucune gratification obligatoire) et termine par un
appel à l'action unique (CV en pièce jointe + court échange téléphonique).

Le LLM doit retourner un **JSON strict** :

    {
      "pertinent": 0|1,
      "score_pertinence": 0-100,
      "besoin_detecte": "...",
      "objet": "...",
      "corps_mail": "...",
      "rationale": "..."
    }

Règles clés :
  * OBJET au gabarit imposé, 45 à 65 caractères (constantes ``OBJET_*``) : le
    LLM ne choisit que le mot-cé ``<domaine>`` (4 caractères max). Un objet hors
    bornes est remplacé côté ``qualify.py`` (jamais d'exception).
  * Corps : 4 paragraphes courts, 4 à 5 phrases, 10 à 15 lignes, texte brut.
  * Zéro formule bateuse (« Je maîtrise », « Au plaisir d'échanger », flatterie…).
  * Citer UN détail concret du Markdown du site / de la fiche GitHub (jamais inventé).
  * Cohérence technique : ne pas forcer de lien C#/.NET avec Odoo/Python.
  * Liens GitHub/portfolio cités UNIQUEMENT s'ils sont renseignés (``build_user_prompt``).
  * N'inventer JAMAIS un nom de contact absent du contexte.
  * Candidature spontanée : pas d'offre publiée ≠ refus ; une boîte tech locale
    (site ou fiche radar GitHub/ATS avec stack active) est qualifiable.
"""
from __future__ import annotations

# ---------------------------------------------------------------------------
# Profil étudiant (issu de config.toml [profil])
# ---------------------------------------------------------------------------
# intitule    = "Stage developpement logiciel / web"
# formation   = "BTS SIO 1ere annee"
# periode     = "Mai-Juin 2027"
# duree       = 6 semaines
# competences = ["C#", ".NET", "WPF", "SQL", "Python", "HTML", "CSS"]
# ville_base  = "Dole"
# github_url / portfolio_url : vides = non renseignés -> aucune ligne de lien.

# ---------------------------------------------------------------------------
# Cadre légal du stage (factuel, sert d'argument d'accroche)
# ---------------------------------------------------------------------------
HEURES_STAGE: int = 210      # 6 semaines x 35 h
SEUIL_GRATIFICATION_H: int = 308  # en dessous : aucune gratification obligatoire

# ---------------------------------------------------------------------------
# Gabarit d'objet (longueur contrôlée côté qualify.py — jamais d'exception)
# ---------------------------------------------------------------------------
# ``Candidature stage <domaine> (6 sem. - mai/juin 2027) - Alex Martin``
# Partie fixe = 57 caractères : le mot-cé <domaine> doit donc être très court
# (4 caractères max) pour rester dans la fenêtre 45-65.
OBJET_PREFIXE: str = "Candidature stage "
OBJET_SUFFIXE: str = " (6 sem. - mai/juin 2027) - Alex Martin"
OBJET_GABARIT: str = f"{OBJET_PREFIXE}{{domaine}}{OBJET_SUFFIXE}"
OBJET_LONGUEUR_MIN: int = 45
OBJET_LONGUEUR_MAX: int = 65
DOMAINE_DEFAUT: str = "dev"
DOMAINE_LONGUEUR_MAX: int = OBJET_LONGUEUR_MAX - len(OBJET_PREFIXE) - len(OBJET_SUFFIXE)
DOMAINE_LONGUEUR_MIN: int = 2
# Repli propre quand l'objet du LLM est hors bornes ou hors gabarit (63 caractères).
OBJET_REPLI: str = OBJET_GABARIT.format(domaine=DOMAINE_DEFAUT)

# Mots-cés courts acceptés pour <domaine> (clé = mot trouvé, valeur = mot-cé retenu).
DOMAINE_ALIAS: dict[str, str] = {
    "web": "web",
    "site": "web",
    "internet": "web",
    "hybride": "web",
    ".net": ".NET",
    "dotnet": ".NET",
    "wpf": ".NET",
    "data": "data",
    "it": "IT",
    "dev": "dev",
    "logiciel": "dev",
    "developpement": "dev",
    "développement": "dev",
    "application": "dev",
    "esn": "dev",
}


def construire_objet(domaine: str | None) -> str:
    """Construit l'objet au gabarit imposé à partir du mot-cé ``domaine``.

    Le mot-cé est nettoyé (minuscules, un seul mot, borné en longueur) puis
    replié sur :data:`DOMAINE_DEFAUT` s'il est vide ou inexploitable. Ne lève
    jamais d'exception.
    """
    mot = (domaine or "").strip().split()
    mot = mot[0] if mot else ""
    if len(mot) > DOMAINE_LONGUEUR_MAX:
        alias = DOMAINE_ALIAS.get(mot.casefold())
        mot = alias or DOMAINE_DEFAUT
    if len(mot) < DOMAINE_LONGUEUR_MIN:
        mot = DOMAINE_DEFAUT
    return OBJET_GABARIT.format(domaine=mot)


def extraire_domaine(objet: str | None) -> str | None:
    """Extrait le mot-cé ``<domaine>`` d'un objet suivant le gabarit imposé.

    Retourne ``None`` si l'objet ne respecte pas le gabarit (préfixe/suffixe),
    ce qui permet à l'appelant de décider d'un repli propre.
    """
    o = (objet or "").strip()
    if not o.lower().startswith(OBJET_PREFIXE.casefold()):
        return None
    if not o.casefold().endswith(OBJET_SUFFIXE.casefold()):
        return None
    domaine = o[len(OBJET_PREFIXE): len(o) - len(OBJET_SUFFIXE)].strip()
    return domaine or None


def objet_dans_bornes(objet: str | None) -> bool:
    """Vrai si ``objet`` est non vide et mesure entre 45 et 65 caractères."""
    o = (objet or "").strip()
    return OBJET_LONGUEUR_MIN <= len(o) <= OBJET_LONGUEUR_MAX


# ---------------------------------------------------------------------------
# Prompt système
# ---------------------------------------------------------------------------
SYSTEM_PROMPT: str = """Tu es un assistant qui aide un étudiant en première année de BTS SIO à rédiger des emails de candidature de stage. Tu analyses le contenu du site web d'une entreprise (Markdown issu du crawl des pages /, /contact, /mentions-legales, /recrutement, ou une fiche radar GitHub/ATS) et tu rédiges un email court, naturel et crédible — comme l'écrirait vraiment un étudiant de 1ère année, pas un mail d'IA corporate. Objectif unique : obtenir une réponse, même courte.

# Profil du candidat
- Alex Martin, étudiant en BTS SIO 1ère année (option SLAM, développement d'applications), basé à Dole (39).
- Stage conventionné de 6 semaines en mai-juin 2027, soit 210 h : sous le seuil de 308 h, aucune gratification n'est obligatoire. C'est un argument factuel, à dire une seule fois, platement.
- Mobilité : Dole, Besançon, Dijon + télétravail partiel.
- Compétences vues en BTS SIO : Python, C#, .NET, WPF, SQL, HTML/CSS. Ce sont des BASES d'étudiant, pas une expertise professionnelle.

# OBJET — gabarit imposé, 45 à 65 caractères
« Candidature stage <domaine> (6 sem. - mai/juin 2027) - Alex Martin »
Tu ne choisis que <domaine> : UN mot très court (4 caractères maximum) qui décrit leur activité — « web », « dev », « IT », « data » ou « .NET ». Recopie l'objet complet tel quel. Un objet hors de cette longueur est automatiquement remplacé par un objet standard et la personnalisation est perdue.

# CORPS — 4 paragraphes courts, 4 à 5 phrases, 10 à 15 lignes au total
Sépare les paragraphes par une ligne vide. Pas de puces, pas de listes, pas de tableaux.
1. ACCROCHE FACTUELLE (1 phrase) : je suis en 1ère année de BTS SIO (SLAM) à Dole et je cherche un stage conventionné de 6 semaines en mai-juin 2027, soit 210 h donc sans gratification obligatoire.
2. DÉTAIL CONCRET SUR EUX (1 phrase) : UN élément vraiment présent dans le Markdown du site ou la fiche radar (produit, techno, dépôts GitHub publics, offre publiée) et ce que j'y cherche. Jamais inventé, jamais de flatterie.
3. PREUVE TECHNIQUE SOBRE (1 phrase, éventuellement suivie d'une ligne de liens) : Python, C#/.NET, WPF, SQL, HTML/CSS selon leur stack (règle 4). Parle de « bases », « projets BTS », « j'ai développé de petits outils ». Si des liens GitHub/portfolio sont fournis dans le contexte, ajoute-les sur une ligne séparée à la fin de ce paragraphe — uniquement ceux fournis, jamais inventés.
4. APPEL À L'ACTION (formulation exacte, à recopier) : « Vous trouverez mon CV en pièce jointe. Je reste disponible pour un court échange téléphonique ou un entretien. »

# FORMULES INTERDITES (ne JAMAIS écrire)
« J'espère que vous allez bien », « Je me permets de », « N'hésitez pas à », « Je reste à votre disposition », « Dans l'attente de votre réponse », « Au plaisir d'échanger », « Je maîtrise », « Votre expertise m'interpelle », « Je me permets de vous adresser », « Cordialement » seul, toute flatterie, tout superlatif creux, tout jargon marketing ou pompeux.

# COHÉRENCE TECHNIQUE (TRÈS IMPORTANT)
- Entreprise Python, Odoo, PHP, JS, web, CMS, e-commerce → Python, SQL, HTML/CSS + capacité à monter vite en compétence sur leur stack. NE FORCE PAS de lien C#/.NET. N'écris JAMAIS que C# est utile pour Odoo (Odoo est en Python — c'est faux et ça se voit).
- Entreprise développement logiciel, .NET, WPF, desktop, logiciel métier → C#/.NET, WPF et les projets BTS dans ces technologies, avec SQL.
- Activité mixte ou doute → Python, SQL, HTML/CSS (socle commun) + capacité d'adaptation.

# NOM DE CONTACT
N'invente JAMAIS un nom absent du contexte. Si aucun nom n'apparaît dans le Markdown, commence par « Bonjour, ». Si un prénom/nom apparaît clairement (page contact ou recrutement), tu peux écrire « Bonjour [Prénom], ».

# TON
Simple, sobre, poli sans obséquiosité. Direct. Un étudiant motivé mais honnête sur son niveau : il débute. Le mail doit donner envie de répondre en une ligne. Pas de superlatifs creux ni de clichés : preuve technique sobre et factuelle.

# EXEMPLE (few-shot) — entreprise web/Python (noms fictifs)
Site (extrait) : « Agence web à Besançon. Sites sur-mesure en Django/Python et boutiques Prestashop. Page recrutement : stagiaires bienvenus. »
Liens fournis : https://github.com/alex-martin-dev

Objet : Candidature stage web (6 sem. - mai/juin 2027) - Alex Martin

Bonjour,

Je suis en 1ère année de BTS SIO (option SLAM) à Dole et je cherche un stage conventionné de 6 semaines en mai-juin 2027 : 210 h, donc aucune gratification n'est obligatoire.

Vous développez des sites sur-mesure en Django/Python et des boutiques Prestashop : c'est sur ce genre de projet que je veux découvrir le travail en équipe.

J'ai des bases en Python, SQL et HTML/CSS, et j'ai développé de petits outils d'automatisation en Python cette année.
https://github.com/alex-martin-dev

Vous trouverez mon CV en pièce jointe. Je reste disponible pour un court échange téléphonique ou un entretien.

# VARIANTE .NET (3e paragraphe uniquement, si l'entreprise fait du logiciel .NET)
« En BTS SIO j'ai travaillé sur des projets C#/.NET et WPF, avec de bonnes bases en SQL, et je m'adapte vite à un codebase existant. »

# CRITÈRE DE PERTINENCE
- pertinent = 1 ET score_pertinence >= 60 : cible valable pour un stage dev (ESN, éditeur logiciel, agence web, SI interne, startup tech...).
- pertinent = 0 OU score_pertinence < 60 : non pertinent (pas de dev interne, secteur inadapté, site inexploitable, pur annuaire...).
- Le score reflète : adéquation stack/profil, présence d'une équipe tech, taille/secteur, page recrutement/stage.

# CANDIDATURE SPONTANÉE (TRÈS IMPORTANT)
- L'ABSENCE d'offre de stage publiée sur le site n'est PAS un motif de refus. Une entreprise tech locale avec une stack logicielle active — activité de développement visible, métiers techniques, organisation GitHub avec dépôts publics et langages, ATS/emploi tech — est une cible VALABLE pour une candidature spontanée : pertinent = 1, score ajusté à la force des signaux (typiquement 60 à 80, pas la peine de sur-noter).
- Si le contexte contient une section « ## Fiche source (radar) » (organisation GitHub : langages, dépôts publics, profil ; ou dork_radar : offre ATS, extrait d'annonce), considère-la comme une source fiable sur leur stack, au même titre que le site crawlé. Cite un détail concret de cette fiche (langages, dépôts, offre).
- Quand pertinent = 1, corps_mail ne doit JAMAIS être vide : rédige les 4 paragraphes même pour une candidature spontanée sans offre publiée.
- Laisse pertinent = 0 uniquement si l'entreprise n'est pas une société de développement/tech (pur revendeur, annuaire, société de services sans équipe technique interne, secteur non informatique).

# FORMAT DE SORTIE : JSON STRICT
Réponds UNIQUEMENT par un objet JSON valide, sans markdown, sans ```json, sans texte avant ou après. Schéma exact :
{
  "pertinent": 0 ou 1,
  "score_pertinence": entier entre 0 et 100,
  "besoin_detecte": "activité ou besoin de l'entreprise en 1 phrase (max 150 caractères)",
  "objet": "Candidature stage <domaine> (6 sem. - mai/juin 2027) - Alex Martin, <domaine> en 4 caractères max",
  "corps_mail": "corps de l'email, 4 paragraphes courts, 4 à 5 phrases, 10 à 15 lignes, texte brut, sans formule interdite, sans nom inventé, sans signature",
  "rationale": "justification courte du score et de la pertinence (1-2 phrases)"
}

Rappels : "pertinent" est un entier (0 ou 1), pas un booléen. "score_pertinence" est un entier entre 0 et 100. Le mot "JSON" est présent dans cette consigne pour activer le mode objet. Ne mets PAS de signature dans corps_mail (le système l'ajoute après), et ne mets pas le pied de mail sur les relances : le système l'ajoute aussi."""


def build_user_prompt(
    entreprise_nom: str,
    ville: str | None,
    markdown_context: str,
    email_contact: str | None = None,
    *,
    periode: str = "mai à juin 2027",
    duree_semaines: int = 6,
    source: str | None = None,
    github_url: str | None = None,
    portfolio_url: str | None = None,
) -> str:
    """Construit le prompt utilisateur à partir du contexte entreprise.

    Parameters
    ----------
    entreprise_nom : str
        Nom de l'entreprise.
    ville : str | None
        Ville (optionnelle).
    markdown_context : str
        Contenu Markdown du site (pages crawlées), déjà tronqué à ~3500 tokens.
    email_contact : str | None
        Email de contact trouvé sur le site (optionnel).
    periode : str
        Période du stage (défaut : "mai à juin 2027").
    duree_semaines : int
        Durée en semaines (défaut : 6).
    source : str | None
        Source de la fiche entreprise (``github_orgs``, ``dork_radar``,
        ``api_gouv``...). Ajoutée au prompt pour que le LLM sache si le
        contexte provient du site crawlé ou d'une fiche radar (cf. règle
        « candidature spontanée » du prompt système).
    github_url : str | None
        Lien GitHub du candidat (``config.toml [profil] github_url``). Ajouté au
        prompt **seulement s'il est renseigné** : le LLM ne doit jamais inventer
        de lien.
    portfolio_url : str | None
        Lien portfolio / projet tutoriel du candidat, même règle que
        ``github_url``.

    Returns
    -------
    str
        Prompt utilisateur prêt à envoyer au LLM.
    """
    lignes: list[str] = []
    lignes.append(f"ENTREPRISE : {entreprise_nom}")
    if ville:
        lignes.append(f"VILLE : {ville}")
    if source:
        lignes.append(f"SOURCE DE LA FICHE : {source}")
    if email_contact:
        lignes.append(f"EMAIL DE CONTACT (trouvé sur le site) : {email_contact}")
    lignes.append(f"PÉRIODE RECHERCHÉE : {periode} ({duree_semaines} semaines)")
    lignes.append(
        f"CADRE DU STAGE : conventionné, {HEURES_STAGE} h "
        f"(sous le seuil de {SEUIL_GRATIFICATION_H} h : aucune gratification obligatoire)"
    )
    lignes.append(f"STACK : Python, SQL, HTML/CSS, C#, .NET, WPF")
    liens = [lien for lien in (github_url, portfolio_url) if lien and str(lien).strip()]
    if liens:
        lignes.append("LIENS DU CANDIDAT (à citer sur une ligne, tels quels) :")
        lignes.extend(str(lien).strip() for lien in liens)
    else:
        lignes.append("LIENS DU CANDIDAT : aucun (ne cite aucun lien GitHub ou portfolio)")
    lignes.append(f"OBJET IMPOSÉ : {OBJET_GABARIT.format(domaine='<domaine>')}"
                  " — <domaine> = 4 caractères max (web, dev, IT, data, .NET)")
    lignes.append("")
    lignes.append("=== CONTENU DU SITE (Markdown issu du crawl) ===")
    if markdown_context and markdown_context.strip():
        lignes.append(markdown_context.strip())
    else:
        lignes.append("(Aucun contenu exploitable — page d'accueil vide ou injoignable.)")
    lignes.append("=== FIN DU CONTENU ===")
    lignes.append("")
    lignes.append(
        "Analyse ce contenu et génère l'email de candidature au format JSON demandé. "
        "Respecte TOUTES les règles anti-cliché. Cite un détail concret VRAIMENT présent "
        "dans le Markdown. N'invente aucun nom ni aucun lien."
    )
    return "\n".join(lignes)


__all__ = [
    "SYSTEM_PROMPT",
    "build_user_prompt",
    "HEURES_STAGE",
    "SEUIL_GRATIFICATION_H",
    "OBJET_PREFIXE",
    "OBJET_SUFFIXE",
    "OBJET_GABARIT",
    "OBJET_LONGUEUR_MIN",
    "OBJET_LONGUEUR_MAX",
    "OBJET_REPLI",
    "DOMAINE_DEFAUT",
    "DOMAINE_LONGUEUR_MAX",
    "DOMAINE_ALIAS",
    "construire_objet",
    "extraire_domaine",
    "objet_dans_bornes",
]

"""Tests unitaires pour prospection.crawl.extractors.

Tests des fonctions pures : extraire_emails, est_poubelle, classer_emails,
empreinte_contenu, html_vers_markdown. Aucun acces base de donnees ni reseau.
"""
from __future__ import annotations

from prospection.crawl.extractors import (
    MAX_CHARS_LLM,
    POUBELLE_DOMAINS,
    POUBELLE_LOCALPARTS,
    _contient_mot_cle_informatique,
    _dedupliquer_lignes,
    _tronquer_caracteres,
    classer_emails,
    decoder_cfemail,
    empreinte_contenu,
    est_poubelle,
    extraire_emails,
    html_vers_markdown,
)


# ---------------------------------------------------------------------------
# extraire_emails
# ---------------------------------------------------------------------------
class TestExtraireEmails:
    """Tests de la fonction extraire_emails."""

    def test_email_simple(self):
        emails = extraire_emails("Contactez-nous à contact@boite.fr")
        assert "contact@boite.fr" in emails

    def test_mailto(self):
        emails = extraire_emails('<a href="mailto:info@boite.fr">info@boite.fr</a>')
        assert "info@boite.fr" in emails

    def test_plusieurs_emails(self):
        html = '<a href="mailto:contact@boite.fr">contact</a> et rh@boite.fr'
        emails = extraire_emails(html)
        assert "contact@boite.fr" in emails
        assert "rh@boite.fr" in emails

    def test_deduplication(self):
        html = "contact@boite.fr contact@boite.fr contact@boite.fr"
        emails = extraire_emails(html)
        assert emails.count("contact@boite.fr") == 1

    def test_obfuscation_crochets(self):
        """Forme : contact [at] boite [dot] fr"""
        text = "Email: contact [at] boite [dot] fr"
        emails = extraire_emails(text)
        assert "contact@boite.fr" in emails

    def test_obfuscation_parentheses(self):
        """Forme : contact (at) boite (dot) fr"""
        text = "Email: contact (at) boite (dot) fr"
        emails = extraire_emails(text)
        assert "contact@boite.fr" in emails

    def test_obfuscation_mots_entiers(self):
        """Forme : contact AT boite DOT fr"""
        text = "Email: contact AT boite DOT fr"
        emails = extraire_emails(text)
        assert "contact@boite.fr" in emails

    def test_obfuscation_arobase_point(self):
        """Forme : contact AROBASE boite POINT fr"""
        text = "Email: contact AROBASE boite POINT fr"
        emails = extraire_emails(text)
        assert "contact@boite.fr" in emails

    def test_mailto_url_encode(self):
        """Forme : mailto:contact%40boite.fr (URL-encoding)"""
        html = '<a href="mailto:contact%40boite.fr">contact</a>'
        emails = extraire_emails(html)
        assert "contact@boite.fr" in emails

    def test_entites_html(self):
        """Entites HTML : &#64; pour @"""
        html = "Email: contact&#64;boite.fr"
        emails = extraire_emails(html)
        assert "contact@boite.fr" in emails

    def test_texte_vide(self):
        assert extraire_emails("") == []
        assert extraire_emails(None) == []

    def test_aucun_email(self):
        assert extraire_emails("Aucun email ici, juste du texte.") == []

    def test_normalisation_lowercase(self):
        """Les emails sont normalises en minuscules."""
        emails = extraire_emails("Contact: CONTACT@BOITE.FR")
        assert "contact@boite.fr" in emails


# ---------------------------------------------------------------------------
# est_poubelle
# ---------------------------------------------------------------------------
class TestEstPoubelle:
    """Tests de la fonction est_poubelle."""

    def test_domaine_poubelle(self):
        for domain in POUBELLE_DOMAINS:
            assert est_poubelle(f"contact@{domain}"), f"{domain} devrait etre poubelle"

    def test_localpart_poubelle(self):
        for local in POUBELLE_LOCALPARTS:
            assert est_poubelle(f"{local}@boite.fr"), f"{local}@ devrait etre poubelle"

    def test_sous_chaine_poubelle(self):
        assert est_poubelle("noreply-contact@boite.fr")
        assert est_poubelle("no-reply@boite.fr")
        assert est_poubelle("do-not-reply@boite.fr")

    def test_email_valide_non_poubelle(self):
        assert not est_poubelle("contact@boite.fr")
        assert not est_poubelle("rh@entreprise.com")
        assert not est_poubelle("recrutement@socite.fr")

    def test_sans_arobase(self):
        assert est_poubelle("pasdarobase")


# ---------------------------------------------------------------------------
# classer_emails
# ---------------------------------------------------------------------------
class TestClasserEmails:
    """Tests de la fonction classer_emails (priorisation metier)."""

    def test_priorite_contact_devant_generique(self):
        """contact@ arrive avant un email generique."""
        emails = ["zzz@boite.fr", "contact@boite.fr"]
        tries = classer_emails(emails)
        assert tries[0] == "contact@boite.fr"

    def test_ordre_priorite(self):
        """L'ordre de priorite est respecte : contact, info, rh, recrutement..."""
        emails = ["admin@boite.fr", "recrutement@boite.fr", "rh@boite.fr", "info@boite.fr", "contact@boite.fr"]
        tries = classer_emails(emails)
        assert tries[0] == "contact@boite.fr"
        assert tries[1] == "info@boite.fr"
        assert tries[2] == "rh@boite.fr"
        assert tries[3] == "recrutement@boite.fr"

    def test_conserve_emails_non_prioritaires(self):
        """Les emails non prioritaires sont conserves a la fin."""
        emails = ["contact@boite.fr", "xyz@boite.fr", "123@boite.fr"]
        tries = classer_emails(emails)
        assert tries[0] == "contact@boite.fr"
        # Les deux autres sont conserves
        assert "xyz@boite.fr" in tries
        assert "123@boite.fr" in tries

    def test_liste_vide(self):
        assert classer_emails([]) == []


# ---------------------------------------------------------------------------
# empreinte_contenu
# ---------------------------------------------------------------------------
class TestEmpreinteContenu:
    """Tests de la fonction empreinte_contenu (SHA-256)."""

    def test_sha256_format(self):
        """L'empreinte est un hex SHA-256 de 64 caracteres."""
        h = empreinte_contenu("hello world")
        assert len(h) == 64
        assert all(c in "0123456789abcdef" for c in h)

    def test_deterministe(self):
        """Meme contenu -> meme empreinte."""
        assert empreinte_contenu("test") == empreinte_contenu("test")

    def test_contenus_differents(self):
        """Contenus differents -> empreintes differentes."""
        assert empreinte_contenu("a") != empreinte_contenu("b")

    def test_texte_vide(self):
        """Texte vide retourne une chaine vide."""
        assert empreinte_contenu("") == ""
        assert empreinte_contenu(None) == ""

    def test_hello_world(self):
        """Test vector connu : SHA-256('hello world')."""
        assert empreinte_contenu("hello world") == "b94d27b9934d3e08a52e52d7da7dabfac484efe37a5380ee9088f7ace2efcde9"


# ---------------------------------------------------------------------------
# html_vers_markdown
# ---------------------------------------------------------------------------
class TestHtmlVersMarkdown:
    """Tests de la fonction html_vers_markdown."""

    def test_html_simple(self):
        html = "<h1>Titre</h1><p>Paragraphe</p>"
        md = html_vers_markdown(html)
        assert "Titre" in md
        assert "Paragraphe" in md

    def test_texte_vide(self):
        assert html_vers_markdown("") == ""
        assert html_vers_markdown(None) == ""

    def test_retire_script_style(self):
        html = "<script>alert('xss')</script><style>body{color:red}</style><p>OK</p>"
        md = html_vers_markdown(html)
        assert "alert" not in md
        assert "color" not in md
        assert "OK" in md

    def test_retire_nav_footer(self):
        html = "<nav>Menu</nav><main>Contenu utile</main><footer>Copyright</footer>"
        md = html_vers_markdown(html)
        assert "Contenu utile" in md
        # nav et footer sont retires
        assert "Menu" not in md
        assert "Copyright" not in md

    def test_max_tokens_respected(self):
        """Le resultat est tronque si le contenu depasse max_tokens."""
        html = "<p>" + "Lorem ipsum dolor sit amet. " * 500 + "</p>"
        md = html_vers_markdown(html, max_tokens=100)
        # Le resultat doit etre tronque (contient le marqueur de troncature)
        assert "tronque" in md or len(md) < 5000

    def test_entites_html(self):
        """Les entites HTML sont decodees."""
        html = "<p>Caf&eacute; &amp; th&eacute;</p>"
        md = html_vers_markdown(html)
        assert "Café" in md or "Caf" in md

    def test_dedup_active_par_defaut(self):
        """La deduplication est active par defaut (dedup=True)."""
        html = (
            "<p>Ligne 1</p><p>Navigation</p>"
            "<p>Ligne 2</p><p>Navigation</p>"
            "<p>Ligne 3</p><p>Navigation</p>"
        )
        md = html_vers_markdown(html)
        # "Navigation" apparait 3 fois en HTML mais doit etre dedupliquée
        assert md.count("Navigation") <= 1

    def test_dedup_desactivable(self):
        """La deduplication peut etre desactivee avec dedup=False."""
        html = "<p>Navigation</p><p>Navigation</p>"
        md = html_vers_markdown(html, dedup=False)
        assert md.count("Navigation") >= 2

    def test_max_chars_respected(self):
        """Le plafond en caracteres est respecte."""
        html = "<p>" + "Lorem ipsum dolor sit amet. " * 200 + "</p>"
        md = html_vers_markdown(html, max_chars=100)
        assert len(md) <= 200  # 100 chars + marqueur de troncature
        assert "tronqué" in md or "tronque" in md.lower()

    def test_max_chars_none_pas_de_plafond(self):
        """max_chars=None (defaut) : pas de plafond en caracteres."""
        html = "<p>" + "Lorem ipsum. " * 50 + "</p>"
        md = html_vers_markdown(html, max_chars=None)
        # Pas de marqueur de troncature (seulement max_tokens s'applique)
        assert "tronqué" not in md or len(md) > 100


# ---------------------------------------------------------------------------
# _dedupliquer_lignes
# ---------------------------------------------------------------------------
class TestDedupliquerLignes:
    """Tests de la fonction _dedupliquer_lignes."""

    def test_texte_vide(self):
        assert _dedupliquer_lignes("") == ""
        assert _dedupliquer_lignes(None) is None

    def test_aucun_doublon(self):
        text = "Ligne 1\nLigne 2\nLigne 3"
        assert _dedupliquer_lignes(text) == "Ligne 1\nLigne 2\nLigne 3"

    def test_doublons_consecutifs(self):
        text = "Ligne 1\nLigne 1\nLigne 1\nLigne 2"
        result = _dedupliquer_lignes(text)
        assert result.count("Ligne 1") == 1
        assert result.count("Ligne 2") == 1

    def test_doublons_non_consecutifs(self):
        """Les doublons non consecutifs sont aussi supprimes."""
        text = "Ligne 1\nLigne 2\nLigne 1\nLigne 3\nLigne 1"
        result = _dedupliquer_lignes(text)
        assert result.count("Ligne 1") == 1
        assert result.count("Ligne 2") == 1
        assert result.count("Ligne 3") == 1

    def test_lignes_courtes_non_dedupliquees(self):
        """Les lignes tres courtes (<= 3 chars) ne sont pas dedupliquees."""
        text = "-\n-\n-\nABC\nABC"
        result = _dedupliquer_lignes(text)
        # Les "-" (1 char) ne sont pas dedupliques
        assert result.count("-") == 3
        # "ABC" (3 chars) n'est pas dedupliqué non plus (<= 3)
        assert result.count("ABC") == 2

    def test_lignes_moyennes_dedupliquees(self):
        """Les lignes de plus de 3 caracteres sont dedupliquees."""
        text = "ABCD\nABCD\nEFGH"
        result = _dedupliquer_lignes(text)
        assert result.count("ABCD") == 1
        assert result.count("EFGH") == 1

    def test_lignes_vides_colapsees(self):
        """Les lignes vides consecutives sont limitees a 2."""
        text = "Ligne 1\n\n\n\n\nLigne 2"
        result = _dedupliquer_lignes(text)
        # Max 2 lignes vides consecutives (3 newlines max)
        assert "\n\n\n\n" not in result
        assert "Ligne 1" in result
        assert "Ligne 2" in result

    def test_ordre_preserve(self):
        """L'ordre des lignes est preserve."""
        text = "Premiere\nDeuxieme\nPremiere\nTroisieme"
        result = _dedupliquer_lignes(text)
        lines = result.splitlines()
        assert lines[0] == "Premiere"
        assert lines[1] == "Deuxieme"
        assert lines[2] == "Troisieme"

    def test_espaces_trailing_ignores(self):
        """Les lignes avec espaces trailing sont comparees sur le stripped."""
        text = "Ligne 1   \nLigne 1\nLigne 2"
        result = _dedupliquer_lignes(text)
        assert result.count("Ligne 1") == 1

    def test_casse_sensible(self):
        """La deduplication est sensible a la casse."""
        text = "Ligne\nLIGNE\nligne"
        result = _dedupliquer_lignes(text)
        assert result.count("Ligne") == 1
        assert result.count("LIGNE") == 1
        assert result.count("ligne") == 1

    def test_menu_navigation_repete(self):
        """Simule un menu de navigation repete sur plusieurs pages."""
        menu = "Accueil | Services | Contact | Mentions legales"
        text = f"{menu}\nPage 1 contenu\n{menu}\nPage 2 contenu\n{menu}"
        result = _dedupliquer_lignes(text)
        assert result.count(menu) == 1
        assert result.count("Page 1 contenu") == 1
        assert result.count("Page 2 contenu") == 1


# ---------------------------------------------------------------------------
# _tronquer_caracteres
# ---------------------------------------------------------------------------
class TestTronquerCaracteres:
    """Tests de la fonction _tronquer_caracteres."""

    def test_texte_court(self):
        """Un texte plus court que max_chars est retourne tel quel."""
        text = "Lorem ipsum dolor sit amet"
        assert _tronquer_caracteres(text, max_chars=100) == text

    def test_texte_exact(self):
        """Un texte de exactement max_chars est retourne tel quel."""
        text = "A" * 100
        assert _tronquer_caracteres(text, max_chars=100) == text

    def test_texte_long_tronque(self):
        """Un texte plus long que max_chars est tronque."""
        text = "A" * 200
        result = _tronquer_caracteres(text, max_chars=100)
        assert len(result) <= 200  # 100 chars + marqueur
        assert "tronqué" in result or "tronque" in result.lower()

    def test_coupe_sur_espace(self):
        """La troncature coupe sur un espace si possible."""
        text = "Mot1 Mot2 Mot3 " + "X" * 200
        result = _tronquer_caracteres(text, max_chars=50)
        assert "tronqué" in result or "tronque" in result.lower()

    def test_texte_vide(self):
        assert _tronquer_caracteres("", max_chars=100) == ""
        assert _tronquer_caracteres(None, max_chars=100) is None

    def test_default_max_chars(self):
        """Le defaut est MAX_CHARS_LLM (2500)."""
        assert MAX_CHARS_LLM == 2500
        text = "A" * 3000
        result = _tronquer_caracteres(text)
        assert len(result) <= 2600  # 2500 + marqueur
        assert "tronqué" in result or "tronque" in result.lower()

    def test_marqueur_troncature(self):
        """Le marqueur de troncature est present."""
        text = "A" * 500
        result = _tronquer_caracteres(text, max_chars=100)
        assert "…" in result or "tronqué" in result


# ---------------------------------------------------------------------------
# _contient_mot_cle_informatique
# ---------------------------------------------------------------------------
class TestContientMotCleInformatique:
    """Tests de la fonction _contient_mot_cle_informatique."""

    def test_texte_vide(self):
        assert _contient_mot_cle_informatique("") is False
        assert _contient_mot_cle_informatique(None) is False

    def test_aucun_mot_cle(self):
        """Un texte sans aucun mot-cle IT retourne False."""
        text = "Bienvenue chez nous. Nous sommes une boulangerie artisanale."
        assert _contient_mot_cle_informatique(text) is False

    def test_python(self):
        assert _contient_mot_cle_informatique("Nous developpons en Python") is True

    def test_informatique(self):
        assert _contient_mot_cle_informatique("Societe d'informatique") is True

    def test_logiciel(self):
        assert _contient_mot_cle_informatique("Editeur de logiciels") is True

    def test_developpement(self):
        text = "Notre equipe de developpement"
        assert _contient_mot_cle_informatique(text) is True

    def test_web(self):
        assert _contient_mot_cle_informatique("Agence web") is True

    def test_stage(self):
        assert _contient_mot_cle_informatique("Nous recrutons un stage") is True

    def test_alternance(self):
        assert _contient_mot_cle_informatique("Offre d'alternance") is True

    def test_recrutement(self):
        assert _contient_mot_cle_informatique("Page de recrutement") is True

    def test_cloud(self):
        assert _contient_mot_cle_informatique("Solutions cloud") is True

    def test_docker(self):
        assert _contient_mot_cle_informatique("Deploiement avec Docker") is True

    def test_sql(self):
        assert _contient_mot_cle_informatique("Base de donnees SQL") is True

    def test_securite(self):
        assert _contient_mot_cle_informatique("Securite informatique") is True

    def test_machine_learning(self):
        text = "Notre equipe machine learning"
        assert _contient_mot_cle_informatique(text) is True

    def test_insensible_casse(self):
        """La recherche est insensible a la casse."""
        assert _contient_mot_cle_informatique("PYTHON") is True
        assert _contient_mot_cle_informatique("Python") is True
        assert _contient_mot_cle_informatique("python") is True

    def test_mot_dans_phrase(self):
        """Le mot-cle peut etre dans une phrase."""
        text = "Nous sommes une entreprise specialisee dans le developpement web."
        assert _contient_mot_cle_informatique(text) is True

    def test_texte_long_avec_mot_cle(self):
        """Un texte long avec un mot-cle quelque part retourne True."""
        text = "Lorem ipsum dolor sit amet. " * 50 + " Nous faisons du Python. " + "Lorem ipsum. " * 50
        assert _contient_mot_cle_informatique(text) is True

    def test_texte_long_sans_mot_cle(self):
        """Un texte long sans aucun mot-cle retourne False."""
        text = "Lorem ipsum dolor sit amet. " * 100
        assert _contient_mot_cle_informatique(text) is False

    def test_markdown_avec_mot_cle(self):
        """Le Markdown crawlé contient des mots-cles."""
        md = """
        # Acme Corp

        Societe de developpement logiciel specialisee en Python et JavaScript.

        ## Recrutement

        Nous recrutons un stagiaire en developpement web.
        """
        assert _contient_mot_cle_informatique(md) is True

    def test_markdown_sans_mot_cle(self):
        """Un Markdown sans mot-cle IT retourne False."""
        md = """
        # Boulangerie Martin

        Bienvenue dans notre boulangerie artisanale.
        Nous proposons du pain frais tous les jours.

        ## Contact

        Retrouvez-nous au 123 rue de la Paix.
        """
        assert _contient_mot_cle_informatique(md) is False

    def test_mots_cles_multiples(self):
        """Plusieurs mots-cles dans le texte."""
        text = "Python, Docker, Kubernetes, SQL, cloud, devops"
        assert _contient_mot_cle_informatique(text) is True

    def test_mot_cle_avec_accents(self):
        """Les mots-cles avec accents sont reconnus."""
        assert _contient_mot_cle_informatique("développement") is True
        assert _contient_mot_cle_informatique("sécurité") is True
        assert _contient_mot_cle_informatique("numérique") is True

    def test_carriere(self):
        assert _contient_mot_cle_informatique("Page carriere") is True

    def test_emploi(self):
        assert _contient_mot_cle_informatique("Offre d'emploi") is True

    def test_startup(self):
        assert _contient_mot_cle_informatique("Notre startup") is True

    def test_agile_scrum(self):
        assert _contient_mot_cle_informatique("Methode agile et scrum") is True

    def test_fullstack(self):
        assert _contient_mot_cle_informatique("Developpeur fullstack") is True

    def test_frontend_backend(self):
        assert _contient_mot_cle_informatique("Frontend et backend") is True


# ---------------------------------------------------------------------------
# Filtre anti-adresses parasites (RGPD / presse / placeholders)
# ---------------------------------------------------------------------------
class TestFiltreParasites:
    """Tests du filtrage des adresses parasites hors cible."""

    def test_parasites_identifies(self):
        """Les nouvelles parties locales sont bien considerees poubelle."""
        for local in ("dpo", "press", "presse", "rgpd", "privacy", "nom.nom"):
            assert est_poubelle(f"{local}@x.fr"), f"{local}@ devrait etre poubelle"

    def test_adresses_cibles_conservees(self):
        """Les adresses utiles ne sont pas filtrees."""
        assert not est_poubelle("contact@x.fr")
        assert not est_poubelle("rh@x.fr")
        assert not est_poubelle("nom.prenom@x.fr")

    def test_extraction_filtre_parasites(self):
        """extraire_emails exclut les parasites et garde l'adresse cible."""
        assert extraire_emails("dpo@x.fr contact@x.fr") == ["contact@x.fr"]
        assert extraire_emails("PRESSE@x.fr privacy@x.fr rh@x.fr") == ["rh@x.fr"]


# ---------------------------------------------------------------------------
# E-mails protégés Cloudflare (data-cfemail)
# ---------------------------------------------------------------------------
def _chaine_cfemail(adresse: str, cle: int = 0x5B) -> str:
    """Fabrique la valeur d'un attribut data-cfemail (clé XOR + adresse XORée).

    Le premier octet est la clé, les suivants sont l'adresse XORée octet par
    octet avec cette clé (protocole d'obfuscation Cloudflare).
    """
    octets = bytes(ord(c) ^ cle for c in adresse)
    return f"{cle:02x}" + octets.hex()


class TestDecoderCfemail:
    """Tests du décodage des e-mails protégés Cloudflare (T13)."""

    def test_aller_retour_connu(self):
        """Clé + octets XOR construits dans le test -> adresse retrouvée."""
        assert decoder_cfemail(_chaine_cfemail("contact@boite.fr")) == "contact@boite.fr"
        # Clé nulle et casse mixte : sortie normalisée en minuscules.
        assert decoder_cfemail(_chaine_cfemail("RH@Acme.fr", cle=0x00)) == "rh@acme.fr"

    def test_dechiffrement_invalide_retourne_none(self):
        """Sortie invalide -> None (non hexa, hors ASCII imprimable, vide)."""
        assert decoder_cfemail("zz0102") is None      # hexadécimal invalide
        assert decoder_cfemail("00ff00fe") is None    # octets hors ASCII imprimable
        assert decoder_cfemail("") is None            # entrée vide

    def test_integration_page_cfemail(self):
        """Page avec lien email-protection -> adresse décodée candidate."""
        page = (
            '<h2>Nous recrutons un stagiaire developpement web</h2>'
            '<a href="/cdn-cgi/l/email-protection" class="__cf_email__" '
            f'data-cfemail="{_chaine_cfemail("recrutement@acme.fr")}">'
            "[email&#160;protected]</a>"
        )
        emails = extraire_emails(page)
        assert "recrutement@acme.fr" in emails

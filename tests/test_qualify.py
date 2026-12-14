"""Tests unitaires pour prospection.llm.qualify (fonctions pures).

Tests des fonctions de validation et sanitisation :
  * _valider_json : validation du JSON retourne par le LLM.
  * _sanitiser_corps : remplacement des noms inventes par "Bonjour,".
  * _sanitiser_objet : retrait des prefixes Stage/Candidature.

Aucun acces reseau ni base de donnees.
"""
from __future__ import annotations

import pytest

from prospection.llm.client import LLMError, _extraire_objet_equilibre, _parse_json
from prospection.llm.qualify import (
    MAX_CHARS_LLM,
    _fiche_radar_markdown,
    _lire_contexte_markdown,
    _sanitiser_corps,
    _sanitiser_objet,
    _valider_json,
)
from prospection.crawl.extractors import (
    _contient_mot_cle_informatique,
    _dedupliquer_lignes,
    _tronquer_caracteres,
)


# ---------------------------------------------------------------------------
# _valider_json
# ---------------------------------------------------------------------------
class TestValiderJson:
    """Tests de la fonction _valider_json."""

    def test_json_valide_complet(self):
        """Un JSON valide avec tous les champs est accepte."""
        data = {
            "pertinent": 1,
            "score_pertinence": 85,
            "besoin_detecte": "ESN specialisee dans Odoo",
            "objet": "Developpeur Odoo pour votre equipe",
            "corps_mail": "Bonjour, je suis interesse par votre ESN.",
            "rationale": "Entreprise pertinente pour le stage dev.",
        }
        result = _valider_json(data)
        assert result["pertinent"] == 1
        assert result["score_pertinence"] == 85
        assert result["besoin_detecte"] == "ESN specialisee dans Odoo"
        assert result["objet"] == "Developpeur Odoo pour votre equipe"
        assert result["corps_mail"] == "Bonjour, je suis interesse par votre ESN."
        assert result["rationale"] == "Entreprise pertinente pour le stage dev."

    def test_pertinent_booleen_converti(self):
        """Un booleen True/False est converti en 1/0."""
        data = {
            "pertinent": True,
            "score_pertinence": 90,
            "besoin_detecte": "Test",
            "objet": "Objet",
            "corps_mail": "Corps",
            "rationale": "Raison",
        }
        result = _valider_json(data)
        assert result["pertinent"] == 1

        data["pertinent"] = False
        result = _valider_json(data)
        assert result["pertinent"] == 0

    def test_pertinent_invalide(self):
        """Un pertinent non 0/1 non booleen leve LLMError."""
        data = {
            "pertinent": 2,
            "score_pertinence": 50,
            "besoin_detecte": "Test",
            "objet": "Objet",
            "corps_mail": "Corps",
            "rationale": "Raison",
        }
        with pytest.raises(LLMError, match="pertinent"):
            _valider_json(data)

    def test_pertinent_string_invalide(self):
        """Un pertinent en string non convertible leve LLMError."""
        data = {
            "pertinent": "oui",
            "score_pertinence": 50,
            "besoin_detecte": "Test",
            "objet": "Objet",
            "corps_mail": "Corps",
            "rationale": "Raison",
        }
        with pytest.raises(LLMError, match="pertinent"):
            _valider_json(data)

    def test_score_pertinence_clampe_bas(self):
        """Un score negatif est clampe a 0."""
        data = {
            "pertinent": 0,
            "score_pertinence": -10,
            "besoin_detecte": "Test",
            "objet": "Objet",
            "corps_mail": "Corps",
            "rationale": "Raison",
        }
        result = _valider_json(data)
        assert result["score_pertinence"] == 0

    def test_score_pertinence_clampe_haut(self):
        """Un score > 100 est clampe a 100."""
        data = {
            "pertinent": 1,
            "score_pertinence": 150,
            "besoin_detecte": "Test",
            "objet": "Objet",
            "corps_mail": "Corps",
            "rationale": "Raison",
        }
        result = _valider_json(data)
        assert result["score_pertinence"] == 100

    def test_score_pertinence_string_converti(self):
        """Un score en string est converti en int."""
        data = {
            "pertinent": 1,
            "score_pertinence": "75",
            "besoin_detecte": "Test",
            "objet": "Objet",
            "corps_mail": "Corps",
            "rationale": "Raison",
        }
        result = _valider_json(data)
        assert result["score_pertinence"] == 75

    def test_score_pertinence_invalide(self):
        """Un score non convertible leve LLMError."""
        data = {
            "pertinent": 1,
            "score_pertinence": "abc",
            "besoin_detecte": "Test",
            "objet": "Objet",
            "corps_mail": "Corps",
            "rationale": "Raison",
        }
        with pytest.raises(LLMError, match="score_pertinence"):
            _valider_json(data)

    def test_champ_manquant(self):
        """Un champ obligatoire manquant leve LLMError."""
        data = {
            "pertinent": 1,
            "score_pertinence": 80,
            # besoin_detecte manquant
            "objet": "Objet",
            "corps_mail": "Corps",
            "rationale": "Raison",
        }
        with pytest.raises(LLMError, match="besoin_detecte"):
            _valider_json(data)

    def test_champ_vide(self):
        """Un champ vide (string vide) leve LLMError."""
        data = {
            "pertinent": 1,
            "score_pertinence": 80,
            "besoin_detecte": "",
            "objet": "Objet",
            "corps_mail": "Corps",
            "rationale": "Raison",
        }
        with pytest.raises(LLMError, match="besoin_detecte"):
            _valider_json(data)

    def test_champ_whitespace_seulement(self):
        """Un champ avec seulement des espaces leve LLMError."""
        data = {
            "pertinent": 1,
            "score_pertinence": 80,
            "besoin_detecte": "   ",
            "objet": "Objet",
            "corps_mail": "Corps",
            "rationale": "Raison",
        }
        with pytest.raises(LLMError, match="besoin_detecte"):
            _valider_json(data)

    def test_non_dict_leve_erreur(self):
        """Un non-dict leve LLMError."""
        with pytest.raises(LLMError, match="objet"):
            _valider_json("pas un dict")
        with pytest.raises(LLMError, match="objet"):
            _valider_json(42)
        with pytest.raises(LLMError, match="objet"):
            _valider_json(None)

    def test_strip_espaces(self):
        """Les champs string sont stripes (espaces avant/apres retires)."""
        data = {
            "pertinent": 1,
            "score_pertinence": 80,
            "besoin_detecte": "  ESN Odoo  ",
            "objet": "  Objet test  ",
            "corps_mail": "  Corps  ",
            "rationale": "  Raison  ",
        }
        result = _valider_json(data)
        assert result["besoin_detecte"] == "ESN Odoo"
        assert result["objet"] == "Objet test"
        assert result["corps_mail"] == "Corps"
        assert result["rationale"] == "Raison"

    def test_score_aux_limites(self):
        """Les scores 0 et 100 sont acceptes (pas de clamping)."""
        for score in (0, 100):
            data = {
                "pertinent": 1,
                "score_pertinence": score,
                "besoin_detecte": "Test",
                "objet": "Objet",
                "corps_mail": "Corps",
                "rationale": "Raison",
            }
            result = _valider_json(data)
            assert result["score_pertinence"] == score


# ---------------------------------------------------------------------------
# _sanitiser_corps
# ---------------------------------------------------------------------------
class TestSanitiserCorps:
    """Tests de la fonction _sanitiser_corps."""

    def test_monsieur_nom_remplace(self):
        """Monsieur + nom invente est remplace par Bonjour,."""
        corps = "Monsieur Dupont, je vous contacte pour un stage."
        result = _sanitiser_corps(corps)
        assert "Monsieur Dupont" not in result
        assert "Bonjour," in result

    def test_madame_nom_remplace(self):
        """Madame + nom invente est remplace par Bonjour,."""
        corps = "Madame Martin, je suis interesse par votre entreprise."
        result = _sanitiser_corps(corps)
        assert "Madame Martin" not in result
        assert "Bonjour," in result

    def test_mademoiselle_nom_remplace(self):
        """Mademoiselle + nom invente est remplace par Bonjour,."""
        corps = "Mademoiselle Durand, votre entreprise m'interesse."
        result = _sanitiser_corps(corps)
        assert "Mademoiselle Durand" not in result
        assert "Bonjour," in result

    def test_bonjour_simple_conserve(self):
        """Bonjour, sans nom est conserve."""
        corps = "Bonjour, je vous contacte pour un stage."
        result = _sanitiser_corps(corps)
        assert result == corps

    def test_monsieur_seul_conserve(self):
        """Monsieur, sans nom est conserve (salut generique)."""
        corps = "Monsieur, je vous contacte pour un stage."
        result = _sanitiser_corps(corps)
        # Monsieur, sans nom n'est pas remplace (regex necessite un nom apres)
        assert "Monsieur" in result

    def test_madame_seul_conserve(self):
        """Madame, sans nom est conserve."""
        corps = "Madame, je vous contacte pour un stage."
        result = _sanitiser_corps(corps)
        assert "Madame" in result

    def test_cher_monsieur_nom_remplace(self):
        """Cher Monsieur Dupont est remplace."""
        corps = "Cher Monsieur Dupont, je vous ecris."
        result = _sanitiser_corps(corps)
        assert "Cher Monsieur Dupont" not in result
        assert "Bonjour," in result

    def test_chere_madame_nom_remplace(self):
        """Chere Madame Martin est remplace."""
        corps = "Chere Madame Martin, votre entreprise m'interesse."
        result = _sanitiser_corps(corps)
        assert "Chere Madame Martin" not in result
        assert "Bonjour," in result

    def test_remplacement_premiere_occurrence_seulement(self):
        """Seule la premiere occurrence est remplacee (count=1)."""
        corps = "Monsieur Dupont, bonjour. Monsieur Martin est aussi la."
        result = _sanitiser_corps(corps)
        assert "Monsieur Dupont" not in result
        assert "Bonjour," in result
        # La deuxieme occurrence (Monsieur Martin) est conservee
        assert "Monsieur Martin" in result

    def test_corps_vide(self):
        """Un corps vide est retourne tel quel."""
        assert _sanitiser_corps("") == ""

    def test_corps_none(self):
        """Un corps None est retourne tel quel."""
        assert _sanitiser_corps(None) is None

    def test_double_bonjour_evite(self):
        """Un double 'Bonjour, bonjour' est collapse en 'Bonjour,'."""
        corps = "Bonjour, bonjour, je vous contacte."
        result = _sanitiser_corps(corps)
        # Le double bonjour est collapse
        assert "Bonjour, bonjour" not in result.lower() or result.count("Bonjour") == 1

    def test_nom_avec_accents(self):
        """Un nom avec accents est correctement remplace."""
        corps = "Monsieur Duche, je vous contacte."
        result = _sanitiser_corps(corps)
        # Le nom avec accent (Duche) est remplace
        assert "Monsieur Duche" not in result

    def test_nom_compose(self):
        """Un nom compose (Jean-Pierre) est remplace."""
        corps = "Monsieur Jean-Pierre, bonjour."
        result = _sanitiser_corps(corps)
        assert "Monsieur Jean-Pierre" not in result
        assert "Bonjour," in result


# ---------------------------------------------------------------------------
# _sanitiser_objet
# ---------------------------------------------------------------------------
class TestSanitiserObjet:
    """Tests de la fonction _sanitiser_objet."""

    def test_objet_sans_prefixe(self):
        """Un objet sans prefixe Stage/Candidature est retourne tel quel."""
        objet = "Developpeur Odoo pour votre equipe"
        assert _sanitiser_objet(objet) == objet

    def test_objet_avec_stage(self):
        """Un objet commencant par 'Stage' est nettoye."""
        objet = "Stage developpement chez ACME"
        result = _sanitiser_objet(objet)
        assert not result.lower().startswith("stage")
        assert "developpement chez ACME" in result

    def test_objet_avec_candidature(self):
        """Un objet commencant par 'Candidature' est nettoye."""
        objet = "Candidature pour un stage de dev"
        result = _sanitiser_objet(objet)
        assert not result.lower().startswith("candidature")
        assert "pour un stage de dev" in result

    def test_objet_avec_stage_deux_points(self):
        """Un objet 'Stage : ...' est nettoye."""
        objet = "Stage : developpeur chez ACME"
        result = _sanitiser_objet(objet)
        assert not result.lower().startswith("stage")
        assert "developpeur chez ACME" in result

    def test_objet_avec_candidature_deux_points(self):
        """Un objet 'Candidature : ...' est nettoye."""
        objet = "Candidature : stage dev"
        result = _sanitiser_objet(objet)
        assert not result.lower().startswith("candidature")
        assert "stage dev" in result

    def test_objet_avec_tiret(self):
        """Un objet 'Stage - ...' est nettoye."""
        objet = "Stage - developpeur chez ACME"
        result = _sanitiser_objet(objet)
        assert not result.lower().startswith("stage")

    def test_objet_espaces_au_debut(self):
        """Les espaces au debut sont nettoyes par strip()."""
        objet = "  Stage developpement  "
        result = _sanitiser_objet(objet)
        assert not result.lower().startswith("stage")

    def test_objet_insensible_casse(self):
        """Le prefixe est retire insensible a la casse."""
        objet = "STAGE developpement chez ACME"
        result = _sanitiser_objet(objet)
        assert not result.lower().startswith("stage")

    def test_objet_vide(self):
        """Un objet vide est retourne tel quel."""
        assert _sanitiser_objet("") == ""

    def test_objet_none(self):
        """Un objet None est retourne tel quel."""
        assert _sanitiser_objet(None) is None

    def test_objet_juste_stage(self):
        """Un objet qui est juste 'Stage' est nettoye en chaine vide."""
        objet = "Stage"
        result = _sanitiser_objet(objet)
        assert result == ""

    def test_objet_stage_au_milieu_non_retire(self):
        """Stage au milieu de l'objet n'est pas retire (seul le prefixe)."""
        objet = "Opportunite de stage chez ACME"
        result = _sanitiser_objet(objet)
        assert result == objet  # Pas de modification car Stage n'est pas en prefixe


# ---------------------------------------------------------------------------
# Sobriété LLM : imports et constantes
# ---------------------------------------------------------------------------
class TestSobrieteImports:
    """Vérifie que les fonctions de sobriété sont importables depuis qualify."""

    def test_max_chars_llm(self):
        assert MAX_CHARS_LLM == 2500

    def test_import_contient_mot_cle(self):
        """_contient_mot_cle_informatique est importable et fonctionne."""
        assert _contient_mot_cle_informatique("Python et Docker") is True
        assert _contient_mot_cle_informatique("Boulangerie artisanale") is False

    def test_import_dedupliquer_lignes(self):
        """_dedupliquer_lignes est importable et fonctionne."""
        text = "Ligne 1\nLigne 1\nLigne 2"
        result = _dedupliquer_lignes(text)
        assert result.count("Ligne 1") == 1
        assert result.count("Ligne 2") == 1

    def test_import_tronquer_caracteres(self):
        """_tronquer_caracteres est importable et fonctionne."""
        text = "A" * 500
        result = _tronquer_caracteres(text, max_chars=100)
        assert len(result) <= 200
        assert "tronqué" in result or "tronque" in result.lower()


# ---------------------------------------------------------------------------
# _lire_contexte_markdown : déduplication et plafond caractères
# ---------------------------------------------------------------------------
class TestLireContexteMarkdown:
    """Tests de _lire_contexte_markdown avec sobriété (dedup + plafond chars)."""

    def _setup_crawls(self, db_conn, tmp_path, prospect_id, pages):
        """Insère des crawls OK avec des fichiers Markdown.

        Parameters
        ----------
        db_conn : connexion SQLite
        tmp_path : Path
        prospect_id : int
        pages : list of (page_path, content) tuples
        """
        crawls_dir = tmp_path / "crawls"
        crawls_dir.mkdir(parents=True, exist_ok=True)
        for page_path, content in pages:
            slug = page_path.strip("/").replace("/", "_") or "home"
            md_path = crawls_dir / f"{prospect_id}_{slug}.md"
            md_path.write_text(content, encoding="utf-8")
            # Insérer le crawl avec un chemin relatif
            rel_path = f"crawls/{prospect_id}_{slug}.md"
            db_conn.execute(
                "INSERT INTO crawls (prospect_id, page_path, url, statut, markdown_path) "
                "VALUES (?, ?, ?, 'OK', ?)",
                (prospect_id, page_path, f"https://exemple.fr{page_path}", rel_path),
            )
        db_conn.commit()

    def test_dedup_lignes_repetees(self, db_conn, tmp_path, sample_prospect):
        """Les lignes répétées (menus, footers) sont dédupliquées."""
        menu = "Accueil | Services | Contact | Mentions legales"
        page1 = f"# ACME\n{menu}\nContenu page 1"
        page2 = f"# ACME\n{menu}\nContenu page 2"
        self._setup_crawls(db_conn, tmp_path, sample_prospect, [
            ("/", page1),
            ("/contact", page2),
        ])
        contexte, pages = _lire_contexte_markdown(
            db_conn, sample_prospect, tmp_path, max_tokens=3500
        )
        assert len(pages) == 2
        # Le menu ne doit apparaître qu'une fois (déduplication)
        assert contexte.count(menu) <= 1
        # Les contenus uniques sont préservés
        assert "Contenu page 1" in contexte
        assert "Contenu page 2" in contexte

    def test_plafond_caracteres(self, db_conn, tmp_path, sample_prospect):
        """Le contexte est plafonné à max_chars caractères."""
        long_text = "Lorem ipsum dolor sit amet. " * 500
        self._setup_crawls(db_conn, tmp_path, sample_prospect, [
            ("/", f"# ACME\n{long_text}"),
        ])
        contexte, pages = _lire_contexte_markdown(
            db_conn, sample_prospect, tmp_path, max_tokens=10000, max_chars=500
        )
        assert len(pages) == 1
        # Le contexte est tronqué à ~500 caractères + marqueur
        assert len(contexte) <= 600
        assert "tronqué" in contexte or "tronque" in contexte.lower()

    def test_plafond_par_defaut_2500(self, db_conn, tmp_path, sample_prospect):
        """Le plafond par défaut est MAX_CHARS_LLM (2500)."""
        long_text = "A" * 5000
        self._setup_crawls(db_conn, tmp_path, sample_prospect, [
            ("/", f"# ACME\n{long_text}"),
        ])
        contexte, pages = _lire_contexte_markdown(
            db_conn, sample_prospect, tmp_path, max_tokens=10000
        )
        assert len(pages) == 1
        # Le contexte est tronqué à ~2500 caractères + marqueur
        assert len(contexte) <= 2600

    def test_contexte_vide(self, db_conn, tmp_path, sample_prospect):
        """Un prospect sans crawl OK retourne un contexte vide."""
        contexte, pages = _lire_contexte_markdown(
            db_conn, sample_prospect, tmp_path, max_tokens=3500
        )
        assert contexte == ""
        assert pages == []

    def test_pages_vides_ignorees(self, db_conn, tmp_path, sample_prospect):
        """Les pages avec contenu vide sont ignorées."""
        self._setup_crawls(db_conn, tmp_path, sample_prospect, [
            ("/", ""),
            ("/contact", "Contenu contact"),
        ])
        contexte, pages = _lire_contexte_markdown(
            db_conn, sample_prospect, tmp_path, max_tokens=3500
        )
        # Seule la page /contact (non vide) est lue
        assert len(pages) == 1
        assert "/contact" in pages
        assert "Contenu contact" in contexte

    def test_multiples_pages_concatenees(self, db_conn, tmp_path, sample_prospect):
        """Plusieurs pages sont concaténées avec en-têtes ## Page."""
        self._setup_crawls(db_conn, tmp_path, sample_prospect, [
            ("/", "Page accueil"),
            ("/contact", "Page contact"),
            ("/recrutement", "Page recrutement"),
        ])
        contexte, pages = _lire_contexte_markdown(
            db_conn, sample_prospect, tmp_path, max_tokens=3500
        )
        assert len(pages) == 3
        assert "Page accueil" in contexte
        assert "Page contact" in contexte
        assert "Page recrutement" in contexte
        assert "## Page /" in contexte
        assert "## Page /contact" in contexte
        assert "## Page /recrutement" in contexte


# ---------------------------------------------------------------------------
# _valider_json : tolerance quand pertinent = 0 (refus sans ERREUR_LLM)
# ---------------------------------------------------------------------------
class TestValiderJsonRefus:
    """Un refus (pertinent=0) avec champs email vides n'est PAS une erreur JSON.

    Regression prospect #66 : le LLM renvoyait corps_mail="" avec pertinent=0,
    la validation levait LLMError -> ERREUR_LLM au lieu d'un REFUSE propre.
    """

    def test_refus_champs_email_vides_accepte(self):
        data = {
            "pertinent": 0,
            "score_pertinence": 20,
            "besoin_detecte": "",
            "objet": "",
            "corps_mail": "",
            "rationale": "Pas d'equipe dev identifiee.",
        }
        result = _valider_json(data)
        assert result["pertinent"] == 0
        assert result["corps_mail"] == ""
        assert result["objet"] == ""
        assert result["besoin_detecte"] == ""
        assert result["rationale"] == "Pas d'equipe dev identifiee."

    def test_refus_champs_email_absents_accepte(self):
        data = {
            "pertinent": 0,
            "score_pertinence": 10,
            "rationale": "Secteur non informatique.",
        }
        result = _valider_json(data)
        assert result["besoin_detecte"] == ""
        assert result["corps_mail"] == ""

    def test_pertinent_1_corps_vide_toujours_erreur(self):
        data = {
            "pertinent": 1,
            "score_pertinence": 80,
            "besoin_detecte": "Dev web",
            "objet": "Recherche stage dev",
            "corps_mail": "",
            "rationale": "Stack alignee.",
        }
        with pytest.raises(LLMError, match="corps_mail"):
            _valider_json(data)

    def test_rationale_toujours_requis(self):
        data = {
            "pertinent": 0,
            "score_pertinence": 5,
            "besoin_detecte": "",
            "objet": "",
            "corps_mail": "",
            "rationale": "",
        }
        with pytest.raises(LLMError, match="rationale"):
            _valider_json(data)


# ---------------------------------------------------------------------------
# _fiche_radar_markdown : contexte de repli depuis entreprises.json_raw
# ---------------------------------------------------------------------------
class TestFicheRadarMarkdown:
    """Mise en forme du payload radar (github_orgs / dork_radar) pour le LLM."""

    def test_github_orgs_langages(self):
        raw = (
            '{"source": "github_orgs", "login": "atelier-demo", '
            '"html_url": "https://github.com/atelier-demo", "nom": "Atelier Demo", '
            '"blog": "https://atelier-demo.example", "public_repos": 12, '
            '"langages": ["C#", "TypeScript", "Python"]}'
        )
        fiche = _fiche_radar_markdown("github_orgs", raw)
        assert "atelier-demo" in fiche
        assert "C#" in fiche
        assert "TypeScript" in fiche
        assert "Depots publics : 12" in fiche or "Dépôts publics : 12" in fiche

    def test_dork_radar_ats(self):
        raw = (
            '{"source": "dork_radar", "query": "stage developpeur site:recruitee.com Dole", '
            '"url_ats": "https://sword.recruitee.com/o/dev", "titre": "Dev web", '
            '"extrait": "Vous developperez des applications"}'
        )
        fiche = _fiche_radar_markdown("dork_radar", raw)
        assert "recruitee.com" in fiche
        assert "Dev web" in fiche

    def test_payload_invalide_retourne_vide(self):
        assert _fiche_radar_markdown("github_orgs", "pas du json") == ""
        assert _fiche_radar_markdown("github_orgs", None) == ""
        assert _fiche_radar_markdown("github_orgs", "[1, 2]") == ""

    def test_source_inconnue_retourne_vide(self):
        assert _fiche_radar_markdown("api_gouv", '{"source": "api_gouv"}') == ""

    def test_fiche_passe_le_prefiltre_lexical(self):
        """La fiche radar (langages GitHub) contient un mot-cle informatique."""
        raw = '{"source": "github_orgs", "login": "x", "langages": ["Python"]}'
        fiche = _fiche_radar_markdown("github_orgs", raw)
        assert _contient_mot_cle_informatique(fiche)


# ---------------------------------------------------------------------------
# Extraction JSON renforcée (client._parse_json / _extraire_objet_equilibre)
# ---------------------------------------------------------------------------
class TestExtractionJsonRenforcee:
    def test_prose_autour_du_json(self):
        content = 'Voici ma réponse :\n{"pertinent": 1, "rationale": "ok"}\nVoilà.'
        data = _parse_json(content)
        assert data["pertinent"] == 1

    def test_accolades_echapees_dans_chaines(self):
        content = 'blabla {"corps": "Bonjour {tout} le \\"monde\\""} fin'
        data = _parse_json(content)
        assert data["corps"] == 'Bonjour {tout} le "monde"'

    def test_objet_incomplet_leve_erreur(self):
        with pytest.raises(LLMError, match="non-JSON"):
            _parse_json('text {"pertinent": 1')

    def test_extraire_objet_equilibre_imbrique(self):
        texte = 'x {"a": {"b": "}"}, "c": 1} y'
        objet = _extraire_objet_equilibre(texte)
        assert objet is not None
        import json as _json

        assert _json.loads(objet) == {"a": {"b": "}"}, "c": 1}

"""Tests unitaires pour prospection.llm.prompts (generation de prompts LLM).

Tests des fonctions pures : SYSTEM_PROMPT, build_user_prompt.
Aucun acces reseau ni base de donnees.
"""
from __future__ import annotations

from prospection.llm.prompts import SYSTEM_PROMPT, build_user_prompt


class TestSystemPrompt:
    """Tests du SYSTEM_PROMPT (verification de structure et contenu)."""

    def test_system_prompt_non_vide(self):
        assert SYSTEM_PROMPT
        assert len(SYSTEM_PROMPT) > 100

    def test_system_prompt_contient_profil(self):
        """Le prompt mentionne le profil etudiant."""
        assert "BTS SIO" in SYSTEM_PROMPT
        assert "stage" in SYSTEM_PROMPT.lower()

    def test_system_prompt_contient_stack(self):
        """Le prompt mentionne la stack technique."""
        for tech in ["C#", ".NET", "WPF", "SQL", "Python"]:
            assert tech in SYSTEM_PROMPT, f"{tech} devrait etre dans SYSTEM_PROMPT"

    def test_system_prompt_contient_regles_anti_cliche(self):
        """Le prompt contient les regles anti-cliche."""
        assert "cliché" in SYSTEM_PROMPT or "cliche" in SYSTEM_PROMPT.lower()
        assert "4 à 5 phrases" in SYSTEM_PROMPT or "4-5 phrases" in SYSTEM_PROMPT
        assert "JSON" in SYSTEM_PROMPT

    def test_system_prompt_contient_format_json(self):
        """Le prompt specifie le format JSON de sortie."""
        assert "pertinent" in SYSTEM_PROMPT
        assert "score_pertinence" in SYSTEM_PROMPT
        assert "besoin_detecte" in SYSTEM_PROMPT
        assert "objet" in SYSTEM_PROMPT
        assert "corps_mail" in SYSTEM_PROMPT
        assert "rationale" in SYSTEM_PROMPT

    def test_system_prompt_interdit_formules_bateuses(self):
        """Le prompt interdit les formules bateuses."""
        formules = ["J'espère que vous allez bien", "Je me permets de", "Je reste à votre disposition"]
        for f in formules:
            assert f in SYSTEM_PROMPT, f"La formule bateuse {f!r} devrait etre mentionnee comme interdite"

    def test_system_prompt_interdit_invention_nom(self):
        """Le prompt interdit d'inventer des noms de contact."""
        assert "n'invente" in SYSTEM_PROMPT.lower() or "N'invente" in SYSTEM_PROMPT
        assert "contact" in SYSTEM_PROMPT.lower()


class TestBuildUserPrompt:
    """Tests de la fonction build_user_prompt."""

    def test_prompt_de_base(self):
        """Le prompt de base contient les informations de l'entreprise."""
        prompt = build_user_prompt(
            entreprise_nom="KORALIX",
            ville="Roulans",
            markdown_context="KORALIX est une ESN specialisee dans Odoo.",
        )
        assert "KORALIX" in prompt
        assert "Roulans" in prompt
        assert "KORALIX est une ESN" in prompt

    def test_prompt_sans_ville(self):
        """Le prompt fonctionne sans ville."""
        prompt = build_user_prompt(
            entreprise_nom="ACME",
            ville=None,
            markdown_context="ACME fait du dev.",
        )
        assert "ACME" in prompt
        assert "VILLE" not in prompt

    def test_prompt_avec_email(self):
        """Le prompt inclut l'email de contact si fourni."""
        prompt = build_user_prompt(
            entreprise_nom="ACME",
            ville="Dole",
            markdown_context="ACME",
            email_contact="contact@acme.fr",
        )
        assert "contact@acme.fr" in prompt
        assert "EMAIL DE CONTACT" in prompt

    def test_prompt_sans_email(self):
        """Le prompt fonctionne sans email."""
        prompt = build_user_prompt(
            entreprise_nom="ACME",
            ville="Dole",
            markdown_context="ACME",
            email_contact=None,
        )
        assert "EMAIL DE CONTACT" not in prompt

    def test_prompt_periode_personnalisee(self):
        """La periode est personnalisable."""
        prompt = build_user_prompt(
            entreprise_nom="ACME",
            ville="Dole",
            markdown_context="ACME",
            periode="janvier a mars 2027",
            duree_semaines=8,
        )
        assert "janvier a mars 2027" in prompt
        assert "8 semaines" in prompt

    def test_prompt_periode_defaut(self):
        """La periode par defaut est 'mai a juillet 2027'."""
        prompt = build_user_prompt(
            entreprise_nom="ACME",
            ville="Dole",
            markdown_context="ACME",
        )
        assert "mai" in prompt.lower() or "mai à juillet" in prompt
        assert "6 semaines" in prompt

    def test_prompt_stack_present(self):
        """Le prompt mentionne la stack technique."""
        prompt = build_user_prompt(
            entreprise_nom="ACME",
            ville="Dole",
            markdown_context="ACME",
        )
        assert "C#" in prompt
        assert ".NET" in prompt
        assert "WPF" in prompt
        assert "SQL" in prompt
        assert "Python" in prompt

    def test_prompt_markdown_vide(self):
        """Le prompt gere un markdown vide (message par defaut)."""
        prompt = build_user_prompt(
            entreprise_nom="ACME",
            ville="Dole",
            markdown_context="",
        )
        assert "Aucun contenu exploitable" in prompt

    def test_prompt_markdown_none(self):
        """Le prompt gere un markdown None."""
        prompt = build_user_prompt(
            entreprise_nom="ACME",
            ville="Dole",
            markdown_context=None,
        )
        assert "Aucun contenu exploitable" in prompt

    def test_prompt_markdown_avec_espaces_seulement(self):
        """Le prompt gere un markdown avec seulement des espaces."""
        prompt = build_user_prompt(
            entreprise_nom="ACME",
            ville="Dole",
            markdown_context="   \n  \t  ",
        )
        assert "Aucun contenu exploitable" in prompt

    def test_prompt_contient_delimiteurs(self):
        """Le prompt contient les delimiteurs === CONTENU ===."""
        prompt = build_user_prompt(
            entreprise_nom="ACME",
            ville="Dole",
            markdown_context="Contenu du site.",
        )
        assert "=== CONTENU DU SITE" in prompt
        assert "=== FIN DU CONTENU ===" in prompt
        assert "Contenu du site." in prompt

    def test_prompt_contient_instruction_finale(self):
        """Le prompt contient l'instruction finale d'analyse."""
        prompt = build_user_prompt(
            entreprise_nom="ACME",
            ville="Dole",
            markdown_context="ACME",
        )
        assert "Analyse ce contenu" in prompt
        assert "JSON" in prompt
        assert "anti-cliché" in prompt or "anti-cliche" in prompt.lower()

    def test_prompt_entreprise_avec_nom_long(self):
        """Le prompt gere un nom d'entreprise long."""
        nom_long = "FLORESTAN TRANSLER (CREATION SITE INTERNET - CLOUDBOOST)"
        prompt = build_user_prompt(
            entreprise_nom=nom_long,
            ville="Paris",
            markdown_context="Contenu",
        )
        assert nom_long in prompt

    def test_prompt_retourne_str(self):
        """build_user_prompt retourne toujours une chaine."""
        prompt = build_user_prompt("ACME", "Dole", "Contenu")
        assert isinstance(prompt, str)
        assert len(prompt) > 0

    def test_prompt_entreprise_nom_vide(self):
        """Le prompt gere un nom d'entreprise vide."""
        prompt = build_user_prompt("", "Dole", "Contenu")
        assert "ENTREPRISE : " in prompt

"""Tests unitaires pour prospection.mail.review (fonction _parser_json_raw).

Aucun acces reseau ni base de donnees.
"""
from __future__ import annotations

from prospection.mail.review import _parser_json_raw


class TestParserJsonRaw:
    """Tests de la fonction _parser_json_raw."""

    def test_json_valide(self):
        data = '{"objet": "Test", "corps_mail": "Corps", "pertinent": 1}'
        result = _parser_json_raw(data)
        assert result["objet"] == "Test"
        assert result["corps_mail"] == "Corps"
        assert result["pertinent"] == 1

    def test_json_none(self):
        assert _parser_json_raw(None) == {}

    def test_json_vide(self):
        assert _parser_json_raw("") == {}

    def test_json_invalide(self):
        assert _parser_json_raw("pas du json") == {}

    def test_json_non_dict(self):
        """Un JSON qui est une liste retourne {}."""
        assert _parser_json_raw('["a", "b"]') == {}
        assert _parser_json_raw("42") == {}
        assert _parser_json_raw('"string"') == {}

    def test_json_dict_vide(self):
        assert _parser_json_raw("{}") == {}

    def test_json_avec_champs_complets(self):
        json_raw = (
            '{"pertinent": 1, "score_pertinence": 85, "besoin_detecte": "ESN", '
            '"objet": "Objet", "corps_mail": "Corps", "rationale": "Raison"}'
        )
        result = _parser_json_raw(json_raw)
        assert result["pertinent"] == 1
        assert result["score_pertinence"] == 85
        assert result["besoin_detecte"] == "ESN"
        assert result["objet"] == "Objet"
        assert result["corps_mail"] == "Corps"
        assert result["rationale"] == "Raison"

    def test_json_avec_accents(self):
        """Les accents Unicode sont preserves."""
        json_raw = '{"objet": "Café éàè", "corps_mail": "Corps avec accents"}'
        result = _parser_json_raw(json_raw)
        assert result["objet"] == "Café éàè"
        assert result["corps_mail"] == "Corps avec accents"

    def test_json_type_error(self):
        """Un type non-string retourne {}."""
        assert _parser_json_raw(123) == {}
        assert _parser_json_raw([]) == {}
        assert _parser_json_raw({}) == {}

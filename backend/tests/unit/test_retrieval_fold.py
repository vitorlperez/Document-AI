from app.knowledge.retrieval import _fold, _snippet


def test_fold_keeps_length_and_drops_accents():
    text = "Ação İstanbul ÇÃO naïve"
    assert len(_fold(text)) == len(text)
    assert _fold("Relatório AÇÃO") == "relatorio acao"


def test_snippet_finds_accentless_term_and_falls_back_to_start():
    text = "a" * 200 + " relatório final"
    assert "relatório" in _snippet(text, ["relatorio"], limit=120)
    assert _snippet("nada aqui", ["zzz"], limit=60) == "nada aqui"

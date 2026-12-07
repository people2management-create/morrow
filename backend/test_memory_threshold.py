from __future__ import annotations

import pytest

from app import config
from app.services.memory_search import _fts_query


@pytest.mark.parametrize("raw, expected", [(None, 0.9), ("", 0.9), ("0.3", 0.3), ("2.0", 2.0)])
def test_memory_distance_default_and_bounds(monkeypatch, raw, expected):
    if raw is None:
        monkeypatch.delenv("MEMORY_VECTOR_MAX_DISTANCE", raising=False)
    else:
        monkeypatch.setenv("MEMORY_VECTOR_MAX_DISTANCE", raw)
    assert config.memory_vector_max_distance() == expected


@pytest.mark.parametrize("raw", ["off", "none", "disabled"])
def test_memory_distance_can_be_disabled(monkeypatch, raw):
    monkeypatch.setenv("MEMORY_VECTOR_MAX_DISTANCE", raw)
    assert config.memory_vector_max_distance() is None


@pytest.mark.parametrize("raw", ["0.29", "2.01", "not-a-number", "nan", "inf"])
def test_memory_distance_invalid_values_fail_closed_to_default(monkeypatch, raw):
    monkeypatch.setenv("MEMORY_VECTOR_MAX_DISTANCE", raw)
    assert config.memory_vector_max_distance() == 0.9


def test_memory_distance_is_separate_from_document_distance(monkeypatch):
    monkeypatch.setenv("RAG_VECTOR_MAX_DISTANCE", "1.0")
    monkeypatch.delenv("MEMORY_VECTOR_MAX_DISTANCE", raising=False)
    assert config.rag_vector_max_distance() == 1.0
    assert config.memory_vector_max_distance() == 0.9


@pytest.mark.parametrize(
    "word",
    ["그리고", "그런데", "이것", "나는", "저는", "제는", "걸", "뭔가", "어때", "어디", "언제", "누가"],
)
def test_conjugated_korean_stopwords_are_removed(word):
    assert _fts_query(word) == ""


@pytest.mark.parametrize("word", ["나이", "아이", "이사", "가구", "도서", "거리", "제주", "내일", "그림", "이름", "저녁", "어제"])
def test_content_words_are_not_removed_by_suffix_heuristics(word):
    assert _fts_query(word) == f'"{word}"*'


def test_stopwords_do_not_remove_content_terms_from_a_query():
    assert _fts_query("나는 제주 이사하고 내일 도서관") == '"제주"* OR "이사하고"* OR "내일"* OR "도서관"*'

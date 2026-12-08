from __future__ import annotations

import pytest

from app import config
from app.services.ko_morph import content_stems, has_shared_content_stem
from app.services.memory_search import _memory_vector_distance_allowed


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("연식이", {"연식"}),
        ("차는", {"차"}),
        ("2021년식", {"연식"}),
        ("2022년식", {"연식"}),
        ("어떻게", set()),
        ("어때 돼 있어", set()),
        ("아이 나이", {"아이", "나이"}),
    ],
)
def test_content_stems_strip_closed_korean_forms(text, expected):
    assert content_stems(text) == expected


def test_particle_variants_share_stems_without_one_syllable_prefix_matches():
    assert has_shared_content_stem("내 차 연식이 어떻게 돼?", "차는 2022년식 아이오닉 5다")
    assert has_shared_content_stem("연식", "2021년식")
    assert has_shared_content_stem("차는", "차를")
    assert not has_shared_content_stem("차", "차량 보험은 7월에 갱신한다")
    assert not has_shared_content_stem("차량", "차는 2022년식이다")


def test_memory_sure_and_lexical_boundary_rules():
    # Sure-distance hits keep the existing vector behavior.
    assert _memory_vector_distance_allowed(0.80, 0.90, 0.95, False, False, 0.85)
    assert _memory_vector_distance_allowed(0.85, 0.90, 0.95, False, False, 0.85)
    assert not _memory_vector_distance_allowed(0.85001, 0.90, 0.95, False, False, 0.85)
    # A boundary hit requires a shared stem or the existing same-memory FTS hit.
    assert _memory_vector_distance_allowed(0.903, 0.90, 0.95, False, True, 0.85)
    assert _memory_vector_distance_allowed(0.903, 0.90, 0.95, True, False, 0.85)
    assert not _memory_vector_distance_allowed(0.899, 0.90, 0.95, False, False, 0.85)
    assert not _memory_vector_distance_allowed(0.899, 0.90, None, False, False, 0.85)
    assert _memory_vector_distance_allowed(0.899, 0.90, None, False, True, 0.85)
    # The inclusive upper boundary is accepted only with lexical agreement.
    assert _memory_vector_distance_allowed(0.95, 0.90, 0.95, False, True, 0.85)
    assert not _memory_vector_distance_allowed(0.96, 0.90, 0.95, False, True, 0.85)
    # A one-syllable partial word cannot qualify as a match.
    assert not has_shared_content_stem("차", "차량 보험")


def test_sure_distance_defaults_and_invalid_values_keep_legacy_mode(monkeypatch):
    monkeypatch.delenv("MEMORY_VECTOR_SURE_DISTANCE", raising=False)
    monkeypatch.delenv("MEMORY_VECTOR_MAX_DISTANCE", raising=False)
    monkeypatch.delenv("MEMORY_VECTOR_AGREE_DISTANCE", raising=False)
    assert config.memory_vector_sure_distance() == 0.85

    for invalid in ("off", "none", "disabled", "invalid", "nan", "inf", "1.3"):
        monkeypatch.setenv("MEMORY_VECTOR_SURE_DISTANCE", invalid)
        assert config.memory_vector_sure_distance() is None, invalid
        # None selects the pre-I1-ko distance + FTS behavior.
        assert _memory_vector_distance_allowed(0.899, 0.90, 0.95, False, False, None)
        assert _memory_vector_distance_allowed(0.903, 0.90, 0.95, True, False, None)
        assert not _memory_vector_distance_allowed(0.903, 0.90, 0.95, False, False, None)

    monkeypatch.setenv("MEMORY_VECTOR_SURE_DISTANCE", "0.85")
    monkeypatch.setenv("MEMORY_VECTOR_MAX_DISTANCE", "0.8")
    assert config.memory_vector_sure_distance() is None

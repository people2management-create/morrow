from __future__ import annotations

import re
import unicodedata

_TOKEN = re.compile(r"[0-9A-Za-z가-힣]+")
_LEADING_NUMBER = re.compile(r"^\d+(?=[가-힣])")
_SUFFIXES = tuple(sorted({
    "에게서", "한테서", "으로부터", "에서부터", "으로는", "으로도", "에게는",
    "에게도", "에서는", "에서도", "까지는", "까지도", "부터는", "부터도",
    "이라고", "이라고는", "이라도", "이라면", "이라서", "이라고요",
    "인가요", "인가", "일까요", "입니까", "습니까", "나요", "네요", "어요",
    "아요", "예요", "에요", "지요", "죠", "세요", "세요", "해요",
    "에게", "한테", "으로", "에서", "부터", "까지", "처럼", "보다",
    "마다", "조차", "마저", "밖에", "만큼", "대로", "이라", "라서",
    "은", "는", "이", "가", "을", "를", "의", "에", "로", "와", "과",
    "도", "만", "야", "랑", "께", "서", "다",
}, key=len, reverse=True))
_QUESTION_STOPWORDS = frozenset({
    "내", "내가", "나", "저", "제가", "제", "그", "이", "거", "것", "좀",
    "뭐", "뭘", "뭐야", "뭐가", "뭔가", "무엇", "무엇을", "무엇이", "어떤",
    "어떻게", "어때", "어떄", "어디", "언제", "누구", "누가", "알려줘",
    "알려주세요", "해줘", "해줘요", "말해줘", "말해주세요", "해주세요", "있어",
    "있나", "있나요", "돼", "돼요", "되나", "되나요", "될까", "될까요",
    "인가", "인가요", "그런데", "그리고", "그러나", "하지만", "그래서", "그럼",
    "나는", "나도", "나만", "나를", "나의", "나에", "나에게", "나한테", "나와",
    "나랑", "나로", "나까지", "나보다", "나처럼", "저는", "저도", "저만", "저를",
    "저의", "저에게", "저한테", "저와", "저랑", "저로", "저까지", "저보다",
    "저처럼", "제는", "제를", "제의", "제게", "제에게", "제한테", "제와", "제랑",
    "걸", "이것", "그것", "저것", "이거", "그거", "저거", "이게", "그게", "이건",
    "그건", "저건",
})
# Permit stripping a particle from common one-syllable nouns, but never turn a
# longer word such as "아이" or "나이" into an accidental one-syllable match.
_ONE_SYLLABLE_NOUNS = frozenset({
    "차", "집", "책", "밥", "돈", "물", "불", "꽃", "산", "길", "말", "술",
    "옷", "잠", "일", "값", "맛", "밤", "눈", "손", "귀", "피", "힘", "쌀",
})
_CANONICAL_STEMS = {"년식": "연식"}


def _stem_token(token: str) -> str | None:
    word = unicodedata.normalize("NFC", token).casefold()
    if word.isdecimal() or word in _QUESTION_STOPWORDS:
        return None

    # A year prefix is not a content word: 2021년식 and 2022년식 share 연식.
    word = _LEADING_NUMBER.sub("", word)
    if not word:
        return None

    for suffix in _SUFFIXES:
        if not word.endswith(suffix) or len(word) <= len(suffix):
            continue
        candidate = word[:-len(suffix)]
        if len(candidate) >= 2 or candidate in _ONE_SYLLABLE_NOUNS:
            word = candidate
            break

    word = _CANONICAL_STEMS.get(word, word)
    if not word or word in _QUESTION_STOPWORDS:
        return None
    return word


def content_stems(text: str) -> frozenset[str]:
    """Return closed-list Korean content stems without external morphology packages."""
    normalized = unicodedata.normalize("NFC", str(text)).casefold()
    return frozenset(
        stem
        for token in _TOKEN.findall(normalized)
        if (stem := _stem_token(token)) is not None
    )


def has_shared_content_stem(query: str, memory: str) -> bool:
    """Match exact shared stems; one-syllable stems are never prefix-matched."""
    return bool(content_stems(query) & content_stems(memory))

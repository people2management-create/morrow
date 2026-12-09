from __future__ import annotations

import re

import search_providers


def is_search_request(text: str) -> bool:
    return bool(re.search(r"검색|찾아|최신|출처|자료 조사|뉴스|비교해 ?줘", text, re.I))


def search_web(query: str) -> list[dict[str, str]]:
    return search_providers.search(query)

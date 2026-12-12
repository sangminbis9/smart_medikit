"""식약처 허가목록과 공식 API 응답에서 재검증할 후보만 찾는다."""

import os
import re
import unicodedata
from contextlib import closing
from datetime import datetime, timedelta, timezone
from difflib import SequenceMatcher
from pathlib import Path

from .recognition import canonical_brand, name_fields, normalize_name

SOURCE = "https://apis.data.go.kr/1471000/DrugPrdtPrmsnInfoService08/getDrugPrdtPrmsnInq08"
SCHEMA_VERSION = 1


# 취소·취하·미지원 표시는 검색에서 제외한다. 상태 필드가 없는 것 자체는 허가의 증거가 아니다.
def permit_candidate(item):
    return (
        isinstance(item, dict)
        and str(item.get("CANCEL_NAME") or "").strip() in {"", "정상"}
        and not str(item.get("CANCEL_DATE") or "").strip()
        and str(item.get("CANCEL_YN") or "").strip().upper() in {"", "N"}
        and all(
            "의약외품" not in normalize_name(str(item.get(key, "")))
            for key in ("ITEM_NAME", "ETC_OTC_CODE", "PRDUCT_TYPE")
        )
    )


# 허가 목록의 이름·업체명·품목기준코드만 사용하고 검증 전에는 어떤 성분도 추론하지 않는다.
def product_row(item):
    if not isinstance(item, dict):
        raise ValueError("MFDS_INDEX_INVALID_PRODUCT")
    code = str(item.get("ITEM_SEQ", ""))
    name, maker = item.get("ITEM_NAME"), item.get("ENTP_NAME")
    if maker is None:
        maker = ""
    if (
        not re.fullmatch(r"[0-9]{9}", code)
        or not isinstance(name, str)
        or not 1 <= len(name.strip()) <= 1024
        or not isinstance(maker, str)
        or len(maker) > 512
    ):
        raise ValueError("MFDS_INDEX_INVALID_PRODUCT")
    return {"ITEM_SEQ": code, "ITEM_NAME": name.strip(), "ENTP_NAME": maker.strip()}


# 검색용 줄기에서 괄호 뒷부분을 제외한다. 확정 단계에서는 반드시 공식 원문을 다시 대조한다.
def _fields(name):
    fields = name_fields(name.split("(", 1)[0].split("（", 1)[0])
    fields["name"] = canonical_brand(fields["name"])[:64]
    return fields


# 한글을 초성·중성·종성으로 풀어 한 음절의 부분 오인식을 구분한다.
def _jamo(name):
    return unicodedata.normalize("NFD", name)


# 음절과 자모를 각각 비교하며 부분 일치는 완전 일치보다 낮게 둔다.
def _similarity(left, right):
    if min(len(left), len(right)) < 2:
        return 0.0
    if left == right:
        return 1.0
    syllables = SequenceMatcher(None, left, right, autojunk=False).ratio()
    letters = SequenceMatcher(None, _jamo(left), _jamo(right), autojunk=False).ratio()
    value = 0.4 * syllables + 0.6 * letters
    if left in right or right in left:
        return min(0.88, 0.68 + 0.2 * syllables)
    return value


# 0~1 사이의 이름 검색 순위 점수이며 정답 확률이나 등록 근거가 아니다.
def score(name, item_name):
    return _similarity(_fields(name)["name"], _fields(item_name)["name"])


# API 대체 검색에는 관측된 줄기의 앞·뒤 조각과 검증된 별칭만 사용한다.
def partial_queries(name):
    stem = _fields(name)["name"]
    if not re.fullmatch(r"[가-힣a-z][가-힣a-z0-9-]{2,}", stem):
        return []
    lengths = (len(stem) - 1, max(2, len(stem) // 2))
    return list(dict.fromkeys(part for k in lengths for part in (stem[:k], stem[-k:])))


# 관측된 속성만 순위에 반영하고 다른 제형·함량 후보도 후속 충돌 검사에 남겨 둔다.
def _attribute_score(observed, fields, manufacturer, item):
    points = 0
    for key in ("form", "strengths"):
        if observed[key] and fields[key]:
            points += 1 if observed[key] == fields[key] else -1
    if manufacturer and item["ENTP_NAME"]:
        makers = [
            normalize_name(s).replace("(주)", "").replace("주식회사", "")
            for s in (manufacturer, item["ENTP_NAME"])
        ]
        points += 1 if makers[0] == makers[1] else -1
    return points


# 동일 코드를 한 번만 순위에 포함한다. 원본 응답끼리 충돌하면 검색 결과를 쓰지 않는다.
def rank_products(name, products, limit=5, *, manufacturer=None):
    observed = _fields(name)
    if len(observed["name"]) < 2:
        return []
    unique = {}
    for product in products:
        if not permit_candidate(product):
            continue
        try:
            item = product_row(product)
        except ValueError:
            return []
        if unique.setdefault(item["ITEM_SEQ"], item) != item:
            return []
    ranked = []
    for code, item in unique.items():
        fields = _fields(item["ITEM_NAME"])
        value = _similarity(observed["name"], fields["name"])
        if value >= 0.55:
            attributes = _attribute_score(observed, fields, manufacturer, item)
            ranked.append((-(value + attributes * 0.04), -value, code))
    return [unique[code] for _, _, code in sorted(ranked)[: max(0, min(20, limit))]]


# 음절 2개와 자모 3개씩의 역색인을 함께 구축해 이름 중간의 오독도 찾는다.
def search_keys(name):
    stem = _fields(name)["name"]
    if len(stem) < 2:
        return set()
    keys = {"=" + stem}
    for source, width in ((stem, 2), (_jamo(stem), 3)):
        keys.update(source[i : i + width] for i in range(len(source) - width + 1))
    return keys


class ProductIndex:
    score = staticmethod(score)

    # 경로와 유효기간만 기억하고 검색어·OCR 이미지와 DB 연결은 호출 간에 보관하지 않는다.
    def __init__(self, path=None, max_days=30):
        self.path = Path(path) if path else None
        self.max_days = max_days

    # 형식·출처·시각이 유효한 파일만 읽는다. 목록은 유일성을 증명할 수 없다.
    def search(self, name, limit=5, *, manufacturer=None):
        if not self.path or not 1 <= self.max_days <= 365:
            return []
        keys = sorted(search_keys(name))
        if not keys:
            return []
        try:
            import sqlite3
        except ImportError:
            return []
        try:
            uri = self.path.resolve().as_uri() + "?mode=ro&immutable=1"
            with closing(sqlite3.connect(uri, uri=True, timeout=0.1)) as db:
                db.execute("PRAGMA trusted_schema=OFF")
                source, version, built_at = db.execute(
                    "SELECT source, schema_version, built_at FROM metadata"
                ).fetchone()
                age = datetime.now(timezone.utc) - datetime.fromisoformat(built_at)
                if (
                    source != SOURCE
                    or version != SCHEMA_VERSION
                    or not timedelta(0) <= age <= timedelta(days=self.max_days)
                ):
                    return []
                # 정확한 줄기를 먼저 남기고 최대 256개에만 문자 단위 정밀 비교를 적용한다.
                marks = ",".join("?" for _ in keys)
                rows = db.execute(
                    "SELECT code, name, maker FROM products JOIN ("
                    f" SELECT code FROM grams WHERE gram IN ({marks})"
                    " GROUP BY code ORDER BY MAX(gram LIKE '=%') DESC, COUNT(*) DESC, code"
                    " LIMIT 256) USING(code)",
                    keys,
                )
                return rank_products(
                    name,
                    ({"ITEM_SEQ": c, "ITEM_NAME": n, "ENTP_NAME": m} for c, n, m in rows),
                    limit,
                    manufacturer=manufacturer,
                )
        except (OSError, sqlite3.Error, TypeError, ValueError, OverflowError):
            # 손상·미설치·만료 시 공식 API 검색으로 복귀한다.
            return []


# 경로를 명시하지 않은 배포에서는 로컬 인덱스를 사용하지 않는다.
def get_index():
    try:
        days = int(os.environ.get("OCR_MFDS_INDEX_MAX_DAYS", "30"))
    except ValueError:
        return ProductIndex()
    return ProductIndex(os.environ.get("OCR_MFDS_INDEX_PATH"), days)

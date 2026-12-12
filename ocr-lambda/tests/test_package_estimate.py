from types import SimpleNamespace

import pytest

from backend import package_estimate
from backend.image_ocr import ImageError, choose_reading
from backend.package_evidence import package_hypotheses
from backend.recognition import RecognitionError


# 임의의 공식 품목 행을 구성해 실제 API 접근 없이 순위를 검증한다.
def product(code, name, maker="제약사", **kwargs):
    return {"ITEM_SEQ": code, "ITEM_NAME": name, "ENTP_NAME": maker, **kwargs}


# 한 포장에 인쇄된 문자 영역과 점수를 재현한다.
def region(text, box):
    return {"text": text, "score": 0.96, "box": box}


# 검색 결과와 상세 결과를 나눠 오래된 색인 후보도 검증한다.
def estimate(monkeypatch, lines, rows, *, details=None, error="PRODUCT_NOT_FOUND"):
    items = {p["ITEM_SEQ"]: p for p in (details if details is not None else rows)}
    monkeypatch.setattr(
        package_estimate, "get_index", lambda: SimpleNamespace(search=lambda *a, **k: [])
    )
    review = SimpleNamespace(
        matcher=SimpleNamespace(
            search_cache={"original": rows}, api=SimpleNamespace(details=items.get)
        ),
        hypotheses=package_hypotheses,
        search=lambda term: [],
        extra=0,
    )
    return package_estimate.estimate_package(review, lines, RecognitionError("matching", error))


# 잘못 읽은 이름에도 맞는 제형과 함량이 있는 공식 행을 추정으로 반환한다.
def test_typo_and_strength(monkeypatch):
    lines = [region("디아로펀연질캡슐200mg", [10, 10, 320, 70])]
    result = estimate(
        monkeypatch,
        lines,
        [
            product("200000001", "디아로펀연질캡슐400mg"),
            product("200000002", "디아로펀정200mg"),
            product("200000003", "디아로펜연질캡슐200mg"),
        ],
    )
    assert (result["status"], result["product_code"]) == ("ESTIMATED", "200000003")
    assert 0 < float(result["name_similarity"]) <= 1
    assert result["evidence_box"] == [10, 10, 320, 70]


# 앞 줄만 정확히 읽힌 기본형보다 다음 줄의 변형 표지까지 일치하는 품목을 우선한다.
def test_split_variant(monkeypatch):
    lines = [region("디아로펜", [10, 10, 200, 55]), region("플러스", [25, 58, 180, 97])]
    result = estimate(
        monkeypatch,
        lines,
        [
            product("200000001", "디아로펜정"),
            product("200000002", "디아로펜플러스정"),
        ],
    )
    assert result["product_code"] == "200000002"


# 공식 상세에서 취소된 제품과 과거 색인에만 있는 제품은 반환하지 않는다.
@pytest.mark.parametrize(
    "detail", [[], [product("200000001", "디아로펜정", CANCEL_CODE_NAME="취하")]]
)
def test_inactive_or_missing_detail(monkeypatch, detail):
    assert (
        estimate(
            monkeypatch,
            [region("디아로펀정", [0, 0, 200, 50])],
            [product("200000001", "디아로펜정")],
            details=detail,
        )
        is None
    )


# 동일한 공식 제품명은 관측된 제조사의 제품을 우선한다.
def test_manufacturer_breaks_tie(monkeypatch):
    lines = [region("디아로펜정", [0, 0, 200, 50]), region("제조사 한빛제약", [10, 54, 195, 76])]
    result = estimate(
        monkeypatch,
        lines,
        [
            product("200000001", "디아로펜정", "다른제약"),
            product("200000002", "디아로펜정", "한빛제약(주)"),
        ],
        error="AMBIGUOUS_PRODUCT",
    )
    assert result["product_code"] == "200000002"


# 같은 수량에서 단위만 누락된 경우와 실질적인 수량·함량 충돌을 구별한다.
def test_quantity_unit_crop():
    full = region("10정", [10, 10, 100, 70])
    partial = region("10", [10, 10, 75, 70])
    assert choose_reading(full, partial) == choose_reading(partial, full) == full
    for text in ("1", "20정", "10캡슐", "10mg"):
        with pytest.raises(ImageError, match="OCR_TEXT_CONFLICT"):
            choose_reading(full, region(text, partial["box"]))


# 두 글자 상표만 맞는 연질캡슐보다 다음 줄까지 맞는 정제를 선택한다.
def test_compound_title_beats_short_brand(monkeypatch):
    rows = [
        product("200000001", "탁센연질캡슐(나프록센)"),
        product("200000002", "탁센아세트아미노펜정500밀리그램(아세트아미노펜)"),
        product("200000003", "타이레놀정500밀리그램(아세트아미노펜)"),
    ]
    lines = [region("탁센", [20, 10, 200, 60]), region("아세트아미노팬", [0, 61, 280, 101])]
    assert estimate(monkeypatch, lines, rows)["product_code"] == "200000002"
    assert estimate(monkeypatch, lines[:1], rows)["product_code"] == "200000001"
    other = [region("타이레놀정500밀리그램", [0, 0, 330, 90])]
    assert estimate(monkeypatch, other, rows)["product_code"] == "200000003"

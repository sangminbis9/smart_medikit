"""합성 OCR 영역으로 약품명 가설과 별도 속성의 출처를 확인한다."""

from copy import deepcopy
from decimal import Decimal

import pytest
from backend.package_evidence import (
    normalize_strength,
    official_package_fields,
    package_hypotheses,
)
from test_package_retry import sloped_line
from test_recognition import line, product


# 단위와 농도는 유지하고 띄어쓰기·소수 표기 차이만 제거한다.
@pytest.mark.parametrize(
    "value, expected",
    [
        ("500mg", "500mg"),
        ("500밀리 그램", "500mg"),
        ("500밀리그람", "500mg"),
        ("500.00 ㎎", "500mg"),
        ("0.050%", "0.05%"),
        ("1.25mg/5.00mL", "1.25mg/5ml"),
        ("10μg", "10ug"),
        ("10정", ""),
        ("500", ""),
        ("2mg/0ml", ""),
        ("5-10mg", ""),
        ("1.0.5mg", ""),
        ("10 5mg", ""),
        (None, ""),
    ],
)
def test_normalize_strength(value, expected):
    assert normalize_strength(value) == expected


# OCR 원문과 대안의 사각 원본을 지키며 잘못 읽은 이름과 저신뢰 대안을 각각 보존한다.
def test_alternatives_keep_sources_and_scores():
    title = sloped_line("디아로펀", (50, 30), 13)
    alternative = {**title, "text": "디아로펜", "score": 0.62}
    title["alternatives"] = [alternative]
    original = deepcopy(title)
    results = {row["name"]: row for row in package_hypotheses([title], min_score=0.5)}
    assert title == original
    assert set(results) == {"디아로펜", "디아로펀"}
    assert results["디아로펀"]["strong"]
    assert results["디아로펜"]["parts"] == (alternative,)
    assert results["디아로펜"]["score"] == Decimal("0.62")
    assert not results["디아로펜"]["strong"]


# 약품명과 제형, 함량, 포장 수량, 제조사가 떨어져 있어도 원래 영역을 구분한다.
def test_separate_fields():
    title = line("타이레놀", (10, 10, 100, 40))
    labels = [
        line("정", (105, 12, 120, 35)),
        line("500밀리그람", (130, 10, 220, 40)),
        line("10정", (10, 42, 50, 59)),
        line("제조사:가람제약", (52, 42, 140, 62)),
    ]
    (only,) = package_hypotheses([line("두통·치통 완화"), *labels, title])
    assert only["name"] == "타이레놀"
    assert only["form"] == "정"
    assert only["strengths"] == {"500mg"}
    assert only["quantities"] == {(10, "정")}
    assert only["manufacturer"] == "가람제약"
    assert only["parts"] == (title,)
    assert all(label in only["metadata"] for label in labels)
    assert only["strong"]


# 한 영역의 영문 상표와 한글 제형을 해석하고 효능 문구를 업체명과 합치지 않는다.
def test_inline_title_and_maker():
    raw = line("TYLENOL정 500㎎ 10정 제조사: 가람제약 효능: 두통 완화")
    (result,) = package_hypotheses([raw])
    assert result["name"] == "타이레놀"
    assert result["manufacturer"] == "가람제약"
    assert result["form"] == "정"
    assert result["strengths"] == {"500mg"}
    assert result["quantities"] == {(10, "정")}


# 동일한 한글·영문 표기를 하나의 상표를 두 번 말한 새 이름으로 만들지 않는다.
def test_duplicate_translated_titles():
    lines = [line("타이레놀"), line("TYLENOL", (10, 43, 120, 69))]
    results = package_hypotheses(lines)
    assert len(results) == 2
    assert {r["name"] for r in results} == {"타이레놀"}


# 같은 열의 이름과 다른 상표는 모두 남기되 완결된 두 제형을 하나로 붙이지 않는다.
def test_two_rows_and_independent_title():
    lines = [
        line("새빛", (10, 10, 110, 40)),
        line("하늘정", (10, 42, 110, 70)),
        line("바다캡슐", (10, 75, 111, 103)),
    ]
    rows = package_hypotheses(lines)
    assert rows[0]["name"] == "새빛하늘" and rows[0]["form"] == "정"
    assert {r["name"] for r in rows} == {"새빛", "하늘", "새빛하늘", "바다"}
    assert rows[0]["box"] == [10, 10, 110, 70]


# 대각선 기준선을 따라 붙은 제목과 영문 표지를 연결하고 다른 기울기는 분리한다.
def test_sloped_title():
    title = sloped_line("새빛", (30, 30), 35)
    suffix = sloped_line("하늘", (101, 80), 35)
    opposite = sloped_line("다른", (101, 80), -35)
    rows = package_hypotheses([title, suffix, opposite])
    assert any(r["parts"] == (title, suffix) for r in rows)
    assert not any(r["parts"] == (title, opposite) for r in rows)
    initial = package_hypotheses([line("모드코"), line("S", (152, 12, 166, 38))])
    assert initial[0]["name"] == "모드코에스"


# 분리된 숫자와 단위를 연결하고 포장 수량, 중량, 함량을 각각 검증한다.
@pytest.mark.parametrize(
    "unit, expected, field",
    [
        ("정", {(10, "정")}, "quantities"),
        ("mg", {"10mg"}, "strengths"),
        ("g", {"value": Decimal(10), "unit": "g"}, "package_size"),
        ("mL", {"value": Decimal(10), "unit": "ml"}, "package_size"),
    ],
)
def test_split_unit(unit, expected, field):
    title = line("새빛", (10, 10, 100, 40))
    number = line("10", (110, 10, 135, 40))
    marker = line(unit, (140, 10, 185, 40))
    (result,) = package_hypotheses([title, number, marker])
    assert result[field] == expected
    assert result["metadata"] == (number, marker)
    assert result["form"] is None


# 완전한 함량 앞 숫자를 합쳐 새 함량을 만들어 내지 않는다.
def test_does_not_append_number_to_complete_strength():
    rows = package_hypotheses(
        [line("새빛정"), line("10", (10, 42, 50, 62)), line("500mg", (54, 42, 128, 62))]
    )
    assert rows[0]["strengths"] == {"500mg"}


# 한 줄을 따라 연속된 네 구역을 읽을 때도 수량을 놓치지 않는다.
def test_form_strength_quantity_in_one_horizontal_chain():
    labels = [
        line("타이레놀", (10, 10, 100, 40)),
        line("정", (111, 11, 136, 39)),
        line("500mg", (148, 12, 198, 38)),
        line("10정", (210, 14, 248, 37)),
    ]
    (result,) = package_hypotheses(labels)
    assert result["form"] == "정"
    assert result["strengths"] == {"500mg"}
    assert result["quantities"] == {(10, "정")}


# 선명한 제목이 확인되어도 흐릿한 함량을 확정 근거로 승격하지 않는다.
def test_weak_strength_is_not_strong():
    rows = package_hypotheses([line("새빛정"), line("500mg", (15, 43, 125, 64), 0.81)])
    assert rows[0]["strengths"] == {"500mg"}
    assert rows[0]["score"] == Decimal("0.98")
    assert not rows[0]["strong"]


# 서로 모순되는 관측을 첫 번째 값으로 대체하지 않는다.
@pytest.mark.parametrize(
    "labels",
    [
        ("연고", "크림"),
        ("정", "6캡슐"),
        ("500mg", "160mg"),
        ("제조원:가람제약", "업체명:나래제약"),
    ],
)
def test_conflicts(labels):
    rows = package_hypotheses(
        [line("새빛"), line(labels[0], (15, 43, 83, 64)), line(labels[1], (86, 43, 142, 64))]
    )
    assert rows[0]["conflicts"]
    assert not rows[0]["strong"]


# 포장 중량과 분리된 다른 제품의 속성은 제목의 약물 함량이 아니다.
def test_ointment_tube_mass_and_distant_fields():
    rows = package_hypotheses(
        [
            line("새빛연고"),
            line("10g", (12, 43, 95, 65)),
            line("500mg", (300, 200, 380, 230)),
            line("제조사:테스트제약", (300, 240, 380, 260)),
        ]
    )
    assert rows[0]["package_size"] == {"value": Decimal(10), "unit": "g"}
    assert not rows[0]["strengths"]
    assert rows[0]["manufacturer"] is None


# 공식 정보에 없는 괄호는 무시하지 않고 검증 실패로 남긴다.
def test_official_annotation_needs_ingredient():
    row = product("새빛정500.0밀리그람(가상성분)")
    assert official_package_fields(row) is None
    result = official_package_fields(row, [{"name": "가상성분"}])
    assert result["name"] == "새빛"
    assert result["strengths"] == {"500mg"}
    assert result["manufacturer"] == row["ENTP_NAME"]


# 공식 제품명과 OCR에 같은 단위 정규화 기준을 적용한다.
def test_official_strength_spacing():
    row = product("새빛정 500 밀리 그램")
    assert official_package_fields(row)["strengths"] == {"500mg"}
    assert official_package_fields(product("새빛정 10 5mg")) is None

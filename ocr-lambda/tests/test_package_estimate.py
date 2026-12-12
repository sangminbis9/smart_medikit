from types import SimpleNamespace
from unittest.mock import Mock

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
def estimate(monkeypatch, lines, rows, *, details=None, error="PRODUCT_NOT_FOUND", early=False,
             separate_error=None):
    items = {p["ITEM_SEQ"]: p for p in (details if details is not None else rows)}
    monkeypatch.setattr(
        package_estimate, "get_index", lambda: SimpleNamespace(search=lambda *a, **k: [])
    )
    review = SimpleNamespace(
        matcher=SimpleNamespace(
            search_cache={"original": rows}, api=SimpleNamespace(details=items.get)
        ),
        hypotheses=package_hypotheses,
        check_separate_titles=Mock(side_effect=separate_error),
        search=lambda term: [],
        extra=0,
    )
    return package_estimate.estimate_package(review, lines, RecognitionError("matching", error), early=early)


# 상표 옆에 위아래로 배치된 숫자와 성분을 한 줄 이름으로 잘못 합치지 않아도 비교한다.
@pytest.mark.parametrize("early", [True, False])
@pytest.mark.parametrize("brand,number,base,variant", [
    ("탁센", "400", "나프록센", "이부프로펜"),
    ("합성시험", "250", "가상성분", "다른성분"),
])
def test_split_family(monkeypatch, early, brand, number, base, variant):
    rows = [
        product("200000001", f"{brand}연질캡슐({base})"),
        product("200000002", f"{brand}{number}{variant}연질캡슐"),
        product("200000003", f"{brand}600{variant}연질캡슐"),
    ]
    title = region(brand, [430, 617, 824, 896])
    label = region(number, [783, 613, 1035, 749])
    ingredient = region(variant, [792, 702, 1181, 834])
    original = region(base, [802, 829, 933, 886])
    for order in (rows, rows[::-1]):
        assert estimate(monkeypatch, [title, label, ingredient], order, early=early)[
            "product_code"
        ] == "200000002"
        assert estimate(monkeypatch, [title, original], order, early=early)[
            "product_code"
        ] == "200000001"
    for parts in (
        [], [label], [ingredient], [label, original], [label, ingredient, original],
        [dict(label, score=0.52), ingredient], [dict(label, text="10캡슐"), ingredient],
        [label, dict(ingredient, box=[1800, 1800, 2100, 1950])],
    ):
        assert estimate(monkeypatch, [title, *parts], rows, early=early) is None
    assert estimate(monkeypatch, [title, label, ingredient], rows, details=rows[:1], early=early) is None


# 기울기로 외접 영역이 겹친 상표·성분과 제형·함량 세 줄을 공식 품목에 대조한다.
@pytest.mark.parametrize("early", [True, False])
@pytest.mark.parametrize("brand,ingredient,form,dose", [
    ("탁센", "아세트아미노펜", "정", "500"),
    ("다른상표", "합성성분", "경질캡슐", "125"),
])
def test_stacked_title(monkeypatch, early, brand, ingredient, form, dose):
    rows = [
        product("200000001", f"{brand}연질캡슐(가상성분)"),
        product("200000002", f"{brand}400다른성분연질캡슐"),
        product("200000003", f"{brand}{ingredient}{form}{dose}밀리그램({ingredient})"),
        product("200000004", f"{brand}{ingredient}{form}250밀리그램({ingredient})"),
    ]
    title = dict(region(brand, [579, 497, 973, 761]), angle=-9)
    label = dict(region(ingredient + form, [555, 681, 1086, 839]), angle=-8)
    amount = dict(region(dose + "mg", [697, 789, 964, 882]), angle=-9)
    lines = [title, label, amount]
    for order in (rows, rows[::-1], rows[:1] + rows[2:]):
        assert estimate(monkeypatch, lines[::-1], order, early=early)["product_code"] == "200000003"
    for parts in (
        [label], [label, dict(amount, text="10정")], [label, dict(amount, text=dose + "ug")],
        [dict(label, score=0.65), amount], [label, dict(amount, score=0.6)],
        [label, dict(amount, box=[1700, 790, 1800, 860])],
        [label, dict(amount, angle=50)], [label, amount, dict(amount, text="250mg")],
        [dict(label, text=ingredient + "서방정"), amount],
        [label, amount, region("400", [965, 530, 1150, 670])],
    ):
        assert estimate(monkeypatch, [title, *parts], rows, early=early) is None
    duplicate = product("200000005", rows[2]["ITEM_NAME"])
    assert estimate(monkeypatch, lines, [*rows, duplicate], early=early) is None
    assert estimate(monkeypatch, lines, rows, details=rows[:1], early=early) is None


# 분리된 상표와 한글 변형명·제형, 수량 단위가 더 짧은 시럽명보다 우선한다.
@pytest.mark.parametrize("early", [True, False])
@pytest.mark.parametrize("prefix,last,suffix", [("모드", "코", "에스"), ("가상", "약", "플러스")])
def test_split_modifier_form(monkeypatch, early, prefix, last, suffix):
    brand = prefix + last
    rows = [
        product("200000001", brand + "프시럽"),
        product("200000002", brand + suffix + "연질캡슐"),
    ]
    title = [region(prefix, [673, 439, 952, 619]), region(last, [920, 401, 1186, 728])]
    letter = dict(region("S", [1146, 397, 1291, 643]), score=0.25)
    label = dict(region(suffix + "연질캡슬", [1165, 632, 1303, 703]), score=0.887)
    count = region("10연질캡술", [918, 931, 1147, 1036])
    lines = [*title, letter, label, count]
    for order in (rows, rows[::-1]):
        result = estimate(monkeypatch, lines, order, error="AMBIGUOUS_PRODUCT", early=early)
        assert (result["product_code"], result["dosage_form"]) == ("200000002", "연질캡슐")
    for extra in (
        [], [letter], [label], [label, dict(count, text="10정")],
        [label, dict(count, score=0.5)], [label, dict(count, box=label["box"])],
        [dict(label, box=[2300, 800, 2520, 850]), count],
    ):
        assert estimate(monkeypatch, [*title, *extra], rows, early=early) is None
    assert estimate(monkeypatch, lines, rows, details=rows[:1], early=early) is None
    assert estimate(monkeypatch, lines, rows[:1], early=early) is None
    duplicate = product("200000003", rows[1]["ITEM_NAME"])
    assert estimate(monkeypatch, lines, [*rows, duplicate], early=early) is None
    if not early:
        syrup = [region(brand + "프시럽", [0, 0, 360, 110])]
        assert estimate(monkeypatch, syrup, rows)["product_code"] == "200000001"


# 첫 판독은 일반 후보 순위나 추측만으로 종료하지 않는다.
def test_early_requires_specific_evidence(monkeypatch):
    rows = [product("200000001", "가상정"), product("200000002", "가상플러스정")]
    assert estimate(monkeypatch, [region("가상", [0, 0, 200, 70])], rows, early=True) is None


# 첫 화면에 다른 제목이 의심되면 재판독하고, 최종 단계에서도 별도 허가 품목이 보이면 거부한다.
def test_sibling_with_another_title(monkeypatch):
    rows = [
        product("200000001", "합성연질캡슐(가상성분)"),
        product("200000002", "합성250다른성분연질캡슐"),
        product("200000003", "별도제품정"),
    ]
    lines = [region("합성", [458, 692, 827, 944]), region("가상성분", [802, 829, 933, 886])]
    failure = RecognitionError("matching", "AMBIGUOUS_PRODUCT")
    assert estimate(monkeypatch, lines, rows, early=True, separate_error=failure) is None
    assert estimate(monkeypatch, lines, rows, separate_error=failure)["product_code"] == "200000001"
    lines.append(region("별도제품정", [10, 20, 150, 60]))
    assert estimate(monkeypatch, lines, rows) is None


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

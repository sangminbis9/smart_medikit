"""실제 포장 판정·재검색·운영 연결을 합성 영역과 격리된 서비스로 검증한다."""

import hashlib
import io
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from test_package_retry import package_photo, sloped_line
from test_pipeline import dependencies, event
from test_recognition import line, product

from backend import gemini_vision, hybrid_matching
from backend.diagnostics import Diagnostics
from backend.image_ocr import read_image
from backend.lambda_function import process_records
from backend.pi_package import PackageReader
from backend.recognition import RecognitionError
from backend.storage import validate_result
from evaluate_packages import CatalogReplay


# 실제 외부 모델 요청에 도달하지 않도록 시험용 어댑터를 명시적으로 주입한다.
@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.delenv("OCR_GEMINI_PACKAGE_MODE", raising=False)
    monkeypatch.delenv("OCR_MFDS_INDEX_PATH", raising=False)
    monkeypatch.setenv("OCR_GEMINI_POLICY", "off")
    monkeypatch.setattr(gemini_vision, "_generate", Mock(side_effect=AssertionError))


# 읽힌 글자와 실제 조회한 가상 카탈로그를 분리해 여러 배율에 같은 판독을 반환한다.
def run(lines, rows, *, metrics=None, mode="hybrid"):
    reader = PackageReader()
    reader._predict = Mock(return_value=lines)
    return reader.match_package(
        package_photo(),
        CatalogReplay(rows),
        0.9,
        Diagnostics("synthetic", enabled=False),
        mode=mode,
        metrics=metrics,
    )


# 합성 포장에 한해 Gemini 전송을 가로채고 JSON 검증은 실제 코드를 통과하게 한다.
def allow_vision(monkeypatch, name, policy="fallback", dose=500):
    monkeypatch.setenv("GEMINI_API_KEY", "synthetic")
    for key, value in {
        "POLICY": policy,
        "FREE_TIER_CONFIRMED": "true",
        "APPROVED_SHA256": hashlib.sha256(package_photo()).hexdigest(),
    }.items():
        monkeypatch.setenv("OCR_GEMINI_" + key, value)
    data = {
        "product_name_candidates": [name],
        "dosage_form": "정",
        "strength": {"value": dose, "unit": "mg"},
        "manufacturer": None,
        "package_quantity": None,
        "uncertain_fields": [],
        "evidence": [
            {"field": key, "region_ids": [i]}
            for i, key in enumerate(("product_name_candidates", "dosage_form", "strength"))
        ],
    }
    answer = {
        "usageMetadata": {"promptTokenCount": 1200, "candidatesTokenCount": 100},
        "candidates": [
            {
                "finishReason": "STOP",
                "content": {"role": "model", "parts": [{"text": json.dumps(data)}]},
            }
        ],
    }
    client = Mock(return_value=(200, answer))
    monkeypatch.setattr(gemini_vision, "_generate", client)
    return client


# 이름만 한 음절 틀리며 제형과 함량은 따로 인쇄된 동일한 시험 입력을 만든다.
def typo():
    return [
        line("디아로펀"),
        line("정", (151, 10, 170, 40)),
        line("500밀리그람", (171, 10, 261, 40)),
    ]


# API 부분 조회로 오타 후보를 찾더라도 OCR과 외형 근거가 없으면 자동 등록하지 않는다.
def test_retrieve_only_after_typo():
    metrics = {}
    with pytest.raises(RecognitionError):
        run(typo(), [product("디아로펜정500mg")], metrics=metrics)
    assert metrics["top_codes"] == ["900000001"]


# 가상 제형·코드를 사용하며 실제 품목명이나 실제 허가 상태로 취급하지 않는다.
@pytest.mark.parametrize("mode", ["vision", "hybrid"])
def test_vision_correction_requires_fresh_official_and_support(monkeypatch, mode):
    client = allow_vision(monkeypatch, "디아로펜")
    metrics = {}
    result = run(
        typo(),
        [product("디아로펜정500mg"), product("디아로펜정160mg", "900000002")],
        metrics=metrics,
        mode=mode,
    )
    assert result["product_code"] == "900000001"
    assert metrics["vision"]["status"] == "SUPPORTED" and metrics["vision"]["calls"] == 1
    client.assert_called_once()


# 심지어 승인된 제목 교정도 미승인 함량·복수 행·취하 품목·하위 제형을 넘지 못한다.
@pytest.mark.parametrize(
    "rows",
    [
        [product("디아로펜정160mg")],
        [product("디아로펜서방정500mg")],
        [product("디아로펜정500mg", CANCEL_NAME="취하")],
        [product("디아로펜정500mg"), product("디아로펜정500mg", "900000002")],
        [product("디아로펜정500mg", PRDUCT_TYPE="의약외품")],
        [product("다른제품정500mg")],
    ],
)
def test_no_unverified_medicine(rows, monkeypatch):
    allow_vision(monkeypatch, "디아로펜")
    with pytest.raises(RecognitionError):
        run(typo(), rows)


# 확정 가능한 판독에는 장애가 있어도 영향이 없고 불필요한 모델 호출은 생략한다.
@pytest.mark.parametrize(("policy", "count"), [("always", 1), ("fallback", 0)])
def test_strong_match_without_model_dependency(monkeypatch, policy, count):
    client = allow_vision(monkeypatch, "새빛하늘", policy)
    client.side_effect = TimeoutError()
    assert run([line("새빛하늘정")], [product("새빛하늘정")])["product_code"] == "900000001"
    assert client.call_count == count


# 낮은 점수는 로컬 색인 조회에는 남지만 API에서 새 품목을 확정하지 않는다.
def test_weak_title_can_find_index_candidate(monkeypatch):
    index = Mock()
    index.search.return_value = [product("새빛하늘정")]
    monkeypatch.setattr(hybrid_matching, "get_index", Mock(return_value=index))
    metrics = {}
    with pytest.raises(RecognitionError):
        run([line("새빛하늘", score=0.72)], [product("새빛하늘정")], metrics=metrics)
    assert metrics["top_codes"] == ["900000001"]


# 이미지에 없는 성분·함량을 모델이 더하거나 같은 상표의 제형을 바꾸면 보류한다.
def test_hallucinated_strength(monkeypatch):
    allow_vision(monkeypatch, "디아로펜", dose=160)
    with pytest.raises(RecognitionError):
        run(typo(), [product("디아로펜정160mg")])


# 제목 외에 제형이 확인되지 않은 외용제와 무관한 계열 이름은 한 행이어도 거부한다.
@pytest.mark.parametrize(
    ("ocr", "official"),
    [("새빛", "새빛연고"), ("새빛", "새빛크림"), ("새빛", "새빛겔"), ("새빛", "새빛프리미엄정")],
)
def test_partial_is_not_an_identity(ocr, official):
    with pytest.raises(RecognitionError):
        run([line(ocr)], [product(official)])


# 여러 약품이 기재된 약봉투에 대해 검색·외부 전송을 시도하지 않는다.
def test_bag_does_not_call_vision(monkeypatch):
    client = allow_vision(monkeypatch, "새빛하늘", policy="always")
    with pytest.raises(RecognitionError, match="PACKAGE_REVIEW_REQUIRED"):
        run([line("조제일"), line("새빛하늘정"), line("새봄정")], [product("새빛하늘정")])
    client.assert_not_called()


# 두 줄 제목, 분리된 함량, 같은 상표의 다른 제형까지 공식 단일 코드 대조를 통과해야 한다.
@pytest.mark.parametrize(
    ("parts", "catalog"),
    [
        ([line("새빛"), line("하늘정", (12, 42, 134, 75))], [product("새빛하늘정")]),
        (
            [
                line("타이레놀"),
                line("정", (151, 10, 170, 40)),
                line("500mg", (171, 10, 250, 40)),
                line("10정", (44, 43, 89, 67)),
            ],
            [product("타이레놀정160mg", "900000002"), product("타이레놀정500밀리그람")],
        ),
        (
            [line("새빛"), line("크림", (151, 10, 180, 40))],
            [product("새빛연고", "900000002"), product("새빛크림")],
        ),
    ],
)
def test_observed_details_select_only_compatible_product(parts, catalog):
    assert run(parts, catalog)["product_code"] == "900000001"


# 수량이 제형의 세부 구분을 대신하거나 다른 약품의 근거를 가리면 안 된다.
@pytest.mark.parametrize(
    ("parts", "catalog"),
    [
        (
            [
                line("새빛정"),
                line("160mg", (151, 10, 190, 40), 0.81),
                line("10정", (193, 10, 240, 40), 0.41),
            ],
            [product("새빛정500mg")],
        ),
        ([line("새빛정"), line("500mg", (10, 0, 150, 9))], [product("새빛정160mg")]),
        (
            [line("새빛정"), line("새봄정", (200, 120, 280, 150), 0.89)],
            [product("새빛정"), product("새봄정", "900000002")],
        ),
        ([line("새빛정"), line("플러스", (152, 10, 230, 40), 0.84)], [product("새빛정")]),
        ([line("새빛정"), line("가을빛정", (320, 110, 390, 140))], [product("새빛정")]),
        (
            [line("새빛"), line("10정", (152, 10, 198, 40))],
            [product("새빛정"), product("새빛서방정", "900000002")],
        ),
        ([line("새빛정"), line("160mg", (151, 10, 200, 40), 0.84)], [product("새빛정500mg")]),
        ([line("새빛정"), line("제조사:다른제약", (151, 10, 240, 40), 0.89)], [product("새빛정")]),
        (
            [line("새빛정"), line("의약", (120, 60, 180, 83)), line("외품", (183, 60, 235, 83))],
            [product("새빛정")],
        ),
    ],
)
def test_ambiguous_package_guard(parts, catalog):
    with pytest.raises(RecognitionError):
        run(parts, catalog)


# 환자명 표지와 값이 서로 다른 칸에 있어도 공식 제품 검색 전에 중단한다.
@pytest.mark.parametrize("marker", ["성명", "환자", "처방", "생년월일", "patient"])
def test_separate_private_label_stops_all_queries(marker, monkeypatch):
    client = allow_vision(monkeypatch, "새빛", policy="always")
    api = Mock()
    reader = PackageReader()
    reader._predict = Mock(
        return_value=[
            line(marker, score=0.42),
            line("테스트인", (152, 10, 240, 40)),
            line("새빛정", (10, 92, 80, 120)),
        ]
    )
    with pytest.raises(RecognitionError, match="PACKAGE_REVIEW_REQUIRED"):
        reader.match_package(package_photo(), api, 0.9, Diagnostics("synthetic", enabled=False))
    api.search.assert_not_called()
    client.assert_not_called()


# 실제 원근 보정은 수행하고 이미 적재된 운영 인식기로 두 극성의 판독을 흉내 낸다.
def title_reader(first, second, score=0.97):
    infer = Mock(
        return_value=[
            {"rec_text": first, "rec_score": 0.98},
            {"rec_text": second, "rec_score": score},
        ]
    )
    engine = SimpleNamespace(paddlex_pipeline=SimpleNamespace(text_rec_model=infer))
    reader = PackageReader(SimpleNamespace(engine=engine))
    assert reader._engine() is engine
    return reader, infer


# 양쪽 모두 같은 철자로 교정되고 공식 행이 한 개일 때만 대체 판독을 받아들인다.
def test_title_reread_reuses_legacy_engine():
    reader, infer = title_reader("새빛하늘정", "새빛하늘정")
    title = sloped_line("새빛하눌정", (60, 40), 11, width=180, height=42)
    reader._predict = Mock(return_value=[title])
    result = reader.match_package(
        package_photo(),
        CatalogReplay([product("새빛하늘정")]),
        0.9,
        Diagnostics("synthetic", enabled=False),
    )
    assert result["product_code"] == "900000001"
    assert reader._predict.call_count == infer.call_count == 1
    assert len(infer.call_args.args[0]) == 2
    assert title["text"] == "새빛하눌정"


# 단독 교정이나 낮은 점수·다른 제형·다른 함량·다른 제품 번호는 상표 대안이 아니다.
@pytest.mark.parametrize(
    ("old", "first", "second", "score"),
    [
        ("새빛하눌정", "새빛하늘정", "새빛하날정", 0.99),
        ("새빛하눌정", "새빛하늘정", "새빛하늘정", 0.89),
        ("새빛하눌정", "새빛하늘액", "새빛하늘액", 0.99),
        ("새빛하눌정500mg", "새빛하늘정160mg", "새빛하늘정160mg", 0.99),
        ("새빛하늘1정제", "새빛하늘2정제", "새빛하늘2정제", 0.99),
    ],
)
def test_title_reread_rejects_unsupported_variants(old, first, second, score):
    reader, _ = title_reader(first, second, score)
    title = sloped_line(old, (60, 40), 11, width=180, height=42)
    assert not reader.reread_package_titles(read_image(package_photo()), [title], 0.9)


# Pi 포장에서 기존 판독과 보조 판독의 성공·차단·한도 초과가 저장 경계까지 이어지는지 확인한다.
@pytest.mark.parametrize(
    "case,success,calls",
    [
        ("exact", True, 0),
        ("unknown", False, 0),
        ("gemini", True, 1),
        ("quota", False, 1),
        ("unapproved", False, 0),
    ],
)
def test_pi_s3_to_storage(monkeypatch, case, success, calls):
    deps = dependencies({"session-id": "session1", "event-id": "pi_1"})
    data = package_photo()
    deps["s3"].get_object.return_value.update(Body=io.BytesIO(data), ContentLength=len(data))
    deps["ocr"] = PackageReader()
    if case in {"exact", "unknown"}:
        client = gemini_vision._generate
        lines = [line("지르텍정" if success else "가려진이름")]
    else:
        lines = typo()
        deps["api"].search = CatalogReplay([product("디아로펜정500mg")]).search
        client = allow_vision(monkeypatch, "디아로펜")
        if case == "quota":
            client.return_value = (429, None)
        elif case == "unapproved":
            monkeypatch.delenv("OCR_GEMINI_APPROVED_SHA256")
    deps["ocr"]._predict = Mock(return_value=lines)
    e = event()
    e["Records"][0]["s3"]["object"]["key"] = "ocr-input/session1/package.jpg"
    if not success:
        with pytest.raises(RuntimeError, match="RECOGNITION_BATCH_FAILED"):
            process_records(e, **deps)
        assert client.call_count == calls
        deps["store"].fail.assert_called_once()
        deps["store"].finish.assert_not_called()
        return
    assert process_records(e, **deps)["processed"] == 1
    assert client.call_count == calls
    args = deps["store"].finish.call_args.args
    assert args[0] == "pi_1"
    validate_result(args[2])
    assert "raw_titles" not in args[2] and "observed" not in args[2]
    assert "vision" not in args[2] and "usageMetadata" not in str(args[2])

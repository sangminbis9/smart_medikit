"""외부 호출 없이 Gemini 무료 티어 설정과 개인정보·원문 근거 검증을 점검한다."""

import base64
import hashlib
import json
from unittest.mock import Mock

import cv2
import numpy as np
import pytest

from backend import gemini_vision as vision

KEY = "test-only-synthetic"


# 두 줄 제목, 별도 제형·함량·포장 수량 및 업체가 있는 합성 자료를 만든다.
@pytest.fixture
def sample(monkeypatch):
    monkeypatch.delenv("OCR_MODEL_DIR", raising=False)
    monkeypatch.delenv("OCR_GEMINI_PACKAGE_MODE", raising=False)
    image = np.full((720, 1600, 3), 145, np.uint8)
    data = cv2.imencode(".png", image)[1].tobytes() + b"private-metadata"
    lines = [
        {"text": text, "box": [40, i * 60, 160, i * 60 + 55], "angle": 5, "score": 0.87}
        for i, text in enumerate(["새빛", "하눌", "정", "500밀리그람", "10정", "제조사:합성제약"])
    ]
    candidates = [
        {"ITEM_NAME": "새빛하늘정500mg", "ITEM_SEQ": "900000001", "ENTP_NAME": "합성제약"}
    ]
    config = {
        "POLICY": "fallback",
        "FREE_TIER_CONFIRMED": "true",
        "APPROVED_SHA256": hashlib.sha256(data).hexdigest(),
    }
    for key, value in config.items():
        monkeypatch.setenv("OCR_GEMINI_" + key, value)
    monkeypatch.setenv("GEMINI_API_KEY", KEY)
    monkeypatch.setenv("OCR_DIAGNOSTICS", "1")
    answer = {
        vision.NAME: ["새빛하늘"],
        "dosage_form": "정",
        "strength": {"value": 500, "unit": "mg"},
        "manufacturer": "합성제약",
        "package_quantity": {"value": 10, "unit": "정"},
        "uncertain_fields": [],
        "evidence": [
            {"field": key, "region_ids": ids}
            for key, ids in zip(vision.FIELDS, [[0, 1], [2], [3], [5], [4]], strict=True)
        ],
    }
    response = {
        "candidates": [
            {
                "content": {
                    "role": "model",
                    "parts": [{"text": json.dumps(answer), "thoughtSignature": "unused"}],
                },
                "finishReason": "STOP",
            }
        ],
        "usageMetadata": {
            "promptTokenCount": 1500,
            "candidatesTokenCount": 200,
            "thoughtsTokenCount": 10,
        },
    }
    client = Mock(return_value=(200, response))
    monkeypatch.setattr(vision, "_generate", client)
    return (data, lines, candidates), client, answer


# 가림 모드에서만 사용할 네 모서리와 해시가 등록되지 않은 합성 포장을 준비한다.
@pytest.fixture
def masked(sample, monkeypatch):
    args, client, answer = sample
    monkeypatch.setenv("OCR_GEMINI_PACKAGE_MODE", "masked")
    monkeypatch.setenv("OCR_GEMINI_POLICY", "always")
    monkeypatch.delenv("OCR_GEMINI_APPROVED_SHA256")
    for line in args[1]:
        x, y, a, b = line["box"]
        line["quad"] = [[x, y], [a, y], [a, b], [x, b]]
    args[1][5]["text"] = "합성제약"
    return args, client, answer


# 승인 목록 없이도 약품 인쇄 영역만 남기고 사진과 OCR 정보에 같은 목록을 사용한다.
def test_masked_new_package(masked):
    args, client, answer = masked
    image = np.full((720, 1600, 3), (10, 50, 150), np.uint8)
    image[12:43, 64:132] = 245
    data = cv2.imencode(".png", image)[1].tobytes() + b"original-metadata"
    lines = args[1] + [args[1][1] | {"text": "가격999원"}, args[1][0]]
    assert vision.review_package(data, lines, args[2]) == answer
    client.assert_called_once()
    parts = client.call_args.args[1]["contents"][0]["parts"]
    picture = base64.b64decode(parts[0]["inlineData"]["data"])
    pixels = cv2.imdecode(np.frombuffer(picture, np.uint8), cv2.IMREAD_COLOR)
    assert pixels.shape == (576, 1280, 3)
    assert pixels[:, 250:].min() == 255 and pixels[0:45, 32:128].min() < 10
    assert b"original-metadata" not in picture
    content = json.loads(parts[1]["text"].split("\n")[-1])
    assert set(content["ocr"]) == set(map(str, range(6)))
    assert content["ocr"]["0"]["box"] == [32, 0, 128, 44]
    assert "999" not in parts[1]["text"]


# 개인정보·약봉투 단서는 40개 선별 밖이거나 낮은 신뢰도의 대안이어도 전체 전송을 막는다.
@pytest.mark.parametrize(
    "marker",
    ["조제 약 봉투", "환 자 명", "처방전", "patient", "전문의약품", "test@example.invalid"],
)
def test_masked_private_alternative(masked, marker):
    (data, lines, candidates), client, _ = masked
    extra = lines[-1] | {"alternatives": [{"text": marker, "score": 0.1}]}
    assert vision.review_package(data, lines * 10 + [extra], candidates) is None
    client.assert_not_called()


# 가림에 실패하면 원본이 대신 전송되지 않는다.
@pytest.mark.parametrize("bad", ["missing", "invalid", "no_marker", "typo"])
def test_no_unmasked_fallback(masked, bad, monkeypatch):
    (data, lines, candidates), client, _ = masked
    if bad == "missing":
        for line in lines:
            line.pop("quad")
    elif bad == "invalid":
        lines[0]["quad"] = [[0, 0], [1600, 0], [1600, 720], [0, 720]]
    elif bad == "no_marker":
        lines = lines[:2]
    else:
        monkeypatch.setenv("OCR_GEMINI_PACKAGE_MODE", "mask")
    assert vision.review_package(data, lines, candidates) is None
    client.assert_not_called()


# 뒤 배율에서 처음 찾은 제목을 원본 ID 그대로 참조할 수 있어야 한다.
def test_late_title_region(masked):
    args, _, _ = masked
    lines = [args[1][3]] * 35 + [args[1][0]]
    _, regions = vision._prepare(args[0], lines, "masked")
    assert set(regions) == {0, 35}


# 모델 요청 직전에 원본 매처에 없는 영역을 만들어 내면 응답 근거를 찾을 수 없다.
def test_region_ids_bound_to_matcher(masked, monkeypatch):
    (data, lines, candidates), client, answer = masked
    monkeypatch.setenv("OCR_MODEL_DIR", "unused")
    detector = Mock(side_effect=AssertionError)
    monkeypatch.setattr(vision, "supplement_title_regions", detector)
    answer["evidence"][0]["region_ids"] = [len(lines)]
    client.return_value[1]["candidates"][0]["content"]["parts"][0]["text"] = json.dumps(answer)
    metrics = {}
    assert vision.review_package(data, lines, candidates, metrics=metrics) is None
    assert metrics["reason"] == "UNKNOWN_REGION"
    detector.assert_not_called()


# 이름이 일치해도 제형이 불확실하면 등록 근거로 쓰지 않고 해당 필드만 보고한다.
def test_uncertain_form_is_separate_from_supported_title(sample):
    args, client, answer = sample
    answer["uncertain_fields"] = ["dosage_form"]
    client.return_value[1]["candidates"][0]["content"]["parts"][0]["text"] = json.dumps(answer)
    stats = {}
    assert vision.review_package(*args, metrics=stats) is None
    assert stats["title_supported"] is True and stats["reason"] == "UNCERTAIN"
    assert stats["field"] == "dosage_form"


# 응답의 필드 오류만 기록하고 모델이 돌려준 값은 기록하지 않는다.
def test_mismatch_reason_without_text(sample, caplog):
    args, client, answer = sample
    answer[vision.NAME] = ["비밀응답"]
    client.return_value[1]["candidates"][0]["content"]["parts"][0]["text"] = json.dumps(answer)
    metrics = {}
    assert vision.review_package(*args, metrics=metrics) is None
    assert metrics["reason"] == "OCR_MISMATCH" and metrics["field"] == vision.NAME
    assert "비밀응답" not in json.loads(caplog.records[-1].message).values()


# 포장에 맞닿은 큰 글자 획을 찾고 두 극성이 같은 고신뢰 상표일 때만 한 줄을 추가한다.
@pytest.mark.parametrize(
    "second,score,expected", [("새빛하늘", 0.97, 1), ("새빛하날", 0.99, 0), ("새빛하늘", 0.899, 0)]
)
def test_recover_missing_title(masked, second, score, expected):
    image = np.zeros((400, 800, 3), np.uint8)
    for x in [60, 180, 300, 420]:
        cv2.rectangle(image, (x, 50), (x + 75, 180), (255, 255, 255), 15)
    reader = Mock()
    infer = reader._engine.return_value.paddlex_pipeline._pipeline.text_rec_model
    infer.return_value = [
        {"rec_text": "새빛하늘", "rec_score": 0.98},
        {"rec_text": second, "rec_score": score},
    ]
    result = vision.supplement_title_regions(reader, image, [], 0.9)
    assert len(result) == expected
    infer.assert_called_once()
    if result:
        assert result[0]["text"] == "새빛하늘" and result[0]["score"] == score
        assert vision.supplement_title_regions(reader, image, result, 0.9) == result
        infer.assert_called_once()


# 요청 내용과 사용량, 메타데이터 제거 및 원문이 남지 않는 로그를 확인한다.
def test_structured_review_and_usage(sample, caplog):
    args, client, answer = sample
    stats = {}
    assert vision.review_package(*args, metrics=stats) == answer
    assert stats["calls"] == 1 and stats["status"] == "SUPPORTED"
    assert stats["input_tokens"] == 1500 and stats["output_tokens"] == 210
    client.assert_called_once()
    key, request = client.call_args.args
    assert key == KEY and key not in json.dumps(request)
    picture, prompt = request["contents"][0]["parts"]
    assert picture["inlineData"]["mimeType"] == "image/jpeg"
    data = base64.b64decode(picture["inlineData"]["data"], validate=True)
    assert b"private-metadata" not in data
    assert cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR).shape[1] == 1280
    assert "하눌" in prompt["text"] and "새빛하늘정500mg" in prompt["text"]
    assert "900000001" not in prompt["text"]
    config = request["generationConfig"]
    assert config["responseMimeType"] == "application/json"
    assert config["responseJsonSchema"] == vision.SCHEMA
    assert config["candidateCount"] == 1 and config["maxOutputTokens"] == vision.MAX_OUTPUT
    assert json.loads(caplog.records[-1].message) == stats
    assert all(term not in caplog.text for term in (KEY, "하눌", "새빛", "900000001", "합성제약"))


# 정책·발신 승인·무료 프로젝트 확인 중 하나라도 빠지면 키가 있어도 보내지 않는다.
@pytest.mark.parametrize(
    "key,value",
    [
        ("POLICY", "off"),
        ("POLICY", "unreviewed"),
        ("FREE_TIER_CONFIRMED", ""),
        ("FREE_TIER_CONFIRMED", "True"),
        ("FREE_TIER_CONFIRMED", "false"),
        ("APPROVED_SHA256", ""),
        ("APPROVED_SHA256", "*"),
    ],
)
def test_fail_closed_config(sample, key, value, monkeypatch):
    args, client, _ = sample
    monkeypatch.setenv("OCR_GEMINI_" + key, value)
    assert vision.review_package(*args) is None
    client.assert_not_called()


# 다른 서비스의 승인 목록이나 공용 키가 설정돼 있어도 사용하지 않는다.
def test_no_implicit_approval_or_key(sample, monkeypatch):
    args, client, _ = sample
    digest = hashlib.sha256(args[0]).hexdigest()
    monkeypatch.setenv("OCR_BEDROCK_POLICY", "fallback")
    monkeypatch.setenv("OCR_BEDROCK_APPROVED_SHA256", digest)
    monkeypatch.delenv("OCR_GEMINI_APPROVED_SHA256")
    assert vision.review_package(*args) is None
    monkeypatch.setenv("OCR_GEMINI_APPROVED_SHA256", digest)
    monkeypatch.setenv("GOOGLE_API_KEY", KEY)
    monkeypatch.delenv("GEMINI_API_KEY")
    assert vision.review_package(*args) is None
    monkeypatch.setenv("GEMINI_API_KEY", "key\r\nbad-header: synthetic")
    assert vision.review_package(*args) is None
    client.assert_not_called()


# 승인된 사진이라도 OCR 대안·공식 후보의 개인식별 단서 및 시간 부족을 차단한다.
def test_privacy_and_timeout(sample):
    args, client, _ = sample
    data, lines, candidates = args
    bad = [*lines, {"text": "일반", "alternatives": [{"text": "처 방 전"}]}]
    assert vision.review_package(data, bad, candidates) is None
    assert vision.review_package(data, lines + [{"text": "환 자 명"}], candidates) is None
    assert vision.review_package(data + b"other", lines, candidates) is None
    ctx = Mock()
    ctx.get_remaining_time_in_millis.return_value = 44_999
    assert vision.review_package(*args, context=ctx) is None
    candidates[0]["ENTP_NAME"] = "약국"
    assert vision.review_package(*args) is None
    client.assert_not_called()


# 추정 품목, 모순된 수치·제형·업체, 미확인 영역 및 중복 근거를 검증에서 제외한다.
@pytest.mark.parametrize(
    "override",
    [
        {"ITEM_SEQ": "900000001"},
        {"confidence": 0.99},
        {vision.NAME: ["완전다른제품"]},
        {vision.NAME: ["새빛하눌2"]},
        {"uncertain_fields": ["strength"]},
        {"strength": {"value": 10, "unit": "mg"}},
        {"strength": {"value": True, "unit": "mg"}},
        {"strength": {"value": 500, "unit": "ug"}},
        {"dosage_form": "크림"},
        {"manufacturer": "다른업체"},
        {"package_quantity": {"value": 500, "unit": "정"}},
        {"evidence": []},
        {"evidence": [{"field": vision.NAME, "region_ids": [100]}]},
        {"evidence": [{"field": vision.NAME, "region_ids": [0, 1, 1]}]},
    ],
)
def test_no_unverified_fields(sample, override):
    args, client, answer = sample
    client.return_value[1]["candidates"][0]["content"]["parts"][0]["text"] = json.dumps(
        answer | override
    )
    assert vision.review_package(*args) is None
    client.assert_called_once()


# 누락된 업체는 모델이나 공식 후보 정보로 채우지 않는다.
def test_nullable_fields(sample):
    args, client, answer = sample
    answer["manufacturer"] = None
    answer["uncertain_fields"] = ["manufacturer"]
    answer["evidence"] = [e for e in answer["evidence"] if e["field"] != "manufacturer"]
    client.return_value[1]["candidates"][0]["content"]["parts"][0]["text"] = json.dumps(answer)
    assert vision.review_package(*args) == answer


# 장애나 잘린 JSON은 모델·입력·예외 세부 내용의 재전송이나 로그 없이 처리한다.
def test_no_retry_or_secret_in_failure(sample, caplog):
    args, client, _ = sample
    client.side_effect = TimeoutError("synthetic-sensitive-response")
    metrics = {}
    assert vision.review_package(*args, metrics=metrics) is None
    assert metrics["calls"] == 1 and metrics["status"] == "UNAVAILABLE"
    client.assert_called_once()
    assert "synthetic-sensitive-response" not in caplog.text
    client.side_effect = None
    client.return_value[1]["candidates"][0]["finishReason"] = "MAX_TOKENS"
    assert vision.review_package(*args) is None
    client.return_value[1]["candidates"][0]["finishReason"] = "STOP"
    client.return_value[1]["candidates"][0]["content"]["parts"][0]["text"] = '{"key":1,"key":2}'
    assert vision.review_package(*args) is None


# 단위가 같은 소수 표기는 허용하고 용량이나 수량을 함량·제형으로 읽지 않는다.
def test_numeric_evidence():
    assert vision._supported("strength", {"value": 500.0, "unit": "mg"}, "500밀리그램")
    assert not vision._supported("strength", {"value": 10, "unit": "g"}, "10g")
    assert not vision._supported("strength", {"value": 500, "unit": "mg"}, "500mg/5ml")
    assert not vision._supported("dosage_form", "정", "10정")
    assert not vision._supported(vision.NAME, "해열진통제", "해열진통제")
    assert vision._supported(vision.NAME, "디아로펜", "디아로펀")


# 고정된 주소에 키를 헤더로만 보내고 오류 본문은 읽거나 다른 주소로 전달하지 않는다.
@pytest.mark.parametrize("status", [200, 307, 401, 403, 429, 503])
def test_transport(monkeypatch, status):
    https = Mock()
    monkeypatch.setattr(vision.http.client, "HTTPSConnection", https)
    connection = https.return_value
    response = connection.getresponse.return_value
    response.status = status
    response.read.return_value = b'{"mock":true}'
    result = vision._generate(KEY, {"contents": []})
    https.assert_called_once_with("generativelanguage.googleapis.com", timeout=2)
    connection.set_debuglevel.assert_called_once_with(0)
    connection.sock.settimeout.assert_called_once_with(10)
    connection.request.assert_called_once_with(
        "POST",
        "/v1beta/models/gemini-3.1-flash-lite:generateContent",
        body=b'{"contents": []}',
        headers={"Content-Type": "application/json", "x-goog-api-key": KEY},
    )
    connection.close.assert_called_once()
    if status == 200:
        assert result == (200, {"mock": True})
        response.read.assert_called_once_with(vision.MAX_RESPONSE_BYTES + 1)
    else:
        assert result == (status, None)
        response.read.assert_not_called()


# 비정상적으로 큰 응답과 중복 키는 해석하지 않는다.
@pytest.mark.parametrize("body", [b" " * (vision.MAX_RESPONSE_BYTES + 1), b'{"a":1,"a":1}'])
def test_bad_transport_response(monkeypatch, body):
    https = Mock()
    monkeypatch.setattr(vision.http.client, "HTTPSConnection", https)
    response = https.return_value.getresponse.return_value
    response.status = 200
    response.read.return_value = body
    with pytest.raises(ValueError):
        vision._generate(KEY, {})
    https.return_value.close.assert_called_once()


# 무료 쿼터 초과·키 오류·서비스 중단 시 추가 호출 없이 원래 처리로 복귀한다.
@pytest.mark.parametrize(
    "code,status",
    [(429, "RATE_LIMITED"), (401, "ACCESS_DENIED"), (403, "ACCESS_DENIED"), (500, "UNAVAILABLE")],
)
def test_service_error(sample, code, status):
    args, client, _ = sample
    client.return_value = (code, None)
    metrics = {}
    assert vision.review_package(*args, metrics=metrics) is None
    assert metrics["status"] == status and metrics["calls"] == 1
    client.assert_called_once()


# 안전 차단·도구 요청·복수 답변·초과 사용량이 있는 응답은 채택하지 않는다.
def test_reject_unsafe_response(sample):
    args, client, _ = sample
    _, response = client.return_value
    candidate = response["candidates"][0]
    part = candidate["content"]["parts"][0]
    for bad in [
        {"promptFeedback": {"blockReason": "SAFETY"}},
        {"candidates": [candidate, candidate]},
        {"candidates": [candidate | {"safetyRatings": [{"blocked": True}]}]},
        {"usageMetadata": {"promptTokenCount": 100, "candidatesTokenCount": vision.MAX_OUTPUT + 1}},
        {"usageMetadata": {"promptTokenCount": True, "candidatesTokenCount": 10}},
    ]:
        client.return_value = (200, response | bad)
        assert vision.review_package(*args) is None
    client.return_value = (200, response)
    part["thought"] = True
    assert vision.review_package(*args) is None
    part["thought"] = False
    part["functionCall"] = {}
    assert vision.review_package(*args) is None

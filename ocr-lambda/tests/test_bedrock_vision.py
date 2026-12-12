"""외부 호출 없이 Bedrock의 개인정보·예산·원문 근거 경계를 검증한다."""

import hashlib
import json
import logging
from unittest.mock import Mock

import cv2
import numpy as np
import pytest

from backend import bedrock_vision as vision

CLAUDE = "global.anthropic.claude-haiku-4-5-20251001-v1:0"
NOVA = "apac.amazon.nova-lite-v1:0"


# 두 줄 제목, 별도 제형·함량·포장 수량 및 업체가 있는 합성 자료를 만든다.
@pytest.fixture
def sample(monkeypatch):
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
        "REGION": "ap-northeast-2",
        "MODEL_ID": CLAUDE,
        "APPROVED_SCOPE": "global",
        "APPROVED_SHA256": hashlib.sha256(data).hexdigest(),
        "INPUT_USD_PER_MILLION": "1",
        "OUTPUT_USD_PER_MILLION": "5",
        "MAX_USD": "0.03",
    }
    for key, value in config.items():
        monkeypatch.setenv("OCR_BEDROCK_" + key, value)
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
        "output": {"message": {"role": "assistant", "content": [{"text": json.dumps(answer)}]}},
        "stopReason": "end_turn",
        "usage": {"inputTokens": 1500, "outputTokens": 200},
    }
    client = Mock(return_value=response)
    monkeypatch.setattr(vision, "_converse", client)
    return (data, lines, candidates), client, answer


# 모델명과 범위가 일치해야 하며 두 모델의 구조화 방식과 측정값을 각각 확인한다.
@pytest.mark.parametrize("model,scope", [(CLAUDE, "global"), (NOVA, "apac")])
def test_structured_review_and_usage(sample, model, scope, monkeypatch, caplog):
    args, client, answer = sample
    monkeypatch.setenv("OCR_BEDROCK_MODEL_ID", model)
    monkeypatch.setenv("OCR_BEDROCK_APPROVED_SCOPE", scope)
    stats = {}
    assert vision.review_package(*args, metrics=stats) == answer
    assert stats["calls"] == 1 and stats["status"] == "SUPPORTED"
    assert stats["estimated_usd"] == pytest.approx(0.0025)
    client.assert_called_once()
    region, request = client.call_args.args
    assert region == "ap-northeast-2" and request["modelId"] == model
    picture, prompt = request["messages"][0]["content"]
    data = picture["image"]["source"]["bytes"]
    assert b"private-metadata" not in data
    assert cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR).shape[1] == 1280
    assert "하눌" in prompt["text"] and "새빛하늘정500mg" in prompt["text"]
    assert "900000001" not in prompt["text"]
    if model == CLAUDE:
        fmt = request["outputConfig"]["textFormat"]
        assert json.loads(fmt["structure"]["jsonSchema"]["schema"]) == vision.SCHEMA
    else:
        assert "outputConfig" not in request and vision.SCHEMA_TEXT in prompt["text"]
    assert json.loads(caplog.records[-1].message) == stats
    assert all(term not in caplog.text for term in ("하눌", "새빛", "900000001", "합성제약"))


# 실계정 접근 없이 설치된 SDK의 Converse 요청 모양을 검사한다.
@pytest.mark.parametrize("model", [CLAUDE, NOVA])
def test_sdk_input_schema(sample, model):
    session = pytest.importorskip("botocore.session")
    validate = pytest.importorskip("botocore.validate")
    service = session.get_session().get_service_model("bedrock-runtime")
    shape = service.operation_model("Converse").input_shape
    if model == CLAUDE and "outputConfig" not in shape.members:
        pytest.skip("설치된 SDK는 Converse 구조화 출력을 지원하지 않음")
    data, lines, candidates = sample[0]
    request, _ = vision._request(model, vision._jpeg(data), lines, candidates)
    validate.validate_parameters(request, shape)


# 전송 전 권한·예산·프로파일·리전·원본 일치 조건 중 하나라도 위반하면 SDK를 호출하지 않는다.
@pytest.mark.parametrize(
    "key,value",
    [
        ("POLICY", "off"),
        ("POLICY", "unreviewed"),
        ("REGION", "us-east-1"),
        ("MODEL_ID", "unverified"),
        ("APPROVED_SCOPE", "apac"),
        ("APPROVED_SHA256", ""),
        ("APPROVED_SHA256", "*"),
        ("MAX_USD", "0.001"),
        ("MAX_USD", "nan"),
        ("OUTPUT_USD_PER_MILLION", "inf"),
        ("INPUT_USD_PER_MILLION", "0"),
    ],
)
def test_fail_closed_config(sample, key, value, monkeypatch):
    args, client, _ = sample
    monkeypatch.setenv("OCR_BEDROCK_" + key, value)
    assert vision.review_package(*args) is None
    client.assert_not_called()


# 승인된 사진이라도 OCR 대안의 개인식별 단서, 디버그 출력 및 시간 부족을 차단한다.
def test_privacy_and_timeout(sample, caplog):
    args, client, _ = sample
    data, lines, candidates = args
    bad = [*lines, {"text": "일반", "alternatives": [{"text": "처 방 전"}]}]
    assert vision.review_package(data, bad, candidates) is None
    assert vision.review_package(data + b"other", lines, candidates) is None
    ctx = Mock()
    ctx.get_remaining_time_in_millis.return_value = 44_999
    assert vision.review_package(*args, context=ctx) is None
    with caplog.at_level(logging.DEBUG, logger="botocore.endpoint"):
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
    client.return_value["output"]["message"]["content"][0]["text"] = json.dumps(answer | override)
    assert vision.review_package(*args) is None
    client.assert_called_once()


# 누락된 업체는 모델이나 공식 후보 정보로 채우지 않는다.
def test_nullable_fields(sample):
    args, client, answer = sample
    answer["manufacturer"] = None
    answer["uncertain_fields"] = ["manufacturer"]
    answer["evidence"] = [e for e in answer["evidence"] if e["field"] != "manufacturer"]
    client.return_value["output"]["message"]["content"][0]["text"] = json.dumps(answer)
    assert vision.review_package(*args) == answer


# 장애나 잘린 JSON은 모델·입력·예외 세부 내용의 재전송이나 로그 없이 처리한다.
def test_no_retry_or_secret_in_failure(sample, caplog):
    args, client, _ = sample
    client.side_effect = TimeoutError("synthetic-sensitive-response")
    metrics = {}
    assert vision.review_package(*args, metrics=metrics) is None
    assert metrics["calls"] == 1 and metrics["estimated_usd"] is None
    client.assert_called_once()
    assert "synthetic-sensitive-response" not in caplog.text
    client.side_effect = None
    client.return_value["stopReason"] = "max_tokens"
    assert vision.review_package(*args) is None
    client.return_value["stopReason"] = "end_turn"
    client.return_value["output"]["message"]["content"][0]["text"] = '{"key":1,"key":2}'
    assert vision.review_package(*args) is None


# 단위가 같은 소수 표기는 허용하고 용량이나 수량을 함량·제형으로 읽지 않는다.
def test_numeric_evidence():
    assert vision._supported("strength", {"value": 500.0, "unit": "mg"}, "500밀리그램")
    assert not vision._supported("strength", {"value": 10, "unit": "g"}, "10g")
    assert not vision._supported("strength", {"value": 500, "unit": "mg"}, "500mg/5ml")
    assert not vision._supported("dosage_form", "정", "10정")
    assert not vision._supported(vision.NAME, "해열진통제", "해열진통제")
    assert vision._supported(vision.NAME, "디아로펜", "디아로펀")


# 모의 클라이언트로 SDK 자동 재시도 비활성화와 제한시간을 확인한다.
def test_sdk_single_attempt(monkeypatch):
    boto3 = pytest.importorskip("boto3")
    client = Mock()
    monkeypatch.setattr(boto3, "client", client)
    vision._converse("ap-northeast-2", {"modelId": NOVA})
    client.return_value.converse.assert_called_once_with(modelId=NOVA)
    config = client.call_args.kwargs["config"]
    assert config.retries["total_max_attempts"] == 1
    assert config.connect_timeout == 2 and config.read_timeout == 10
    assert config.ignore_configured_endpoint_urls

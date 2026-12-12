"""합성 라벨·모의 판독으로 집계 분모와 외부 호출 차단을 검증한다."""

import hashlib
import json
import os
from unittest.mock import Mock

import evaluate_packages as bench
import pytest
from backend.mfds import ApiError
from backend.recognition import RecognitionError
from test_package_retry import package_photo
from test_recognition import line, product


# 사진·정답을 서로 다른 값으로 고정해 잘못된 등록과 중복 입력을 검출한다.
def inputs(path, codes):
    labels = []
    for i, code in enumerate(codes):
        image = path / f"{i}.jpg"
        image.write_bytes(f"test-only-{i}".encode())
        labels.append(
            {
                "image": image.name,
                "sha256": hashlib.sha256(image.read_bytes()).hexdigest(),
                "item_seq": code,
                "title": "합성약" if code else None,
                "source": "synthetic",
            }
        )
    manifest = path / "test.json"
    manifest.write_text(json.dumps(labels), encoding="utf-8")
    return manifest


# 확인 대기 대상에 대한 잘못된 단일 품목 자동 등록도 오인식에 넣는다.
def test_metrics_denominators_and_top_k(tmp_path, monkeypatch):
    cases = bench.load_cases(inputs(tmp_path, ["900000001", "900000002", None, None]))
    clock = iter([0, 1, 2, 5, 6, 10, 11, 13])
    monkeypatch.setattr(bench.time, "perf_counter", clock.__next__)

    # 첫 사진은 정답, 다음은 확인 대기, 복수 제품은 오인식 또는 재시도 장애로 가정한다.
    def replay(data, api, threshold, diagnostics, *, mode, metrics):
        assert threshold == 0.9 and mode == "hybrid"
        metrics["top_codes"] = ["900000001", "900000002"]
        if data.endswith(b"0"):
            metrics["raw_titles"] = ["합성약정500mg"]
            return {"product_code": "900000001"}
        if data.endswith(b"1"):
            metrics["raw_titles"] = ["합성악"]
            metrics["vision"] = {
                "calls": 1,
                "elapsed_ms": 221,
                "input_tokens": 1200,
                "output_tokens": 250,
                "status": "SUPPORTED",
            }
            raise RecognitionError("matching", "AMBIGUOUS_PRODUCT")
        if data.endswith(b"2"):
            return {"product_code": "900000002"}
        raise RecognitionError("matching", "API_TIMEOUT", True)

    result = bench.evaluate(Mock(match_package=replay), Mock(), cases, "hybrid")
    assert result["images"] == 4 and result["positive_labels"] == 2
    assert result["raw_name_accuracy"] == 0.5
    assert result["top1"] == 0.5 and result["top5"] == 1
    assert result["auto_precision"] == result["correct_auto_rate"] == 0.5
    assert result["wrong_auto_rate"] == result["review_rate"] == result["failed_rate"] == 0.25
    assert result["mean_ms"] == 2500 and result["p95_ms"] == 4000
    assert result["gemini_calls"] == result["gemini_supported"] == 1
    assert result["gemini_calls_per_image"] == 0.25
    assert result["gemini_input_tokens"] == 1200
    assert result["gemini_output_tokens"] == 250
    assert result["gemini_mean_ms"] == 221
    assert "estimated_usd_per_image" not in result
    previous = result | {"correct_auto_rate": 0.25, "wrong_auto_rate": 0}
    diff = bench.vision_deltas({"fuzzy": previous, "hybrid": result})["hybrid"]
    assert diff["correct_auto_rate"] == diff["wrong_auto_rate"] == 0.25


# 호출 장애로 토큰 수를 알 수 없을 때나 정답 라벨이 없을 때 0으로 오해하지 않게 한다.
def test_unknown_usage_and_empty_denominator(tmp_path):
    cases = bench.load_cases(inputs(tmp_path, [None, None]))

    # 응답이 하나라도 누락되면 일부 사용량을 합계로 표시하지 않는다.
    def unavailable(data, *args, **kwargs):
        vision = {"calls": 1, "elapsed_ms": 32}
        if data.endswith(b"0"):
            vision.update(input_tokens=300, output_tokens=60)
        kwargs["metrics"]["vision"] = vision
        raise RecognitionError("matching", "NO_PRODUCT_NAME")

    result = bench.evaluate(Mock(match_package=unavailable), Mock(), cases, "vision")
    assert result["gemini_calls"] == 2 and result["gemini_supported"] == 0
    assert result["gemini_input_tokens"] is result["gemini_output_tokens"] is None
    assert result["auto_precision"] is result["top1"] is result["raw_name_accuracy"] is None
    assert result["review_rate"] == 1
    assert bench.vision_deltas({"baseline": result, "vision": result}) == {"vision": None}


# 원본 파일 교체·중복·누락된 정답 출처로 집계 결과를 왜곡하지 않는다.
def test_invalid_or_changed_manifest(tmp_path):
    manifest = inputs(tmp_path, ["900000001"])
    labels = json.loads(manifest.read_text(encoding="utf-8"))
    cases = bench.load_cases(manifest)
    for values in (labels * 2, [labels[0] | {"source": ""}], [labels[0] | {"item_seq": "1"}]):
        manifest.write_text(json.dumps(values), encoding="utf-8")
        with pytest.raises(ValueError):
            bench.load_cases(manifest)
    cases[0][0].write_bytes(b"different")
    with pytest.raises(ValueError, match="IMAGE_CHANGED"):
        bench.evaluate(Mock(), Mock(), cases, "baseline")


# 대응 자료가 없으면 성분을 꾸며 내거나 원격 API로 재시도하지 않는다.
def test_offline_catalog_is_separate():
    row = {"ITEM_SEQ": "900000001", "ITEM_NAME": "합성약정", "ENTP_NAME": "합성제약"}
    api = bench.CatalogReplay([row])
    assert api.supports_partial_search
    assert api.search("합성약") == [row] and not api.search("없는약")
    assert api.details("900000001") == row
    with pytest.raises(ApiError):
        api.ingredients("900000001")


# 모델 판독만 대체하고 포장 처리·공식 후보 재검색·지표 수집을 실제 비교 경로에서 확인한다.
def test_replay_measures_retrieval_without_marking_fuzzy_as_confirmed(tmp_path, monkeypatch):
    monkeypatch.delenv("OCR_MFDS_INDEX_PATH", raising=False)
    path = tmp_path / "synthetic.jpg"
    data = package_photo()
    path.write_bytes(data)
    cases = [(path, hashlib.sha256(data).hexdigest(), "900000001", "디아로펜")]
    api = bench.CatalogReplay([product("디아로펜정")])
    reader = bench.PackageReader()
    reader._predict = Mock(return_value=[line("디아로펀")])
    baseline = bench.evaluate(reader, Mock(return_value=api), cases, "baseline")
    fuzzy = bench.evaluate(reader, Mock(return_value=api), cases, "fuzzy")
    assert baseline["raw_name_accuracy"] == fuzzy["raw_name_accuracy"] == 0
    assert baseline["top5"] == 0 and fuzzy["top5"] == 1
    assert baseline["review_rate"] == fuzzy["review_rate"] == 1


# 운영 환경변수가 켜져도 명시적 선택 없이 Vision 또는 실시간 API를 호출하지 않는다.
def test_cli_offline_by_default(tmp_path, monkeypatch, capsys):
    manifest = inputs(tmp_path, ["900000001"])
    catalog = tmp_path / "catalog.json"
    catalog.write_text(json.dumps([{"ITEM_SEQ": "900000001", "ITEM_NAME": "합성약정"}]))
    monkeypatch.setattr("sys.argv", ["bench", str(manifest), "--catalog", str(catalog)])
    monkeypatch.setenv("OCR_GEMINI_POLICY", "always")
    live = Mock()
    monkeypatch.setattr(bench, "MfdsClient", live)

    # 터미널에는 모델 내부 출력과 사진 이름이 남지 않아야 한다.
    def match(*args, **kwargs):
        assert os.environ["OCR_GEMINI_POLICY"] == "off"
        print("SENSITIVE_TEST_DATA")
        return {"product_code": "900000001"}

    monkeypatch.setattr(bench, "PackageReader", Mock(return_value=Mock(match_package=match)))
    bench.main()
    live.assert_not_called()
    captured = capsys.readouterr()
    assert not captured.err
    assert set(json.loads(captured.out)["metrics"]) == {"baseline", "fuzzy"}
    assert "SENSITIVE_TEST_DATA" not in captured.out and "900000001" not in captured.out
    assert os.environ["OCR_GEMINI_POLICY"] == "always"


# Vision 방식 선택만으로 환경의 외부 전송 설정을 활성화하지 않는다.
def test_cli_requires_explicit_gemini_policy(monkeypatch, capsys):
    monkeypatch.setenv("OCR_GEMINI_POLICY", "always")
    monkeypatch.setattr("sys.argv", ["bench", "labels.json", "--live-mfds", "--modes", "vision"])
    reader = Mock()
    monkeypatch.setattr(bench, "PackageReader", reader)
    with pytest.raises(SystemExit) as error:
        bench.main()
    assert error.value.code == 2 and "Gemini" in capsys.readouterr().err
    reader.assert_not_called()

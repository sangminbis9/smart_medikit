"""네 조합의 모델 선택과 실물 평가 분모·회귀 기준을 합성 입력으로 검증한다."""

import hashlib
from types import SimpleNamespace

import pytest

from training import benchmark


# 두 모델의 파일이 섞이지 않고 지정한 조합만 적재되는지 검사한다.
@pytest.mark.parametrize("pair", benchmark.PAIRS)
def test_models(tmp_path, pair):
    for version in ("old", "new"):
        for kind in ("det", "rec"):
            source = tmp_path / version / kind
            source.mkdir(parents=True)
            for name in ("inference.json", "inference.pdiparams", "inference.yml"):
                (source / name).write_text(version + kind)
    hashes = benchmark._models(tmp_path, tmp_path / "old", tmp_path / "new", pair)
    assert len(hashes["det"]) == len(hashes["rec"]) == 64
    for kind in ("det", "rec"):
        version = "new" if "new_" + kind in pair else "old"
        assert (tmp_path / kind / "inference.pdiparams").read_text() == version + kind


# 같은 검출 결과를 정답 영역 두 개의 적중으로 중복 집계하지 않는다.
def test_title_region_match_once():
    boxes = [[0, 0, 100, 50], [10, 0, 110, 50]]
    assert benchmark._title_indices(boxes, [[1, 0, 99, 50]]) == [0]
    assert benchmark._title_indices(boxes, [[0, 0, 49, 50]]) == []
    assert benchmark._title_indices(boxes, [[0, 0, 50, 50]]) == [0]
    with pytest.raises(ValueError):
        benchmark._title_indices([[0, 0, 0, 10]], [])


# 상표가 여러 조각일 때 올바른 읽기 순서와 가림 누락을 독립적으로 집계한다.
def test_order_and_mask(monkeypatch):
    from backend import gemini_vision

    boxes = [[0, 0, 75, 35], [95, 0, 130, 35]]
    raw = [
        {"box": boxes[1], "text": "펜", "angle": 0, "score": 0.96},
        {"box": boxes[0], "text": "디아로", "angle": 0, "score": 0.96},
    ]

    # 가린 결과에 첫 영역만 남은 경우를 재현한다.
    def prepare(data, lines, mode):
        assert mode == "masked" and lines == raw
        return b"", {1: {}}

    monkeypatch.setattr(gemini_vision, "_prepare", prepare)
    label = {"title": "디아로펜", "title_boxes": boxes}
    result = benchmark._observed(raw, label, b"test")
    assert result["region_exact"] and result["region_edits"] == 0
    assert result["masked_boxes"] == 2 and result["masked_hits"] == 1


# 판독기에 정답을 넘기지 않고 첫 영역에서 얻은 후보 하나의 철자·제형·함량을 채점한다.
def test_first_readout():
    box = [5, 10, 205, 75]
    raw = [{"box": box, "score": 0.97, "text": "디아로펀정500mg", "angle": 0}]
    label = {
        "title": "디아로펜",
        "title_boxes": [box],
        "dosage_form": "정",
        "strengths": ["500밀리그램"],
    }
    result = benchmark._observed(raw, label)
    assert result["detected"] == 1
    assert result["form"] and result["strength"]
    assert not result["exact"] and result["edits"] == 1 and result["chars"] == 4
    assert result["word_edits"] == 1 and result["words"] == 1
    assert benchmark._observed([], label)["edits"] == 4
    assert benchmark._distance(["한", "두"], ["한", "세", "네"]) == 2


# 대기 정답을 확정한 경우와 올바른 제품을 확정한 경우의 분모를 따로 검사한다.
def test_review_and_metrics(tmp_path, monkeypatch):
    image = tmp_path / "test.jpg"
    image.write_bytes(b"synthetic")
    digest = hashlib.sha256(image.read_bytes()).hexdigest()
    code = "900000001"
    monkeypatch.setattr(benchmark, "_predict", _synthetic_result)
    rows = [benchmark._case(None, (image, digest, item, None), {}, None) for item in (code, None)]
    result = benchmark.summarize(rows, rows)
    assert result["images"] == 2 and result["positive_labels"] == 1
    assert result["top1"] == 0 and result["top5"] == 1
    assert result["wrong_auto_rate"] == 0.5 and result["correct_auto_rate"] == 1
    assert result["auto_precision"] == 0.5 and result["mean_ms"] == 30
    assert result["title_region_recall_iou50"] is None and result["title_wer"] is None
    assert result["strength_accuracy"] is result["dosage_form_accuracy"] is None
    assert not benchmark.candidate_passes(result, result)
    with pytest.raises(ValueError, match="IMAGE_CHANGED"):
        benchmark._case(None, (image, "bad", code, None), {}, None)


# 정답 코드와 무관한 고정 판독값 및 후보 순위를 돌려준다.
def _synthetic_result(reader, data, catalog):
    return [], "900000001", ["900000002", "900000001"], False, 30


# 전체 정확도와 오확정 건수가 같아도 서로 다른 사례에서의 신규 오확정을 차단한다.
def test_paired_regressions():
    ok = {"correct": True, "wrong": False, "exact": True, "positive": True, "ms": 25}
    wrong = dict(ok, wrong=True, correct=False, exact=False)
    wait = dict(ok, wrong=False, correct=False, exact=False)
    before = [ok, wrong, wait]
    base = benchmark.summarize(before, before)
    assert benchmark.candidate_passes(base, benchmark.summarize([ok, ok, wait], before))
    after = benchmark.summarize([wrong, ok, ok], before)
    assert after["wrong_auto_count"] == base["wrong_auto_count"]
    assert after["new_wrong"] == after["lost_correct"] == after["lost_title"] == 1
    assert not benchmark.candidate_passes(base, after)


# ZIP 내용이 바뀌면 압축 파일의 파이썬을 하나도 불러오기 전에 중단한다.
def test_reject_untrusted_zip(tmp_path, monkeypatch):
    import sys

    monkeypatch.setattr(sys, "path", sys.path.copy())
    path = tmp_path / "changed.zip"
    path.write_bytes(b"unexpected")
    args = SimpleNamespace(runtime_zip=path, runtime_sha256="0" * 64)
    with pytest.raises(ValueError, match="RUNTIME_DIGEST_MISMATCH"):
        benchmark._run(args, benchmark.BASE, tmp_path)


# 평가 결과가 입력 정답표나 식약처 목록 자체를 덮어쓰지 못하도록 한다.
def test_reject_shared_input_output(tmp_path):
    labels = tmp_path / "labels.json"
    catalog = tmp_path / "catalog.json"
    args = SimpleNamespace(
        manifest=[labels], catalog=catalog, runtime_zip=None, output=labels, recognition_set=None
    )
    with pytest.raises(ValueError, match="OUTPUT_OVERWRITES_INPUT"):
        benchmark.benchmark(args)
    labels.write_text("[]")
    catalog.write_text("[]")
    inputs = benchmark._inputs(args)
    labels.write_text("[{}, {}]")
    assert inputs != benchmark._inputs(args)


# 전처리 경로 밖의 사진과 잘못된 라벨을 인식 평가에 포함하지 않는다.
def test_crops_only_in_prepared_dataset(tmp_path):
    manifest = tmp_path / "rec" / "test.txt"
    manifest.parent.mkdir()
    manifest.write_text("../elsewhere.jpg\t500mg\n", encoding="utf-8")
    with pytest.raises(ValueError, match="INVALID_RECOGNITION_INPUT"):
        list(benchmark._crops(manifest))


# 문자 조각 평가의 CER·WER은 개별 비율 평균 대신 전체 정답 길이를 분모로 삼는다.
def test_recognition_metrics(tmp_path, monkeypatch):
    import sys
    from unittest.mock import Mock

    ocr = Mock()
    ocr.return_value.predict.return_value = [{"rec_text": "디아로펀"}, {"rec_text": "1 정"}]
    monkeypatch.setitem(sys.modules, "paddleocr", SimpleNamespace(TextRecognition=ocr))
    monkeypatch.setattr(benchmark, "_models", Mock(return_value={}))
    monkeypatch.setattr(benchmark, "_peak_mib", Mock(return_value=1))
    rows = [(None, "디아로펜", b"1"), (None, "1 정", b"2")]
    monkeypatch.setattr(benchmark, "_crops", Mock(return_value=iter(rows)))
    args = SimpleNamespace(recognition_set="test.txt", baseline=tmp_path, candidate=None)
    metrics = benchmark._recognition(args, "old_rec", tmp_path)
    assert metrics["crops"] == 2 and metrics["text_accuracy"] == 0.5
    assert metrics["cer"] == pytest.approx(1 / 7)
    assert metrics["wer"] == pytest.approx(1 / 3)
    monkeypatch.setattr(benchmark, "_crops", Mock(return_value=iter([])))
    with pytest.raises(ValueError, match="EMPTY_RECOGNITION_SET"):
        benchmark._recognition(args, "old_rec", tmp_path)


# 보고서에는 정답·경로·사진별 결과 없이 각 모델의 집계와 회귀 판단만 남긴다.
@pytest.mark.parametrize("synthetic", [False, True])
def test_comparison_report(tmp_path, monkeypatch, synthetic):
    import json
    from unittest.mock import MagicMock

    labels = tmp_path / "private-source.json"
    labels.write_text("fake-medical-label")
    catalog = tmp_path / "catalog.json"
    catalog.write_text("[]")
    output = tmp_path / "report.json"
    args = SimpleNamespace(
        manifest=[labels],
        catalog=catalog,
        baseline=tmp_path,
        candidate=tmp_path,
        runtime_zip=None,
        runtime_sha256=None,
        synthetic=synthetic,
        resume_recognition=False,
        output=output,
        recognition_set=None,
    )
    pool = MagicMock()
    worker = pool.return_value.__enter__.return_value.submit.return_value
    row = {"correct": True, "wrong": False, "positive": True, "ms": 1}
    worker.result.side_effect = [
        (
            [dict(row, exact=pair != benchmark.BASE)],
            {"models_sha256": {"det": pair.split("_")[0], "rec": pair.split("_")[2]}},
        )
        for pair in benchmark.PAIRS
    ]
    monkeypatch.setattr(benchmark, "ProcessPoolExecutor", pool)
    report = benchmark.benchmark(args)
    assert list(report["metrics"]) == benchmark.PAIRS
    assert report["synthetic"] is synthetic
    assert report["metrics"]["new_det_new_rec"]["offline_candidate"] is not synthetic
    raw = output.read_text(encoding="utf-8")
    assert "fake-medical-label" not in raw and "private-source" not in raw
    assert json.loads(raw) == report


# 중단 뒤 동일한 인식기·정답·이미지로만 재개한다.
def test_recognition_resume(tmp_path, monkeypatch):
    import json
    from unittest.mock import Mock

    args = SimpleNamespace(
        recognition_set=tmp_path / "test.txt",
        candidate=tmp_path,
        baseline=tmp_path,
        output=tmp_path / "resume.json",
    )
    digest = hashlib.sha256(b"sample").digest()
    row = {
        "models_sha256": {"rec": "base"},
        "crops": 1,
        "crops_sha256": hashlib.sha256(digest).hexdigest(),
    }
    report = {"labels_sha256": "fixed", "synthetic": True, "metrics": {}}
    args.output.write_text(json.dumps(dict(report, metrics={"old_rec": row})))
    monkeypatch.setattr(benchmark, "_models", Mock(return_value={"rec": "base"}))
    monkeypatch.setattr(benchmark, "_crops", Mock(return_value=[(None, None, digest)]))
    assert benchmark._resume_recognition(args, report) == {"old_rec": row}
    with pytest.raises(ValueError, match="INVALID_BASELINE"):
        benchmark._resume_recognition(args, dict(report, synthetic=False))
    monkeypatch.setattr(benchmark, "_crops", Mock(return_value=[(None, None, b"bad")]))
    with pytest.raises(ValueError, match="BASELINE_CHANGED"):
        benchmark._resume_recognition(args, report)


# PaddleX 3.3의 모델 서버 확인은 소켓을 열기 전에 오프라인으로 응답한다.
def test_offline_model_host(monkeypatch):
    import logging
    import os
    import sys
    from unittest.mock import Mock, patch

    requests = SimpleNamespace(head=Mock())
    monkeypatch.setitem(sys.modules, "requests", requests)

    # 설치된 SDK와 동일하게 연결 확인 실패를 처리하고 로컬 판독을 계속한다.
    def simulate(args, pair, root):
        with pytest.raises(OSError, match="OFFLINE_MODEL_HOST"):
            requests.head("https://offline.invalid")
        return "local"

    monkeypatch.setattr(benchmark, "_run", simulate)
    monkeypatch.setattr(logging, "disable", Mock())
    with patch.dict(os.environ):
        assert benchmark._worker(SimpleNamespace(recognition_set=None), benchmark.BASE) == "local"
    requests.head.assert_not_called()

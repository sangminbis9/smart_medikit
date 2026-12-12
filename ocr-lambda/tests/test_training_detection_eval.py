"""합성 사각형과 임시 이미지로 검출기 시험 분할 및 집계 오류를 검사한다."""

import hashlib
import json
import sys
from types import SimpleNamespace

import cv2
import numpy as np
import pytest

from training.detection_eval import _samples, count_regions, evaluate, summarize


# 좌표계 시작점과 한 변의 길이로 합성 단어 영역을 만든다.
def _square(x, y, size=30):
    return [[x, y], [x + size, y], [x + size, y + size], [x, y + size]]


# 한 단어에 겹친 여러 검출은 한 번만 인정하며 제외 영역의 작은 검출은 정밀도에서 뺀다.
def test_detection_ignores_and_duplicates():
    labels = [
        {"points": _square(0, 0), "transcription": "정답"},
        {"points": _square(50, 0), "transcription": "누락"},
        {"points": _square(0, 60), "transcription": "###"},
        {"points": _square(50, 60), "transcription": "*"},
    ]
    regions = [_square(0, 0), _square(0, 0), _square(5, 65, 7), _square(50, 60)]
    counts = count_regions(labels, regions)
    assert counts == {"tp": 1, "fp": 1, "fn": 1, "ignored": 2}
    scores = summarize(counts)
    assert scores["precision"] == scores["recall"] == scores["hmean"] == 0.5
    assert summarize(count_regions(labels, []))["hmean"] == 0


# 첫 검출이 두 정답과 정확히 0.5로 겹칠 때 순서를 바꿔도 두 정답 모두 맞춰야 한다.
def test_detection_assignment_uses_inclusive_iou():
    labels = [
        {"points": _square(0, 0), "transcription": "첫째"},
        {"points": _square(20, 0), "transcription": "둘째"},
    ]
    predictions = [_square(10, 0), _square(0, 0)]
    assert count_regions(labels, predictions)["tp"] == 2
    assert count_regions(labels, predictions[::-1])["tp"] == 2


# 가로세로 범위가 같은 서로 다른 기울기의 단어를 한 영역으로 간주하지 않는다.
def test_detection_uses_true_polygons():
    labels = [{"points": [[0, 0], [4, 0], [30, 30], [26, 30]], "transcription": "단어"}]
    assert count_regions(labels, [[[26, 0], [30, 0], [4, 30], [0, 30]]])["tp"] == 0
    with pytest.raises(ValueError, match="NO_VALID_TEST_LABELS"):
        summarize(count_regions([dict(labels[0], transcription="###")], []))


# 전처리 출력 구조를 본뜬 합성 자료 한 장과 시험 목록을 만든다.
@pytest.fixture
def manifest(tmp_path):
    (tmp_path / "images").mkdir()
    (tmp_path / "det").mkdir()
    img = cv2.imencode(".jpg", np.zeros((56, 87, 3), np.uint8))[1]
    (tmp_path / "images/a.jpg").write_bytes(img.tobytes())
    (tmp_path / "groups.tsv").write_text("images/a.jpg\tg\ttest\n", encoding="utf8")
    labels = [{"points": _square(0, 0), "transcription": "합성글자"}]
    path = tmp_path / "det/test.txt"
    path.write_text("images/a.jpg\t" + json.dumps(labels) + "\n", encoding="utf8")
    return path


# 같은 그룹의 사진이 학습과 시험에 동시에 등장하면 결과를 내지 않는다.
def test_detection_rejects_leakage(manifest):
    with (manifest.parents[1] / "groups.tsv").open("a", encoding="utf8") as stream:
        stream.write("images/b.jpg\tg\ttrain\n")
    with pytest.raises(ValueError, match="GROUP_LEAKAGE"):
        list(_samples(manifest, hashlib.sha256()))
    with pytest.raises(ValueError, match="INVALID_TEST_SPLIT"):
        list(_samples(manifest.with_name("val.txt"), hashlib.sha256()))


# 두 검출기의 입력 픽셀을 동일하게 유지하고 정답 원문을 내보내지 않는다.
def test_detection_report_does_not_include_labels(manifest, monkeypatch, tmp_path):
    outputs = iter(([_square(0, 0)], []))
    closed = []

    class Detector:
        # 첫 측정의 픽셀 조작이 다음 모델로 넘어가는지 확인한다.
        def predict(self, image, batch_size):
            assert batch_size == 1 and not image.any()
            image.fill(120)
            return [{"dt_polys": next(outputs)}]

        # 두 모델 모두 정상 해제되는지 확인한다.
        def close(self):
            closed.append(self)

    # 모델별 가짜 가중치로 두 추론 경로를 나눈다.
    def factory(**kwargs):
        assert kwargs["cpu_threads"] == 1 and kwargs["device"] == "cpu"
        return Detector()

    monkeypatch.setitem(sys.modules, "paddleocr", SimpleNamespace(TextDetection=factory))
    for version in ("old", "new"):
        folder = tmp_path / version / "det"
        folder.mkdir(parents=True)
        for suffix in ("json", "yml", "pdiparams"):
            (folder / ("inference." + suffix)).write_text(version)
    args = SimpleNamespace(
        baseline=tmp_path / "old",
        candidate=tmp_path / "new",
        synthetic=True,
        detection_set=manifest,
        output=tmp_path / "score.json",
    )
    report = evaluate(args)
    assert len(set(closed)) == 2
    assert report["images"] == 1 and report["synthetic"]
    assert report["metrics"]["old_det"]["hmean"] == 1
    assert report["metrics"]["new_det"]["hmean"] == 0
    assert "합성글자" not in str(report)

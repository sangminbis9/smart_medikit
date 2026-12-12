"""AI-Hub 633 공개 라벨 예시 구조에 합성 사각형과 가상 코드를 넣어 검증한다."""

import json
from pathlib import Path

import cv2
import numpy as np
import pytest

from training.prepare import SPLITS, prepare


# 포장단위만 다른 합성 번호에 오류 검출용 검증번호를 붙인다.
def _barcode(product, package):
    prefix = f"8806400{product:04d}{package}"
    total = sum(int(c) * (1 if i % 2 == 0 else 3) for i, c in enumerate(prefix))
    return prefix + str(-total % 10)


# 공개 예시와 같이 사각형 좌표를 교차 순으로 주고 메타데이터에는 감시 문자열을 넣는다.
def _record(name, text):
    return {
        "Dataset": {
            "images": {
                "name": name,
                "class": "의약품",
                "width": 160,
                "height": 100,
                "writer_num": "not-for-training",
                "gps": "not-for-training",
            },
            "annotations": [
                {"polygon": {"text": text, "points": [4, 14, 104, 26, 4, 34, 104, 46]}},
                {"polygon": {"text": "한A5mg", "points": [[4, 60], [94, 60], [94, 76], [4, 76]]}},
            ],
        }
    }


# 원본을 포함하지 않는 라벨, 이미지, 임시 문자 사전과 출력 위치를 구성한다.
@pytest.fixture
def inputs(tmp_path):
    labels, images = tmp_path / "json", tmp_path / "pictures"
    labels.mkdir()
    images.mkdir()
    dictionary = tmp_path / "dictionary.txt"
    dictionary.write_text("\n".join("0123456789한Amg"), encoding="utf8")
    return dict(labels=labels, images=images, output=tmp_path / "out", dictionary=dictionary)


# 각 입력에 서로 다른 픽셀을 저장하고 요청한 경우 같은 촬영본을 복제한다.
def _add(inputs, stem, text, shade, *, record=None):
    name = stem + ".png"
    data = record or _record(name, text)
    (inputs["labels"] / (stem + ".json")).write_text(json.dumps(data), encoding="utf8")
    image = np.full((100, 160, 3), shade, dtype=np.uint8)
    image[15:20, 10:15] = 255
    (inputs["images"] / name).write_bytes(cv2.imencode(".png", image)[1].tobytes())


# 실제로 참조할 수 있는 파일과 UTF-8 정답으로 기록됐는지 확인한다.
def _rows(root, kind, split):
    content = (root / kind / f"{split}.txt").read_bytes()
    assert b"\r" not in content
    lines = content.decode("utf8").splitlines()
    rows = []
    for line in lines:
        path, target = line.split("\t")
        assert not Path(path).is_absolute() and (root / path).is_file()
        assert "not-for-training" not in line
        rows.append((path, target))
    return rows


# 같은 제품의 다른 포장과 반복 촬영은 같은 분할로 가며 중복 이미지는 한 번만 기록한다.
def test_product_split_and_crop(inputs):
    for i, package in enumerate([1, 2, 3]):
        _add(inputs, f"포장{i}", _barcode(i + 1, package), 31 + i)
    _add(inputs, "다른크기", _barcode(1, 2), 41)
    _add(inputs, "중복", _barcode(1, 1), 31)
    stats = prepare(**inputs)
    assert stats["ready"]
    assert stats["rejected"] == {"duplicate_image": 1}
    assert sum(x["groups"] for x in stats["splits"].values()) == 3
    product_splits = {}
    for split in SPLITS:
        det = _rows(inputs["output"], "det", split)
        rec = _rows(inputs["output"], "rec", split)
        assert len(rec) == 2 * len(det) > 0
        assert stats["splits"][split]["slanted"] == len(det)
        assert stats["splits"][split]["mixed_script"] == len(det)
        assert stats["splits"][split]["measure"] == len(det)
        for _, data in det:
            first, _ = json.loads(data)
            assert first["points"] == [[4, 14], [104, 26], [104, 46], [4, 34]]
            product = first["transcription"][:11]
            assert product_splits.setdefault(product, split) == split
        for path, _ in rec:
            raw = np.fromfile(inputs["output"] / path, np.uint8)
            assert cv2.imdecode(raw, cv2.IMREAD_COLOR).shape[1] in (90, 101)
    assert len(product_splits) == 3
    report = inputs["output"] / "stats.json"
    assert json.loads(report.read_text()) == stats
    assert prepare(**inputs) == stats


# 잘못된 좌표가 있는 장면은 배경으로 학습하지 않고 다른 분류·빈 이미지도 걸러낸다.
def test_invalid_and_unverified_are_filtered(inputs):
    code = _barcode(1, 1)
    (inputs["labels"] / "broken.json").write_text("{", encoding="utf8")
    for i, reason in enumerate(("other", "polygon", "missing", "invalid", "wrong_code")):
        row = _record(reason + ".png", code)
        if reason == "other":
            row["Dataset"]["images"]["class"] = "화장품"
        if reason == "polygon":
            row["Dataset"]["annotations"][0]["polygon"]["points"][0] = -50
        if reason == "wrong_code":
            row["Dataset"]["annotations"][0]["polygon"]["text"] = code[:-1] + str(
                (int(code[-1]) + 1) % 10
            )
        _add(inputs, reason, code, i, record=row)
    (inputs["images"] / "missing.png").unlink()
    (inputs["images"] / "invalid.png").write_bytes(b"")
    stats = prepare(**inputs)
    assert not stats["ready"]
    assert stats["rejected"] == {
        "invalid_label": 1,
        "other_class": 1,
        "bad_polygon": 1,
        "missing_image": 1,
        "invalid_image": 1,
        "unresolved_group": 1,
    }


# 사전 외 문자와 NRTR 길이 초과는 검출 정답에는 보존하고 단어 인식에서는 제외한다.
def test_reviewed_selection_and_dictionary(inputs, tmp_path):
    _add(inputs, "front", "한" * 24, 15)
    _add(inputs, "back", "한글", 21)
    _add(inputs, "unknown", _barcode(1, 1), 33)
    group_file = tmp_path / "groups.csv"
    group_file.write_text("image,group\nfront.png,A\nback.png,A\n", encoding="utf8")
    model = tmp_path / "inference.yml"
    model.write_text("PostProcess:\n  character_dict: [한, A, '5', m, g]", encoding="utf8")
    inputs["dictionary"] = model
    stats = prepare(**inputs, groups=group_file)
    assert not stats["ready"] and stats["grouping"] == "reviewed"
    assert stats["rejected"] == {"not_reviewed": 1}
    train = stats["splits"]["train"]
    assert train["too_long"] == train["out_of_dictionary"] == train["groups"] == 1
    assert train["det"] == train["rec"] == 2
    assert [t for _, t in _rows(inputs["output"], "rec", "train")] == ["한A5mg"] * 2


# 검토표가 같은 품목의 포장단위나 하나의 촬영본을 분리하더라도 학습으로 넘기지 않는다.
@pytest.mark.parametrize("same_photo", [False, True])
def test_conflicting_reviewed_groups(inputs, tmp_path, same_photo):
    _add(inputs, "first", _barcode(1, 1), 12)
    _add(inputs, "second", _barcode(2 if same_photo else 1, 2), 12 if same_photo else 24)
    group_file = tmp_path / "groups.csv"
    group_file.write_text("image,group\nfirst.png,A\nsecond.png,B\n", encoding="utf8")
    with pytest.raises(ValueError, match="서로 다른"):
        prepare(**inputs, groups=group_file)
    assert not (inputs["output"] / "stats.json").exists()


# 실제 TL1의 배열 구조에 합성 명칭을 넣고 함량·포장 수량별 변형이 분리되지 않는지 본다.
def test_pilot_product_family(inputs):
    names = [
        "구름정 120mg (가상성분) 10정",
        "구름정300밀리그램(가상성분) 60정(10정 x 6)",
        "노을캡슐 30캡슐",
        "아침연고 5g",
    ]
    for i, product in enumerate(names):
        record = _record(f"{i}.png", "한")["Dataset"]
        image = dict(record["images"], product_name=product, product_category="합성")
        polygons = [ann["polygon"] for ann in record["annotations"]]
        actual = {"images": [image], "annotations": [{"polygons": polygons, "bbox": []}]}
        _add(inputs, str(i), "한", 10 + i, record=actual)
    stats = prepare(**inputs)
    assert stats["ready"] and not stats["rejected"]
    assert sum(c["groups"] for c in stats["splits"].values()) == 3
    assert sum(c["det"] for c in stats["splits"].values()) == 4
    assert "구름정" not in (inputs["output"] / "groups.tsv").read_text("utf8")
    for split in SPLITS:
        for _, label in _rows(inputs["output"], "det", split):
            assert [p["transcription"] for p in json.loads(label)] == ["한", "한A5mg"]

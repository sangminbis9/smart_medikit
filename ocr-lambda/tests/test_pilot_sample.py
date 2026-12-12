"""합성 예시로 제품군별 표본 선택·시험 세트 보존·경로 검증을 확인한다."""

import hashlib

import pytest
from PIL import Image

from training import pilot_sample


# 실제 약품 정보 없이 한 품목에 사진이 여러 장인 전처리 결과를 구성한다.
@pytest.fixture
def source(tmp_path):
    root = tmp_path / "prepared"
    for part in ("det", "rec"):
        (root / part).mkdir(parents=True)
    (root / "stats.json").write_text('{"ready":true}', encoding="utf8")
    groups = []
    for split in ("train", "val", "test"):
        det, rec = [], []
        for index in range(3):
            stem = hashlib.sha256(f"{split}{index}".encode()).hexdigest()
            image = f"images/{stem[:2]}/{stem}.jpg"
            groups.append(f"{image}\t{split}{index // 2}\t{split}\n")
            det.append(f'{image}\t[{{"points":[[1,1],[9,3],[9,9],[1,9]]}}]\n')
            (root / image).parent.mkdir(parents=True, exist_ok=True)
            Image.new("RGB", (80, 40)).save(root / image)
            for i, word in enumerate(("가상정", "8mg", "시험A")):
                crop = f"crops/{stem[:2]}/{stem}_{i}.jpg"
                rec.append(f"{crop}\t{word}\n")
                (root / crop).parent.mkdir(parents=True, exist_ok=True)
                Image.new("L", (60, 20)).save(root / crop)
        for part, rows in (("det", det), ("rec", rec)):
            (root / part / f"{split}.txt").write_text("".join(rows), encoding="utf8", newline="\n")
    (root / "groups.tsv").write_text("".join(groups), encoding="utf8")
    return root


# 고정 분할에서는 두 번의 결과가 같고 한 품목에 쏠리지 않으며 시험 파일도 온전히 남는다.
def test_reproducible_and_preserves_test(source, tmp_path):
    one, two = tmp_path / "one", tmp_path / "two"
    limits = dict(det_train=2, rec_train=4, det_val=2, rec_val=2)
    report = pilot_sample.sample(source, one, **limits)
    assert report == pilot_sample.sample(source, two, **limits)
    assert report["ready"]
    for split in ("train", "val"):
        assert report["splits"][split]["groups"] == 2
        for kind in ("det", "rec"):
            assert report["splits"][split][kind] == limits[f"{kind}_{split}"]
    assert report["splits"]["test"] == {"groups": 2, "det": 3, "rec": 9}
    for kind in ("det", "rec"):
        path = f"{kind}/test.txt"
        assert (source / path).read_bytes() == (one / path).read_bytes()
        for line in (one / path).read_text(encoding="utf8").splitlines():
            rel = line.split("\t")[0]
            assert (one / rel).read_bytes() == (source / rel).read_bytes()


# 다른 분할에서 같은 제품군이 발견되면 표본을 발행하지 않는다.
def test_disjoint_products(source, tmp_path):
    path = source / "groups.tsv"
    path.write_text(path.read_text(encoding="utf8").replace("val0", "train0"), encoding="utf8")
    with pytest.raises(ValueError, match="분할"):
        pilot_sample.sample(source, tmp_path / "out")
    assert not (tmp_path / "out").exists()


# 절대 경로와 상위 경로가 포함된 목록은 복사하지 않는다.
@pytest.mark.parametrize("prefix", ["../prepared/", "absolute"])
def test_unsafe_manifest(source, tmp_path, prefix):
    path = source / "rec/test.txt"
    if prefix == "absolute":
        prefix = source.as_posix() + "/"
    path.write_text(prefix + path.read_text(encoding="utf8"), encoding="utf8")
    with pytest.raises(ValueError, match="경로"):
        pilot_sample.sample(source, tmp_path / "out")


# 기존 파일과 원본 폴더를 덮어쓰거나 잘못된 표본 수로 실행하지 않는다.
def test_output_and_limits(source, tmp_path):
    existing = tmp_path / "old"
    existing.write_bytes(b"preserve")
    with pytest.raises(ValueError, match="덮어쓰지"):
        pilot_sample.sample(source, existing)
    assert existing.read_bytes() == b"preserve"
    with pytest.raises(ValueError, match="겹치지"):
        pilot_sample.sample(source, source / "out")
    with pytest.raises(ValueError, match="양수"):
        pilot_sample.sample(source, tmp_path / "out", rec_val=0)

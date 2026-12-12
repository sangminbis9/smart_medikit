"""AI-Hub 633 의약품의 사각형 라벨을 제품별로 묶어 PaddleOCR 입력으로 변환한다."""

import argparse
import csv
import hashlib
import json
import re
import unicodedata
from collections import Counter, defaultdict
from contextlib import ExitStack
from pathlib import Path

import cv2
import numpy as np
import yaml

SPLITS = ("train", "val", "test")
# 공식 한국어 모델의 NRTR 인코더는 25칸 중 시작·종료 기호에 두 칸을 쓴다.
MAX_WORD = 23


# 파일명은 검색에만 사용하며 라벨에 적힌 절대경로나 상위 폴더를 따라가지 않는다.
def _name(value):
    if not isinstance(value, str) or not value.strip() or re.search(r"[/\\:\x00]", value):
        raise ValueError("bad_filename")
    return unicodedata.normalize("NFC", value.strip()).casefold()


# 실자료의 최상위 목록과 공개 예시의 Dataset 객체를 구분하며 촬영자 정보는 버린다.
def _label(path):
    try:
        doc = json.loads(path.read_text(encoding="utf-8-sig"))
        data = doc["Dataset"] if "Dataset" in doc else doc
        image = data["images"]
        if isinstance(image, list):
            if len(image) != 1:
                raise ValueError("ambiguous_images")
            image = image[0]
        label_class = image["class"]
        if label_class not in {"의약품", "일반의약품"}:
            raise ValueError("other_class")
        size = (image["width"], image["height"])
        if not all(type(v) is int and v > 0 for v in size) or size[0] * size[1] > 64_000_000:
            raise ValueError("bad_size")
        annotations = data["annotations"]
        if not isinstance(annotations, list) or not annotations:
            raise ValueError("no_regions")
        if "polygons" in annotations[0]:
            if len(annotations) != 1 or not isinstance(annotations[0]["polygons"], list):
                raise ValueError("ambiguous_annotations")
            polygons = annotations[0]["polygons"]
        else:
            polygons = [ann["polygon"] for ann in annotations]
        if not polygons:
            raise ValueError("no_regions")
        if any(not isinstance(p["text"], str) for p in polygons):
            raise ValueError("bad_text")
        return _name(image["name"]), size, polygons, _product_group(image.get("product_name"))
    except (json.JSONDecodeError, UnicodeError, KeyError, TypeError, RecursionError) as exc:
        raise ValueError("invalid_label") from exc


# 사진별 제품명은 분할에만 쓴다. 괄호 속 성분·함량·포장단위가 다른 같은 상표군도 묶는다.
def _product_group(value):
    if not isinstance(value, str):
        return None
    normalized = unicodedata.normalize("NFKC", value).casefold()
    normalized = re.sub(r"\s+", "", normalized)
    prefix = re.split(
        r"[\[(]|\d+(?:[.,]\d+)?(?:[mu]?g|ml|밀리그램|밀리리터|그램|정|캡슐|포|매|개|병|팩|통|입|%)",
        normalized,
    )[0]
    family = re.sub("[^가-힣a-z]", "", prefix)
    if len(family) < 2:
        family = re.sub("[^가-힣a-z]", "", normalized)
    if len(family) < 2 or family in {"none", "null", "unknown", "na", "미상", "미확인", "의약품"}:
        return None
    return "name:" + family


# 심평원 의약품 표준코드의 업체 범위와 검증번호를 확인한 뒤 포장단위·검증번호를 뺀다.
# https://www.hira.or.kr/ebooksc/2025/01/BZ202501031000353.pdf#page=627
def _product_codes(polygons):
    codes = set()
    for region in polygons:
        code = re.sub(r"[\s-]", "", region["text"])
        if not re.fullmatch(r"880(?:0[5-9]|62|6[4-9])[0-9]{8}", code):
            continue
        checksum = sum(int(digit) * (1 if i % 2 == 0 else 3) for i, digit in enumerate(code))
        if checksum % 10 == 0 and code[7:11] != "0000":
            codes.add(code[:11])
    return codes


# 검토표에 같은 사진을 여러 번 넣거나 그룹을 비워 두면 분할하지 않는다.
def _reviewed(path):
    if path is None:
        return None
    mapping = {}
    with path.open(encoding="utf-8-sig", newline="") as stream:
        rows = csv.DictReader(stream)
        if rows.fieldnames != ["image", "group"]:
            raise ValueError("그룹 CSV의 열은 image,group 순서여야 합니다.")
        for row in rows:
            key = _name(row["image"])
            group = unicodedata.normalize("NFC", (row["group"] or "").strip()).casefold()
            if not group or key in mapping or None in row:
                raise ValueError("그룹 CSV에 빈 값, 중복 사진 또는 잘못된 열이 있습니다.")
            mapping[key] = group
    return mapping


# 사전에서 빠지는 문자를 임의로 잘라 학습하지 않도록 실제 모델의 문자 집합을 쓴다.
def _alphabet(path):
    raw = path.read_text(encoding="utf-8-sig")
    if path.suffix.lower() in {".yml", ".yaml"}:
        symbols = yaml.safe_load(raw)["PostProcess"]["character_dict"]
    else:
        symbols = raw.splitlines()
    if (
        not isinstance(symbols, list)
        or not symbols
        or not all(isinstance(symbol, str) and len(symbol) == 1 for symbol in symbols)
    ):
        raise ValueError("한국어 인식 모델 문자 사전을 확인하세요.")
    return set(symbols) | {" "}


# 검토표와 실자료 제품명을 우선하고, 이름이 없으면 단일 표준코드 근거가 필요하다.
def _index(labels, images, reviewed, rejected):
    paths = defaultdict(list)
    for path in images.rglob("*"):
        if (
            path.suffix.lower() in {".jpg", ".jpeg", ".png"}
            and path.is_file()
            and not path.is_symlink()
        ):
            paths[_name(path.name)].append(path)
    grouped = defaultdict(list)
    checked = {}
    seen = set()
    for path in sorted(labels.rglob("*")):
        if path.suffix.lower() != ".json" or not path.is_file() or path.is_symlink():
            continue
        try:
            name, _, polygons, product = _label(path)
            if not paths[name]:
                raise ValueError("missing_image")
            if len(paths[name]) != 1:
                raise ValueError("ambiguous_filename")
            if reviewed is not None and name not in reviewed:
                raise ValueError("not_reviewed")
            codes = _product_codes(polygons)
            if len(codes) > 1 or (reviewed is None and not product and not codes):
                raise ValueError("unresolved_group")
        except ValueError as exc:
            # 예외에 원본 라벨 값이 들어 있어도 보고서에는 지정한 분류만 기록한다.
            code = str(exc)
            rejected[code if re.fullmatch("[a-z_]{1,32}", code) else "invalid_label"] += 1
            continue
        if name in seen:
            raise ValueError("한 이미지에 여러 JSON 라벨이 대응합니다.")
        seen.add(name)
        group = reviewed[name] if reviewed is not None else product or next(iter(codes))
        if product:
            codes.add(product)
        if any(checked.setdefault(code, group) != group for code in codes):
            raise ValueError("같은 품목의 포장단위가 검토표에서 서로 다른 그룹에 있습니다.")
        digest = hashlib.sha256(group.encode()).hexdigest()
        grouped[digest].append((path, paths[name][0]))
    return grouped


# 제품 그룹의 해시 순으로 약 8:1:1로 배분한다. 3개 미만이면 시험 성적을 낼 수 없다.
def _split(groups):
    holdout = max(1, len(groups) // 10) if len(groups) >= 3 else 0
    for i, group in enumerate(sorted(groups)):
        yield group, "test" if i < holdout else "val" if i < 2 * holdout else "train"


# 공식 예시처럼 점 순서가 교차해도 네 꼭짓점을 좌상단부터 시계 방향으로 정렬한다.
def _quad(region, size):
    points = np.asarray(region.get("points"))
    if points.shape not in {(8,), (4, 2)} or points.dtype.kind not in "iuf":
        raise ValueError("bad_polygon")
    points = points.reshape(4, 2)
    if not np.isfinite(points).all() or (points < 0).any() or (points > size).any():
        raise ValueError("bad_polygon")
    pixels = np.minimum(points.round(), np.subtract(size, 1)).astype(np.int32)
    hull = cv2.convexHull(pixels, clockwise=False).reshape(-1, 2)
    if len(hull) != 4 or cv2.contourArea(hull) < 4:
        raise ValueError("bad_polygon")
    return np.roll(hull, -hull.sum(axis=1).argmin(), axis=0)


# 기울어진 사각형을 펴고 세로로 찍힌 긴 단어는 PaddleOCR의 기본 방향으로 돌린다.
def _crop(image, points):
    edges = np.linalg.norm(np.roll(points, -1, axis=0) - points, axis=1)
    width, height = np.maximum(edges[:2], edges[2:]).round().astype(int)
    if min(width, height) < 2 or width * height > 16_000_000:
        return None
    dest = np.float32([[0, 0], [width - 1, 0], [width - 1, height - 1], [0, height - 1]])
    matrix = cv2.getPerspectiveTransform(np.float32(points), dest)
    crop = cv2.warpPerspective(image, matrix, (int(width), int(height)), flags=cv2.INTER_CUBIC)
    return np.rot90(crop) if height >= width * 1.5 else crop


# 촬영 메타데이터가 남지 않도록 픽셀만 다시 인코딩하고 완성된 파일만 교체한다.
def _save(path, image):
    path.parent.mkdir(parents=True, exist_ok=True)
    ok, encoded = cv2.imencode(".jpg", image, [cv2.IMWRITE_JPEG_QUALITY, 95])
    if not ok:
        raise OSError("학습 이미지 인코딩 실패")
    partial = path.with_suffix(".part")
    partial.write_bytes(encoded)
    partial.replace(path)


# 필드가 없는 상자·튜브·반사·제품명 등은 분류하지 않고 확인 가능한 글자 특성만 센다.
def _features(counts, text, points, image_height):
    dx, dy = points[1] - points[0]
    if abs(dy) > 0.1 * abs(dx):
        counts["slanted"] += 1
    if re.search("[가-힣]", text) and re.search("[a-zA-Z]", text):
        counts["mixed_script"] += 1
    if re.search(r"\d\s*(?:mg|ml|%|밀리그램|밀리리터)", text, re.I):
        counts["measure"] += 1
        if np.linalg.norm(points[0] - points[3]) < 0.02 * image_height:
            counts["small_measure"] += 1
    if re.search(r"캡슐|연고|크림|정$|겔$", text):
        counts["form_text"] += 1


# 검출은 화면 단위로 기록하고 인식 학습용으로 쓸 수 있는 영역만 별도 저장한다.
def _emit(output, streams, split, group, image, regions, digest, alphabet, counts):
    image_path = f"images/{digest[:2]}/{digest}.jpg"
    _save(output / image_path, image)
    labels = []
    for i, (points, text) in enumerate(regions):
        labels.append({"transcription": text, "points": points.tolist()})
        counts["regions"] += 1
        _features(counts, text, points, image.shape[0])
        if text == "###" or text == "*":
            counts["ignore_text"] += 1
        elif len(text) > MAX_WORD:
            counts["too_long"] += 1
        elif not alphabet.issuperset(text):
            counts["out_of_dictionary"] += 1
        else:
            crop = _crop(image, points)
            if crop is None:
                counts["bad_crop"] += 1
                continue
            path = f"crops/{digest[:2]}/{digest}_{i}.jpg"
            _save(output / path, crop)
            streams["rec", split].write(f"{path}\t{text}\n")
            counts["rec"] += 1
    streams["det", split].write(f"{image_path}\t{json.dumps(labels, ensure_ascii=False)}\n")
    streams["groups"].write(f"{image_path}\t{group}\t{split}\n")
    counts["det"] += 1


# 무효 영역을 배경으로 학습하지 않도록 전체 화면의 라벨을 저장 전에 확인한다.
def _decode(label, path):
    _, size, polygons, _ = _label(label)
    try:
        regions = [
            (_quad(p, size), unicodedata.normalize("NFC", p["text"].strip()) or "###")
            for p in polygons
        ]
    except (ValueError, TypeError, OverflowError, cv2.error) as exc:
        raise ValueError("bad_polygon") from exc
    if any(re.search(r"[\x00-\x1f]", text) for _, text in regions):
        raise ValueError("bad_text")
    raw = np.fromfile(path, np.uint8)
    try:
        image = cv2.imdecode(raw, cv2.IMREAD_COLOR | cv2.IMREAD_IGNORE_ORIENTATION)
    except cv2.error:
        image = None
    if image is None or image.shape[1::-1] != size:
        raise ValueError("invalid_image")
    return image, regions


# 중복 사진은 해시로 제거하고 완료 표시는 모든 목록이 기록된 후에 남긴다.
def prepare(labels, images, output, dictionary, groups=None):
    if not labels.is_dir() or not images.is_dir():
        raise ValueError("압축을 해제한 라벨·원천 이미지 폴더가 필요합니다.")
    if any(output.resolve().is_relative_to(p.resolve()) for p in (labels, images)):
        raise ValueError("변환 결과를 입력 폴더 밖에 저장하세요.")
    alphabet = _alphabet(dictionary)
    rejected = Counter()
    grouped = _index(labels, images, _reviewed(groups), rejected)
    counts = {split: Counter(det=0, rec=0, groups=0) for split in SPLITS}
    output.mkdir(parents=True, exist_ok=True)
    report = output / "stats.json"
    report.unlink(missing_ok=True)
    seen = {}
    with ExitStack() as stack:
        paths = {
            (kind, split): output / kind / f"{split}.txt"
            for kind in ("det", "rec")
            for split in SPLITS
        }
        paths["groups"] = output / "groups.tsv"
        streams = {}
        for key, path in paths.items():
            path.parent.mkdir(parents=True, exist_ok=True)
            # PaddleOCR가 바이트 단위로 읽어 LF만 제거하므로 Windows에서도 LF를 쓴다.
            streams[key] = stack.enter_context(
                path.with_suffix(".part").open("w", encoding="utf8", newline="\n")
            )
        for group, split in _split(grouped):
            before = counts[split]["det"]
            for label, path in grouped[group]:
                try:
                    image, regions = _decode(label, path)
                except ValueError as exc:
                    rejected[str(exc)] += 1
                    continue
                digest = hashlib.sha256(image).hexdigest()
                if digest in seen:
                    if seen[digest] != group:
                        raise ValueError("동일 이미지가 서로 다른 제품 그룹에 포함됐습니다.")
                    rejected["duplicate_image"] += 1
                    continue
                seen[digest] = group
                _emit(
                    output, streams, split, group, image, regions, digest, alphabet, counts[split]
                )
            if counts[split]["det"] > before:
                counts[split]["groups"] += 1
    for path in paths.values():
        path.with_suffix(".part").replace(path)
    stats = {
        "grouping": "reviewed" if groups else "product_family_or_barcode_prefix",
        "dictionary_sha256": hashlib.sha256(dictionary.read_bytes()).hexdigest(),
        "splits": counts,
        "rejected": rejected,
        "ready": all(c["det"] and c["rec"] for c in counts.values()),
    }
    report.write_text(json.dumps(stats, indent=2), encoding="utf8")
    return stats


# 비공개 로컬 폴더의 파일만 변환하고 원문이나 경로 없이 집계만 출력한다.
def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--labels", type=Path, required=True)
    parser.add_argument("--images", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument(
        "--dictionary", type=Path, required=True, help="한국어 사전 또는 inference.yml"
    )
    parser.add_argument("--groups", type=Path, help="검토된 이미지와 제품 그룹 CSV (image,group)")
    result = prepare(**vars(parser.parse_args()))
    print(json.dumps(result))
    return 0 if result["ready"] else 1


if __name__ == "__main__":
    raise SystemExit(main())

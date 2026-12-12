"""전처리된 det/test.txt에 한해 학습 검증과 별도로 내보낸 검출기를 평가한다."""

import argparse
import hashlib
import json
import os
import socket
from collections import Counter, deque
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import cv2
import numpy as np

if __package__:
    from .benchmark import _models, _save
else:
    from benchmark import _models, _save


# 사진별 그룹이 여러 분할에 들어가거나 시험 목록이 바뀌면 점수를 내지 않는다.
def _samples(manifest, digest):
    root = manifest.resolve().parents[1]
    if manifest.resolve() != root / "det" / "test.txt":
        raise ValueError("INVALID_TEST_SPLIT")
    assignments, expected, seen = {}, set(), set()
    with (root / "groups.tsv").open(encoding="utf-8") as stream:
        for row in stream:
            image, group, split = row.rstrip("\n").split("\t")
            if split not in {"train", "val", "test"} or not group:
                raise ValueError("INVALID_GROUP")
            if image in seen or assignments.setdefault(group, split) != split:
                raise ValueError("GROUP_LEAKAGE")
            seen.add(image)
            if split == "test":
                expected.add(image)
    with manifest.open(encoding="utf-8") as stream:
        for row in stream:
            relative, labels = row.rstrip("\n").split("\t")
            path = (root / relative).resolve()
            if relative not in expected or not path.is_relative_to(root / "images"):
                raise ValueError("INVALID_TEST_IMAGE")
            expected.remove(relative)
            raw = path.read_bytes()
            pixels = cv2.imdecode(np.frombuffer(raw, dtype=np.uint8), cv2.IMREAD_COLOR)
            if pixels is None:
                raise ValueError("UNREADABLE_IMAGE")
            digest.update(hashlib.sha256(row.encode()).digest())
            digest.update(hashlib.sha256(raw).digest())
            yield pixels, json.loads(labels)
    if expected:
        raise ValueError("INCOMPLETE_TEST_SET")


# 외접 직사각형은 겹치지 않는 후보를 거를 때만 쓰고 면적은 실제 사각형에서 계산한다.
def _shape(points):
    polygon = np.asarray(points, dtype=np.float32)
    if polygon.shape != (4, 2) or not np.isfinite(polygon).all():
        raise ValueError("INVALID_QUAD")
    hull = cv2.convexHull(polygon)
    area = cv2.contourArea(hull)
    if len(hull) != 4 or area <= 0:
        raise ValueError("DEGENERATE_QUAD")
    return hull, area, [*polygon.min(axis=0), *polygon.max(axis=0)]


# 겹침 기준을 만족하는 연결 중 최대 개수를 찾아 예측 순서와 중복에 따른 과대평가를 차단한다.
def _matches(edges):
    owner, assigned = {}, {}
    for start in range(len(edges)):
        queue, parent = deque([start]), {}
        while queue:
            current = queue.popleft()
            for label in edges[current]:
                if label in parent:
                    continue
                parent[label] = current
                if label in owner:
                    queue.append(owner[label])
                    continue
                # 기존 연결을 다른 정답으로 옮겨 한 개 더 맞출 수 있을 때만 바꾼다.
                while label is not None:
                    prediction = parent[label]
                    owner[label] = prediction
                    previous = assigned.get(prediction)
                    assigned[prediction] = label
                    label = previous
                queue.clear()
                break
    return len(owner)


# 유효 정답에 먼저 연결하고 제외 영역에 절반 이상 포함된 별도 검출만 집계에서 뺀다.
def count_regions(labels, predictions):
    targets = [_shape(label["points"]) for label in labels]
    if not targets:
        raise ValueError("MISSING_ANNOTATIONS")
    ignored = [label["transcription"] in ("###", "*") for label in labels]
    bounds = np.array([box for _, _, box in targets])
    edges, excluded = [], 0
    for points in predictions:
        polygon, area, (x, y, a, b) = _shape(points)
        overlap = (bounds[:, 0] < a) & (bounds[:, 1] < b) & (bounds[:, 2] > x) & (bounds[:, 3] > y)
        choices, skip = [], False
        for j in np.flatnonzero(overlap):
            target, target_area, _ = targets[j]
            common, _ = cv2.intersectConvexConvex(polygon, target)
            if ignored[j]:
                skip |= 2 * common >= area
            elif 2 * common >= area + target_area - common:
                choices.append(j)
        if skip and not choices:
            excluded += 1
        else:
            edges.append(choices)
    tp = _matches(edges)
    return Counter(tp=tp, fp=len(edges) - tp, fn=ignored.count(False) - tp, ignored=excluded)


# 전체 시험 사진의 영역 수를 합산해 정밀도와 재현율 및 조화평균을 구한다.
def summarize(counts):
    tp, fp, fn = counts["tp"], counts["fp"], counts["fn"]
    if tp + fn == 0:
        raise ValueError("NO_VALID_TEST_LABELS")
    return {
        **counts,
        "precision": tp / (tp + fp) if tp + fp else 0.0,
        "recall": tp / (tp + fn),
        "hmean": 2 * tp / (2 * tp + fp + fn),
    }


# 독립 추론 모델만 쓰며 같은 사진을 같은 순서로 각 검출기에 전달한다.
def evaluate(args):
    from paddleocr import TextDetection

    models, hashes, totals = {}, {}, {}
    target = args.output.resolve()
    if target in {
        args.detection_set.resolve(),
        args.detection_set.resolve().parents[1] / "groups.tsv",
    }:
        raise ValueError("OUTPUT_OVERWRITES_INPUT")
    digest = hashlib.sha256()
    size = 0
    with ExitStack() as stack:
        for pair in ["old_det", "new_det"] if args.candidate else ["old_det"]:
            folder = Path(stack.enter_context(TemporaryDirectory()))
            hashes[pair] = _models(folder, args.baseline, args.candidate, pair)["det"]
            models[pair] = TextDetection(
                model_name="PP-OCRv5_mobile_det",
                model_dir=str(folder / "det"),
                device="cpu",
                cpu_threads=1,
                enable_mkldnn=False,
            )
            stack.callback(models[pair].close)
            totals[pair] = Counter()
        for image, labels in _samples(args.detection_set, digest):
            size += 1
            for pair, model in models.items():
                (result,) = model.predict(image.copy(), batch_size=1)
                totals[pair].update(count_regions(labels, result["dt_polys"]))
    return {
        "runtime": "exported_detector_cpu",
        "synthetic": args.synthetic,
        "external_calls": False,
        "test_sha256": digest.hexdigest(),
        "models_sha256": hashes,
        "images": size,
        "iou_min": 0.5,
        "ignore_prediction_coverage_min": 0.5,
        "metrics": {name: summarize(counts) for name, counts in totals.items()},
    }


# 모델 다운로드와 원문 로그를 차단하고 완전한 집계가 만들어진 경우에만 저장한다.
def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--detection-set", type=Path, required=True)
    parser.add_argument("--baseline", type=Path, required=True)
    parser.add_argument("--candidate", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--synthetic", action="store_true")
    args = parser.parse_args()
    os.environ.update(PADDLE_PDX_DISABLE_MODEL_SOURCE_CHECK="True", OMP_NUM_THREADS="1")
    cv2.setNumThreads(1)
    try:
        with (
            open(os.devnull, "w") as sink,
            redirect_stderr(sink),
            redirect_stdout(sink),
            # PaddleX 3.3.0은 로컬 모델 사용 시에도 내려받기 호스트를 확인한다.
            patch("requests.head", side_effect=OSError("OFFLINE_MODEL_HOST")),
            patch.object(socket.socket, "connect", side_effect=RuntimeError("OFFLINE")),
        ):
            report = evaluate(args)
        args.output.parent.mkdir(parents=True, exist_ok=True)
        _save(args.output, report)
    except Exception as error:
        parser.exit(1, f"검출 평가 실패({type(error).__name__}). 모델·시험 분할을 확인하세요.\n")


if __name__ == "__main__":
    main()

"""Pi 실물 정답표로 검출기·인식기 조합을 외부 호출과 저장 없이 비교한다."""

import argparse
import hashlib
import json
import logging
import math
import os
import shutil
import socket
import statistics
import sys
import time
import unicodedata
from concurrent.futures import ProcessPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
from itertools import islice
from multiprocessing import get_context
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory
from unittest.mock import patch

BASE = "old_det_old_rec"
PAIRS = [BASE, "new_det_old_rec", "old_det_new_rec", "new_det_new_rec"]


# 정답이 없는 항목은 미측정으로 남긴다.
def _rate(n, d):
    return n / d if d else None


# 문자 또는 어절 단위의 삽입·삭제·대치 횟수를 계산한다.
def _distance(reference, prediction):
    costs = list(range(len(prediction) + 1))
    for i, left in enumerate(reference, 1):
        row = [i]
        for j, right in enumerate(prediction, 1):
            row.append(min(costs[j] + 1, row[-1] + 1, costs[j - 1] + (left != right)))
        costs = row
    return costs[-1]


# 검출과 정답 영역을 각각 한 번만 연결하고 정답표의 읽기 순서를 보존한다.
def _title_indices(boxes, predicted):
    matches = []
    for i, (x, y, a, b) in enumerate(boxes):
        if not (0 <= x < a and 0 <= y < b):
            raise ValueError("INVALID_TITLE_BOX")
        for j, (u, v, c, d) in enumerate(predicted):
            area = max(0, min(a, c) - max(x, u)) * max(0, min(b, d) - max(y, v))
            union = (a - x) * (b - y) + (c - u) * (d - v) - area
            if area and 2 * area >= union:
                matches.append((area / union, i, j))
    used, assigned = {}, set()
    for _, i, j in sorted(matches, reverse=True):
        if i not in used and j not in assigned:
            used[i] = j
            assigned.add(j)
    return [used[i] for i in sorted(used)]


# 이후 후보 검색과 분리하여 첫 판독에서만 제품명과 인쇄 속성의 정확도를 측정한다.
def _observed(lines, label, data=None):
    from backend.package_evidence import normalize_strength, package_hypotheses
    from backend.recognition import name_fields, normalize_name

    hypotheses = package_hypotheses(lines)
    first = hypotheses[0] if hypotheses else {}
    raw = first.get("name", "")
    boxes = label.get("title_boxes", [])
    indices = _title_indices(boxes, [p["box"] for p in lines])
    metrics = {
        "boxes": len(boxes),
        "detected": len(indices),
    }
    # 판독 후에만 정답 좌표를 대조한다. 가림용 입력은 메모리에서 만들고 전송하지 않는다.
    if boxes and data is not None:
        from backend.gemini_vision import _prepare

        try:
            _, masked = _prepare(data, lines, "masked")
        except ValueError as error:
            if str(error) not in ("NO_PRINT_REGIONS", "NO_PACKAGE_MARKER"):
                raise
            masked = {}
        metrics["masked_boxes"] = len(boxes)
        metrics["masked_hits"] = sum(i in masked for i in indices)
    if label.get("title"):
        expected = name_fields(label["title"])["name"]
        # 정답 위치의 인식 오류와 후보 순위에서 생긴 오류를 별도로 집계한다.
        if boxes:
            localized = name_fields("".join(lines[i]["text"] for i in indices))["name"]
            metrics.update(
                region_exact=len(indices) == len(boxes) and localized == expected,
                region_chars=len(expected),
                region_edits=_distance(expected, localized),
                title_in_candidates=any(h["name"] == expected for h in hypotheses),
            )
        # 상표에서 제형·함량은 제외하되 줄바꿈과 띄어쓰기는 어절 경계로 유지한다.
        words = [normalize_name(word) for word in label["title"].split()]
        parts = [normalize_name(w) for part in first.get("parts", []) for w in part["text"].split()]
        expected_words = words if "".join(words) == expected else [expected]
        actual_words = parts if "".join(parts) == raw else raw.split()
        metrics.update(
            exact=raw == expected,
            chars=len(expected),
            edits=_distance(expected, raw),
            words=len(expected_words),
            word_edits=_distance(expected_words, actual_words),
        )
    if label.get("dosage_form"):
        metrics["form"] = first.get("form") == label["dosage_form"]
    if label.get("strengths"):
        expected = {normalize_strength(value) for value in label["strengths"]}
        if "" in expected:
            raise ValueError("INVALID_STRENGTH")
        metrics["strength"] = first.get("strengths") == expected
    return metrics


# 운영 ZIP과 저장소에서 공통으로 쓰는 매처를 관찰해 재판독 결과를 정답과 분리한다.
def _predict(reader, data, catalog):
    from backend.diagnostics import Diagnostics
    from backend.hybrid_matching import HybridMatcher
    from backend.image_ocr import ImageError
    from backend.recognition import RecognitionError

    first, matchers = [], []
    predict, initialize = reader._predict, HybridMatcher.__init__

    # 첫 프레임의 원래 검출 영역만 보존하고 확대·재검출 결과를 섞지 않는다.
    def capture(*args, **kwargs):
        fresh = predict(*args, **kwargs)
        if not first:
            first.append([dict(line) for line in fresh])
        return fresh

    # 운영판이 반환하지 않는 후보 순위는 요청별 매처에서 읽는다.
    def track(instance, *args, **kwargs):
        initialize(instance, *args, **kwargs)
        matchers.append(instance)

    code, failed = None, False
    with patch.object(reader, "_predict", capture), patch.object(HybridMatcher, "__init__", track):
        started = time.perf_counter()
        try:
            result = reader.match_package(data, catalog, 0.9, Diagnostics("offline", enabled=False))
            code = result["product_code"]
        except (RecognitionError, ImageError) as error:
            failed = isinstance(error, ImageError) or bool(getattr(error, "retryable", False))
        elapsed = (time.perf_counter() - started) * 1000
    # 순위가 없으면 확정한 코드를 맨 앞에 두고 검색 결과의 원래 순서로 보충한다.
    candidates = []
    if matchers:
        matcher = matchers[-1]
        if not matcher.metrics.get("top_codes"):
            matcher.record_candidates(code)
        candidates = matcher.metrics["top_codes"]
    elif not failed:
        raise ValueError("INCOMPATIBLE_MATCHER")
    return first[0] if first else [], code, candidates, failed, elapsed


# 정답 코드가 비어 있는 확인 대기 대상에서의 자동 확정도 오확정으로 센다.
def _case(reader, case, label, catalog):
    path, digest, expected, _ = case
    data = path.read_bytes()
    if hashlib.sha256(data).hexdigest() != digest:
        raise ValueError("IMAGE_CHANGED")
    lines, code, candidates, failed, elapsed = _predict(reader, data, catalog)
    return {
        **_observed(lines, label, data),
        "positive": bool(expected),
        "top1": bool(expected and expected in candidates[:1]),
        "top5": bool(expected and expected in candidates[:5]),
        "correct": bool(expected and code == expected),
        "wrong": bool(code and code != expected),
        "review": not code and not failed,
        "failed": failed,
        "ms": elapsed,
    }


# 모델 조합마다 새 프로세스를 사용해 CPU 프로세스 최대 상주 메모리를 비교한다.
def _peak_mib():
    if sys.platform == "win32":
        import psutil

        return psutil.Process().memory_info().peak_wset / 1024**2
    import resource

    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return peak / (1024**2 if sys.platform == "darwin" else 1024)


# 로더가 요구하는 det·rec 디렉터리를 구성하고 입력 모델의 해시를 반환한다.
def _models(root, baseline, candidate, pair):
    hashes = {}
    tokens = iter(pair.split("_"))
    for version, kind in zip(tokens, tokens, strict=True):
        source = (baseline if version == "old" else candidate) / kind
        destination = root / kind
        destination.mkdir()
        digest = hashlib.sha256()
        for name in ("inference.json", "inference.pdiparams", "inference.yml"):
            file = destination / name
            shutil.copyfile(source / name, file)
            digest.update(hashlib.sha256(file.read_bytes()).digest())
        hashes[kind] = digest.hexdigest()
    return hashes


# 인식용 문자 조각만 읽어 학습·운영 환경과 같은 BGR 배열을 넘긴다.
def _crops(manifest):
    import cv2
    import numpy as np

    root = manifest.resolve().parents[1]
    with manifest.open(encoding="utf-8-sig") as stream:
        for row in stream:
            relative, label = row.rstrip("\n").split("\t")
            image = (root / relative).resolve()
            if not image.is_relative_to(root / "crops") or not label.strip():
                raise ValueError("INVALID_RECOGNITION_INPUT")
            data = image.read_bytes()
            pixels = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)
            if pixels is None:
                raise ValueError("INVALID_CROP")
            yield pixels, unicodedata.normalize("NFC", label), hashlib.sha256(data).digest()


# 정답 영역에서 인식기만 비교하므로 검출 누락과 제품명 구분을 점수에 섞지 않는다.
def _recognition(args, pair, root):
    from paddleocr import TextRecognition

    hashes = _models(root, args.baseline, args.candidate, pair)
    model = TextRecognition(
        model_name="korean_PP-OCRv5_mobile_rec",
        model_dir=str(root / "rec"),
        device="cpu",
        # 대량 조각을 비교할 때 검출 평가와 같은 단일 CPU 스레드로 제한한다.
        cpu_threads=1,
        enable_mkldnn=False,
    )
    count = exact = chars = words = edits = word_edits = 0
    digest = hashlib.sha256()
    crops = _crops(args.recognition_set)
    while batch := list(islice(crops, 16)):
        predictions = model.predict([image for image, _, _ in batch], batch_size=len(batch))
        for (_, reference, image_hash), result in zip(batch, predictions, strict=True):
            digest.update(image_hash)
            text = unicodedata.normalize("NFC", result["rec_text"])
            count += 1
            exact += int(text == reference)
            chars += len(reference)
            words += len(reference.split())
            edits += _distance(reference, text)
            word_edits += _distance(reference.split(), text.split())
    if not count:
        raise ValueError("EMPTY_RECOGNITION_SET")
    return {
        "models_sha256": hashes,
        "crops_sha256": digest.hexdigest(),
        "crops": count,
        "text_accuracy": exact / count,
        "cer": edits / chars,
        "wer": word_edits / words,
        "peak_rss_mib": _peak_mib(),
    }


# 사전에 검증한 운영 ZIP과 체크섬이 일치할 때만 모듈 경로에 추가한다.
def _run(args, pair, root):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    if args.runtime_zip:
        if hashlib.sha256(args.runtime_zip.read_bytes()).hexdigest() != args.runtime_sha256:
            raise ValueError("RUNTIME_DIGEST_MISMATCH")
        sys.path.insert(0, str(args.runtime_zip.resolve()))
        from backend.verified_package import VerifiedPackageReader as Reader
    else:
        from backend.pi_package import PackageReader as Reader
    from evaluate_packages import CatalogReplay, load_cases

    cases, labels = [], []
    for manifest in args.manifest:
        cases.extend(load_cases(manifest))
        labels.extend(json.loads(manifest.read_text(encoding="utf-8-sig")))
    if len({row[1] for row in cases}) != len(cases):
        raise ValueError("DUPLICATE_IMAGE")
    catalog = CatalogReplay(json.loads(args.catalog.read_text(encoding="utf-8-sig")))
    if any(code and code not in catalog.items for _, _, code, _ in cases):
        raise ValueError("INCOMPLETE_CATALOG")
    hashes = _models(root, args.baseline, args.candidate, pair)
    started = time.perf_counter()
    reader = Reader()
    reader._engine()
    load_ms = (time.perf_counter() - started) * 1000
    rows = [_case(reader, case, label, catalog) for case, label in zip(cases, labels, strict=True)]
    return rows, {
        "models_sha256": hashes,
        "catalog_rows": len(catalog.items),
        "load_ms": load_ms,
        "peak_rss_mib": _peak_mib(),
    }


# 비교 도중 정답 순서나 식약처 후보가 바뀌면 조합 간 회귀 지표를 계산하지 않는다.
def _inputs(args):
    if args.recognition_set:
        return {"labels_sha256": hashlib.sha256(args.recognition_set.read_bytes()).hexdigest()}
    hashes = [hashlib.sha256(path.read_bytes()).hexdigest() for path in args.manifest]
    return {
        "labels_sha256": hashlib.sha256("".join(hashes).encode()).hexdigest(),
        "catalog_sha256": hashlib.sha256(args.catalog.read_bytes()).hexdigest(),
    }


# 자동 가림용 상표 보완만 적용하고 외부 요청은 환경변수와 소켓 양쪽에서 차단한다.
def _worker(args, pair):
    logging.disable(logging.CRITICAL)
    with TemporaryDirectory() as folder, open(os.devnull, "w") as sink:
        os.environ.update(
            OCR_MODEL_DIR=folder,
            OCR_DIAGNOSTICS="0",
            OCR_GEMINI_POLICY="always",
            OCR_GEMINI_PACKAGE_MODE="masked",
            OCR_GEMINI_FREE_TIER_CONFIRMED="false",
            PADDLE_PDX_DISABLE_MODEL_SOURCE_CHECK="True",
        )
        for key in ("GEMINI_API_KEY", "MFDS_API_KEY", "OCR_MFDS_INDEX_PATH"):
            os.environ.pop(key, None)
        with (
            redirect_stderr(sink),
            redirect_stdout(sink),
            # PaddleX 3.3은 로컬 모델을 써도 임포트 시 다운로드 서버를 조회한다.
            patch("requests.head", side_effect=OSError("OFFLINE_MODEL_HOST")),
            patch.object(
                socket.socket, "connect", side_effect=RuntimeError("NETWORK_DISABLED")
            ) as outbound,
        ):
            evaluate = _recognition if args.recognition_set else _run
            result = evaluate(args, pair, Path(folder))
            if outbound.called:
                raise RuntimeError("UNEXPECTED_NETWORK_CALL")
            return result


# 기준 모델과 같은 순서로 판독한 사례를 일대일 비교하고 통계만 내보낸다.
def summarize(rows, baseline):
    # 레이블별로 관측 가능한 사례 수와 정답 수를 각각 누적한다.
    def total(key):
        return sum(row.get(key, 0) for row in rows)

    n = len(rows)
    times = sorted(row["ms"] for row in rows)
    positive = total("positive")
    result = {
        "images": n,
        "positive_labels": positive,
        "title_regions": total("boxes"),
        "title_region_recall_iou50": _rate(total("detected"), total("boxes")),
        "masked_title_recall": _rate(total("masked_hits"), total("masked_boxes")),
        "region_cer": _rate(total("region_edits"), total("region_chars")),
        "region_exact_rate": _rate(
            total("region_exact"), sum("region_exact" in row for row in rows)
        ),
        "title_in_candidates_rate": _rate(
            total("title_in_candidates"), sum("title_in_candidates" in row for row in rows)
        ),
        "title_cer": _rate(total("edits"), total("chars")),
        "title_wer": _rate(total("word_edits"), total("words")),
        "top1": _rate(total("top1"), positive),
        "top5": _rate(total("top5"), positive),
        "correct_auto_count": total("correct"),
        "correct_auto_rate": _rate(total("correct"), positive),
        "auto_precision": _rate(total("correct"), total("correct") + total("wrong")),
        "wrong_auto_count": total("wrong"),
        "wrong_auto_rate": total("wrong") / n,
        "review_rate": total("review") / n,
        "failed_rate": total("failed") / n,
        "mean_ms": statistics.mean(times),
        "p95_ms": times[math.ceil(n * 0.95) - 1],
        "lost_correct": 0,
        "new_wrong": 0,
        "lost_title": 0,
    }
    for key, name in (("exact", "title"), ("form", "dosage_form"), ("strength", "strength")):
        count = sum(key in row for row in rows)
        result[name + "_labels"] = count
        result[name + "_accuracy"] = _rate(total(key), count)
    for old, new in zip(baseline, rows, strict=True):
        result["lost_correct"] += int(old["correct"] and not new["correct"])
        result["new_wrong"] += int(not old["wrong"] and new["wrong"])
        result["lost_title"] += int(bool(old.get("exact") and not new.get("exact")))
    return result


# 오프라인 비교 결과만으로 배포를 승인하지 않고 추가 검증 후보만 선별한다.
def candidate_passes(base, new):
    return bool(
        new["positive_labels"]
        and new["title_labels"]
        and new["title_accuracy"] > base["title_accuracy"]
        and new["correct_auto_count"] >= base["correct_auto_count"]
        and not any(new[k] for k in ("new_wrong", "lost_correct", "lost_title", "failed_rate"))
    )


# 인식기 비교가 중단되면 정답표·기존 모델·실제 글자 이미지의 동일성을 먼저 검증한다.
def _resume_recognition(args, report):
    if not args.recognition_set or not args.candidate:
        raise ValueError("INVALID_RESUME_REQUEST")
    saved = json.loads(args.output.read_text(encoding="utf8"))
    table = saved.pop("metrics")
    if saved != {k: v for k, v in report.items() if k != "metrics"} or set(table) != {"old_rec"}:
        raise ValueError("INVALID_BASELINE")
    with TemporaryDirectory() as folder:
        old = _models(Path(folder), args.baseline, None, "old_rec")
    digest = hashlib.sha256()
    count = 0
    for _, _, image_hash in _crops(args.recognition_set):
        digest.update(image_hash)
        count += 1
    baseline = table["old_rec"]
    if (
        baseline["models_sha256"] != old
        or baseline["crops_sha256"] != digest.hexdigest()
        or not count
        or count != baseline["crops"]
    ):
        raise ValueError("BASELINE_CHANGED")
    return table


# 각 모델 조합을 격리해 실행하고 완주한 결과는 다음 조합 전에 원자적으로 기록한다.
def benchmark(args):
    sources = [args.recognition_set] if args.recognition_set else [*args.manifest, args.catalog]
    if args.runtime_zip:
        sources.append(args.runtime_zip)
    if args.output.resolve() in {path.resolve() for path in sources}:
        raise ValueError("OUTPUT_OVERWRITES_INPUT")
    inputs = _inputs(args)
    pairs = ["old_rec", "new_rec"] if args.recognition_set else PAIRS
    report = {
        "runtime": "recognition"
        if args.recognition_set
        else "zip"
        if args.runtime_zip
        else "repository",
        "runtime_sha256": args.runtime_sha256,
        "synthetic": args.synthetic,
        **inputs,
        "mfds": None if args.recognition_set else "snapshot",
        "external_calls": False,
        "metrics": {},
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    if args.resume_recognition:
        report["metrics"] = _resume_recognition(args, report)
        pairs = ["new_rec"]
    baseline = None
    models = {}
    for pair in pairs if args.candidate else pairs[:1]:
        with ProcessPoolExecutor(1, mp_context=get_context("spawn")) as pool:
            result = pool.submit(_worker, args, pair).result()
        if _inputs(args) != inputs:
            raise ValueError("INPUTS_CHANGED")
        if args.recognition_set:
            previous = report["metrics"].get("old_rec", result)
            if result["crops_sha256"] != previous["crops_sha256"]:
                raise ValueError("CROPS_CHANGED")
            report["metrics"][pair] = result
            _save(args.output, report)
            continue
        rows, environment = result
        for kind, digest in environment["models_sha256"].items():
            version = "new" if "new_" + kind in pair else "old"
            if models.setdefault((version, kind), digest) != digest:
                raise ValueError("MODELS_CHANGED")
        if baseline is None:
            baseline = rows
        metrics = summarize(rows, baseline)
        report["metrics"][pair] = metrics | environment
        if pair != BASE:
            metrics = report["metrics"][pair]
            # 실물 평가에 합성 학습 모델을 넣어 실행 경로만 점검한 경우에도 배포 후보에서 뺀다.
            metrics["offline_candidate"] = not args.synthetic and candidate_passes(
                report["metrics"][BASE], metrics
            )
        _save(args.output, report)
    return report


# 전체 집계가 기록된 임시 파일로만 직전 조합까지의 평가 결과를 교체한다.
def _save(output, report):
    with NamedTemporaryFile("w", dir=output.parent, delete=False, encoding="utf-8") as temp:
        json.dump(report, temp, indent=2, allow_nan=False)
    Path(temp.name).replace(output)


# 정답표와 로컬 목록을 명시적으로 지정하고 잘못된 입력의 세부 내용은 노출하지 않는다.
def main():
    parser = argparse.ArgumentParser(description="Pi 실물 포장 검출·인식 조합 비교")
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--manifest", nargs="+", type=Path)
    source.add_argument("--recognition-set", type=Path)
    parser.add_argument("--catalog", type=Path)
    parser.add_argument("--baseline", type=Path, required=True)
    parser.add_argument("--candidate", type=Path)
    parser.add_argument("--runtime-zip", type=Path)
    parser.add_argument("--runtime-sha256")
    parser.add_argument("--synthetic", action="store_true", help="합성 학습 또는 합성 평가 시험")
    parser.add_argument(
        "--resume-recognition", action="store_true", help="기존 인식기 평가 후 재개"
    )
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if bool(args.runtime_zip) != bool(args.runtime_sha256):
        parser.error("운영 ZIP과 검증된 SHA-256을 함께 지정하세요.")
    if args.recognition_set and (args.catalog or args.runtime_zip):
        parser.error("인식 전용 평가에서는 식약처 목록과 운영 ZIP을 사용하지 않습니다.")
    if args.manifest and not args.catalog:
        parser.error("실물 포장 평가에 로컬 식약처 목록을 지정하세요.")
    try:
        benchmark(args)
    except Exception as error:
        parser.exit(
            1, f"오프라인 평가 실패({type(error).__name__}). 입력 및 실행 환경을 확인하세요.\n"
        )


if __name__ == "__main__":
    main()

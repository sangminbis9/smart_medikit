"""동일한 검증 사진을 방식별로 판독하고 사진·OCR·제품명 없는 집계만 출력한다."""

import argparse
import hashlib
import json
import math
import os
import re
import statistics
import time
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from backend.diagnostics import Diagnostics
from backend.image_ocr import ImageError
from backend.mfds import ApiError, MfdsClient
from backend.pi_package import PackageReader
from backend.product_index import product_row
from backend.recognition import RecognitionError, name_fields, normalize_name

MODES = ("baseline", "fuzzy", "vision", "hybrid")


class CatalogReplay:
    # 공식 클라이언트와 동일하게 관측한 부분 문자열 검색을 지원한다.
    supports_partial_search = True

    # 별도 확보한 공식 응답에서만 후보를 검색한다. 정답 라벨은 여기에 넣지 않는다.
    def __init__(self, rows):
        self.items = {}
        for row in rows:
            product = product_row(row)
            code = product["ITEM_SEQ"]
            if code in self.items:
                raise ValueError("DUPLICATE_PRODUCT")
            self.items[code] = {**row, **product}
        if not self.items:
            raise ValueError("EMPTY_CATALOG")

    # 실제 API의 일시 장애와 페이지 순서는 재현하지 않는 로컬 부분문자열 검색이다.
    def search(self, name):
        stem = re.split(r"\d+(?:\.\d+)?(?:mg|ug|g|ml|%)", normalize_name(name), 1)[0]
        if not stem:
            return []
        rows = [r for r in self.items.values() if stem in normalize_name(r["ITEM_NAME"])]
        if len(rows) > 500:
            raise ApiError("API_RESULT_LIMIT")
        return rows

    # 로컬 자료에 없는 코드나 성분의 근거를 생성하지 않는다.
    def details(self, code):
        if code not in self.items:
            raise ApiError("API_PRODUCT_CODE_MISMATCH")
        return self.items[code]

    # 별도 검증해 둔 주성분 상세만 사용한다.
    def ingredients(self, code):
        if "ingredients" not in self.details(code):
            raise ApiError("API_INGREDIENT_SCHEMA_MISMATCH")
        return self.items[code]["ingredients"]


# 사람이 별도로 확인한 라벨·출처·사진 해시를 검사하고 동일 사진의 중복 집계를 막는다.
def load_cases(manifest):
    labels = json.loads(manifest.read_text(encoding="utf-8-sig"))
    if not isinstance(labels, list) or not labels:
        raise ValueError("EMPTY_MANIFEST")
    cases = []
    hashes = set()
    for label in labels:
        path = (manifest.parent / label["image"]).resolve()
        code = label["item_seq"]
        title = label.get("title")
        if (
            not path.is_relative_to(manifest.parent.resolve())
            or not 0 < path.stat().st_size <= 10_000_000
            or not isinstance(label["source"], str)
            or not label["source"].strip()
            or (
                code is not None
                and (not isinstance(code, str) or not re.fullmatch("[0-9]{9}", code))
            )
            or (
                title is not None and (not isinstance(title, str) or not name_fields(title)["name"])
            )
        ):
            raise ValueError("INVALID_LABEL")
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        if digest != label["sha256"] or digest in hashes:
            raise ValueError("INVALID_IMAGE_HASH")
        hashes.add(digest)
        cases.append((path, digest, code, title))
    return cases


# 분모가 없어 측정할 수 없는 비율은 0%로 잘못 보고하지 않는다.
def ratio(value, count):
    return value / count if count else None


# 양성 품목은 정답 코드로, 복수 약품·확인 대기 대상은 잘못된 자동 확정 여부로 평가한다.
def evaluate(reader, api_factory, cases, mode):
    correct = wrong = review = failed = top1 = top5 = raw_hits = 0
    positives = titles = calls = supported = 0
    elapsed, model_times = [], []
    input_tokens, output_tokens = [], []
    for path, digest, expected, title in cases:
        data = path.read_bytes()
        if hashlib.sha256(data).hexdigest() != digest:
            raise ValueError("IMAGE_CHANGED")
        api = api_factory()
        metrics = {}
        started = time.perf_counter()
        try:
            result = reader.match_package(
                data, api, 0.9, Diagnostics("offline", enabled=False), mode=mode, metrics=metrics
            )
            if expected is not None and result["product_code"] == expected:
                correct += 1
            else:
                wrong += 1
        except (ImageError, RecognitionError) as error:
            if getattr(error, "retryable", False):
                failed += 1
            else:
                review += 1
        elapsed.append((time.perf_counter() - started) * 1000)
        if expected is not None:
            positives += 1
            candidates = metrics.get("top_codes", [])
            top1 += expected in candidates[:1]
            top5 += expected in candidates[:5]
        if title:
            # 첫 패스의 제품명만 정규화하여 비교하고 별칭·후속 교정으로 점수를 올리지 않는다.
            titles += 1
            raw_hits += any(
                name_fields(raw)["name"] == name_fields(title)["name"]
                for raw in metrics.get("raw_titles", [])
            )
        vision = metrics.get("vision") or {}
        if vision.get("calls"):
            calls += vision["calls"]
            supported += vision.get("status") == "SUPPORTED"
            model_times.append(vision["elapsed_ms"])
            # 오류 응답에 사용량이 누락되면 전체 토큰 수를 과소 집계하지 않는다.
            if vision.get("input_tokens") is not None:
                input_tokens.append(vision["input_tokens"])
            if vision.get("output_tokens") is not None:
                output_tokens.append(vision["output_tokens"])
    n = len(cases)
    return {
        "images": n,
        "positive_labels": positives,
        "title_labels": titles,
        "raw_name_accuracy": ratio(raw_hits, titles),
        "top1": ratio(top1, positives),
        "top5": ratio(top5, positives),
        "auto_precision": ratio(correct, correct + wrong),
        "correct_auto_rate": ratio(correct, positives),
        "wrong_auto_count": wrong,
        "wrong_auto_rate": wrong / n,
        "auto_rate": (correct + wrong) / n,
        "review_rate": review / n,
        "failed_rate": failed / n,
        "mean_ms": statistics.mean(elapsed),
        "p95_ms": sorted(elapsed)[math.ceil(n * 0.95) - 1],
        "gemini_calls": calls,
        "gemini_supported": supported,
        "gemini_calls_per_image": calls / n,
        "gemini_mean_ms": statistics.mean(model_times) if model_times else None,
        "gemini_input_tokens": sum(input_tokens) if len(input_tokens) == calls else None,
        "gemini_output_tokens": sum(output_tokens) if len(output_tokens) == calls else None,
    }


# 양쪽 모두 같은 자료를 처리하고 Vision이 실제 응답한 비교 쌍에서만 도입 전후 차이를 낸다.
def vision_deltas(results):
    differences = {}
    for before, after in (("baseline", "vision"), ("fuzzy", "hybrid")):
        if before not in results or after not in results:
            continue
        old, new = results[before], results[after]
        if not new["gemini_supported"]:
            differences[after] = None
            continue
        differences[after] = {
            key: new[key] - old[key] if old[key] is not None and new[key] is not None else None
            for key in (
                "correct_auto_rate",
                "wrong_auto_rate",
                "review_rate",
                "mean_ms",
            )
        }
    return differences


# 라이브 식약처와 Gemini는 각각 명시적으로 켜고 저장소 또는 S3를 호출하지 않는다.
def main():
    parser = argparse.ArgumentParser(description="약품 포장 판독 비교 평가")
    parser.add_argument("manifest", type=Path)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--catalog", type=Path)
    source.add_argument("--live-mfds", action="store_true")
    parser.add_argument("--vision-policy", choices=["off", "fallback", "always"], default="off")
    parser.add_argument("--modes", nargs="+", choices=MODES)
    args = parser.parse_args()
    live_vision = args.vision_policy != "off"
    modes = args.modes or (MODES if live_vision else MODES[:2])
    if len(set(modes)) != len(modes) or (not live_vision and set(modes) & set(MODES[2:])):
        parser.error("중복된 방식 또는 명시적 Gemini 정책이 없는 Vision 평가입니다.")
    try:
        cases = load_cases(args.manifest)
        if (live_vision or args.live_mfds) and len(cases) > 10:
            parser.error("라이브 평가는 최대 사진 10장입니다.")
        catalog = None
        if args.catalog:
            catalog = CatalogReplay(json.loads(args.catalog.read_text(encoding="utf-8-sig")))
            if any(code and code not in catalog.items for _, _, code, _ in cases):
                raise ValueError("INCOMPLETE_CATALOG")

        # 라이브 평가는 이미지·방식별로 새 클라이언트를 사용해 호출 한도와 캐시를 격리한다.
        def api_factory():
            return catalog or MfdsClient(os.environ["MFDS_API_KEY"])

        policy = {
            "OCR_GEMINI_POLICY": args.vision_policy,
            "OCR_DIAGNOSTICS": "0",
            "PADDLE_PDX_DISABLE_MODEL_SOURCE_CHECK": "True",
        }
        with patch.dict(os.environ, policy), open(os.devnull, "w") as sink:
            with redirect_stdout(sink), redirect_stderr(sink):
                reader = PackageReader()
                reader._engine()
                results = {mode: evaluate(reader, api_factory, cases, mode) for mode in modes}
        print(
            json.dumps(
                {
                    "mfds": "live" if args.live_mfds else "replay",
                    "vision_policy": args.vision_policy,
                    "metrics": results,
                    "vision_deltas": vision_deltas(results),
                },
                allow_nan=False,
            )
        )
    except Exception:
        parser.exit(1, "평가 실패. 검증 라벨, 입력 자료, 로컬 모델, API 설정을 확인하세요.\n")


if __name__ == "__main__":
    main()

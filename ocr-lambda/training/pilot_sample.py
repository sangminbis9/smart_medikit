"""기존 제품 단위 분할을 고정한 채 CPU용 학습·검증 표본을 만들고 시험 세트를 보존한다."""

import argparse
import hashlib
import json
import re
import shutil
from collections import Counter, defaultdict
from pathlib import Path

from PIL import Image, ImageFilter, ImageStat

SPLITS = ("train", "val", "test")
MODEL_PATHS = {"det": "images", "rec": "crops"}
DEFAULTS = {"det_train": 16, "det_val": 4, "rec_train": 96, "rec_val": 24}
SEED = "medikit-aihub633-cpu-v1"


# 원본 파일명이나 라벨 대신 고정 시드와 해시로 동점을 결정한다.
def rank(text):
    return hashlib.sha256((SEED + text).encode("utf8")).hexdigest()


# 목록 파일들의 변경을 추적한다.
def digest(path):
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


# 준비된 입력 안에서 링크를 거치지 않고 읽을 수 있는 파일만 허용한다.
def input_file(source, rel):
    path = source / rel
    if path.resolve() != path or not path.is_relative_to(source) or not path.is_file():
        raise ValueError("원본 경로에서 입력 파일을 확인할 수 없습니다.")
    return path


# 원본 OCR 텍스트를 내보내지 않고 관측 가능한 문자 범주를 계산한다.
def traits(text):
    flags = set()
    for label, expr in (
        ("hangul", r"[가-힣]"),
        ("english", r"[a-z]"),
        ("number", r"\d"),
        ("measure", r"mg|ml|%|밀리그램|밀리리터"),
        ("form", r"정$|캡슐|연고|크림|겔|시럽"),
        ("confusable", r"펜|펀"),
    ):
        if re.search(expr, text, re.IGNORECASE):
            flags.add(label)
    if {"hangul", "english"} <= flags:
        flags.add("mixed")
    flags.update("digit_" + digit for digit in "0568" if digit in text)
    return flags


# 그룹과 이미지 분할을 대조해 원본 내 누수가 의심되면 표본 생성을 중지한다.
def groups(source):
    data, assignments = {}, {}
    with input_file(source, "groups.tsv").open(encoding="utf8") as stream:
        for line in stream:
            image, group, split = line.rstrip("\n").split("\t")
            stem = Path(image).stem
            if not group or split not in SPLITS or assignments.setdefault(group, split) != split:
                raise ValueError("제품 그룹의 데이터 분할이 겹칩니다.")
            if stem in data or not re.fullmatch("[a-f0-9]{64}", stem):
                raise ValueError("중복되거나 잘못된 이미지 식별자입니다.")
            data[stem] = (group, split, image)
    return data


# 준비된 경로 안의 정규 파일만 읽고 크롭의 원본 사진과 분할을 대조한다.
def load(source, kind, split, mapping):
    result = []
    used = set()
    with input_file(source, f"{kind}/{split}.txt").open(encoding="utf8") as stream:
        for row in stream:
            rel, text = row.rstrip("\n").split("\t", 1)
            # 원본 해시 기반 상대 경로만 복사해 절대 경로와 상위 경로 우회를 막는다.
            match = re.fullmatch(r"(images|crops)/([a-f0-9]{2})/([a-f0-9]{64})(_\d+)?\.jpg", rel)
            if not match:
                raise ValueError("잘못된 이미지 경로입니다.")
            folder, prefix, stem, index = match.groups()
            if (
                folder != MODEL_PATHS[kind]
                or prefix != stem[:2]
                or bool(index) != (kind == "rec")
                or stem not in mapping
                or mapping[stem][1] != split
                or rel in used
                or not text.strip()
            ):
                raise ValueError("잘못된 경로 또는 분할을 발견했습니다.")
            if kind == "det" and mapping[stem][2] != rel:
                raise ValueError("그룹과 검출 목록의 이미지 경로가 일치하지 않습니다.")
            input_file(source, rel)
            used.add(rel)
            result.append(
                {
                    "rel": rel,
                    "text": text,
                    "stem": stem,
                    "group": mapping[stem][0],
                    "rank": rank(rel),
                }
            )
    return result


# 학습 사진은 서로 다른 품목부터, 검증 사진은 난이도와 무관하게 해시 순서로 고른다.
def photos(rows, words, limit, split):
    by_image = defaultdict(list)
    for word in words:
        by_image[word["stem"]].append(word)
    pool = []
    for row in rows:
        crops = by_image[row["stem"]]
        if not crops:
            continue
        if split == "train":
            flags = set()
            for crop in crops:
                flags.update(traits(crop["text"]))
            polygons = json.loads(row["text"])
            tilted = False
            for entry in polygons:
                a, b = entry["points"][:2]
                if abs(b[1] - a[1]) > 0.10 * abs(b[0] - a[0]):
                    tilted = True
                    break
            if tilted:
                flags.add("tilted")
            row.update(flags=flags, count=len(crops))
        pool.append(row)
    chosen, seen, covered = [], Counter(), set()
    while pool and len(chosen) < limit:
        # 큰 텍스트와 작은 숫자가 함께 있는 다양한 구성을 우선하되 한 품목에 편중하지 않는다.
        def score(row):
            features = row.get("flags", set())
            return (
                -seen[row["group"]],
                len(features - covered),
                min(row.get("count", 0), 24),
                row["rank"],
            )

        best = max(pool, key=score)
        pool.remove(best)
        chosen.append(best)
        seen[best["group"]] += 1
        covered.update(best.get("flags", set()))
    return chosen


# 낮은 대비·기울기 표본도 일부 남기면서 해상도, 대비, 획의 선명도를 보조 기준으로 쓴다.
def word_features(source, row):
    with Image.open(source / row["rel"]) as im:
        w, h = im.size
        im.draft("L", (240, 60))
        gray = im.convert("L")
        gray.thumbnail((320, 96))
        contrast = ImageStat.Stat(gray).stddev[0]
        edges = ImageStat.Stat(gray.filter(ImageFilter.FIND_EDGES)).mean[0]
    score = min(h, 48) / 48 + min(contrast, 45) / 45 + min(edges, 50) / 50
    score -= int(w / h > 10 or h < 8)
    flags = traits(row["text"])
    if 8 <= contrast < 22:
        flags.add("low_contrast")
    if h < 20:
        flags.add("small")
    return flags, round(score, 3)


# 학습에만 문자·화질 분포를 반영한다. 검증은 제품·사진별 균형 외에 라벨을 참조하지 않는다.
def regions(source, rows, chosen, limit, split):
    stems = {row["stem"] for row in chosen}
    pool = [row for row in rows if row["stem"] in stems]
    if split == "train":
        for row in pool:
            row["flags"], row["quality"] = word_features(source, row)
    group_count, photo_count, covered = Counter(), Counter(), Counter()
    labels, chars, result = set(), set(), []
    while pool and len(result) < limit:
        # 중복 텍스트보다 새 조합, 미관측 글자 및 상대적으로 적은 범주에 가중치를 둔다.
        def score(row):
            base = (-group_count[row["group"]], -photo_count[row["stem"]])
            if split == "val":
                return base + (row["rank"],)
            key = row["text"].casefold().strip()
            novelty = sum(1 / (1 + covered[f]) for f in sorted(row["flags"]))
            weight = min(5, len(set(key) - chars)) * 0.3 + row["quality"] * 0.55 + 1.5 * novelty
            return base + (key not in labels, round(weight, 5), row["rank"])

        best = max(pool, key=score)
        pool.remove(best)
        group_count[best["group"]] += 1
        photo_count[best["stem"]] += 1
        if split == "train":
            labels.add(best["text"].casefold().strip())
            chars.update(best["text"].casefold().strip())
            covered.update(best["flags"])
        result.append(best)
    return result


# 학습용 표본만 선택하고 시험용 목록은 원본 바이트와 순서를 그대로 유지한다.
def select(source, mapping, limits):
    selected = {}
    for split in SPLITS:
        det = load(source, "det", split, mapping)
        rec = load(source, "rec", split, mapping)
        if {row["stem"] for row in det} != {k for k, v in mapping.items() if v[1] == split}:
            raise ValueError("그룹과 검출 입력 목록의 개수가 다릅니다.")
        if split != "test":
            det = photos(det, rec, limits["det_" + split], split)
            rec = regions(source, rec, det, limits["rec_" + split], split)
        if not det or not rec:
            raise ValueError(f"{split} 표본이 충분하지 않습니다.")
        selected["det", split], selected["rec", split] = det, rec
    return selected


# 원본을 덮어쓰지 않고 새 디렉터리에 표본과 그룹 표를 완성한 뒤 교체한다.
def sample(source, output, **counts):
    limits = DEFAULTS | counts
    if counts.keys() - DEFAULTS.keys() or min(limits.values()) < 1:
        raise ValueError("학습·검증 표본 수는 양수만 허용합니다.")
    source = source.resolve()
    if output.is_symlink():
        raise ValueError("출력 경로에 링크를 사용할 수 없습니다.")
    output = output.resolve()
    if output.is_relative_to(source) or source.is_relative_to(output):
        raise ValueError("원본과 겹치지 않는 별도 경로를 지정하세요.")
    temp = output.with_name(output.name + ".preparing")
    if output.exists() or temp.exists() or temp.is_symlink():
        raise ValueError("기존 결과 또는 미완료 출력이 있습니다. 데이터를 덮어쓰지 않습니다.")
    source_stats = json.loads(input_file(source, "stats.json").read_text("utf8"))
    if source_stats.get("ready") is not True:
        raise ValueError("원본 전처리 결과와 분할을 확인하세요.")
    selected = select(source, groups(source), limits)
    temp.mkdir(parents=True)
    report = {
        "seed": SEED,
        "grouping": source_stats.get("grouping"),
        "dictionary_sha256": source_stats.get("dictionary_sha256"),
        "requested": limits,
        "splits": {},
        "files": {},
        "ready": False,
    }
    with (temp / "groups.tsv").open("w", encoding="utf8", newline="\n") as table:
        for split in SPLITS:
            det = selected["det", split]
            rec = selected["rec", split]
            report["splits"][split] = {
                "det": len(det),
                "rec": len(rec),
                "groups": len({r["group"] for r in det}),
            }
            if split != "test":
                stats = Counter()
                for row in rec:
                    stats.update(traits(row["text"]))
                report["splits"][split]["features"] = dict(sorted(stats.items()))
            for row in det:
                table.write(f"{row['rel']}\t{row['group']}\t{split}\n")
            for kind in ("det", "rec"):
                name = f"{kind}/{split}.txt"
                path = temp / name
                path.parent.mkdir(exist_ok=True)
                if split == "test":
                    shutil.copyfile(source / name, path)
                    if digest(source / name) != digest(path):
                        raise ValueError("시험 입력이 바뀌었습니다.")
                else:
                    with path.open("w", encoding="utf8", newline="\n") as f:
                        for row in selected[kind, split]:
                            f.write(f"{row['rel']}\t{row['text']}\n")
                report["files"][name] = {
                    "source": digest(source / name),
                    "subset": digest(path),
                }
                for row in selected[kind, split]:
                    target = temp / row["rel"]
                    target.parent.mkdir(exist_ok=True, parents=True)
                    shutil.copyfile(source / row["rel"], target)
    report["ready"] = True
    (temp / "stats.json").write_text(json.dumps(report, indent=2), encoding="utf8")
    temp.rename(output)
    return report


# 원본 경로와 새 출력 경로를 명시하고 분할별 상한만 선택적으로 지정한다.
def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    for key, default in DEFAULTS.items():
        parser.add_argument("--" + key.replace("_", "-"), type=int, default=default)
    args = parser.parse_args()
    counts = {key: getattr(args, key) for key in DEFAULTS}
    try:
        report = sample(args.source, args.output, **counts)
    except (ValueError, OSError) as exc:
        parser.error(str(exc))
    print(json.dumps(report["splits"]))


if __name__ == "__main__":
    main()

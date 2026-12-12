"""PaddleOCR v3.4.1 공식 설정으로 포장 문자를 미세조정하고 검증 최적 모델을 내보낸다."""

import argparse
import hashlib
import json
import math
import os
import subprocess
import sys
import urllib.request
from importlib import metadata
from pathlib import Path
from unittest.mock import patch

import yaml

SOURCE_REV = "4e7a1c622c9c63d0f20e77a6a4dd8bd9931f655f"
PADDLE_VERSION = "3.2.2"
PRETRAINED = "https://paddle-model-ecology.bj.bcebos.com/paddlex/official_pretrained_model/"
MODELS = {
    "det": (
        "PP-OCRv5_mobile_det",
        "det/PP-OCRv5/PP-OCRv5_mobile_det.yml",
        "7e2e3b0bd5bbdcb0b842cb92aaacc2852f80299a4858b8767a45bd0c6e955648",
    ),
    "rec": (
        "korean_PP-OCRv5_mobile_rec",
        "rec/PP-OCRv5/multi_language/korean_PP-OCRv5_mobile_rec.yml",
        "8975dede5e0c2f47e0a7712b3d79ffdc766972f872fd0441ebcccd9d77cd52a3",
    ),
}


# 상위 버전이 만든 PIR 그래프를 운영 CPU 런타임에서 열지 못하는 문제를 방지한다.
def check_runtime():
    installed = []
    for package in ("paddlepaddle", "paddlepaddle-gpu"):
        try:
            installed.append(metadata.version(package))
        except metadata.PackageNotFoundError:
            continue
    if installed != [PADDLE_VERSION]:
        raise ValueError(
            f"학습·추론 변환 환경에 PaddlePaddle {PADDLE_VERSION} 한 종류만 설치하세요."
        )


# 큰 가중치와 데이터 목록을 메모리에 통째로 읽지 않고 검증한다.
def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


# 공식 학습용 파라미터만 받고 검증이 끝나기 전에는 역직렬화하지 않는다.
def pretrained(directory, model):
    name, _, expected = MODELS[model]
    path = directory / f"{name}_pretrained.pdparams"
    if not path.exists():
        directory.mkdir(exist_ok=True, parents=True)
        temp = path.with_suffix(".part-download")
        with urllib.request.urlopen(PRETRAINED + path.name, timeout=120) as response:
            with temp.open("wb") as out:
                while chunk := response.read(1 << 20):
                    out.write(chunk)
                    if out.tell() > 130_000_000:
                        raise ValueError("초기 모델의 크기가 범위를 벗어났습니다.")
        if digest(temp) != expected:
            raise ValueError("학습용 모델의 다운로드 해시가 다릅니다.")
        temp.replace(path)
    if digest(path) != expected:
        raise ValueError("지정한 공식 초기 모델과 파일 해시가 다릅니다.")
    return path


# 공식 모델 구조와 사전을 유지하고 학습·검증 경로 및 미세조정 값만 지정한다.
def configure(args):
    name, relative, _ = MODELS[args.model]
    config = yaml.safe_load((args.source / "configs" / relative).read_text("utf-8"))
    settings = config["Global"]
    if settings["model_name"] != name or config["Architecture"]["model_type"] != args.model:
        raise ValueError("공식 모델과 설정이 일치하지 않습니다.")
    folder = args.output / args.model
    checkpoint = folder / "checkpoints"
    settings.update(
        use_gpu=args.device == "gpu",
        epoch_num=args.epochs,
        eval_batch_epoch=1,
        save_epoch_step=args.epochs + 1,
        distributed=False,
        save_model_dir=str(checkpoint),
        save_inference_dir=str(args.output / "inference" / args.model),
        save_res_path=str(folder / "predicts.txt"),
        seed=20261212,
        pretrained_model=str(pretrained(args.weights, args.model)),
        checkpoints=None,
    )
    config["Optimizer"]["lr"].update(learning_rate=args.lr, warmup_epoch=int(args.epochs >= 3))
    for key, split in (("Train", "train"), ("Eval", "val")):
        manifest = args.data / args.model / f"{split}.txt"
        if not manifest.is_file() or not manifest.stat().st_size:
            raise ValueError(f"학습·검증 목록이 없거나 비어 있습니다. {manifest}")
        block = config[key]
        block["dataset"].update(data_dir=str(args.data), label_file_list=[str(manifest)])
        batch = 1 if key == "Eval" and args.model == "det" else args.batch
        block["loader"].update(
            batch_size_per_card=batch, num_workers=0, shuffle=key == "Train", drop_last=False
        )
    steps = config["Train"]["dataset"]["transforms"]
    if args.model == "rec":
        dictionary = args.source / settings["character_dict_path"]
        settings["character_dict_path"] = str(dictionary)
        config["Train"]["sampler"].update(first_bs=args.batch, fix_bs=True)
        # 다른 포장의 글자를 임의로 이어 붙이는 확률은 낮추고 시점·노이즈 증강을 유지한다.
        for step in steps:
            if "RecConAug" in step:
                step["RecConAug"]["prob"] = 0.1
    else:
        for step in steps:
            for transform in ("MakeBorderMap", "MakeShrinkMap"):
                if transform in step:
                    step[transform]["total_epoch"] = args.epochs
            if "IaaAugment" in step:
                step["IaaAugment"]["augmenter_args"].append(
                    {"type": "RandomBrightnessContrast", "args": {"p": 0.35}}
                )
        for step in config["Eval"]["dataset"]["transforms"]:
            if "DetResizeForTest" in step:
                step["DetResizeForTest"] = {"resize_long": 960}
    return config


# 검증 점수가 개선되지 않은 연속 횟수를 계산하며 동점은 개선으로 세지 않는다.
def stalled(history, metric, patience):
    scores = [row[metric] for row in history]
    return bool(scores) and len(scores) - 1 - scores.index(max(scores)) >= patience


# 중단 중에도 직전에 완료된 기록을 읽을 수 있도록 임시 파일을 교체한다.
def write_json(path, value):
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(value, allow_nan=False, indent=2), encoding="utf-8")
    temp.replace(path)


class _WindowsBatches:
    # v3.4.1의 Windows 반복문이 마지막 배치를 빼므로 단일 프로세스 입력만 보정한다.
    def __init__(self, loader):
        self.loader = loader
        self.dataset = loader.dataset

    # 실제 데이터와 순서는 원래 로더에 맡긴다.
    def __iter__(self):
        return iter(self.loader)

    # 공식 학습·검증 반복문에서만 사용하는 상한을 보정한다.
    def __len__(self):
        return len(self.loader) + 1


class _EarlyStop(Exception):
    """에포크 저장을 끝낸 후 학습 루프만 종료한다."""


# 공식 학습기의 한 에포크당 검증을 기록하고 마지막 체크포인트 저장 후에만 중단한다.
def train(source, config_path, history_path, history, patience):
    sys.path.insert(0, str(source))
    from tools import program
    from tools import train as official

    with patch.object(sys, "argv", ["train.py", "-c", str(config_path)]):
        config, device, logger, writer = program.preprocess(is_train=True)
    official.set_seed(config["Global"]["seed"])
    metric = config["Metric"]["main_indicator"]
    real_train, real_eval, real_save = program.train, program.eval, program.save_model
    measured = {}

    # 재개 시 공식 로더가 초기화한 정확도와 전역 스텝을 기존 검증 이력으로 복구한다.
    def run(config, train_loader, validation_loader, *rest):
        state = rest[7]
        if history:
            if state.get("start_epoch") != history[-1]["epoch"] + 1:
                raise ValueError("학습 기록과 체크포인트의 에포크가 다릅니다.")
            state[metric] = max(row[metric] for row in history)
            state["global_step"] = history[-1]["global_step"]
        if sys.platform == "win32":
            train_loader = _WindowsBatches(train_loader)
            validation_loader = _WindowsBatches(validation_loader)
        return real_train(config, train_loader, validation_loader, *rest)

    # 검증이 실행되지 않았거나 수치가 발산하면 새 최적 모델을 인정하지 않는다.
    def evaluate(*args, **kwargs):
        values = real_eval(*args, **kwargs)
        measured.update({k: float(v) for k, v in values.items() if k != "fps"})
        if metric not in measured or not all(math.isfinite(x) for x in measured.values()):
            raise ValueError("검증 결과를 확인할 수 없습니다.")
        return values

    # 공식 체크포인트에 모델·옵티마이저·에포크가 모두 기록된 뒤 지표를 갱신한다.
    def save(*args, **kwargs):
        real_save(*args, **kwargs)
        if kwargs.get("prefix") != "latest":
            return
        if metric not in measured:
            raise RuntimeError("에포크가 끝났으나 검증 지표가 없습니다.")
        history.append(dict(measured, epoch=kwargs["epoch"], global_step=kwargs["global_step"]))
        measured.clear()
        write_json(history_path, history)
        if stalled(history, metric, patience):
            raise _EarlyStop

    try:
        with (
            patch.object(program, "train", run),
            patch.object(program, "eval", evaluate),
            patch.object(program, "save_model", save),
        ):
            official.main(config, device, logger, writer, config["Global"]["seed"])
    except _EarlyStop:
        logger.info("검증 지표 정체로 학습을 종료합니다.")


# 최적 모델에서만 추론 구조를 만들고 모델명·전처리·사전이 보존됐는지 확인한다.
def export(source, folder, config):
    settings = config["Global"]
    output = Path(settings["save_inference_dir"])
    best = Path(settings["save_model_dir"]) / "best_accuracy.pdparams"
    if not best.is_file():
        raise ValueError("최적 모델이 없습니다.")
    settings.update(use_gpu=False, checkpoints=None, pretrained_model=str(best))
    config_path = folder / "export.yml"
    config_path.write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")
    subprocess.run(
        [sys.executable, "tools/export_model.py", "-c", str(config_path)], cwd=source, check=True
    )
    files = ("inference.yml", "inference.json", "inference.pdiparams")
    if any(not (output / name).stat().st_size for name in files):
        raise ValueError("추론 파일이 비어 있습니다.")
    meta = yaml.safe_load((output / "inference.yml").read_text("utf-8"))
    if meta["Global"]["model_name"] != settings["model_name"] or not meta["PreProcess"]:
        raise ValueError("추론 모델의 이름 또는 전처리 설정이 다릅니다.")
    if "character_dict_path" in settings:
        chars = Path(settings["character_dict_path"]).read_text("utf-8").splitlines()
        if meta["PostProcess"]["character_dict"] != chars:
            raise ValueError("내보낸 한국어 사전이 바뀌었습니다.")
    write_json(folder / "export.json", {name: digest(output / name) for name in files})


# 공식 소스와 입력 명세를 고정하고 설정·이력·가중치·추론 파일을 구분한다.
def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", choices=MODELS, required=True)
    for name in ("source", "weights", "data", "output"):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument("--epochs", type=int, default=20)
    parser.add_argument("--batch", type=int, default=4)
    parser.add_argument("--lr", type=float, default=0.00005)
    parser.add_argument("--patience", type=int, default=4)
    parser.add_argument("--device", choices=("cpu", "gpu"), default="cpu")
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--export-only", action="store_true")
    parser.add_argument("--export-root", type=Path, help="기존 결과를 보존할 별도 출력 경로")
    args = parser.parse_args()
    if min(args.epochs, args.batch, args.patience) < 1 or not 0 < args.lr < 1:
        parser.error("에포크·배치·조기 종료 횟수 또는 학습률을 확인하세요.")
    for name in ("source", "weights", "data", "output"):
        setattr(args, name, getattr(args, name).resolve())
    revision = subprocess.check_output(
        ["git", "-C", str(args.source), "rev-parse", "HEAD"], text=True
    ).strip()
    if revision != SOURCE_REV:
        parser.error("공식 PaddleOCR v3.4.1 소스가 필요합니다.")
    check_runtime()
    os.environ.update(PYTHONUTF8="1", PYTHONDONTWRITEBYTECODE="1", NO_ALBUMENTATIONS_UPDATE="1")
    config = configure(args)
    folder = args.output / args.model
    folder.mkdir(parents=True, exist_ok=True)
    config_path, history_path = folder / "train.yml", folder / "history.json"
    manifest_path = folder / "inputs.json"
    inputs = {s: digest(args.data / args.model / f"{s}.txt") for s in ("train", "val")}
    inputs["config"] = hashlib.sha256(yaml.safe_dump(config).encode()).hexdigest()
    checks = Path(config["Global"]["save_model_dir"])
    history = []
    if args.resume or args.export_only:
        if json.loads(manifest_path.read_text("utf-8")) != inputs:
            parser.error("재개할 학습의 데이터 또는 설정이 바뀌었습니다.")
        history = json.loads(history_path.read_text("utf-8"))
        for ext in ("pdparams", "pdopt", "states"):
            if not (checks / f"latest.{ext}").is_file():
                parser.error("마지막 체크포인트가 불완전합니다.")
        config["Global"]["checkpoints"] = str(checks / "latest")
    elif manifest_path.exists() or checks.exists():
        parser.error("기존 결과가 있습니다. 다른 출력 위치 또는 --resume을 사용하세요.")
    else:
        write_json(manifest_path, inputs)
    metric = config["Metric"]["main_indicator"]
    if len(history) < args.epochs and not stalled(history, metric, args.patience):
        if args.export_only:
            parser.error("완료되지 않은 학습은 내보낼 수 없습니다.")
        config_path.write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")
        train(args.source, config_path, history_path, history, args.patience)
    if len(history) < args.epochs and not stalled(history, metric, args.patience):
        parser.error("검증을 마치지 못했습니다.")
    if args.export_root:
        # 학습 입력의 해시 대조가 끝난 후에만 추론 출력 위치를 바꾼다.
        root = args.export_root.resolve()
        folder = root / args.model
        folder.mkdir(parents=True, exist_ok=True)
        config["Global"]["save_inference_dir"] = str(root / "inference" / args.model)
    export(args.source, folder, config)


if __name__ == "__main__":
    main()

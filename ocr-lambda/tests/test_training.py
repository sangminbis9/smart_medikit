"""합성 설정으로 데이터 분리·초기 모델 검증과 조기 종료를 확인한다."""

import argparse
import hashlib

import pytest
import yaml

from training import train


# 실제 모델과 원천 데이터 없이 설정에 필요한 최소 경로만 구성한다.
@pytest.fixture(params=["det", "rec"])
def args(tmp_path, request, monkeypatch):
    model = request.param
    name, relative, _ = train.MODELS[model]
    args = argparse.Namespace(
        model=model,
        data=tmp_path / "data",
        source=tmp_path / "src",
        weights=tmp_path / "weights",
        output=tmp_path / "run",
        batch=2,
        epochs=8,
        lr=0.00005,
        device="cpu",
    )
    config = {
        "Global": {"model_name": name, "character_dict_path": "dictionary.txt"},
        "Architecture": {"model_type": model},
        "Optimizer": {"lr": {}},
        "Train": {"dataset": {"transforms": []}, "loader": {}, "sampler": {}},
        "Eval": {"dataset": {"transforms": [{"DetResizeForTest": None}]}, "loader": {}},
    }
    config_path = args.source / "configs" / relative
    config_path.parent.mkdir(parents=True)
    config_path.write_text(yaml.safe_dump(config), encoding="utf-8")
    labels = args.data / model
    labels.mkdir(parents=True)
    for split in ("train", "val", "test"):
        (labels / f"{split}.txt").write_text("예시", encoding="utf-8")
    args.weights.mkdir()
    weights = args.weights / f"{name}_pretrained.pdparams"
    weights.write_bytes(b"synthetic")
    monkeypatch.setitem(
        train.MODELS, model, (name, relative, hashlib.sha256(b"synthetic").hexdigest())
    )
    return args


# 검증용으로 테스트 세트를 쓰거나 학습 파일을 공유하지 않는다.
def test_split_settings(args):
    config = train.configure(args)
    for key, split in (("Train", "train"), ("Eval", "val")):
        expected = str(args.data / args.model / f"{split}.txt")
        assert config[key]["dataset"]["label_file_list"] == [expected]
    assert config["Global"]["use_gpu"] is False
    assert config["Global"]["eval_batch_epoch"] == 1
    assert config["Eval"]["loader"]["shuffle"] is False
    assert config["Eval"]["loader"]["drop_last"] is False
    if args.model == "det":
        assert config["Eval"]["loader"]["batch_size_per_card"] == 1
    else:
        assert config["Train"]["sampler"]["first_bs"] == args.batch


# 변조되거나 불완전한 가중치를 열지 않는다.
def test_invalid_weight(args):
    next(args.weights.glob("*.pdparams")).write_bytes(b"changed")
    with pytest.raises(ValueError, match="해시"):
        train.configure(args)


# 검증 목록 없이 학습을 시도하지 않는다.
def test_empty_validation(args):
    (args.data / args.model / "val.txt").write_bytes(b"")
    with pytest.raises(ValueError, match="목록"):
        train.configure(args)


# 동점이 지속되면 중단하고 그 전까지는 개선 시점을 갱신한다.
def test_patience():
    progress = [{"acc": x} for x in (0.5, 0.6, 0.6, 0.6)]
    assert not train.stalled([], "acc", 2)
    assert not train.stalled(progress[:3], "acc", 2)
    assert train.stalled(progress, "acc", 2)
    assert not train.stalled([*progress, {"acc": 0.7}], "acc", 2)


# 운영에서 오류를 일으킨 상위 PIR 버전 및 CPU·GPU 중복 설치를 차단한다.
@pytest.mark.parametrize(
    "installed,valid",
    [
        ({"paddlepaddle": "3.2.2"}, True),
        ({"paddlepaddle-gpu": "3.2.2"}, True),
        ({"paddlepaddle": "3.3.1"}, False),
        ({"paddlepaddle": "3.2.2", "paddlepaddle-gpu": "3.2.2"}, False),
        ({}, False),
    ],
)
def test_export_runtime(monkeypatch, installed, valid):
    # 설치 목록과 누락된 패키지의 예외만 모의한다.
    def version(name):
        if name not in installed:
            raise train.metadata.PackageNotFoundError(name)
        return installed[name]

    monkeypatch.setattr(train.metadata, "version", version)
    if valid:
        train.check_runtime()
    else:
        with pytest.raises(ValueError, match="3.2.2"):
            train.check_runtime()

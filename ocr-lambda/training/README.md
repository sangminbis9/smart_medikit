# 의약품 포장 OCR 훈련·평가·복구

## 2026-12-12 실행 기록

**운영 유지.** AI-Hub 633에서 실제 의약품 사진 263장을 선별했다. 이 중 전문의약품 135장과 일반의약품 124장을 별도로 전처리했다. 원천 자료 일부만 사용한 CPU 시험이며 전체 데이터셋을 대표하지 않는다. 검출기는 `PP-OCRv5_mobile_det`, 인식기는 `korean_PP-OCRv5_mobile_rec`을 사용했다. 양쪽 모두 공식 초기 가중치에서 시작했다.

### AI-Hub 시험 분할

검출은 IoU 0.5 이상인 정답 영역과 예측 영역을 한 번씩만 연결했다. 전체 포장의 작은 글씨와 여러 단어가 붙은 영역도 포함한다. 판독기가 여러 라벨을 한 줄로 묶으면 글자 단위의 검출 점수는 낮아질 수 있다. 인식기는 정답 영역으로 잘라 놓은 이미지에서 측정했다.

| 포장 분류 | 검출 학습 / 검증 / 시험 | 인식 학습 / 검증 / 시험 | 정밀도 기존 → 시험 | 재현율 기존 → 시험 | Hmean 기존 → 시험 |
| --- | --- | --- | ---: | ---: | ---: |
| 일반약 | 24 / 5 / 13장 | 128 / 32 / 851영역 | 35.27 → 35.65% | 8.99 → 9.33% | 14.32 → 14.79% |
| 전문약 | 16 / 4 / 22장 | 96 / 24 / 909영역 | 44.37 → 44.95% | 13.36 → 13.68% | 20.54 → 20.98% |

전문약의 문자 오류율은 4.60%에서 7.67%, 단어 오류율은 15.07%에서 27.50%로 증가했다. 라벨 완전 일치율은 86.47%에서 73.82%로 하락했다. 이 인식기는 운영 후보에서 제외했다. 수치의 원본은 `local_data/ocr-eval-633/{det,rec}-633.json`에 있다. `*-before.json`은 제품군을 다시 나누기 전의 별도 점검 결과로 성능 비교에서 제외했다.

전문약은 TL1과 TS1 첫 조각에서 라벨 512개와 사진 135장을 추출한 뒤, 해당 시점까지 이미지가 확보되지 않은 라벨 377개를 제외했다. 일반약은 `product_category`를 확인한 별도의 128쌍에서 아래 기록대로 4쌍을 제외했다. 사진별 크기·CRC를 확인하고 SHA-256을 기록했다.

실제 TL1은 최상위 `images[0]`에 제품명과 분류가 있고 `annotations[0].polygons[]`에 전사와 꼭짓점이 있다. 제품명은 분할에만 사용했다. 괄호 속 성분·함량·포장 수량·숫자 차이를 무시한 제품군 52개를 훈련 42군 101장, 검증 5군 12장, 시험 5군 22장으로 분리했다. 영역 5,145개 중 인식용은 4,836개다. 분할 간 중복 제품군, 표준코드 충돌 및 64비트 지각 해시 차이 5비트 이내인 사진 쌍은 발견되지 않았다. 개별 제목 위치·반사·튜브 여부를 라벨에서 임의 추정하지 않았다.

일반약은 글자 영역 851개에서 완전 일치율이 87.78%에서 58.64%로 하락했다. 문자 오류율은 4.80%에서 15.59%, 단어 오류율은 13.28%에서 35.14%로 높아졌다. 같은 사진의 추론 모델과 정답 목록·입력 바이트 해시를 대조했다. 수치의 원본은 `local_data/ocr-eval-633/{det,rec}-otc-633.json`에 있다. 수신 자료를 모두 학습하지 않았고 1에포크만 실행해 조기 종료와 장기 수렴을 확인할 수 없다. 두 시험 모두 단어별 완전 일치율이며 제품명이 맞은 비율과 구별한다.

별도 확인용으로 실제 TS1 수신 구간에서 기존 실험과 다른 일반약 24개 제품군을 골라 '펜'을 포함하는 영역 1개씩을 비교했다. 전체 글자 일치는 기존 23/24, 새 모델 18/24다. '펜'을 포함한 판독은 24/24에서 23/24로 줄었다. 양쪽에서 '펀'이 나온 경우는 없었다. '펀' 정답과 디아로펜 실물은 이 자료에 없으므로 해당 제품의 오독 해결 여부는 미확인이다. 추가 확인 결과는 `targeted-633.json`으로 분리했다.

### 실물 사진 평가 조건과 합성 시험 구분

Windows 11, i5-1335U, RAM 16GB, NVIDIA CUDA 없음. 새 클라우드 자원을 만들지 않았다. 공식 검출·인식 초기 가중치의 SHA-256을 대조했다. 별도 합성 샘플을 훈련 4장·검증 2장·시험 2장으로 나눴고 두 모델을 CPU로 각각 1에포크 학습했다. 합성 시험 2장에서는 기존·시험 검출기의 정밀도·재현율·Hmean이 모두 1.0, 두 인식기의 CER·WER이 모두 0이었다. 단순한 합성 글자 두 줄이므로 의약품 인식 성능을 나타내지 않는다.

실물 평가는 운영 함수 코드 ZIP, 운영 추론 모델, PaddleOCR 3.3.2, PaddleX 3.3.0, PaddlePaddle 3.2.2와 식약처 품목 스냅샷 13건을 사용했다. 기존 사진 4장 중 3장은 단일 품목 정답이 있고 1장은 확인 대기가 정답이다. 과거 조정에 쓰인 표본이 있어 독립 시험으로 볼 수 없다. 모든 처리는 로컬에서 수행했다. 보고서에는 OCR 원문과 사진을 포함하지 않는다.

기존 모델로 검출한 제품명 영역 6개가 첫 판독의 가림 입력에 모두 남았다. 별도로 표시한 위치에서 글자를 읽기 순서대로 합치면 완전 일치 1/4, 글자 오류 3/18이었다. 3장에서 한 글자씩 틀렸고 정확한 이름을 읽은 나머지 1장에서는 그 이름이 후보 2위였다. 첫 판독의 최상위 이름 자체는 0/4였다. 상표를 찾은 뒤의 문자 판독과 후보 순위를 분리해서 봐야 한다. 표시된 위치는 채점에만 쓰며 실제 판독기에 넘기지 않는다.

합성 학습 모델로도 교체 경로를 점검했다. 합성 검출기를 사용한 두 조합에서 각각 확인 대기가 정답인 사진을 자동 확정했다. `four-way-synthetic-training.json`은 이 실패 경로의 기록이고 `reviewed-baseline-final.json`은 기존 모델의 영역별 재검사 결과다. 합성 모델은 배포할 수 없다.

### 일반약 모델의 Pi 실물 사진 4장 비교

아래 '시험'은 일반약으로 미세조정한 모델을 의미한다. 각 회차에서 사진 4장과 같은 13개 품목 목록을 사용했다. Top-1과 Top-5는 정답 품목이 한 개인 3장으로 계산했다. 정답 자동 확정·오확정·보류·실패는 사진 4장에 대한 건수다. 자동 확정은 로컬 매처의 결과이며 실제로 등록된 재고는 없다.

| 검출 / 인식 | 최상위 제목 일치 | 정답 위치 CER | Top-1 / Top-5 | 정답 / 오확정 / 보류 / 실패 | 평균 / P95 초 | 최대 RSS MiB |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 기존 / 기존 | 0/4 | 16.67% | 2/3 · 3/3 | 1 / 0 / 3 / 0 | 29.45 / 40.54 | 1,233 |
| 시험 / 기존 | 0/4 | 16.67% | 2/3 · 2/3 | 1 / 0 / 2 / 1 | 34.46 / 57.99 | 1,140 |
| 기존 / 시험 | 0/4 | 27.78% | 2/3 · 2/3 | 0 / 0 / 4 / 0 | 43.54 / 53.21 | 1,118 |
| 시험 / 시험 | 0/4 | 27.78% | 2/3 · 2/3 | 0 / 0 / 2 / 2 | 39.48 / 53.94 | 1,218 |

네 조합에서 제품명 검출·가림 입력 유지 모두 6/6영역, 정답 위치의 제품명 완전 일치는 모두 1/4장이었다. 제형은 표 순서대로 3/4, 3/4, 4/4, 4/4, 함량은 1/2, 1/2, 1/2, 0/2였다. 모델 적재를 제외한 Windows CPU 시간이며 표본 4장의 P95는 최댓값이다. 동시 실행한 다른 작업이 있어 Lambda 실행 시간으로 해석할 수 없다.

세 교체 조합이 모두 기존 정답 1건을 놓쳤다. 검출기만 바꾼 경우 다른 사진 1건을 맞혔고 1건에서 재판독 내용이 충돌한 `OCR_TEXT_CONFLICT`를 재현했다. 보류와 예외는 구별해서 집계했다. 오확정 0건만으로는 개선을 입증할 수 없고 세 조합 모두 배포 판정을 통과하지 못했다. 원본 집계는 `local_data/ocr-eval-633/pi-otc-633.json`에 있다.

### 운영 백업과 격리 검증

일반약 학습 산출물은 `local_data/aihub633/otc-run`의 `det`·`rec` 및 `inference` 아래에 있다. 전문약 시험은 별도 `pilot-run`에 있다. 운영 런타임과 같은 형태로 만든 일반약 CPU 시험 패키지는 `local_data/aihub633/otc-633-pilot-runtime.zip`이며 SHA-256은 `3ee7775e8ba45b0b1bcdebeecd781edbf21f6c3ae635247454ace07e8df1c82f`이다. 운영 함수 ZIP의 로더와 모의 S3로 이 파일을 검증하고 압축 해제한 결과 모델 파일 6개 모두 일치했다. 비 S3 요청은 건너뜀 1건, 처리 0건, DB와 외부 네트워크 호출 0건이었다. 실제 일반약 모델로 별도 합성 화면 3건을 처리했을 때 검출 8개 중 선택된 7개 영역의 한글·좌표와 배경 가림을 확인했다.

- 서울 리전 `inha-capstone-02-ocr`의 최근 실행은 `$LATEST`였다. 기존 게시 버전 1이 있고 이번에 새 버전을 만들지 않았다. Python 3.12, x86_64, ZIP, 4,096MB 메모리, 5,120MB 임시 공간, 300초, 레이어 0개, S3 입력 경로 `ocr-input/`을 콘솔에서 확인했다. 역할은 `SafeRole-inha-capstone-02`다.
- AWS CLI에서 자격증명을 찾지 못했다. 기존 함수와 런타임 ZIP의 SHA-256은 콘솔에 표시된 값과 각각 대조했고 비밀값을 제외한 설정을 따로 기록했다. 전체 설정 복원이나 CLI 접근 검증은 완료되지 않았다. 함수 ZIP 19개 파일 중 저장소와 8개가 동일하고 8개가 다르며 3개는 ZIP에만 있다.
- 합성 체크포인트를 3.2.2로 변환한 시험용 ZIP은 14,133개 항목 중 추론 파일 6개만 교체했다. Linux x86_64 라이브러리 헤더, 한국어 사전, 전처리·후처리 설정, 압축 무결성을 검사했다. 운영 함수의 로더와 모의 S3로 압축 해제 및 비 S3 기동 이벤트를 실행했다. 처리 0건, 건너뜀 1건, DB 호출 0건이었다. 별도 Windows CPU 추론에서 합성 이미지 3장의 6개 영역이 가림 처리 후 유지됐고 축소 좌표를 확인했다.
- 가림 입력 생성 이후 실제 Gemini와 식약처 API 호출, Linux Lambda 추론, 운영 인증, 저장, 알림, CloudWatch 검증은 하지 않았다. 운영 사진 전송·재고 변경은 없었다. 승인 자료로 훈련한 후에는 다른 제품과 조명·거리·포장 형태가 포함된 별도 실기기 표본 및 격리 Lambda 시험이 필요하다.

비공개 파일 위치는 `local_data/aihub633/backup`(백업), `local_data/paddle-ft/smoke1`(훈련 설정·이력·체크포인트), `local_data/paddle-ft/smoke322/inference`(재변환 결과), `local_data/ocr-eval-633`(평가), `local_data/aihub633/synthetic-paddle322-test-only.zip`(합성 시험 전용)이다. 합성 결과는 배포 대상에서 제외한다.

## 입력과 이용 범위

[AI-Hub 의약품, 화장품 패키징 OCR 데이터](https://www.aihub.or.kr/aihubdata/data/view.do?dataSetSn=633)에서 데이터 이용을 신청하고 해당 계정의 승인을 확인한다. [이용정책](https://www.aihub.or.kr/intrcn/guid/usagepolicy.do?currMenu=151&topMenu=105)과 [결과물 이용 안내](https://aihub.or.kr/aihubnews/faq/list.do?currMenu=146&topMenu=104)에 따라 학습 결과물을 공개할 때 데이터셋 명칭과 출처를 표시한다. 원천 이미지·라벨·가공본은 재배포하지 않는다. 로컬 자료는 Git이 제외하는 `local_data/` 아래 둔다. API 키는 공식 호스트에만 보내며 셸 인수, Git, 훈련 파일과 AWS 설정에 넣지 않는다.

아래 명령은 저장소 루트의 PowerShell 예시다. Python 3.12 환경을 학습과 평가용으로 따로 사용한다. 현재 PC에서는 NVIDIA CUDA를 사용할 수 없어 CPU로 실행했다. GPU 호스트는 [PaddlePaddle 설치 안내](https://www.paddlepaddle.org.cn/install/quick)에서 해당 CUDA와 호환되는 버전을 확인하고 `paddle.utils.run_check()` 통과 후에만 `--device gpu`를 사용한다.

```powershell
$tools = "ocr-lambda/training"
$work = "local_data/aihub633"
$train = ".\local_data\paddle-ft\train322\Scripts\python.exe"
$eval = ".\local_data\ocr-prod633\Scripts\python.exe"
$ops = ".\local_data\ocr312\Scripts\python.exe"
& $ops "$tools/download.py" --output $work
& $ops "$tools/download.py" --output $work --files 51046 51048 --probe
& $ops "$tools/download.py" --output $work --files 51046 51048 --extract
```

숫자는 [공식 파일 목록](https://api.aihub.or.kr/info/633.do)의 TL1·TS1 파일키다. TL2·TS2는 51047·51049, VL1·VS1은 51050·51051이다. 파일 번호에 의약품·화장품 구분 의미를 가정하지 않는다. 총 150GB 이상의 압축 자료를 받기 전에 tar, 조각 병합, 압축 해제, 결과물의 여유 공간을 단계별로 확인한다. 승인된 범위에서 필요한 파일만 조회한다.

[AI-Hub Shell](https://api.aihub.or.kr/api/aihubshell.do) 0.6과 같은 HTTPS 다운로드 경로를 사용한다. 중단 시 같은 명령을 다시 실행하면 부분 파일 뒤에서 이어받는다. 서버가 처음부터 재전송하면 기존 부분과 대조한다. tar에서 지정된 ZIP만 합치고 크기 및 CRC를 점검해 SHA-256을 기록한다. 이 해시는 최초 수신한 파일의 이후 변경을 확인하기 위한 값이다. 공급자 해시와 독립 대조한 값으로 해석하지 않는다.

## 분할과 학습

새 Windows 환경에서는 `python -m venv`로 위 세 경로를 생성한다. 모델 변환에는 운영과 같은 PaddlePaddle 3.2.2를 쓴다. 3.3.1에서 내보낸 검출기의 보간 배율이 64비트로 저장돼 운영의 32비트 속성 검사에서 실패했다. 임의로 그래프를 수정하지 않고 3.2.2에서 체크포인트를 다시 내보냈다. Linux Lambda와 Windows CPU는 바이너리가 다르다.

```powershell
git clone --branch v3.4.1 --single-branch --depth 1 https://github.com/PaddlePaddle/PaddleOCR.git local_data/paddle-ft/PaddleOCR
& $ops -m pip install -r ocr-lambda/requirements-dev.txt
& $eval -m pip install -r "$tools/requirements-eval.txt"
& $train -m pip install paddlepaddle==3.2.2 -r "$tools/requirements-train.txt"
& $train -m pip check
& $ops "$tools/prepare.py" --labels "$work/labels" --images "$work/images" --output "$work/prepared" --groups "$work/groups.csv" --dictionary local_data/ocr_models/rec/inference.yml
if ($LASTEXITCODE) { throw "훈련·검증·시험 자료 확인 필요" }
foreach ($model in "det","rec") {
    & $train "$tools/train.py" --model $model --source local_data/paddle-ft/PaddleOCR --weights local_data/paddle-ft --data "$work/prepared" --output "$work/run" --device cpu --batch 2 --epochs 20 --patience 4
    if ($LASTEXITCODE) { throw "체크포인트와 검증 이력 확인 필요" }
}
```

실제 TL1과 [공개 라벨 예시](https://www.aihub.or.kr/web-nas/aihub21/files/editor/2022/06/9e37e2fcb7134012ab1df004ecc8e470.png)의 두 구조를 지원한다. CSV 헤더는 `image,group`이다. 동일 제품의 서로 다른 면·거리·조명·포장 단위 사진을 한 그룹에 지정한다. 표를 생략하면 정규화한 제품명을 우선하고, 이름이 없을 때 검증 가능한 표준코드의 품목 부분을 사용한다. 중복이 의심되면 검토표로 묶는다. 그룹별로 약 8대 1대 1로 나누며 같은 픽셀이 서로 다른 그룹에 있으면 중단한다. 모든 자료를 분리한 뒤 목록과 `groups.tsv`를 고정한다. 데이터를 추가해 다시 분할한 시험 결과를 이전 결과와 직접 비교하지 않는다.

### CPU용 일반약 시험 재현

실제 수신한 TL1 라벨 43,565건 중 일반의약품은 11,932건, 전문의약품은 22,302건, 건강기능식품은 9,331건이었다. 전체 TS1 파일이 없어도 전송 중인 tar에서 바이트 오프셋 순으로 연결되는 ZIP 항목을 읽을 수 있다. `--pilot 128 --otc`는 일반약 분류 및 파일명이 일치하고 항목별 CRC가 맞는 사진만 별도 저장한다. 부분 파일의 검사 결과가 전체 원천 ZIP 검사를 대신하지 않는다. 원격 서버가 Range를 무시하면 재시도 때 앞부분도 네트워크로 다시 받는다.

검토표에서 Pi 정답 상표와 겹칠 가능성이 있는 사진 2장을 제외했다. 사각형이 성립하지 않는 1장과 EXIF 방향에 따라 라벨 크기와 실제 크기가 다른 1장을 추가 제외했다. 최종 124장을 제품군 기준으로 분리해 훈련 43군 97장, 검증 5군 14장, 시험 5군 13장을 확보했다. 검토표와 실제 훈련 자료는 로컬에만 둔다.

아래 명령은 기존 훈련 출력이 없는 작업 폴더를 전제로 한다. `pilot_sample.py`는 제품군과 문자 다양성을 고려해 훈련 자료를 축소하고 시험 목록은 원본과 동일하게 유지한다. 일반약은 전문약 체크포인트와 독립적으로 공식 초기 모델에서 시작한다.

```powershell
& $ops "$tools/download.py" --output $work --pilot 128 --otc
& $ops "$tools/prepare.py" --labels "$work/otc/labels" --images "$work/otc/images" --output "$work/otc-prepared" --groups "$work/otc-groups.csv" --dictionary local_data/ocr_models/rec/inference.yml
& $ops "$tools/pilot_sample.py" --source "$work/otc-prepared" --output "$work/otc-cpu" --det-train 24 --det-val 5 --rec-train 128 --rec-val 32
foreach ($model in "det","rec") {
    $batch = if ($model -eq "det") { 2 } else { 8 }
    & $train "$tools/train.py" --model $model --source local_data/paddle-ft/PaddleOCR --weights local_data/paddle-ft --data "$work/otc-cpu" --output "$work/otc-run" --device cpu --batch $batch --epochs 1 --patience 2
    if ($LASTEXITCODE) { throw "시범 학습 결과 확인 필요" }
}
```

`stats.json`에는 제외 사유·유효 영역 수·기울기·혼합 문자·작은 함량 표기 등을 집계한다. 상자·튜브·반사 여부나 상표 정답을 자동 생성하지 않는다. 제품명 위치와 포장 유형별 분석에는 검토한 보조 정답표가 필요하다.

공식 [검출기](https://www.paddleocr.ai/main/en/version3.x/module_usage/text_detection.html)와 [한국어 인식기](https://www.paddleocr.ai/main/en/version3.x/module_usage/text_recognition.html)의 학습용 초기 가중치를 해시로 확인한다. `run/{det,rec}/`에 `train.yml`, `inputs.json`, `history.json`, `checkpoints/`, `export.json`을 남긴다. 같은 인수에 `--resume`을 추가하면 마지막 완료 에포크에서 재개한다. `--export-only`는 학습이 끝난 경우에만 검증 최적 체크포인트를 `run/inference/{det,rec}/`로 변환한다. 중단 시 체크포인트와 검증 이력이 불일치하면 자동으로 이어가지 않는다.

## 고정 시험 자료와 실물 비교

기존 추론 파일은 검증한 운영 런타임 ZIP의 `models/{det,rec}` 폴더에서 가져온다. 학습한 체크포인트를 별도 경로로 다시 변환하려면 훈련 인수에 `--export-only --export-root <새 출력 폴더>`를 추가한다. 모델 학습 또는 시험 자료에 합성 데이터를 사용하면 아래 세 평가 명령에 각각 `--synthetic`을 붙인다. 결과에 합성 시험 여부를 남기고 운영 배포에서 제외한다.

```powershell
$common = @("--baseline", "local_data/ocr_models", "--candidate", "$work/run/inference")
& $eval "$tools/detection_eval.py" --detection-set "$work/prepared/det/test.txt" @common --output "$work/det.json"
& $eval "$tools/benchmark.py" --recognition-set "$work/prepared/rec/test.txt" @common --output "$work/rec.json"
& $eval "$tools/benchmark.py" --manifest local_data/ocr_eval/labels-633-reviewed.json --catalog local_data/ocr_eval/official.json @common --runtime-zip "$work/backup/function.zip" --runtime-sha256 f95a6ebf7e42f804b7e396651a22911e1d9049b0c5785c3f40b6c1261ad88572 --output "$work/pi.json"
```

검출은 꼭짓점 기준 IoU 0.5 이상을 일대일로 연결해 precision·recall·Hmean을 구한다. 인식은 정답 글자 영역의 CER·WER·완전 일치율을 측정한다. Pi 비교는 기존 정답표의 `image`, `sha256`, `item_seq`, `title`, `source`를 사용한다. 선택 항목은 픽셀 단위 `title_boxes` 배열, `dosage_form`, `strengths` 배열이다. 누락된 항목은 미측정으로 남긴다. 보류가 정답인 사진의 `item_seq`는 null이다.

`--candidate`를 빼면 기존 조합만 실행한다. 후보가 있으면 검출기와 인식기를 두 종류씩 교차해 네 조합을 비교한다. 첫 판독에서 가장 높은 순위의 제목과 최종 품목 확정을 별도로 기록한다. WER에는 OCR 조각 경계와 삽입도 반영된다. 시간은 모델 적재와 개별 처리 시간을 구분한다. 로컬 공식 품목 스냅샷을 사용하고 네트워크를 차단한다. 실시간 식약처 검색, Gemini 호출이나 운영 DB 저장을 시험한 결과와 구분한다.

## 운영 반영과 복구

운영 S3 실행 ZIP과 함수 ZIP은 각각 `backup/runtime.zip`, `backup/function.zip`에 보관한다. 기존 [Lambda ZIP 배포 형식](https://docs.aws.amazon.com/lambda/latest/dg/configuration-function-zip.html)을 유지한다. 모델을 고를 때 혼합 조합이 우수하면 해당 버전의 det·rec만 하나의 로컬 폴더로 모은다. `build`는 전처리·후처리·문자 사전과 Linux x86_64 라이브러리를 확인하고 기존 ZIP의 추론 파일 여섯 개만 교체한다.

```powershell
& $ops "$tools/release.py" build --backup "$work/backup" --models "$work/run/inference" --package "$work/candidate.zip"
```

현재 운영 Lambda에서 격리 추론을 실행하는 기능은 없다. 실제 운영과 분리한 Lambda에서 한글 추론, 가림 입력, API 인증, 식약처 매칭, S3와 DynamoDB 모의 계약을 검증하고 운영 기록이 발생하지 않았는지 확인한다. 이 단계 없이 운영 전환을 시도하지 않는다. 새 유료 자원을 자동 생성하지 않는다.

`release.py`의 `qualify()` 함수는 격리 시험에서 확인한 기록을 읽는다. 대상 데이터 번호 `dataset`, 합성 여부 `synthetic`, `runtime_sha256`, `function_sha256`, `report_sha256`과 실제로 통과한 검사항목을 담는다. 시험하지 않은 값을 채워 넣지 않는다. 코드가 별도로 네 조합 결과, 기존 정답 소실과 신규 오확정 유무, 제품명 완전 일치율 개선, 패키지 모델 해시와 비모델 파일 일치를 대조한다. 검증 기록 자체에 대한 독립 증명은 제공하지 않는다.

배포는 `release.py deploy --backup <백업 폴더> --package <후보 ZIP> --report <pi.json> --evidence <검증 JSON>`으로 실행한다. 복구는 같은 패키지와 백업 경로로 `release.py rollback --backup <백업 폴더> --package <후보 ZIP>`을 사용한다. 기존 배포판에 한정해 만든 도구로, SHA-256이 달라지면 재검토한다. S3 트리거와 겹치지 않는 새 키로만 올리고 최신 리비전의 런타임 키와 해시만 전환한다. 비밀 환경변수는 기록하지 않는다. 비 S3 시험 이벤트로 기동에 실패하면 같은 후보가 활성인 경우 원본으로 복구한다. 이 시험은 OCR 추론이나 제품 확정 시험을 대신하지 않는다.

import { createWorker, OEM, PSM, type Line } from 'tesseract.js';
import workerPath from 'tesseract.js/dist/worker.min.js?url';
import corePath from 'tesseract.js-core/tesseract-core-lstm.wasm.js?url';
import {
  extractPhotoMedicines,
  medicationOcrModelPath,
  photoNameColumn,
  type PhotoLine,
} from './prescriptionPhoto';

// 열 사이에 넓은 공백이 있는 OCR 줄을 각각의 셀로 나눈다.
function splitLine(line: Line): PhotoLine[] {
  if (!line.words.length)
    return [{ text: line.text, confidence: line.confidence, ...line.bbox }];
  const segments: PhotoLine[] = [];
  let segment: PhotoLine | undefined;
  const gap = Math.max(8, (line.bbox.y1 - line.bbox.y0) * 1.05);
  for (const word of line.words) {
    // 서로 다른 숫자 칸은 간격이 좁아도 원래 열 좌표를 유지한다.
    const adjacentNumbers =
      segment &&
      /^\d+(?:\.\d+)?$/.test(segment.text) &&
      /^\d+(?:\.\d+)?$/.test(word.text) &&
      word.bbox.x0 - segment.x1 > gap * 0.45;
    if (!segment || adjacentNumbers || word.bbox.x0 - segment.x1 > gap) {
      segment = {
        text: word.text,
        confidence: word.confidence,
        words: [word],
        ...word.bbox,
      };
      segments.push(segment);
    } else {
      segment.text += ` ${word.text}`;
      segment.words?.push(word);
      segment.confidence = Math.min(segment.confidence, word.confidence);
      segment.x1 = word.bbox.x1;
      segment.y0 = Math.min(segment.y0, word.bbox.y0);
      segment.y1 = Math.max(segment.y1, word.bbox.y1);
    }
  }
  return segments;
}

// 파일을 픽셀로 읽고 OCR과 취소에 필요한 브라우저 메모리만 사용한다.
export async function readPrescriptionPhoto(
  file: File,
  signal: AbortSignal,
  onReading: () => void,
) {
  signal.throwIfAborted();
  const canvas = document.createElement('canvas');
  const bitmap = await createImageBitmap(file);
  try {
    signal.throwIfAborted();
    const scale = Math.min(1.5, 2300 / Math.max(bitmap.width, bitmap.height));
    canvas.width = Math.max(1, Math.round(bitmap.width * scale));
    canvas.height = Math.max(1, Math.round(bitmap.height * scale));
    const context = canvas.getContext('2d');
    if (!context) throw new Error('OCR_IMAGE_UNAVAILABLE');
    context.fillStyle = '#fff';
    context.fillRect(0, 0, canvas.width, canvas.height);
    // 작은 인쇄 글씨를 확대할 때 획이 끊기지 않도록 고품질 보간을 사용한다.
    context.imageSmoothingQuality = 'high';
    context.drawImage(bitmap, 0, 0, canvas.width, canvas.height);
  } finally {
    bitmap.close();
  }
  // 초기화와 판독은 각각 오류·취소를 전달하며 OCR 원문을 기록하지 않는다.
  let interrupt!: (reason: unknown) => void;
  const failure = new Promise<never>(function captureInterrupt(
    _resolve,
    reject,
  ) {
    interrupt = reject;
  });
  const initialization = createWorker('kor+eng', OEM.LSTM_ONLY, {
    workerPath: new URL(workerPath, location.href).href,
    corePath: new URL(corePath, location.href).href,
    langPath: new URL(medicationOcrModelPath, location.href).href,
    workerBlobURL: false,
    cacheMethod: 'none',
    // OCR 엔진 오류의 원문 대신 고정 코드를 전달한다.
    errorHandler() {
      interrupt(new Error('OCR_FAILED'));
    },
  });
  // 닫힌 화면에 결과를 넘기지 않고 초기화가 늦게 끝나도 작업자를 종료한다.
  function abort() {
    interrupt(signal.reason);
  }
  signal.addEventListener('abort', abort, { once: true });
  try {
    signal.throwIfAborted();
    const worker = await Promise.race([initialization, failure]);
    // 전체 사진에서 열을 찾은 뒤 동일한 엔진으로 열만 다시 읽을 수 있다.
    async function recognize(image: HTMLCanvasElement, mode: PSM) {
      await Promise.race([
        worker.setParameters({ tessedit_pageseg_mode: mode }),
        failure,
      ]);
      signal.throwIfAborted();
      const result = await Promise.race([
        worker.recognize(image, {}, { blocks: true }),
        failure,
      ]);
      signal.throwIfAborted();
      return (result.data.blocks ?? []).flatMap(function blockLines(block) {
        return block.paragraphs.flatMap(function paragraphLines(paragraph) {
          return paragraph.lines.flatMap(splitLine);
        });
      });
    }
    onReading();
    const lines = await recognize(canvas, PSM.SPARSE_TEXT);
    const column = photoNameColumn(lines);
    if (!column) return [];
    const initial = extractPhotoMedicines(lines, column);
    const width = Math.min(column.right, canvas.width) - column.left;
    const height = canvas.height - column.top;
    if (width < 24 || height < 24) return initial;
    const section = document.createElement('canvas');
    section.width = width;
    section.height = height;
    const context = section.getContext('2d');
    if (!context) return initial;
    context.drawImage(canvas, -column.left, -column.top);
    try {
      const retry = (await recognize(section, PSM.SINGLE_BLOCK)).map(
        function mapColumn(line) {
          return {
            ...line,
            x0: line.x0 + column.left,
            x1: line.x1 + column.left,
            y0: line.y0 + column.top,
            y1: line.y1 + column.top,
          };
        },
      );
      const refined = extractPhotoMedicines(retry, column, lines);
      // 누락한 행을 복구했을 때만 열 판독 결과를 사용한다.
      function recognizedCount(items: typeof initial) {
        return items.filter(function hasName(item) {
          return item.name !== '';
        }).length;
      }
      const extraNames = recognizedCount(refined) - recognizedCount(initial);
      return extraNames > 0 ||
        (extraNames === 0 && refined.length > initial.length)
        ? refined
        : initial;
    } finally {
      section.width = 0;
      section.height = 0;
    }
  } finally {
    signal.removeEventListener('abort', abort);
    canvas.width = 0;
    canvas.height = 0;
    // 초기화 도중 취소한 경우 준비가 끝나는 즉시 작업자를 폐기한다.
    void initialization
      .then(function dispose(worker) {
        return worker.terminate();
      })
      .catch(function ignoreTerminationFailure() {
        // 종료 단계에서는 약품이나 이미지 정보를 기록하지 않는다.
      });
  }
}

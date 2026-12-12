import { tableRules, alignCells } from './photoGrid';
import { createWorker, OEM, PSM, type Line } from 'tesseract.js';
import workerPath from 'tesseract.js/dist/worker.min.js?url';
import corePath from 'tesseract.js-core/tesseract-core-lstm.wasm.js?url';
import {
  fillDirections,
  photoRows,
  reconcileRows,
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
    const { left, top, height: h } = column;
    const pixels = canvas
      .getContext('2d')
      ?.getImageData(0, 0, canvas.width, canvas.height);
    const rules = pixels
      ? tableRules(pixels.data, canvas.width, canvas.height, left, top, h)
      : [];
    const aligned = alignCells(lines, rules, left);
    const initial = photoRows(aligned, column);
    const bottom = Math.min(
      canvas.height,
      Math.max(
        top + 6 * h,
        ...initial.map(function end(r) {
          return r.line.y1 + 4 * h;
        }),
      ),
    );
    // 재판독한 영역의 좌표를 원본에 복원한 뒤 같은 경계선 보정을 적용한다.
    async function reread(
      x: number,
      right: number,
      mode: PSM,
      limit = canvas.height,
    ) {
      const x0 = Math.max(0, Math.floor(x)),
        y0 = Math.max(0, Math.floor(top - h * 0.5));
      const width = Math.min(right, canvas.width) - x0,
        height = limit - y0;
      if (width < 24 || height < 24) return [];
      const scale = Math.min(1.7, 2600 / Math.max(width, height));
      const section = document.createElement('canvas');
      section.width = Math.ceil(width * scale);
      section.height = Math.ceil(height * scale);
      try {
        const context = section.getContext('2d');
        if (!context) return [];
        context.imageSmoothingQuality = 'high';
        context.drawImage(
          canvas,
          x0,
          y0,
          width,
          height,
          0,
          0,
          section.width,
          section.height,
        );
        const result = await recognize(section, mode);
        return alignCells(
          result.map(function restore(line) {
            return {
              ...line,
              x0: x0 + (line.x0 * width) / section.width,
              x1: x0 + (line.x1 * width) / section.width,
              y0: y0 + (line.y0 * height) / section.height,
              y1: y0 + (line.y1 * height) / section.height,
            };
          }),
          rules,
          left,
        );
      } finally {
        section.width = 0;
        section.height = 0;
      }
    }
    // 표 왼쪽으로 밀린 첫 음절과 오른쪽 함량을 함께 포함한다.
    const padded = { ...column, left: Math.max(0, left - h * 1.5) };
    const retry = await reread(padded.left, column.right + h, PSM.SINGLE_BLOCK);
    const rows = reconcileRows(initial, photoRows(retry, padded), h);
    const first = fillDirections(rows, aligned, top, h);
    if (
      !first.some(function missing(item) {
        return item.name && (!item.dose || !item.frequency || !item.days);
      })
    )
      return first;
    // 제목과 이미 인식된 지시의 위치를 이용해 복약 안내만 확대한다.
    const hints = aligned.filter(function guide(c) {
      return (
        c.x0 > column.right &&
        /복약안내|투약량|횟수|일수|일분|씩/.test(c.text.replace(/\s/g, ''))
      );
    });
    const start = Math.max(
      column.right - h,
      Math.min(
        canvas.width * 0.58,
        ...hints.map(function edge(c) {
          return c.x0 - h;
        }),
      ),
    );
    const limit = Math.min(
      canvas.height,
      Math.max(
        bottom,
        ...rows.map(function end(r) {
          return r.line.y1 + 3 * h;
        }),
      ),
    );
    const extra = await reread(start, canvas.width, PSM.SPARSE_TEXT, limit);
    const second = fillDirections(
      rows,
      [
        ...aligned.filter(function keepHeader(c) {
          return c.y0 < top;
        }),
        ...extra,
      ],
      top,
      h,
    );
    return first.map(function complete(item, i) {
      const other = second[i];
      if (!other.dose || !other.frequency || !other.days) return item;
      if (
        (item.dose && item.dose !== other.dose) ||
        (item.frequency && item.frequency !== other.frequency) ||
        (item.days && item.days !== other.days)
      )
        return { name: item.name, strength: item.strength };
      return other;
    });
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

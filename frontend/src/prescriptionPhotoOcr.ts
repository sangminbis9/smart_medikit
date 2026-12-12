import { confirmedSchedule, guideCell } from './photoDirections';
import {
  detachedStrength,
  nameBoundary,
  capsuleCandidate,
  numericRowStarts,
  doseTable,
  tableValues,
} from './photoTable';
import {
  printedRows,
  missingGuide,
  titleBox,
  strengthBox,
  tableRules,
  alignCells,
} from './photoGrid';
import { createWorker, OEM, PSM, type Line } from 'tesseract.js';
import workerPath from 'tesseract.js/dist/worker.min.js?url';
import corePath from 'tesseract.js-core/tesseract-core-lstm.wasm.js?url';
import {
  verifiedStrength,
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
  // 단어 상자가 줄 밖으로 확장되면 제목 높이와 열 경계가 두 배로 커지는 것을 막는다.
  for (const segment of segments) {
    if (
      /^(?:의)?약품명$/.test(segment.text.replace(/\s/g, '')) ||
      (segment.y1 - segment.y0 > 1.35 * (line.bbox.y1 - line.bbox.y0) &&
        /투약량|복용량|캡[슐술슬줄즐]/.test(segment.text.replace(/\s/g, '')))
    ) {
      segment.y0 = line.bbox.y0;
      segment.y1 = line.bbox.y1;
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
    let lines = await recognize(canvas, PSM.SPARSE_TEXT);
    // 영수증 안내문과 옆 봉투가 표 제목과 합쳐지면 중앙 영역만 원래 좌표로 재판독한다.
    if (
      !doseTable(lines) &&
      !photoNameColumn(lines) &&
      canvas.height > canvas.width
    ) {
      const region = document.createElement('canvas');
      region.width = canvas.width;
      region.height = canvas.height;
      try {
        const ctx = region.getContext('2d');
        if (ctx) {
          const x = Math.floor(canvas.width * 0.155);
          const y = Math.floor(canvas.height * 0.285);
          const w = Math.floor(canvas.width * 0.76);
          const h = Math.round(canvas.height * 0.19);
          ctx.fillStyle = '#fff';
          ctx.fillRect(0, 0, canvas.width, canvas.height);
          ctx.drawImage(canvas, x, y, w, h, x, y, w, h);
          const image = ctx.getImageData(x, y, w, h);
          for (let i = 0; i < image.data.length; i += 4) {
            const value = Math.min(255, image.data[i + 1] * 1.6);
            image.data[i] = image.data[i + 1] = image.data[i + 2] = value;
          }
          ctx.putImageData(image, x, y);
          const retry = await recognize(region, PSM.SPARSE_TEXT);
          const detected = doseTable(retry);
          if (
            detected &&
            numericRowStarts(
              retry,
              detected.edges,
              detected.column.top,
              detected.column.height,
            ).length >= 2
          )
            lines = retry;
        }
      } finally {
        region.width = region.height = 0;
      }
    }
    // 배경이나 표 선 때문에 제목이 사라지면 고대비 사본에서 표 구조를 다시 찾는다.
    if (!doseTable(lines) && !photoNameColumn(lines)) {
      const mask = document.createElement('canvas');
      mask.width = canvas.width;
      mask.height = canvas.height;
      try {
        const ctx = mask.getContext('2d');
        if (ctx) {
          ctx.drawImage(canvas, 0, 0);
          const frame = ctx.getImageData(0, 0, mask.width, mask.height);
          for (let p = 0; p < frame.data.length; p += 4) {
            const v = frame.data[p + 1] < 125 ? 0 : 255;
            frame.data[p] = frame.data[p + 1] = frame.data[p + 2] = v;
          }
          ctx.putImageData(frame, 0, 0);
          lines = await recognize(mask, PSM.SPARSE_TEXT);
        }
      } finally {
        mask.width = 0;
        mask.height = 0;
      }
    }
    const table = doseTable(lines);
    if (table) {
      table.column.left = nameBoundary(lines, table);
      // 단어 상자가 두 행에 걸치면 중심 위치를 기준으로 원래 줄의 높이를 복원한다.
      const { height, top, right } = table.column;
      lines = lines.map((c) => {
        if (c.x0 >= right || c.y0 < top || c.y1 - c.y0 < height * 1.35)
          return c;
        const y0 = (c.y0 + c.y1 - height) / 2;
        return {
          ...c,
          originalY: [c.y0, c.y1] as [number, number],
          y0,
          y1: y0 + height,
        };
      });
    }
    const column = table?.column ?? photoNameColumn(lines);
    if (!column) return [];
    const { left, top, height: h } = column;
    const pixels = canvas
      .getContext('2d')
      ?.getImageData(0, 0, canvas.width, canvas.height);
    const rules =
      pixels && !table
        ? tableRules(pixels.data, canvas.width, canvas.height, left, top, h)
        : [];
    const aligned = alignCells(lines, rules, left);
    const source = table
      ? aligned.filter(function data(c) {
          return c.y0 >= top && c.y0 < top + h * 45 && c.x0 < column.right;
        })
      : aligned;
    const initial = photoRows(source, column);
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
    const retry = table
      ? []
      : await reread(padded.left, column.right + h, PSM.SINGLE_BLOCK);
    const rows = reconcileRows(initial, photoRows(retry, padded), h);

    // 작은 한 줄에 여백을 주고 원본 비율로 확대한다.
    async function single(
      left: number,
      top: number,
      right: number,
      bottom: number,
      scale: number,
    ) {
      const piece = document.createElement('canvas');
      const width = right - left,
        height = bottom - top;
      if (width < 4 || height < 4) return [];
      piece.width = Math.ceil(width * scale) + 32;
      piece.height = Math.ceil(height * scale) + 32;
      try {
        const ctx = piece.getContext('2d');
        if (!ctx) return [];
        ctx.fillStyle = '#fff';
        ctx.fillRect(0, 0, piece.width, piece.height);
        ctx.imageSmoothingQuality = 'high';
        ctx.drawImage(
          canvas,
          left,
          top,
          width,
          height,
          16,
          16,
          width * scale,
          height * scale,
        );
        return await recognize(piece, PSM.SINGLE_LINE);
      } finally {
        piece.width = 0;
        piece.height = 0;
      }
    }
    // 행이 통째로 빠지거나 첫 음절이 잘려도 원래 표의 좌우 여백을 기준으로 다시 읽는다.
    if (!table && pixels && rows.length >= 2) {
      const starts = rows
        .map(function x(r) {
          return r.line.x0;
        })
        .sort(function sort(a, b) {
          return a - b;
        });
      const anchor = starts[Math.floor((starts.length - 1) / 2)];
      const bands = rules.length
        ? rules.map(function id(_, i) {
            return i;
          })
        : rows.map(function id(_, i) {
            return i;
          });
      for (const band of bands.slice(0, 30)) {
        const current = rules.length
          ? rows.find(function inBand(r) {
              return r.line.band === band;
            })
          : rows[band];
        const guide = aligned.find(function firstText(c) {
          return (
            c.band === band &&
            c.x0 >= anchor - h * 0.6 &&
            c.x0 < anchor + h * 1.7 &&
            c.x1 - c.x0 > h * 2 &&
            c.y0 > top &&
            c.y1 - c.y0 > h * 0.55
          );
        });
        const line = current?.line ?? guide;
        if (!line) continue;
        const [a, b] = line.originalY ?? [line.y0, line.y1];
        const box = titleBox(pixels, anchor, (a + b) / 2, h, column.right);
        if (
          !box ||
          (current?.medicine.name &&
            line.x0 - box.inkStart < h * 0.4 &&
            !current.medicine.name.endsWith('캡슐'))
        )
          continue;
        const verified: string[] = [];
        for (const scale of [1.5, 2, 2.5]) {
          const read = await single(
            box.left,
            box.top,
            box.right,
            box.bottom,
            scale,
          );
          const candidate = {
            ...line,
            x0: box.inkStart,
            x1: box.right,
            text: read
              .map(function part(c) {
                return c.text;
              })
              .join(''),
            words: read.flatMap(function parts(c) {
              return c.words ?? [c];
            }),
            originalY: [box.top, box.bottom] as [number, number],
          };
          const next = photoRows([candidate], padded)[0];
          if (!next?.medicine.name) continue;
          const old = current?.medicine.name;
          if (
            old &&
            !(
              next.medicine.name.length === old.length + 1 &&
              next.medicine.name.endsWith(old)
            )
          )
            continue;
          if (verified.includes(next.medicine.name)) {
            if (current) {
              current.medicine.name = next.medicine.name;
              current.line = next.line;
            } else rows.push(next);
            break;
          }
          verified.push(next.medicine.name);
        }
      }
      rows.sort(function readingOrder(a, b) {
        return a.line.y0 - b.line.y0;
      });
    }
    // 표에서는 세 숫자 칸과 같은 높이에 있는 제품명을 한글 전용으로 교차 판독한다.
    if (table && pixels) {
      const boxes = printedRows(
        pixels,
        left,
        column.right,
        top,
        top + h * 45,
        h,
      ).filter(
        (b) =>
          b.x1 - b.x0 > h * 1.4 &&
          aligned.some(
            (c) =>
              c.x0 >= column.right &&
              c.x0 < table.edges[3] &&
              /^\d+(?:\.\d+)?$/.test(c.text.trim()) &&
              Math.abs(c.y0 - b.y0) < h * 0.6,
          ),
      );
      // 숫자 위치가 확실하면 이름이 빠지거나 두 행의 획이 붙어도 독립된 입력칸을 확보한다.
      const starts = numericRowStarts(aligned, table.edges, top, h);
      for (const y of starts) {
        const near = boxes.find((b) => Math.abs(b.y0 - y) < h * 0.58);
        if (!near) {
          const cropped = printedRows(
            pixels,
            left,
            column.right,
            y - h * 0.06,
            y + h * 1.05,
            h,
          ).find((b) => b.x1 - b.x0 > h * 1.4);
          if (cropped) boxes.push(cropped);
        }
        if (rows.some((r) => Math.abs(r.line.y0 - y) < h * 0.59)) continue;
        rows.push({
          line: {
            x0: left,
            x1: column.right,
            y0: y,
            y1: y + h,
            text: '',
            confidence: 0,
          },
          medicine: { name: '', strength: '' },
        });
      }
      if (boxes.length)
        await Promise.race([
          worker.reinitialize('kor', OEM.LSTM_ONLY),
          failure,
        ]);
      for (const box of boxes.slice(0, 30)) {
        const current = rows.find(
          (r) => Math.abs(r.line.y0 - box.y0) < h * 0.59,
        );
        if (current?.medicine.name && current.line.x0 - box.x0 < h * 0.35)
          continue;
        const seen = new Set<string>();
        const complete = new Map<string, (typeof rows)[number]>();
        let recovered = false;
        for (const scale of [1.5, 2, 1]) {
          const read = await single(
            box.x0 - 7,
            box.y0 - 4,
            box.x1 + 7,
            box.y1 + 4,
            scale,
          );
          const line = {
            ...box,
            text: read.map((c) => c.text).join(''),
            confidence: Math.min(...read.map((c) => c.confidence)),
            words: read.flatMap((c) => c.words ?? [c]),
          };
          let next = photoRows([line], column)[0];
          const capsule = capsuleCandidate(line);
          if (!next?.medicine.name && capsule)
            next = { line, medicine: { name: capsule.name, strength: '' } };
          if (!next?.medicine.name) continue;
          if (capsule?.suffix) complete.set(next.medicine.name, next);
          const name = next.medicine.name;
          if (
            current?.medicine.name &&
            !(
              name.endsWith(current.medicine.name) &&
              name.length === current.medicine.name.length + 1
            )
          )
            continue;
          if (seen.has(name)) {
            if (current) {
              current.line = line;
              current.medicine = next.medicine;
            } else rows.push(next);
            recovered = true;
            break;
          }
          seen.add(name);
        }
        // 함량이 붙은 긴 행은 마지막 한글과 숫자 사이의 공백을 찾아 이름만 다시 읽는다.
        if (!recovered && !current?.medicine.name && box.x1 - box.x0 > h * 4) {
          const candidates = [];
          let gap = 0;
          for (let x = box.x0; x < box.x1; x++) {
            let ink = 0;
            for (let y = box.y0; y < box.y1; y++)
              if (pixels.data[(y * pixels.width + x) * 4 + 1] < 135) ink++;
            if (ink < 2) gap++;
            else {
              const rest = box.x1 - x;
              if (gap >= h * 0.07 && rest > h * 1.5 && rest < h * 3.5)
                candidates.push(Math.round(x - gap / 2));
              gap = 0;
            }
          }
          candidates.sort(
            (a, b) =>
              Math.abs(box.x1 - a - 2.5 * h) - Math.abs(box.x1 - b - 2.5 * h),
          );
          for (const end of candidates.slice(0, 2)) {
            for (const scale of [1.5, 2]) {
              const read = await single(
                box.x0 - 5,
                box.y0 - 3,
                end,
                box.y1 + 3,
                scale,
              );
              const line = {
                ...box,
                text: read.map((c) => c.text).join(''),
                confidence: Math.min(...read.map((c) => c.confidence)),
                words: read.flatMap((c) => c.words ?? [c]),
              };
              let next = photoRows([line], column)[0];
              const capsule = capsuleCandidate(line);
              if (!next?.medicine.name && capsule)
                next = { line, medicine: { name: capsule.name, strength: '' } };
              if (!next?.medicine.name || next.medicine.strength) continue;
              const name = next.medicine.name;
              if (seen.has(name)) {
                const restored = complete.get(name) ?? next;
                if (current) {
                  current.line = restored.line;
                  current.medicine = restored.medicine;
                } else rows.push(restored);
                recovered = true;
                break;
              }
              seen.add(name);
            }
            if (recovered) break;
          }
        }
      }
      rows.sort((a, b) => a.line.y0 - b.line.y0);
    }
    const first = fillDirections(rows, table ? [] : aligned, top, h);
    const needsGuide =
      !table &&
      first.some(function missing(item) {
        return item.name && (!item.dose || !item.frequency || !item.days);
      });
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
    const extra = needsGuide
      ? await reread(start, canvas.width, PSM.SPARSE_TEXT, limit)
      : [];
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
    const results = first.map(function complete(item, i) {
      const other = second[i];
      if (!other.dose || !other.frequency || !other.days) return item;
      if (
        (item.dose && item.dose !== other.dose) ||
        (item.frequency && item.frequency !== other.frequency) ||
        (item.days && item.days !== other.days)
      )
        return {
          ...item,
          dose: undefined,
          frequency: undefined,
          days: undefined,
        };
      return other;
    });
    let koreanOnly = false;
    // 정렬된 복약 열에서 글자가 깨진 셀만 한 줄 판독한다. 보관 행은 대상에서 제외한다.
    for (const [i, row] of rows.entries()) {
      const item = results[i];
      if (table || !item.name || (item.dose && item.days && item.frequency))
        continue;
      const cell =
        (pixels &&
          missingGuide(pixels, row.line, aligned, rules, left, start, h)) ??
        guideCell(row.line, aligned, start, h) ??
        guideCell(
          row.line,
          [
            ...extra,
            ...aligned.filter(function reference(c) {
              return c.band !== row.line.band;
            }),
          ],
          start,
          h,
        );
      if (!cell) continue;
      if (!koreanOnly) {
        await Promise.race([
          worker.reinitialize('kor', OEM.LSTM_ONLY),
          failure,
        ]);
        koreanOnly = true;
      }
      const [y0, y1] = cell.originalY ?? [cell.y0, cell.y1];
      // 서로 다른 배율에서 완전한 지시가 두 번 일치할 때만 복원한다.
      const readings: typeof results = [];
      const texts: string[] = [];
      for (const scale of [1.5, 2, 2.5, 3]) {
        const read = await single(
          cell.x0 - 4,
          y0 - 4,
          cell.x1 + 4,
          y1 + 4,
          scale,
        );
        const text = read
          .map(function part(c) {
            return c.text;
          })
          .join('');
        texts.push(text);
        const [candidate] = fillDirections([row], [{ ...cell, text }], top, h);
        if (candidate.dose && candidate.frequency && candidate.days)
          readings.push(candidate);
        if (readings.length === 2) break;
      }
      const schedule = confirmedSchedule(texts);
      if (
        !schedule.days ||
        !schedule.frequency ||
        (item.frequency && item.frequency !== schedule.frequency) ||
        (item.days && item.days !== schedule.days)
      )
        continue;
      results[i] = { ...item, ...schedule };
      if (
        readings.length === 2 &&
        readings.every(function agrees(r) {
          return (
            r.frequency === schedule.frequency &&
            r.days === schedule.days &&
            r.dose === readings[0].dose
          );
        }) &&
        (!item.dose || item.dose === readings[0].dose)
      )
        results[i].dose = readings[0].dose;
    }
    // 한글 판독을 모두 끝낸 뒤 숫자가 인쇄된 행의 함량 부분만 영어로 확인한다.
    let english = false;
    if (table && rows.length) {
      const { edges } = table;
      const names = rows.map(function position(r) {
        return r.line;
      });
      const cells = lines.filter(function body(c) {
        return c.y0 >= top;
      });
      const initialValues = tableValues(names, cells, edges, h);
      const last = names[names.length - 1].y0 + h * 0.8;
      await Promise.race([worker.reinitialize('eng', OEM.LSTM_ONLY), failure]);
      english = true;
      for (let k = 0; k < 3; k++) {
        if (
          initialValues.every(function present(v) {
            return !!v[k];
          })
        )
          continue;
        const x0 = Math.floor(edges[k] + h * 0.18),
          x1 = Math.min(canvas.width, Math.ceil(edges[k + 1]));
        // 빠진 숫자는 열을 여러 배율로 읽어 같은 행에서 반복된 값만 채운다.
        const votes = names.map(function empty() {
          return new Map<string, number>();
        });
        for (const scale of [1, 1.5, 2.5, 3]) {
          const found: PhotoLine[] = [];
          const crop = document.createElement('canvas');
          crop.width = Math.ceil((x1 - x0) * scale) + 32;
          crop.height = Math.ceil((last - top) * scale) + 32;
          try {
            const ctx = crop.getContext('2d');
            if (!ctx) continue;
            ctx.fillStyle = '#fff';
            ctx.fillRect(0, 0, crop.width, crop.height);
            ctx.imageSmoothingQuality = 'high';
            ctx.drawImage(
              canvas,
              x0,
              top,
              x1 - x0,
              last - top,
              16,
              16,
              (x1 - x0) * scale,
              (last - top) * scale,
            );
            const retryCells = await recognize(crop, PSM.SINGLE_BLOCK);
            for (const c of retryCells)
              found.push({
                ...c,
                x0: x0 + (c.x0 - 16) / scale,
                x1: x0 + (c.x1 - 16) / scale,
                y0: top + (c.y0 - 16) / scale,
                y1: top + (c.y1 - 16) / scale,
              });
          } finally {
            crop.width = 0;
            crop.height = 0;
          }
          const pass = tableValues(names, found, edges, h);
          for (const [i, v] of pass.entries()) {
            const n = v[k];
            if (n) votes[i].set(n, (votes[i].get(n) ?? 0) + 1);
          }
        }
        for (const [i, map] of votes.entries()) {
          const best = [...map].filter(function repeated(entry) {
            return entry[1] >= 2;
          });
          if (
            best.length === 1 &&
            (!initialValues[i][k] || initialValues[i][k] === best[0][0])
          )
            initialValues[i][k] = best[0][0];
          else if (best.length) initialValues[i][k] = undefined;
        }
      }
      // 숫자가 빠진 열은 세로로 나열된 숫자를 개별 이미지로 잘라 확인한다.
      if (pixels)
        for (const k of [0, 1, 2]) {
          if (!initialValues.some((v) => !v[k])) continue;
          const boxes = printedRows(
            pixels,
            edges[k],
            edges[k + 1],
            top,
            last + h * 0.12,
            h,
          );
          for (const [i, line] of names.entries()) {
            if (initialValues[i][k]) continue;
            const matched = boxes.filter(
              (b) => Math.abs(b.y0 - line.y0) < h * 0.55,
            );
            if (matched.length !== 1) continue;
            const box = matched[0],
              seen = new Set<string>();
            let n = 0;
            for (const scale of [1, 1.5, 2]) {
              const read = await single(
                box.x0 - 5,
                box.y0 - 5,
                box.x1 + 5,
                box.y1 + 5,
                scale,
              );
              if (
                read.length === 1 &&
                read[0].confidence >= 75 &&
                (k === 0
                  ? /^(?:0|[1-9]\d*)(?:\.\d+)?$/
                  : /^[1-9]\d{0,2}$/
                ).test(read[0].text.trim()) &&
                Number(read[0].text) > 0
              ) {
                seen.add(read[0].text.trim());
                n++;
              }
            }
            if (n >= 2 && seen.size === 1) initialValues[i][k] = [...seen][0];
          }
        }
      const values = initialValues;
      for (const [i, item] of results.entries()) {
        const [dose, count, days] = values[i];
        if (dose) item.dose = dose + (item.name.match(/(정|캡슐)$/)?.[1] ?? '');
        if (count) item.frequency = Number(count);
        if (days) item.days = Number(days);
      }
    }
    if (pixels)
      for (const [i, row] of rows.entries()) {
        const item = results[i];
        if (!item.name || item.strength) continue;
        const suffix = row.line.text
          .normalize('NFKC')
          .replace(/\s/g, '')
          .slice(item.name.length);
        if (!/^\d/.test(suffix)) continue;
        // 원래 행에서 분리된 함량은 이름 재판독의 숫자와 일치할 때만 채택한다.
        if (table) {
          const unit = detachedStrength(row.line, source);
          if (unit)
            item.strength = verifiedStrength(
              unit.text,
              unit.confidence,
              suffix,
            );
          if (item.strength) continue;
        }
        for (const alternative of [0, 1, 2]) {
          const box = strengthBox(
            pixels,
            row.line,
            item.name.length,
            alternative,
          );
          if (!box) continue;
          if (!english) {
            await Promise.race([
              worker.reinitialize('eng', OEM.LSTM_ONLY),
              failure,
            ]);
            english = true;
          }
          const read = await single(
            box.left,
            box.top,
            box.right,
            box.bottom,
            2,
          );
          if (read.length === 1)
            item.strength = verifiedStrength(
              read[0].text,
              read[0].confidence,
              suffix,
            );
          if (
            !item.strength &&
            table &&
            read.length === 1 &&
            /(?:정|캡슐)$/.test(item.name)
          ) {
            const partial = read[0].text
              .replace(/\s/g, '')
              .match(/^(\d+(?:\.\d+)?)m$/i);
            if (
              partial &&
              read[0].confidence >= 85 &&
              suffix.startsWith(partial[1]) &&
              Number(partial[1]) > 0 &&
              box.right >= row.line.x1 - 4
            ) {
              item.strength = partial[1] + 'mg';
              item.inferredStrength = true;
            }
          }
          if (item.strength) break;
        }
      }
    return results;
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

import { readDirections, type Directions } from './photoDirections';
export type PhotoMedicine = Directions & { name: string; strength: string };

export const medicationOcrModelPath = '/medication-ocr/v1';

export type PhotoLine = {
  text: string;
  confidence: number;
  x0: number;
  y0: number;
  x1: number;
  y1: number;
  words?: { text: string; confidence: number }[];
};

const forms =
  '장용캡슐|서방캡슐|캡슐|캡슬|캅셀|시럽|현탁액|점안액|점이액|점비액|내복액|과립|연고|크림|패취|패치|흡입제|정|액|겔|산';
const medicineStart = new RegExp(
  `^([가-힣a-z][가-힣a-z0-9-]{1,60}?(?:${forms}))(?=\\d|[^가-힣a-z]|$)`,
  'i',
);
const amount = '(?:[0-9]+(?:\\.[0-9]+)?)';
const unit = '(?:밀리그램|마이크로그램|그람|밀리리터|mcg|[μµ]g|mg|ml|iu|g|%)';
const strengthPattern = new RegExp(
  `^${amount}(?:${unit})?(?:(?:/|·)${amount}(?:${unit})?)*${unit}(?![a-z가-힣])`,
  'i',
);

// 뒤에 붙은 불분명한 숫자가 이미 읽은 이름의 신뢰도를 낮추지 않게 한다.
function nameConfidence(line: PhotoLine, name: string): number {
  if (!line.words?.length) return line.confidence;
  let characters = 0;
  let confidence = 100;
  for (const word of line.words) {
    const text = word.text.normalize('NFKC').replace(/\s+/g, '');
    characters += text.length;
    confidence = Math.min(confidence, word.confidence);
    if (characters >= name.length) return confidence;
  }
  return line.confidence;
}

// 기존 약봉투 OCR과 같이 이름 열의 좌우와 머리말 아래 범위를 찾는다.
export function photoNameColumn(lines: PhotoLine[]) {
  const header = lines.find(function isHeader(line) {
    return /^(?:약품명|약명|제품명|약품이름|의약품명)(?:[/·]?성분(?:명)?|및성분|\(성분(?:명)?\))?$/.test(
      line.text.normalize('NFKC').replace(/\s+/g, ''),
    );
  });
  // 열 제목을 읽지 못하면 환자와 관련된 머리말을 약 이름으로 가져올 수 있다.
  if (!header) return null;
  const height = Math.max(1, header.y1 - header.y0);
  let right = header.x1 + height * 6;
  for (const line of lines) {
    if (
      line.x0 >= header.x1 &&
      Math.abs(line.y0 - header.y0) <= height &&
      /복약|투약|횟수|일수/.test(line.text)
    )
      right = Math.min(right, line.x0);
  }
  return {
    left: Math.max(0, header.x0 - height * 6),
    top: header.y1,
    right,
    height,
  };
}

// 찾은 약품명 열에서 약 이름과 온전한 함량만 기존 등록 형식으로 가져온다.
export function extractPhotoMedicines(
  lines: PhotoLine[],
  column = photoNameColumn(lines),
  source = lines,
): PhotoMedicine[] {
  if (!column) return [];
  const { left, top, right, height } = column;
  const candidates: { line: PhotoLine; medicine: PhotoMedicine }[] = [];
  for (const line of lines) {
    if (line.y0 < top || line.x0 < left || line.x0 >= right) continue;
    const text = line.text
      .normalize('NFKC')
      .trim()
      .replace(/^(?:\((?:한|비|비급여|급여)\)\s*)|^(?:[•●▪]\s*)/, '');
    // 제형 뒤 숫자와 기호만 함량으로 해석하고 안내 문장에는 약 이름을 붙이지 않는다.
    const nameLabel = text.split(/(?:\[|（|\()/, 1)[0];
    const compact = nameLabel.replace(/\s+/g, '');
    const name = compact.match(medicineStart)?.[1];
    if (!name || !/[가-힣]/.test(name)) continue;
    const rest = compact.slice(name.length);
    const truncated = /\.{2,}|…|\.$/.test(rest);
    const strength = rest.match(strengthPattern)?.[0] ?? '';
    if (rest && !truncated && !/^\d/.test(rest)) continue;
    const confidence = nameConfidence(line, name);
    // 제품명이 온전하면 남기고 제형이나 함량 판독이 불명확한 부분만 비운다.
    const medicine =
      confidence < 65
        ? { name: '', strength: '' }
        : {
            name: name.replace(/캡슬$/, '캡슐'),
            strength:
              rest === strength && line.confidence >= 65 ? strength : '',
          };
    candidates.push({ line, medicine });
  }
  // 제품의 왼쪽 경계가 반복되는 열을 우선해 다른 표의 항목이 섞이지 않게 한다.
  const sorted = candidates.sort(function readingOrder(a, b) {
    return a.line.y0 - b.line.y0 || a.line.x0 - b.line.x0;
  });
  const selected =
    sorted.length > 1
      ? sorted.reduce<typeof sorted>(function selectColumn(best, anchor) {
          const group = sorted.filter(function aligned(candidate) {
            const rowHeight = Math.max(
              height,
              anchor.line.y1 - anchor.line.y0,
              candidate.line.y1 - candidate.line.y0,
            );
            return (
              Math.abs(candidate.line.x0 - anchor.line.x0) <= rowHeight * 1.4
            );
          });
          return group.length > best.length ? group : best;
        }, [])
      : sorted;
  const directions = readDirections(
    source,
    selected.map(function position(entry) {
      return entry.line;
    }),
    top,
    height,
  );
  return selected.map(function readMedicine(entry, i) {
    if (!entry.medicine.name) return entry.medicine;
    const result = { ...entry.medicine, ...directions[i] };
    // 숫자만 있는 표에서는 약품명에 명시된 정·캡슐만 단위로 붙인다.
    const form = result.name.match(/(정|캡슐)$/)?.[1];
    if (form && result.dose && /^\d+(?:\.\d+)?$/.test(result.dose))
      result.dose += form;
    return result;
  });
}

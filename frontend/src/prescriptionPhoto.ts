import { readDirections, type Directions } from './photoDirections';
export type PhotoMedicine = Directions & {
  name: string;
  strength: string;
  inferredStrength?: boolean;
};

export const medicationOcrModelPath = '/medication-ocr/v1';

export type PhotoLine = {
  text: string;
  confidence: number;
  x0: number;
  y0: number;
  x1: number;
  y1: number;
  band?: number;
  originalY?: [number, number];
  words?: { text: string; confidence: number }[];
};

const forms =
  '장용캡슐|서방캡슐|캡슐|캡슬|캡술|캡줄|캡즐|캅셀|시럽|현탁액|점안액|점이액|점비액|내복액|과립|연고|크림|패취|패치|흡입제|정|액|겔|산';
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

// 색·형태·성상을 설명하는 행은 제형으로 끝나도 제품명이 아니다.
const appearance =
  /(?:흰색|백색|미백색|유백색|황색|분홍색|갈색|청색|적색|주황색|녹색|보라색|회색|무색|노란색|노랑색|빨간색|파란색|연두색|주홍색|흑색|검은색|하얀색|색상의|불투명|투명한|원형|타원형|장방형|삼각형|사각형|모양의|성상|필름코팅된|내용물이든|경질캡슐제)/;

// 한 글자가 따로 분리된 경우 같은 높이의 바로 옆 한글 조각만 합친다.
function joinPrefix(line: PhotoLine, lines: PhotoLine[], left: number) {
  const h = line.y1 - line.y0;
  const prefix = lines.filter(function adjacent(prev) {
    return (
      prev.x0 >= left - h &&
      prev.x1 <= line.x0 &&
      line.x0 - prev.x1 < h * 0.65 &&
      prev.band === line.band &&
      Math.abs(prev.y0 - line.y0) < h * 0.4 &&
      prev.confidence >= 65 &&
      /^[가-힣]$/.test(prev.text.trim())
    );
  });
  if (prefix.length !== 1) return line;
  return {
    ...line,
    text: prefix[0].text.trim() + line.text,
    x0: prefix[0].x0,
    words: [prefix[0], ...(line.words ?? [line])],
  };
}

// 찾은 약품명 열에서 약 이름과 온전한 함량만 기존 등록 형식으로 가져온다.
export function photoRows(lines: PhotoLine[], column = photoNameColumn(lines)) {
  if (!column) return [];
  const { left, top, right, height } = column;
  const candidates: { line: PhotoLine; medicine: PhotoMedicine }[] = [];
  for (const raw of lines) {
    const line = joinPrefix(raw, lines, left);
    if (line.y0 < top || raw.x0 < left || line.x0 >= right) continue;
    const text = line.text
      .normalize('NFKC')
      .trim()
      .replace(/^(?:\((?:한|비|비급여|급여)\)\s*)|^(?:[•●▪]\s*)/, '');
    // 제형 뒤 숫자와 기호만 함량으로 해석하고 안내 문장에는 약 이름을 붙이지 않는다.
    const nameLabel = text.split(/(?:\[|（|\()/, 1)[0];
    const compact = nameLabel.replace(/\s+/g, '');
    if (appearance.test(compact)) continue;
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
            name: name.replace(/캡[슬술줄즐]$/, '캡슐'),
            strength:
              (rest === strength ||
                (strength &&
                  nameLabel.replace(/\s+$/, '').split(/\s+/)[0] ===
                    name + strength)) &&
              line.confidence >= 65
                ? strength
                : '',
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
  return selected;
}

// 재판독에서 실제로 읽힌 접두 글자만 복원하며 제품명 사전으로 추측하지 않는다.
export function reconcileRows(
  initial: ReturnType<typeof photoRows>,
  retry: ReturnType<typeof photoRows>,
  height: number,
) {
  const merged = initial.slice();
  for (const next of retry) {
    if (!next.medicine.name) continue;
    const idx = merged.findIndex(function same(row) {
      return (
        row.line.band === next.line.band &&
        Math.abs(row.line.y0 - next.line.y0) < height * 0.75
      );
    });
    if (idx < 0) {
      if (
        !merged.some(function occupied(row) {
          return (
            row.line.band !== undefined && row.line.band === next.line.band
          );
        })
      )
        merged.push(next);
      continue;
    }
    const old = merged[idx];
    const a = old.medicine.name,
      b = next.medicine.name;
    const recovered =
      b.length === a.length + 1 &&
      b.endsWith(a) &&
      next.line.x0 < old.line.x0 - height * 0.25 &&
      next.line.x0 >= old.line.x0 - height * 1.6;
    if (
      !a ||
      recovered ||
      (a === b && !old.medicine.strength && next.medicine.strength)
    ) {
      merged[idx] = {
        line: next.line,
        medicine: {
          name: b,
          strength: next.medicine.strength || old.medicine.strength,
        },
      };
    }
  }
  return merged.sort(function order(a, b) {
    return a.line.y0 - b.line.y0;
  });
}

// 약품명과 복약 안내를 같은 행으로 연결한다.
export function extractPhotoMedicines(
  lines: PhotoLine[],
  column = photoNameColumn(lines),
  source = lines,
): PhotoMedicine[] {
  if (!column) return [];
  return fillDirections(
    photoRows(lines, column),
    source,
    column.top,
    column.height,
  );
}

// 복용 지시의 단위가 생략된 경우 명시된 제형만 사용한다.
export function fillDirections(
  selected: ReturnType<typeof photoRows>,
  source: PhotoLine[],
  top: number,
  height: number,
): PhotoMedicine[] {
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

// 단위가 실제로 판독되고 앞서 읽은 숫자와 일치할 때만 함량을 채운다.
export function verifiedStrength(
  raw: string,
  confidence: number,
  evidence: string,
) {
  const text = raw.normalize('NFKC').replace(/\s/g, '');
  const match = text.match(/^(\d+(?:\.\d+)?)(mg|mcg|ml|g|μg|iu|%)$/i);
  if (
    !match ||
    confidence < 75 ||
    !evidence.startsWith(match[1]) ||
    Number(match[1]) <= 0
  )
    return '';
  if (evidence[match[1].length] === '.') return '';
  return match[1] + match[2].toLowerCase();
}

// 복구가 끝난 최종 이름으로 메모를 생성하고 추정한 단위를 표시한다.
export function photoNotes(items: PhotoMedicine[]) {
  return items
    .flatMap(function directions(item, index) {
      if (!item.name.trim() && !item.dose && !item.frequency && !item.days)
        return [];
      const title = item.name.trim() || index + 1 + '번째 약 이름 확인 필요';
      const info = [
        item.frequency ? '하루 ' + item.frequency + '회' : '횟수 확인 필요',
        item.days ? item.days + '일분' : '일수 확인 필요',
        item.inferredStrength &&
          '함량 단위 추정(' + item.strength + ') · 원본 확인 필요',
      ].filter(Boolean);
      return [title + ' · ' + info.join(' · ')];
    })
    .join('\n');
}

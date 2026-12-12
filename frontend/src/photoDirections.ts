import type { PhotoLine } from './prescriptionPhoto';

export type Directions = { dose?: string; frequency?: number; days?: number };

// 글자 크기가 다른 셀도 중심을 기준으로 대조한다.
function x(cell: PhotoLine) {
  return (cell.x0 + cell.x1) / 2;
}
// 약봉투가 살짝 기울어져도 가까운 행을 찾는다.
function y(cell: PhotoLine) {
  return (cell.y0 + cell.y1) / 2;
}

const storage =
  /실온|상온|냉장|냉동|차광|보관|온도|°|도씨|^도$|\d\s*도|[~〜∼–—-]/i;
const numberCell = /^(?:0|[1-9]\d*)(?:\.\d+)?$/;
const phrase =
  /(?<![\d.,/+-])(\d+(?:\.\d+)?)(정|캡[슐슬술]|캡셀|포|알|mL|병|개)씩?(?:하루|1일)?([1-9]\d?)회([1-9]\d{0,2})일(?:분|수)?(?!\d)/gi;

// 약품명 재판독 시에도 원본의 오른쪽 열을 사용한다.
export function readDirections(
  lines: PhotoLine[],
  rows: PhotoLine[],
  top: number,
  height: number,
): Directions[] {
  const cells = lines.map(function normalize(line) {
    return { ...line, text: line.text.normalize('NFKC').trim() };
  });
  const headers = cells.filter(function header(c) {
    return Math.abs(c.y1 - top) <= height * 1.6 && c.y0 < top;
  });
  const labels = [
    /^(?:1회)?(?:투약량|복용량|용량)$/,
    /^(?:1일)?(?:투약|복용)?횟수$/,
    /^(?:총)?(?:투약|복용)?일(?:수|분)$/,
  ];
  const anchors = labels.map(function locate(pattern) {
    return headers.find(function matches(c) {
      return pattern.test(c.text.replace(/\s/g, ''));
    });
  });
  const groups = rows.map(function empty(): PhotoLine[] {
    return [];
  });
  for (const c of cells) {
    if (c.y0 < top) continue;
    let best = -1,
      distance = Infinity;
    for (const [i, row] of rows.entries()) {
      if (c.band !== row.band) continue;
      if (c.x0 <= row.x0 || c.x0 < row.x1) continue;
      const delta = Math.abs(y(c) - y(row));
      if (
        delta <= Math.max(height, row.y1 - row.y0) * 1.35 &&
        delta < distance
      ) {
        best = i;
        distance = delta;
      }
    }
    if (best >= 0) groups[best].push(c);
  }
  // 1회량·하루 횟수·일수 순으로 읽되 독립된 제목이 있으면 열 위치를 우선한다.
  return groups.map(function parse(group, index) {
    const row = rows[index];
    const candidates: Directions[] = [];
    const digits: PhotoLine[] = [];
    const ordered = group.sort(function leftFirst(a, b) {
      return a.x0 - b.x0;
    });
    for (const start of [row, ...ordered]) {
      // 소수점 앞뒤가 나뉘면 뒤쪽 숫자만 독립된 복용량으로 읽지 않는다.
      if (
        ordered.some(function decimal(prev) {
          return (
            prev.x1 <= start.x0 &&
            start.x0 - prev.x1 < height &&
            Math.abs(y(prev) - y(start)) < height * 0.6 &&
            /[.,]$/.test(prev.text)
          );
        })
      )
        continue;
      // 보관 문구가 같은 셀 뒤에 붙어 있어도 앞의 완전한 지시는 보존한다.
      const band = ordered.filter(function aligned(c) {
        return c.x0 > start.x0 && Math.abs(y(c) - y(start)) < height * 0.65;
      });
      const text = [start, ...band]
        .map(function label(c) {
          return c.text;
        })
        .join(' ')
        .replace(/(?<!\d)\s+|\s+(?!\d)/g, '');
      for (const match of text.split(storage, 1)[0].matchAll(phrase)) {
        if (Number(match[1]) > 0)
          candidates.push({
            dose: match[1] + match[2].replace(/^캡[슬술]$/, '캡슐'),
            frequency: Number(match[3]),
            days: Number(match[4]),
          });
      }
    }
    // 같은 행의 온도 범위가 여러 OCR 조각으로 나뉘어도 숫자 열로 사용하지 않는다.
    for (const c of ordered) {
      if (c.confidence < 60 || storage.test(c.text)) continue;
      const parts = c.text.split(/[\s|/]+/);
      if (
        !parts.every(function numeric(p) {
          return numberCell.test(p) && Number(p) > 0;
        })
      )
        continue;
      if (
        ordered.some(function temperature(other) {
          return (
            Math.abs(y(other) - y(c)) < height * 0.6 &&
            storage.test(other.text) &&
            Math.max(other.x0 - c.x1, c.x0 - other.x1) < height * 4
          );
        })
      )
        continue;
      if (parts.length === 1) digits.push(c);
      if (
        parts.length === 3 &&
        /^[1-9]\d?$/.test(parts[1]) &&
        /^[1-9]\d{0,2}$/.test(parts[2])
      )
        candidates.push({
          dose: parts[0],
          frequency: Number(parts[1]),
          days: Number(parts[2]),
        });
    }
    const triple =
      digits.length === 3 &&
      Math.max(...digits.map(y)) - Math.min(...digits.map(y)) < height * 0.75;
    const values = anchors.map(function value(anchor, i) {
      if (!anchor) return triple ? digits[i] : undefined;
      const matches = digits.filter(function under(c) {
        return (
          Math.abs(x(c) - x(anchor)) <=
            Math.max(height * 1.5, (anchor.x1 - anchor.x0) / 2) &&
          !anchors.some(function closer(other) {
            return (
              other &&
              other !== anchor &&
              Math.abs(x(c) - x(other)) <= Math.abs(x(c) - x(anchor))
            );
          })
        );
      });
      return matches.length === 1 ? matches[0] : undefined;
    });
    const [dose, count, days] = values;
    const numeric: Directions = {};
    if (dose && dose !== count && dose !== days) numeric.dose = dose.text;
    if (count && count !== days && /^[1-9]\d?$/.test(count.text))
      numeric.frequency = Number(count.text);
    if (days && /^[1-9]\d{0,2}$/.test(days.text))
      numeric.days = Number(days.text);
    if (Object.keys(numeric).length) candidates.push(numeric);
    const first = candidates[0] ?? {};
    return candidates.every(function consistent(c) {
      return (
        c.dose === first.dose &&
        c.frequency === first.frequency &&
        c.days === first.days
      );
    })
      ? first
      : {};
  });
}

// 제형이 깨져도 같은 행에서 반복 확인된 횟수와 일수는 보존한다.
export function confirmedSchedule(readings: string[]): Directions {
  const pairs = new Set<string>();
  let count = 0;
  for (const reading of readings) {
    const text = reading.normalize('NFKC').replace(/\s/g, '');
    if (storage.test(text) || text.split('회').length !== 2) continue;
    const match = text.match(
      /(?<![\d.,])([1-9]\d?)회([1-9]\d{0,2})일(?:분|수)?$/,
    );
    if (!match) continue;
    pairs.add(match[1] + ',' + match[2]);
    count++;
  }
  if (count < 2 || pairs.size !== 1) return {};
  const [frequency, days] = [...pairs][0].split(',').map(Number);
  return { frequency, days };
}

// 행 안에서 분리된 지시 조각을 합치고 보관 문구와 이웃 행은 제외한다.
export function guideCell(
  row: PhotoLine,
  lines: PhotoLine[],
  start: number,
  h: number,
) {
  const guides = lines.filter(function known(c) {
    return (
      c.x0 >= start && /회\s*\d+\s*일/.test(c.text) && !storage.test(c.text)
    );
  });
  const candidates = lines.filter(function same(c) {
    return (
      c.band === row.band &&
      c.x0 >= start &&
      Math.abs(c.y0 - row.y0) < h * 0.8 &&
      !storage.test(c.text) &&
      guides.some(function near(g) {
        return c.x0 >= g.x0 - h && c.x1 <= g.x1 + 2 * h;
      })
    );
  });
  if (!candidates.length) return;
  const first = candidates[0];
  const bounds = candidates.map(function bounds(c) {
    return c.originalY ?? [c.y0, c.y1];
  });
  if (
    Math.max(...bounds.map((b) => b[0])) -
      Math.min(...bounds.map((b) => b[0])) >
    h * 0.45
  )
    return;
  return {
    ...first,
    x0: Math.min(...candidates.map((c) => c.x0)),
    x1: Math.max(...candidates.map((c) => c.x1)),
    originalY: [
      Math.min(...bounds.map((b) => b[0])),
      Math.max(...bounds.map((b) => b[1])),
    ] as [number, number],
  };
}

import type { PhotoLine } from './prescriptionPhoto';

// 함께 인쇄된 열 제목만 표의 근거로 쓰고 총투 열은 경계 밖에 둔다.
export function doseTable(lines: PhotoLine[]) {
  for (const first of lines) {
    const height = first.y1 - first.y0;
    if (
      height < 5 ||
      !/^(?:약품명)?(?:1회)?(?:투약량|복용량)/.test(
        first.text.replace(/\s/g, ''),
      )
    )
      continue;
    const group = lines
      .filter(function header(c) {
        return c.x0 >= first.x0 && Math.abs(c.y0 - first.y0) < height * 0.55;
      })
      .sort(function left(a, b) {
        return a.x0 - b.x0;
      });
    let text = '';
    for (const c of group) {
      text += c.text.replace(/[\s|/·]/g, '');
      const m = text.match(
        /^(약품명)?((?:1회)?(?:투약량|복용량))((?:1일)?횟수)((?:투약)?일[수분])((?:총|종)투?.*)?$/,
      );
      if (!m) continue;
      const step = (c.x1 - first.x0) / text.length;
      const start = first.x0 + (m[1]?.length ?? 0) * step;
      const doseEnd = start + m[2].length * step;
      const countEnd = doseEnd + m[3].length * step;
      const end = countEnd + m[4].length * step;
      const top = Math.max(first.y1, c.y1);
      const column = {
        left: Math.max(0, start - 11 * height),
        right: start,
        top,
        height,
      };
      return {
        column,
        edges: [
          start,
          doseEnd + step * 0.25,
          countEnd + step * 0.25,
          end + step * 0.25,
        ],
      };
    }
  }
  return null;
}

// 같은 열의 숫자를 가장 가까운 약 한 행에만 배정한다. 빈칸은 위로 당기지 않는다.
export function tableValues(
  rows: PhotoLine[],
  cells: PhotoLine[],
  edges: number[],
  height: number,
) {
  const values = rows.map(function empty() {
    return [new Set<string>(), new Set<string>(), new Set<string>()];
  });
  for (const c of cells) {
    const text = c.text.trim();
    const x = (c.x0 + c.x1) / 2;
    const col =
      edges.findIndex(function right(edge) {
        return x < edge;
      }) - 1;
    if (
      col < 0 ||
      col > 2 ||
      c.confidence < 60 ||
      !/^(?:0|[1-9]\d*)(?:\.\d+)?$/.test(text) ||
      Number(text) <= 0
    )
      continue;
    if (col > 0 && !/^[1-9]\d{0,2}$/.test(text)) continue;
    let best = -1,
      dist = height * 0.59;
    for (const [i, row] of rows.entries()) {
      const diff = Math.abs(c.y0 - row.y0);
      if (diff < dist) {
        best = i;
        dist = diff;
      }
    }
    if (best >= 0) values[best][col].add(text);
  }
  return values.map(function row(cols) {
    return cols.map(function unique(set) {
      return set.size === 1 ? [...set][0] : undefined;
    });
  });
}

// 이름 OCR이 실패해도 두 개 이상의 숫자 열이 일치하는 행은 보존한다.
export function numericRowStarts(
  cells: PhotoLine[],
  edges: number[],
  top: number,
  h: number,
) {
  const groups: { start: number; columns: Set<number> }[] = [];
  const ordered = cells
    .filter(
      (c) =>
        c.y0 >= top &&
        c.y0 < top + 45 * h &&
        /^\d+(?:\.\d+)?$/.test(c.text.trim()),
    )
    .sort((a, b) => a.y0 - b.y0);
  for (const c of ordered) {
    const col = edges.findIndex((edge) => (c.x0 + c.x1) / 2 < edge) - 1;
    if (col < 0 || col >= 3) continue;
    let group = groups.at(-1);
    if (!group || c.y0 - group.start > h * 0.42) {
      group = { start: c.y0, columns: new Set<number>() };
      groups.push(group);
    }
    group.columns.add(col);
  }
  return groups.filter((g) => g.columns.size >= 2).map((g) => g.start);
}

// 약 이름 본문과 '캡'이 선명할 때 마지막 제형 한 글자의 오독만 별도로 대조한다.
export function capsuleCandidate(line: PhotoLine) {
  const compact = line.text.normalize('NFKC').replace(/\s/g, '');
  const match = compact.match(
    /^([가-힣][가-힣A-Za-z0-9-]{1,59}캡)[슐슬술숄줄즐](\d.*)?$/,
  );
  if (!match || !line.words?.length) return;
  let prefix = '';
  for (const word of line.words) {
    if (word.confidence < 65) return;
    prefix += word.text.normalize('NFKC').replace(/\s/g, '');
    if (prefix === match[1])
      return { name: prefix + '슐', suffix: match[2] ?? '' };
    if (!match[1].startsWith(prefix)) return;
  }
}

// 제목 너비와 무관하게 숫자 행과 나란히 반복되는 본문 시작점을 찾는다.
export function nameBoundary(
  lines: PhotoLine[],
  table: NonNullable<ReturnType<typeof doseTable>>,
) {
  const {
    column: { top, height: h, right, left },
    edges,
  } = table;
  const starts = numericRowStarts(lines, edges, top, h);
  const names = lines.filter(
    (c) =>
      c.y0 >= top &&
      c.x1 <= right + h * 0.25 &&
      c.x1 - c.x0 >= h * 1.35 &&
      /[가-힣]/.test(c.text) &&
      starts.some((y) => Math.abs(y - (c.y0 + c.y1 - h) / 2) < h * 0.65),
  );
  const groups = names.map((c) =>
    names.filter((n) => Math.abs(n.x0 - c.x0) < h * 0.8),
  );
  const best = groups.sort((a, b) => b.length - a.length)[0];
  if (
    best &&
    Math.max(...best.map((c) => c.y0)) - Math.min(...best.map((c) => c.y0)) >
      h * 0.6
  )
    return Math.max(
      0,
      Math.floor(Math.min(...best.map((c) => c.x0)) - h * 0.24),
    );
  const header = lines.find(
    (c) =>
      Math.abs(c.y1 - top) < h &&
      /^(?:의)?약품명$/.test(c.text.replace(/\s/g, '')),
  );
  return Math.max(
    0,
    Math.min(
      left,
      header ? header.x0 - 6 * h : left,
      ...names.map((c) => c.x0 - h * 0.25),
    ),
  );
}

// 같은 인쇄 행 끝의 독립 함량 상자가 하나일 때만 재판독 근거로 사용한다.
export function detachedStrength(row: PhotoLine, cells: PhotoLine[]) {
  const h = row.y1 - row.y0;
  const candidates = cells.filter(function trailing(cell) {
    return (
      cell.confidence >= 85 &&
      cell.x0 >= row.x0 + h * 1.5 &&
      Math.abs(cell.x1 - row.x1) < h * 0.25 &&
      Math.abs(cell.y0 + cell.y1 - row.y0 - row.y1) < h * 0.6 &&
      /^\d+(?:\.\d+)?(?:mg|mcg|ml|g|μg|iu|%)$/i.test(cell.text.trim())
    );
  });
  return candidates.length === 1 ? candidates[0] : undefined;
}

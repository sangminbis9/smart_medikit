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

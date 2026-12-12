import type { PhotoLine } from './prescriptionPhoto';

type Rule = { at: number; slope: number; votes: number };

// 긴 가로선의 위아래 밝기 차이를 표본으로 비교해 글자 획과 구분한다.
export function tableRules(
  data: Uint8ClampedArray,
  width: number,
  height: number,
  left: number,
  top: number,
  h: number,
) {
  const rules: Rule[] = [];
  const span = width - left - 1;
  if (span < 100) return rules;
  const offset = Math.max(2, Math.round(h * 0.15));
  const samples = 56;
  const range = Math.ceil(span * 0.08);
  for (
    let at = Math.max(offset, Math.round(top));
    at < height - offset;
    at += 2
  ) {
    let best: Rule = { at, slope: 0, votes: 0 };
    for (let drop = -range; drop <= range; drop += 3) {
      let votes = 0;
      for (let i = 0; i < samples; i++) {
        const t = i / samples;
        const yy = Math.round(at + drop * t);
        if (yy < offset || yy >= height - offset) continue;
        const p = (yy * width + Math.round(left + t * span)) * 4 + 1;
        const d = offset * width * 4;
        if (
          Math.min(data[p - d], data[p + d]) -
            Math.min(data[p], data[p + width * 4]) >
          22
        )
          votes++;
      }
      if (votes > best.votes) best = { at, slope: drop / span, votes };
    }
    if (best.votes < samples * 0.48) continue;
    const prev = rules.at(-1);
    if (!prev || at - prev.at > h * 0.7) rules.push(best);
    else if (best.votes > prev.votes) rules[rules.length - 1] = best;
  }
  return rules;
}

//  각 셀의 중심을 가장 가까운 경계선의 기울기로 약품명 열에 투영한다.
export function alignCells(
  lines: PhotoLine[],
  rules: Rule[],
  left: number,
): PhotoLine[] {
  if (!rules.length) return lines;
  return lines.map(function project(line) {
    const dx = line.x0 - left;
    const mid = (line.y0 + line.y1) / 2;
    let nearest = Infinity,
      shift = 0,
      band = 0;
    for (const rule of rules) {
      const distance = mid - rule.at - dx * rule.slope;
      if (distance > 0) band++;
      if (Math.abs(distance) < nearest) {
        nearest = Math.abs(distance);
        shift = dx * rule.slope;
      }
    }
    return {
      ...line,
      originalY: [line.y0, line.y1] as [number, number],
      y0: line.y0 - shift,
      y1: line.y1 - shift,
      band,
    };
  });
}

// 글자 사이의 빈 세로 구간을 찾아 한글 마지막 획을 숫자로 오인하지 않도록 자른다.
export function strengthBox(
  pixels: ImageData,
  line: PhotoLine,
  count: number,
  alternative = 0,
) {
  const [a, b] = line.originalY ?? [line.y0, line.y1];
  const h = b - a;
  const left = Math.max(0, Math.floor(line.x0)),
    right = Math.min(pixels.width, Math.ceil(line.x1 + 3));
  const top = Math.max(0, Math.floor(a - 2)),
    bottom = Math.min(pixels.height, Math.ceil(b + 2));
  const gaps: number[] = [];
  const spaces: number[] = [];
  let run = 0;
  for (let x = left; x < right; x++) {
    let ink = 0;
    for (
      let y = top + Math.ceil(h * 0.13);
      y < bottom - Math.ceil(h * 0.1);
      y++
    )
      if (pixels.data[(y * pixels.width + x) * 4 + 1] < 135) ink++;
    if (ink < 2) run++;
    else {
      if (run >= 2) gaps.push(x - run / 2);
      if (run > h * 0.21) spaces.push(x - run / 2);
      run = 0;
    }
  }
  const expected = left + h * count * 0.86;
  const start = gaps
    .filter(function near(v) {
      return Math.abs(v - expected) < h * 1.1;
    })
    .sort(function nearest(a, b) {
      return Math.abs(a - expected) - Math.abs(b - expected);
    })[alternative];
  if (!start) return;
  const end = spaces.find(function gap(v) {
    return v - start > h * 1.5;
  });
  return {
    left: Math.ceil(start),
    right: Math.min(right, end ?? right),
    top,
    bottom,
  };
}

// 행의 짙은 인쇄 영역만 따라가며 사진과 효능 사이의 약품명 범위를 찾는다.
export function titleBox(
  pixels: ImageData,
  anchor: number,
  center: number,
  h: number,
  right: number,
) {
  const top = Math.max(0, Math.round(center - h * 0.55)),
    bottom = Math.min(pixels.height, Math.round(center + h * 0.55));
  const runs: { start: number; end: number }[] = [];
  for (
    let x = Math.max(0, Math.round(anchor - h * 0.46));
    x < Math.min(right, pixels.width);
    x++
  ) {
    let ink = 0;
    for (let y = top; y < bottom; y++)
      if (pixels.data[4 * (y * pixels.width + x) + 1] < 128) ink++;
    if (ink < h * 0.1) continue;
    const prev = runs.at(-1);
    if (!prev || x - prev.end > h * 0.31) runs.push({ start: x, end: x });
    else prev.end = x;
  }
  const run = runs.find(function title(r) {
    return Math.abs(r.start - anchor) < h * 0.6 && r.end - r.start > h * 1.5;
  });
  if (!run) return;
  return {
    left: Math.max(0, Math.round(run.start - h * 0.2)),
    right: Math.min(pixels.width, Math.round(run.end + h * 0.19)),
    top,
    bottom,
    inkStart: run.start,
  };
}

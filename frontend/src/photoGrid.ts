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
export function alignCells(lines: PhotoLine[], rules: Rule[], left: number) {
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
    return { ...line, y0: line.y0 - shift, y1: line.y1 - shift, band };
  });
}

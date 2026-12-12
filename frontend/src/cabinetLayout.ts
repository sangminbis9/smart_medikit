import type { Dimensions, Package } from './data';

export const cabinetSize = { width: 305, depth: 165, height: 190 };

type Placement = {
  item: Package;
  order: number;
  temporary: boolean;
  x: number;
  y: number;
  z: number;
  w: number;
  d: number;
  h: number;
};

// 실제 보관 포장만 배치한다. 임시 위치는 화면에서만 사용하고 서버에 기록하지 않는다.
export function cabinetLayout(items: Package[], size: Dimensions) {
  const placed: Placement[] = [];
  const pending: Placement[] = [];
  const { width, depth, height } = size;
  for (const [index, item] of items.entries()) {
    if (item.state !== 'STORED') continue;
    const p = item.position;
    const temporary =
      !p || p.x > width || p.y > depth || p.z_estimated >= height;
    const ratio = { SMALL: 0.23, MEDIUM: 0.3, LARGE: 0.4 }[
      item.size_class ?? 'SMALL'
    ];
    // 광각 사진 가장자리의 늘어남과 그림자 여백을 줄이고 포장의 세로 방향을 보존한다.
    const w =
      width *
      (temporary
        ? 0.2
        : p.width_fraction
          ? Math.max(0.07, 0.86 * p.width_fraction)
          : ratio);
    const d =
      depth *
      (temporary
        ? 0.24
        : p.depth_fraction
          ? Math.max(0.09, 0.82 * p.depth_fraction)
          : ratio * 0.95);
    const h = Math.min(height * 0.24, width * ratio * 0.23);
    pending.push({
      item,
      order: index + 1,
      temporary,
      w,
      d,
      h,
      x: Math.max(w / 2, Math.min(width - w / 2, p?.x ?? 0)),
      y: Math.max(d / 2, Math.min(depth - d / 2, p?.y ?? 0)),
      z: temporary ? 0 : p.z_estimated,
    });
  }
  // 사진으로 확인한 아래층부터 놓고 재조회 시에도 임시 위치의 순서를 유지한다.
  pending.sort(function byLayer(a, b) {
    return (
      Number(a.temporary) - Number(b.temporary) ||
      a.z - b.z ||
      a.item.package_id.localeCompare(b.item.package_id)
    );
  });
  let top = height;
  for (const box of pending) {
    // 같은 공간에 겹치는 상자가 있으면 그 윗면을 새 바닥으로 쓴다.
    function floor(x: number, y: number) {
      let level = 0;
      for (const other of placed) {
        if (
          Math.abs(x - other.x) < (box.w + other.w) / 2 &&
          Math.abs(y - other.y) < (box.d + other.d) / 2
        )
          level = Math.max(level, other.z + other.h);
      }
      return level;
    }
    if (box.temporary) {
      let lowest = Infinity;
      for (let i = 0; i < 12; i++) {
        const x = (((i % 4) + 0.5) * width) / 4;
        const y = ((Math.floor(i / 4) + 0.5) * depth) / 3;
        const level = floor(x, y);
        if (level < lowest) {
          lowest = level;
          box.x = x;
          box.y = y;
        }
      }
    }
    box.z = Math.max(box.z, floor(box.x, box.y));
    top = Math.max(top, box.z + box.h);
    placed.push(box);
  }
  // 같은 위치에 여러 겹이 몰려도 맨 위 포장을 잘라내지 않는다.
  if (top > height) {
    for (const box of placed) {
      box.z *= height / top;
      box.h *= height / top;
    }
  }
  return placed;
}

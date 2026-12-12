import { describe, expect, it } from 'vitest';
import { cabinetLayout, cabinetSize } from './cabinetLayout';
import { packageSchema, type Package } from './data';

// 테스트용 포장에 화면 좌표와 입출고 상태만 설정한다.
function pack(
  id: string,
  position: Package['position'] = null,
  state = 'STORED',
) {
  return packageSchema.parse({
    package_id: id,
    box_id: 'test',
    kind: 'OTC',
    state,
    position,
  });
}

const edge = {
  x: 305,
  y: 165,
  z_estimated: 0,
  certainty: 'ESTIMATED',
} as const;

// 실제 보관 중인 포장만 위치 누락 없이 그리는지 검사한다.
describe('보관함 배치', function layoutSuite() {
  // 누락·범위 밖 포장에는 임시 위치를 주고 이미 나간 포장은 제외한다.
  it('누락 좌표를 대체하고 등록·반출·폐기 상태를 제외한다', function missing() {
    const items = [
      pack('b'),
      pack('a', { ...edge, x: 600 }),
      pack('d', null, 'DISPOSED'),
      pack('o', edge, 'OUT'),
      pack('r', null, 'REGISTERED'),
      pack('e', edge, 'DEPLETED'),
    ];
    const result = cabinetLayout(items, cabinetSize);
    expect(result).toHaveLength(2);
    expect(result[0].temporary).toBe(true);
    expect(result[0].x).not.toBe(result[1].x);
    expect(result[0].x).toBe(cabinetLayout(items.reverse(), cabinetSize)[0].x);
    expect(items[items.length - 1].position).toBeNull();
  });

  // 같은 좌표에 놓인 세로 포장을 순서대로 쌓고 경계를 벗어나지 않는다.
  it('포장 방향과 벽 경계를 유지하고 적층한다', function stacked() {
    const upright = { ...edge, width_fraction: 0.12, depth_fraction: 0.6 };
    const [lower, upper] = cabinetLayout(
      [pack('1', upright), pack('2', upright)],
      cabinetSize,
    );
    expect(lower.w).toBeLessThan(lower.d);
    expect(lower.x + lower.w / 2).toBeCloseTo(305);
    expect(lower.y + lower.d / 2).toBeCloseTo(165);
    expect(upper.z).toBeCloseTo(lower.h);
    expect(lower.temporary).toBe(false);
  });

  // 임시 공간이 다 차거나 포장이 한 곳에 몰려도 모두 그린다.
  it('조밀한 배치에서도 표시 수와 높이 한도를 지킨다', function crowded() {
    const items = [];
    for (let i = 0; i < 40; i++)
      items.push(pack(String(i), i < 18 ? edge : null));
    const boxes = cabinetLayout(items, cabinetSize);
    expect(boxes.length).toBe(items.length);
    for (const b of boxes) expect(b.z + b.h).toBeLessThanOrEqual(190.00001);
  });
});

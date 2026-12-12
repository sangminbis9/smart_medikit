import { printedRows, missingGuide } from './photoGrid';
import { confirmedSchedule, guideCell } from './photoDirections';
import {
  capsuleCandidate,
  detachedStrength,
  nameBoundary,
  numericRowStarts,
  doseTable,
  tableValues,
} from './photoTable';
import { photoNotes } from './prescriptionPhoto';
import {
  verifiedStrength,
  fillDirections,
  photoRows,
  photoNameColumn,
  reconcileRows,
} from './prescriptionPhoto';
import { alignCells, tableRules } from './photoGrid';
import { describe, expect, it } from 'vitest';
import { extractPhotoMedicines, type PhotoLine } from './prescriptionPhoto';

// 세로 약품명 열과 인접한 안내 영역을 개인정보 없는 합성 OCR로 만든다.
function line(
  text: string,
  x0: number,
  y0: number,
  confidence = 95,
): PhotoLine {
  return { text, x0, y0, x1: x0 + 85, y1: y0 + 20, confidence };
}

describe('약봉투 사진의 약품명 읽기', function prescriptionPhoto() {
  // 약품명만 순서대로 읽고 단위가 있는 온전한 함량만 파싱한다.
  it('약품명 열을 사용하고 머리말과 복약 안내 및 영수증을 제외한다', function columns() {
    expect(
      extractPhotoMedicines([
        line('가상표본정', 90, 8),
        line('약품명 / 성분', 140, 44),
        line('복약안내', 310, 44),
        line('가상감마정 0.5/1000mg', 90, 90),
        line('주의사항을 확인해 주세요.', 310, 90),
        line('성분 A 0.5mg', 90, 115),
        line('가상델타캡슐 300밀리그램', 90, 150),
        line('가상수납정', 450, 160),
      ]),
    ).toEqual([
      { name: '가상감마정', strength: '0.5/1000mg' },
      { name: '가상델타캡슐', strength: '300밀리그램' },
    ]);
  });

  // 끝이 잘리거나 읽기 어려운 행은 공식 제품으로 추측하지 않는다.
  it('불명확한 행은 비워 두고 읽은 이름과 복용 지시를 혼동하지 않는다', function uncertain() {
    expect(
      extractPhotoMedicines([
        line('약품명(성분)', 90, 25),
        line('가상알파정', 90, 90),
        line('가상베타서방정5/100…', 90, 130),
        line('가상델타정', 90, 170, 55),
        line('가상크림을 하루에 세 번 바르세요', 90, 220),
      ]),
    ).toEqual([
      { name: '가상알파정', strength: '' },
      { name: '가상베타서방정', strength: '' },
      { name: '', strength: '' },
    ]);
  });

  // 이름을 정확히 읽었다면 신뢰도 낮은 단위가 있어도 이름을 보존한다.
  it('불명확한 함량과 캡슐 제형의 문자 오독을 이름과 구분한다', function readTitle() {
    expect(
      extractPhotoMedicines([
        line('약품명/성분', 140, 25),
        {
          ...line('가상캡슬 30009', 90, 90, 28),
          words: [
            { text: '가상캡슬', confidence: 81 },
            { text: '30009', confidence: 28 },
          ],
        },
        {
          ...line('가상델타정 10mg', 90, 130, 42),
          words: [
            { text: '가상델타정', confidence: 87 },
            { text: '10mg', confidence: 42 },
          ],
        },
      ]),
    ).toEqual([
      { name: '가상캡슐', strength: '' },
      { name: '가상델타정', strength: '' },
    ]);
  });

  // 약품 열을 찾지 못하면 이름처럼 보이는 머리말도 등록 후보에 사용하지 않는다.
  it('약품 열 제목이 없으면 사진 전체에서 후보를 가져오지 않는다', function noHeader() {
    expect(extractPhotoMedicines([line('가상성명정', 90, 20)])).toEqual([]);
  });
});

// 약품명과 지시가 서로 다른 위치에 있는 합성 표를 검사한다.
describe('복약안내 열', function directions() {
  const header = line('약품명', 100, 20);
  const name = line('가상정10mg', 90, 90);
  // 붙여 쓴 문구와 분리된 문구를 약별로 대조한다.
  it('기울어진 표의 소수, 캡슐과 보관온도를 구별한다', function phrases() {
    expect(
      extractPhotoMedicines([
        header,
        name,
        line('효능 안내', 300, 85),
        line('1정씩2회3일분', 600, 68),
        line('실온(1~30°C)보관', 600, 99),
        line('가상비정', 90, 165),
        line('0.5정씩', 600, 151),
        line('3회 3일분', 700, 151),
        line('가상캡슐', 90, 235),
        line('1캡슐씩3회3일분 실온(1~30℃)', 600, 223),
      ]),
    ).toMatchObject([
      { dose: '1정', frequency: 2, days: 3 },
      { dose: '0.5정', frequency: 3, days: 3 },
      { dose: '1캡슐', frequency: 3, days: 3 },
    ]);
  });
  // 제목과 숫자를 열의 중심으로 연결한다.
  it.each(['일수', '일분'])(
    '%s 열의 행별 숫자를 읽는다',
    function columns(label) {
      expect(
        extractPhotoMedicines([
          header,
          line('투약량', 300, 20),
          line('횟수', 450, 20),
          line(label, 600, 20),
          name,
          line('1', 300, 90),
          line('2', 450, 90),
          line('3', 600, 90),
          line('가상비정', 90, 150),
          line('5', 600, 150),
        ]),
      ).toEqual([
        {
          name: '가상정',
          strength: '10mg',
          dose: '1정',
          frequency: 2,
          days: 3,
        },
        { name: '가상비정', strength: '', days: 5 },
      ]);
    },
  );
  // 재인식한 이름과 원본 숫자 열을 연결한다.
  it('제목 없는 숫자 세 칸과 한 셀을 읽는다', function triple() {
    for (const cells of [
      [line('1 2 3', 300, 90)],
      [line('1', 300, 90), line('2', 450, 90), line('3', 600, 90)],
    ]) {
      expect(
        extractPhotoMedicines([header, name], undefined, [header, ...cells])[0],
      ).toMatchObject({ dose: '1정', frequency: 2, days: 3 });
    }
  });
  // 온도 숫자는 제목 아래 있어도 제외한다.
  it('보관 조건과 분리된 온도 조각을 버린다', function storage() {
    for (const cells of [
      [line('실온 보관 1~30도', 500, 90)],
      [
        line('실온', 400, 90),
        line('1', 500, 90),
        line('~', 600, 90),
        line('30', 700, 90),
        line('℃', 800, 90),
      ],
    ]) {
      expect(
        extractPhotoMedicines([header, name, line('일수', 500, 20), ...cells]),
      ).toEqual([{ name: '가상정', strength: '10mg' }]);
    }
  });
});

// 누락과 분리, 외형 설명 및 기울어진 행을 서로 구분한다.
describe('약품 표 재판독', function retryTable() {
  const header = line('약품명', 140, 20);
  const column = photoNameColumn([header])!;
  it('외형 설명을 제거하고 별도 인식한 첫 글자를 결합한다', function split() {
    expect(
      extractPhotoMedicines([
        header,
        { ...line('가', 85, 90), x1: 104 },
        line('상캡슐200mg', 109, 90),
        line('흰색 원형의 필름코팅정', 90, 117),
        line('타원형의 필름코팅정', 90, 149),
      ]),
    ).toEqual([{ name: '가상캡슐', strength: '200mg' }]);
  });
  it('약 개수가 같아도 왼쪽에서 복구한 한 글자를 채운다', function recover() {
    const a = photoRows([line('상약캡슐200mg', 112, 90)], column);
    const b = photoRows([line('가상약캡슐200mg', 91, 91)], column);
    expect(reconcileRows(a, b, 20)[0].medicine.name).toBe('가상약캡슐');
    expect(reconcileRows(a, [], 20)[0].medicine.name).toBe('상약캡슐');
  });
  it('기울어진 경계선을 기준으로 같은 행에만 복용량을 연결한다', function skew() {
    const data = new Uint8ClampedArray(800 * 200 * 4).fill(255);
    for (let x = 0; x < 800; x++) {
      const y = Math.round(125 - x * 0.06);
      data.fill(0, (y * 800 + x) * 4, (y * 800 + x + 1) * 4);
    }
    const rules = tableRules(data, 800, 200, 0, 40, 20);
    expect(rules).toHaveLength(1);
    const cells = alignCells(
      [
        line('가상정', 90, 90),
        line('1정씩2회3일분', 670, 55),
        line('2정씩4회7일분', 670, 92),
      ],
      rules,
      0,
    );
    expect(extractPhotoMedicines(cells, column)[0]).toMatchObject({
      dose: '1정',
      frequency: 2,
      days: 3,
    });
  });
  // 두 번째 판독에서 이름과 우측 열이 동시에 복구될 때의 연결을 확인한다.
  it('첫 음절 복구 후 같은 행의 재판독 지시만 붙인다', function combined() {
    const initial = photoRows([line('상약캡슐200mg', 112, 90)], column);
    const retry = photoRows([line('가상약캡슐200mg', 91, 91)], column);
    const rows = reconcileRows(initial, retry, 20);
    const guide = [
      line('1캡슐씩3회3일분', 500, 90),
      line('실온(1~30℃)보관', 500, 115),
    ];
    expect(fillDirections(rows, guide, 40, 20)).toEqual([
      {
        name: '가상약캡슐',
        strength: '200mg',
        dose: '1캡슐',
        frequency: 3,
        days: 3,
      },
    ]);
  });
});

// 단위 문자가 숫자로 오독된 경우 숫자를 임의로 변환하지 않는다.
describe('함량과 캡슐 복약 문구 재판독', function verify() {
  it('영어 단위와 앞자리 숫자가 모두 확인된 경우에만 복원한다', function strength() {
    expect(verifiedStrength('10 mg', 95, '1009')).toBe('10mg');
    expect(verifiedStrength('200mg', 95, '200170')).toBe('200mg');
    expect(verifiedStrength('200mg', 95, '')).toBe('');
    expect(verifiedStrength('200170', 95, '200170')).toBe('');
    expect(verifiedStrength('20mg', 95, '1009')).toBe('');
    expect(verifiedStrength('10mg', 42, '1009')).toBe('');
  });
  it('캡술과 캡슬의 제형 오독을 복구하고 단위 없는 숫자는 보류한다', function capsule() {
    expect(
      extractPhotoMedicines([
        line('약품명', 140, 20),
        line('가상시험캡술200170 [효능]', 90, 90),
        line('1캡슬씩3회3일분', 600, 90),
      ]),
    ).toEqual([
      {
        name: '가상시험캡슐',
        strength: '',
        dose: '1캡슐',
        frequency: 3,
        days: 3,
      },
    ]);
  });
});

// 표 제목이 훼손된 경우와 총투·누락 셀을 함께 검증한다.
describe('숫자형 복약 표', function receipt() {
  it('약품명이 깨져도 세 열을 찾고 총투를 제외한다', function numeric() {
    const header = {
      ...line('투 약 량 횟수 일수', 883, 600),
      x1: 1396,
      y1: 670,
    };
    const table = doseTable([line('Of St', 441, 605), header])!;
    const rows = [line('가상정', 235, 701), line('가상비정', 237, 782)];
    const cells = [
      line('1', 1025, 700),
      line('2', 1180, 699),
      line('3', 1330, 697),
      line('6', 1510, 699),
      line('0.5', 1011, 785),
      line('3', 1180, 782),
      line('4.5', 1510, 780),
    ];
    expect(tableValues(rows, cells, table.edges, 70)).toEqual([
      ['1', '2', '3'],
      ['0.5', '3', undefined],
    ]);
  });
  it('제목이 하나뿐이면 환자 머리말을 읽지 않는다', function noHeader() {
    expect(doseTable([line('투약량', 200, 20)])).toBeNull();
  });
  it('최종 이름과 추정 함량 표시를 메모에 남긴다', function note() {
    expect(
      photoNotes([
        {
          name: '가상캡슐',
          strength: '200mg',
          inferredStrength: true,
          frequency: 3,
          days: 3,
        },
      ]),
    ).toBe(
      '가상캡슐 · 하루 3회 · 3일분 · 함량 단위 추정(200mg) · 원본 확인 필요',
    );
  });
});

// 제형 인식과 메모 생성이 서로 독립적인지 검사한다.
describe('복약 메모 누락 방지', function notes() {
  it('판독한 약 이름을 모두 보존하고 누락된 값만 표시한다', function incomplete() {
    expect(
      photoNotes([
        { name: '가상캡슐', strength: '200mg', dose: '1캡슐' },
        { name: '가상정', strength: '', days: 3 },
        { name: '', strength: '' },
      ]),
    ).toBe(
      '가상캡슐 · 횟수 확인 필요 · 일수 확인 필요\n가상정 · 횟수 확인 필요 · 3일분',
    );
  });
  it('제형이 깨져도 반복된 횟수와 일수를 복원한다', function partial() {
    expect(confirmedSchedule(['1캡??씩3회3일분', '3 회 3 일분'])).toEqual({
      frequency: 3,
      days: 3,
    });
    expect(confirmedSchedule(['3회3일분', '2회3일분'])).toEqual({});
    expect(confirmedSchedule(['실온 1~30도', '3회3일분'])).toEqual({});
  });
  it('인접한 조각만 합쳐 보관 문구는 제외한다', function split() {
    const cell = guideCell(
      line('가상캡슐', 90, 100),
      [
        line('1정씩3회3일분', 500, 20),
        line('1캡슐씩', 500, 100),
        line('3회3일분', 590, 100),
        line('실온1~30도', 680, 100),
      ],
      400,
      50,
    );
    expect(cell).toMatchObject({ x0: 500, x1: 675 });
  });
});

// 실제 사진을 보관하지 않고 인쇄 위치만 흉내 내어 누락된 행 복구를 검사한다.
describe('OCR이 행을 반환하지 않은 경우', function absentRows() {
  // 빈 종이에 두 줄의 짙은 인쇄 영역을 만든다.
  function paper() {
    const width = 500,
      height = 220;
    const data = new Uint8ClampedArray(width * height * 4).fill(255);
    for (const top of [70, 120]) {
      for (let y = top; y < top + 22; y++) {
        for (let x = 300; x < 410; x++) data[4 * (y * width + x) + 1] = 0;
      }
    }
    return { width, height, data } as ImageData;
  }
  it('행마다 따로 자르고 이웃 약의 숫자는 전달하지 않는다', function recover() {
    const guide = missingGuide(
      paper(),
      line('가상캡슐', 80, 120),
      [line('1정씩2회7일분', 300, 70)],
      [],
      0,
      260,
      30,
    );
    expect(guide).toMatchObject({ x0: 300, y0: 120, y1: 142, text: '' });
    expect(printedRows(paper(), 280, 420, 40, 190, 30)).toHaveLength(2);
  });
  it('보관 온도만 있으면 복약 열로 판단하지 않는다', function storage() {
    expect(
      missingGuide(
        paper(),
        line('가상정', 80, 120),
        [line('실온 1~30도 보관', 300, 70)],
        [],
        0,
        260,
        30,
      ),
    ).toBeUndefined();
  });
  it('총투 제목이 종으로 잘려도 마지막 열을 제외한다', function cut() {
    const table = doseTable([
      { ...line('투약량 횟수 일수 종', 200, 10), x1: 600 },
    ]);
    expect(table?.edges[3]).toBeLessThan(580);
  });
});

// 세 번째 제품명이 빠져도 아래 행이 위로 이동하지 않게 한다.
describe('숫자 열에서 약품 행 복구', function missingName() {
  it('같은 행 두 열의 숫자를 요구하고 총투와 중복은 제외한다', function anchors() {
    const cells = [
      line('1', 200, 100),
      line('3', 300, 101),
      line('3', 400, 103),
      line('1', 200, 160),
      line('9', 500, 160),
      line('1', 200, 160),
    ];
    expect(numericRowStarts(cells, [200, 300, 400, 500], 60, 30)).toEqual([
      100,
    ]);
  });
  it('마지막 제형 글자만 오독한 경우 약 이름 후보를 복원한다', function capsule() {
    const sample = {
      ...line('가상캡숄', 100, 80),
      words: [...'가상캡숄'].map((text, i) => ({
        text,
        confidence: i === 3 ? 0 : 93,
      })),
    };
    expect(capsuleCandidate(sample)?.name).toBe('가상캡슐');
    sample.words[1].confidence = 10;
    expect(capsuleCandidate(sample)).toBeUndefined();
  });
  it('이름을 확인하지 못하면 해당 행의 숫자와 메모를 남긴다', function keep() {
    expect(
      photoNotes([
        { name: '', strength: '', dose: '1', frequency: 3, days: 3 },
      ]),
    ).toBe('1번째 약 이름 확인 필요 · 하루 3회 · 3일분');
  });
});

// 긴 공백이 있는 약국 표에서 제목 높이가 달라져도 본문의 첫 글자를 지킨다.
describe('약품명 왼쪽 경계', function leftEdge() {
  it.each([
    [1078, 57, 411],
    [939, 48, 317],
  ])(
    '투약량 열 %i에서 왼쪽에 떨어진 이름을 보존한다',
    function wide(x, h, start) {
      const cells: PhotoLine[] = [
        { ...line('투약량 횟수 일수', x, 600), x1: x + 480, y1: 600 + h },
      ];
      for (const y of [700, 770, 840]) {
        cells.push(
          { ...line('가상표본정', start, y), x1: start + 200, y1: y + 60 },
          line('1', x + 100, y),
          line('3', x + 250, y),
          line('3', x + 390, y),
        );
      }
      const table = doseTable(cells)!;
      expect(table.column.left).toBeGreaterThan(start);
      table.column.left = nameBoundary(cells, table);
      expect(table.column.left).toBeLessThan(start);
      expect(photoRows(cells, table.column)).toHaveLength(3);
    },
  );
});

// 이름 복구 과정에서 다른 줄의 숫자나 단위 없는 숫자를 함량으로 채택하지 않는다.
it('같은 약 이름 끝에 분리된 명확한 함량만 대조한다', () => {
  const row = { ...line('테스트정', 10, 100), x1: 210 };
  const unit = line('50mg', 125, 100);
  expect(detachedStrength(row, [unit, line('10mg', 125, 130)])).toBe(unit);
  expect(
    detachedStrength(row, [unit, line('500mg', 125, 100)]),
  ).toBeUndefined();
  expect(
    detachedStrength(row, [line('7', 125, 100), line('50mg', 125, 100, 41)]),
  ).toBeUndefined();
});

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

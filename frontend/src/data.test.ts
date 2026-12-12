import { describe, expect, it } from 'vitest';
import {
  emptyData,
  displayMedicineName,
  expiryLabel,
  findPackages,
  findCatalogMedicines,
  hasStock,
  packageSchema,
  parseData,
  riskFor,
  stockLabel,
  dayKey,
} from './data';
import { makeDemo } from './demo';
import { readSettings } from './settings';
import {
  formatDosageText,
  formatProductText,
  formatSectionText,
  usageParagraphs,
} from './MedicineUsage';

// 사용정보의 빈 XML 서식을 제거하면서 내용과 표의 구분을 보존한다.
describe('제품 사용정보 표시', function productText() {
  // 문단 번호와 소수·빈도·표의 숫자를 서로 구분한다.
  it('번호 단위로 나누고 이어지는 설명을 보존한다', function numbered() {
    expect(
      usageParagraphs('안내\n1. 조건 1.5배\n다음 줄\n2.조건 2) 참고'),
    ).toEqual([
      { number: '', body: '안내' },
      { number: '1.', body: ' 조건 1.5배\n다음 줄' },
      { number: '2.', body: '조건' },
      { number: '2)', body: ' 참고' },
    ]);
    expect(usageParagraphs('(1) 항목\n① 첫째 ② 둘째\n1일 2회')).toEqual([
      { number: '(1)', body: ' 항목' },
      { number: '①', body: ' 첫째' },
      { number: '②', body: ' 둘째\n1일 2회' },
    ]);
    const plain = '1.25 mg\n1. 항목\t2. 값\n참고 (1) 확인';
    expect(usageParagraphs(plain)).toEqual([{ number: '', body: plain }]);
  });
  // 빈 줄과 들여쓰기만 지우고 줄 순서와 탭을 유지한다.
  it('빈 줄을 정리하고 사용정보의 줄과 표 구분을 보존한다', function spacing() {
    expect(
      formatProductText('  제목\r\n  \r\n   첫째  \n\t\n  둘째\t10 mg  \n'),
    ).toBe('제목\n첫째\n둘째\t10 mg');
    expect(formatProductText(' \n  \n')).toBe('');
    expect(formatProductText(null)).toBe('');
  });
  // 표시용 변환은 원본의 숫자·기호·조건을 바꾸거나 HTML을 실행하지 않는다.
  it('HTML 문자표현과 중복 제목을 정리한다', function entities() {
    expect(
      formatDosageText('용법용량\n  1일&nbsp;2회\n&#60; 30 &amp;lt; 40\n'),
    ).toBe('1일 2회\n< 30 < 40');
    expect(formatProductText('&lt;script&gt;안내&lt;/script&gt;')).toBe(
      '<script>안내</script>',
    );
    expect(formatDosageText('용법용량\n구분\t용량\n정상\t1회')).toBe(
      '구분\t용량\n정상\t1회',
    );
  });
  // 독립된 첫 제목만 생략하고 본문의 같은 단어는 보존한다.
  it('사용정보 항목의 중복 제목을 제거한다', function headings() {
    expect(
      formatSectionText('사용상의주의사항\n1. 복용 전 확인', 'precautions'),
    ).toBe('1. 복용 전 확인');
    expect(formatSectionText('효능효과\n소화불량', 'indications')).toBe(
      '소화불량',
    );
    expect(
      formatSectionText('사용상의주의사항을 확인하세요.', 'precautions'),
    ).toBe('사용상의주의사항을 확인하세요.');
    expect(formatSectionText('사용상의주의사항', 'precautions')).toBe('');
  });
  // 화면 제목만 바꾸며 비어 있는 이름은 원본을 유지한다.
  it('이름 끝의 괄호 정보를 화면에서 숨긴다', function names() {
    expect(displayMedicineName('제품정(합성 성분)')).toBe('제품정');
    expect(displayMedicineName('제품（성분）')).toBe('제품');
    expect(displayMedicineName('(제품명)')).toBe('(제품명)');
    expect(displayMedicineName('괄호 없는 제품')).toBe('괄호 없는 제품');
  });
  // 잘못된 표 구조가 있어도 허가 원문과 다른 제품 정보는 보존한다.
  it('잘못된 표 병합은 구조만 버리고 평문은 유지한다', function invalidTable() {
    const data = parseData(
      {
        box: { box_id: 'test-box' },
        catalog_medicines: [
          {
            medicine_id: 'synthetic',
            name: '합성 제품',
            product_info: {
              source: 'MFDS_PERMIT_DETAIL',
              indications: null,
              dosage: '합성 용법 원문',
              precautions: null,
              documents: {
                dosage: [
                  {
                    type: 'table',
                    rows: [
                      {
                        cells: [
                          {
                            text: '오류',
                            header: false,
                            rowspan: 0,
                            colspan: 1,
                          },
                        ],
                      },
                    ],
                  },
                ],
              },
            },
          },
        ],
      },
      { alerts: [] },
      'test-box',
    );
    expect(data.catalog_medicines[0].product_info?.documents).toBeNull();
    expect(data.catalog_medicines[0].product_info?.dosage).toBe(
      '합성 용법 원문',
    );
  });
});

// 빈 입력과 불확실한 의료정보의 표시 경계를 검증한다.
describe('표시 정책', function policies() {
  // 서버가 없어도 가상의 수량과 날짜가 생기지 않아야 한다.
  it('빈 데이터는 포장·일정·알림 없이 시작한다', function empty() {
    expect(emptyData()).toMatchObject({
      packages: [],
      doses: [],
      alerts: [],
      box: { dimensions: null },
      synced_at: null,
    });
  });
  // 잘못된 재고 플래그가 있더라도 비정제에는 잔여량을 표시하지 않는다.
  it('시럽·제형 미확인에는 숫자나 퍼센트를 표시하지 않는다', function nonTablets() {
    const item = makeDemo().packages[0];
    item.medicines[0].form = 'OTHER';
    expect(hasStock(item)).toBe(false);
    expect(stockLabel(item)).toBeNull();
    item.medicines[0].form = 'UNKNOWN';
    expect(stockLabel(item)).toBeNull();
  });
  // 미확인 수량과 숫자 0은 서로 다른 상태다.
  it('미확인 수량과 소진 수량을 구분한다', function zeroQuantity() {
    const item = makeDemo().packages[0];
    item.inventory!.estimated_qty = null;
    expect(stockLabel(item)).toBe('수량 미확인');
    item.inventory!.estimated_qty = 0;
    expect(stockLabel(item)).toBe('잔여 0정');
    item.inventory!.initial_qty = 3;
    item.inventory!.estimated_qty = 3;
    expect(stockLabel(item)).toBe('전체 수량 3정');
    item.inventory!.estimated_qty = 2;
    expect(stockLabel(item)).toBe('잔여 2정');
  });
  // 처방약은 구성 약품 수와 무관하게 봉투 회분으로 표시한다.
  it('처방약은 정수가 아닌 회분을 표시한다', function prescription() {
    expect(stockLabel(makeDemo().packages[2])).toBe('잔여 6회분');
  });
  // 표시 문구와 관계없이 확인된 날짜만 만료 여부를 판단한다.
  it('확인된 날짜를 우선하고 임시 기준일에는 만료 표시를 붙이지 않는다', function temporaryExpiry() {
    const item = makeDemo().packages[1];
    item.expiry = {
      actual_expiry: '2027-12-01',
      verified: false,
      temporary_management_date: '2027-01-01',
    };
    expect(expiryLabel(item, '2027-01-02')).toBe('유통기한: 2027.01.01');
    expect(item.expiry.verified).toBe(false);
    item.expiry.verified = true;
    expect(expiryLabel(item, '2027-12-01')).toBe('유통기한: 2027.12.01');
    item.expiry.verified = false;
    item.expiry.temporary_management_date = null;
    expect(expiryLabel(item)).toBe('유통기한 미확인');
    item.expiry.verified = true;
    expect(expiryLabel(item, '2027-12-01')).toBe('유통기한: 2027.12.01');
    expect(expiryLabel(item, '2027-12-02')).toBe('유통기한: 2027.12.01 · 만료');
  });
  // 날짜 경계를 기기의 로컬 시간대 대신 한국 날짜로 계산한다.
  it('자정 경계를 KST로 구분한다', function koreanMidnight() {
    expect(dayKey('2026-10-15T14:59:59Z')).toBe('2026-10-15');
    expect(dayKey('2026-10-15T15:00:00Z')).toBe('2026-10-16');
  });
  // 등록된 제품 정보만 검색하고 없는 증상의 약품을 만들어내지 않는다.
  it('효능 검색과 빈 검색 결과를 지원한다', function search() {
    expect(findPackages(makeDemo().packages, '두통')[0].package_id).toBe(
      'demo-p01',
    );
    expect(findPackages(makeDemo().packages, '없는 약품')).toEqual([]);
  });
  // 제품 목록 검색은 보유 상태를 생성하지 않고 포장 연결 여부로 중복을 제거한다.
  it('포장 없는 제품을 검색하고 연결된 제품은 중복 표시하지 않는다', function catalogSearch() {
    const data = makeDemo();
    const medicine = {
      ...data.packages[0].medicines[0],
      medicine_id: 'catalog-only',
      product_code: '000000001',
      name: '합성 등록약',
      ingredients: ['합성 성분'],
      indications: ['시험 효능'],
    };
    data.catalog_medicines = [medicine];
    expect(findCatalogMedicines(data, '합성 성분 시험')).toEqual([medicine]);
    expect(findCatalogMedicines(data, '다른 성분')).toEqual([]);
    data.packages[0].medicines = [medicine];
    expect(findCatalogMedicines(data)).toEqual([]);
  });
  // 보관 검사와 반출 이력 경고를 같은 3D 관계로 취급하지 않는다.
  it('3D는 현재 보관 관계만 강조하고 빨강을 우선한다', function safetyScope() {
    const data = makeDemo();
    const alert = data.alerts[0];
    expect(riskFor('demo-p03', 'demo-p01', [alert], data.packages)).toBe(
      'amber',
    );
    expect(
      riskFor(
        'demo-p03',
        'demo-p01',
        [{ ...alert, scope: 'DAILY_WITHDRAWAL' }],
        data.packages,
      ),
    ).toBeNull();
    expect(
      riskFor(
        'demo-p03',
        'demo-p01',
        [alert, { ...alert, type: 'DUR_CONTRAINDICATION' }],
        data.packages,
      ),
    ).toBe('red');
    data.packages[2].state = 'OUT';
    expect(riskFor('demo-p03', 'demo-p01', [alert], data.packages)).toBeNull();
  });
});

// API 응답과 공개 설정의 오류가 빈 성공 화면으로 바뀌지 않도록 검증한다.
describe('입력 경계', function inputs() {
  // 선택 필드가 없는 포장도 미확인 상태로 조회할 수 있어야 한다.
  it('최소 포장 데이터가 있어도 실행된다', function partialPackage() {
    const item = packageSchema.parse({
      package_id: 'p1',
      box_id: 'b1',
      kind: 'OTC',
      state: 'STORED',
    });
    expect(item.position).toBeNull();
    expect(stockLabel(item)).toBeNull();
    expect(expiryLabel(item)).toBe('유통기한 미확인');
  });
  // 스키마 오류·중복 포장·다른 보관함 응답은 명시적 오류로 거부한다.
  it('잘못된 응답을 안전한 빈 목록으로 오해하지 않는다', function malformed() {
    // 배열이 아닌 포장 응답은 처리하지 않는다.
    expect(function invalid() {
      parseData({ packages: 'invalid' }, {}, 'box');
    }).toThrow();
    const data = makeDemo();
    // 요청한 보관함과 다른 응답을 거부한다.
    expect(function wrongBox() {
      parseData(data, { alerts: [] }, 'other');
    }).toThrow();
    data.packages.push(data.packages[0]);
    // 같은 포장 ID를 중복으로 수신하면 거부한다.
    expect(function duplicate() {
      parseData(data, { alerts: [] }, 'demo-box');
    }).toThrow();
  });
  // 치수나 주소를 비워 둔 기본 설정은 오류가 아니다.
  it('미설정은 허용하고 부분 치수와 비보안 주소는 거부한다', function settings() {
    expect(readSettings({}).issues).toEqual([]);
    expect(readSettings({ VITE_BOX_WIDTH: '300' }).issues).toHaveLength(1);
    expect(
      readSettings({ VITE_API_URL: 'http://example.com', VITE_BOX_ID: 'b1' })
        .issues,
    ).toHaveLength(1);
    expect(
      readSettings({
        VITE_API_URL: 'https://api.example.com',
        VITE_BOX_ID: 'b1',
        VITE_BOX_WIDTH: '300',
        VITE_BOX_DEPTH: '240',
        VITE_BOX_HEIGHT: '120',
      }).issues,
    ).toEqual([]);
  });
});

import { test, expect } from '@playwright/test';
import { packageSchema } from '../src/data';

// 알림을 작게 표시해도 긴 약품명과 두 가지 이동 경로를 보존한다.
test('알림 카드 높이와 줄바꿈', async function compactHistory({
  page,
  isMobile,
}) {
  if (isMobile) await page.setViewportSize({ width: 320, height: 700 });
  const medicineName = '긴이름확인용합성약품'.repeat(5);
  // 재고와 별개인 알림 이력만 합성한다.
  await page.route('**/api/**', async function inventory(route) {
    await route.fulfill({
      json: route.request().url().includes('/inventory')
        ? {
            box: { box_id: 'test-box' },
            packages: [],
            inventory_status: 'CONFIRMED',
          }
        : { alerts: [] },
    });
  });
  // 등록 안내와 긴 복용 확인을 함께 표시한다.
  await page.route(
    'https://activity.test/activity',
    async function activity(route) {
      await route.fulfill({
        json: {
          notices: [
            {
              id: 'first',
              kind: 'INITIAL_REGISTRATION',
              target: 'p1',
              medicineName: null,
              occurredAt: '2026-01-01T01:00:00Z',
            },
            {
              id: 'second',
              kind: 'OUT_CONFIRMATION',
              target: 'e1',
              medicineName,
              occurredAt: '2026-01-01T02:00:00Z',
            },
          ],
        },
      });
    },
  );
  await page.goto('/alerts');
  const cards = page.locator('.notice-history a');
  await expect(cards.first()).toHaveAttribute('href', '/?new_package=p1');
  await expect(cards.last()).toHaveAttribute('href', '/schedule?out_event=e1');
  await expect(cards.last()).toContainText(medicineName);
  expect((await cards.first().boundingBox())!.height).toBeLessThan(
    isMobile ? 105 : 70,
  );
  // 높이를 강제로 제한하거나 가로로 넘기지 않는다.
  for (const card of await cards.all()) {
    expect(
      await card.evaluate(function fits(el) {
        return (
          el.scrollHeight <= el.clientHeight &&
          el.scrollWidth <= el.clientWidth &&
          el.getBoundingClientRect().right <= window.innerWidth
        );
      }),
    ).toBe(true);
  }
});

// 일시적인 API 요청 제한이 풀리면 최신 보관함을 다시 불러온다.
test('요청 제한 후 보관함 조회를 재시도한다', async function retryThrottle({
  page,
}) {
  let calls = 0;
  await page.route('**/api/**', async function api(route) {
    if (route.request().url().includes('/inventory')) {
      calls++;
      if (calls === 1) {
        await route.fulfill({
          status: 429,
          json: { message: 'Too Many Requests' },
        });
        return;
      }
      await route.fulfill({
        json: {
          box: { box_id: 'test-box' },
          packages: [],
          inventory_status: 'CONFIRMED',
        },
      });
      return;
    }
    await route.fulfill({ json: { alerts: [] } });
  });
  await page.goto('/');
  await expect(
    page.getByRole('region', { name: '보관 약품 목록' }),
  ).toContainText('보관 약품 0');
  await expect(
    page.getByText('최신 정보를 가져오지 못했어요.', { exact: false }),
  ).toHaveCount(0);
  expect(calls).toBeGreaterThanOrEqual(2);
});

// 제품 캐시가 남아 있어도 보관 포장이 없으면 홈에 빈 보관함을 표시한다.
test('포장 없는 제품은 홈과 케어 가이드에 표시하지 않는다', async function emptyCabinet({
  page,
}) {
  const item = packageSchema.parse({
    package_id: 'p-cache',
    box_id: 'test-box',
    kind: 'OTC',
    state: 'OUT',
    name: '합성 시험약',
    medicines: [
      {
        medicine_id: 'm-cache',
        name: '합성 시험약',
        product_info_status: 'SUCCEEDED',
        product_info: {
          source: 'DYNAMODB_PRODUCT_INFO',
          indications: '두통 완화',
        },
      },
    ],
  });
  await page.route('**/api/**', async function inventory(route) {
    await route.fulfill({
      json: route.request().url().includes('/inventory')
        ? {
            box: { box_id: 'test-box' },
            packages: [],
            catalog_medicines: item.medicines,
            catalog_complete: true,
            inventory_status: 'CONFIRMED',
          }
        : { alerts: [] },
    });
  });
  await page.goto('/');
  await expect(page.getByText('보관 중 0', { exact: false })).toBeAttached();
  await expect(
    page.getByRole('region', { name: '보관 약품 목록' }),
  ).toContainText('보관 약품 0');
  await expect(page.getByText('합성 시험약')).toHaveCount(0);
  await page.goto('/care/headache');
  await expect(page.getByText('합성 시험약')).toHaveCount(0);
});

// 반출 상태는 재고 기록에 남아도 홈의 보관 목록과 3D에서 제외한다.
test('반출된 포장은 홈 보관 목록에 표시하지 않는다', async function outboundHome({
  page,
}) {
  const item = packageSchema.parse({
    package_id: 'out-p1',
    box_id: 'test-box',
    kind: 'OTC',
    state: 'OUT',
    name: '반출된 합성 시험약',
    medicines: [{ medicine_id: 'm1', name: '반출된 합성 시험약' }],
  });
  await page.route('**/api/**', async function inventory(route) {
    await route.fulfill({
      json: route.request().url().includes('/inventory')
        ? {
            box: { box_id: 'test-box' },
            packages: [item],
            inventory_status: 'CONFIRMED',
          }
        : { alerts: [] },
    });
  });
  await page.goto('/');
  await expect(page.getByText('보관 중 0', { exact: false })).toHaveCount(1);
  await expect(page.locator('[data-package="out-p1"]')).toHaveCount(0);
  await expect(page.getByText('반출된 합성 시험약')).toHaveCount(0);
});

// 합성 재고로 신규 확인과 실제 수량 입력의 서버 왕복을 검증한다.
test('신규 약 정보와 반출 미복용 이력을 저장한다', async function flow({
  page,
}) {
  const item = packageSchema.parse({
    package_id: 'p1',
    box_id: 'test-box',
    kind: 'OTC',
    state: 'STORED',
    name: '합성 시험약',
    first_registration_pending: true,
    inventory: { stock_enabled: true, initial_qty: null, estimated_qty: null },
    medicines: [
      {
        medicine_id: 'm1',
        name: '합성 시험약',
        form: 'TABLET',
        ingredients: [],
      },
    ],
  });
  let confirmed = false;
  // 목록은 저장된 합성 상태만 반영한다.
  await page.route('**/api/**', async function inventory(route) {
    await route.fulfill({
      json: route.request().url().includes('/inventory')
        ? {
            box: { box_id: 'test-box' },
            packages: [item],
            inventory_status: 'CONFIRMED',
            catalog_complete: true,
          }
        : { alerts: [] },
    });
  });
  const event = {
    eventId: 'e1',
    packageId: 'p1',
    medicineName: '합성 시험약',
    occurredAt: '2026-11-10T00:00:00Z',
    status: 'PENDING',
    quantity: null as number | null,
    unit: 'TABLET',
    recordedAt: null as string | null,
    movementCertainty: 'ESTIMATED',
    duplicateWarnings: [
      { medicineName: '먼저 복용한 합성 약', ingredients: ['검증용 성분'] },
    ],
  };
  // API에 전송된 본문을 검사한 뒤에만 성공 응답을 돌려준다.
  await page.route('https://activity.test/**', async function activity(route) {
    const path = new URL(route.request().url()).pathname;
    if (path === '/packages/p1/initial') {
      expect(route.request().postDataJSON()).toEqual({
        condition: 'USED',
        actualExpiry: '2027-12-31',
        remainingQty: 8,
      });
      item.first_registration_pending = false;
      await route.fulfill({
        json: { packageId: 'p1', firstRegistrationPending: false },
      });
    } else if (path.endsWith('/confirm')) {
      const result =
        event.eventId === 'e1'
          ? 'NOT_TAKEN'
          : event.eventId === 'e2'
            ? 'TAKEN'
            : 'DISPOSED';
      const count = event.eventId === 'e2' ? 2 : null;
      expect(route.request().postDataJSON()).toEqual({
        result,
        quantity: count,
      });
      confirmed = true;
      event.status = result;
      event.quantity = count;
      event.recordedAt = '2026-11-10T01:00:00Z';
      await route.fulfill({ json: { event } });
    } else {
      await route.fulfill({
        json: {
          pending: confirmed ? [] : [event],
          history: confirmed ? [event] : [],
        },
      });
    }
  });
  await page.goto('/?new_package=p1');
  await expect(
    page.getByText('처음 등록된 약입니다', { exact: true }),
  ).toBeVisible();
  await page.getByLabel('약품 상태').selectOption('USED');
  await page.getByLabel('유통기한', { exact: true }).fill('2027-12-31');
  await page.getByLabel('잔여 수량').fill('8');
  await page.getByRole('button', { name: '기본 정보 확인' }).click();
  await expect(
    page.getByText('처음 등록된 약입니다', { exact: true }),
  ).toHaveCount(0);
  await page.goto('/schedule?out_event=e1');
  await expect(page.getByText('복용 확인 필요', { exact: true })).toBeVisible();
  const warningCard = page.locator('.outbound-card').filter({
    hasText: '당일 중복 복용 주의',
  });
  await expect(warningCard).toContainText('같은 날 먼저 복용한 합성 약');
  await expect(warningCard).toContainText('겹치는 성분은 검증용 성분입니다.');
  await expect(
    warningCard.getByRole('button', { name: /Y.*복용/ }),
  ).toBeVisible();
  await page.getByRole('button', { name: /N.*복용/ }).click();
  await expect(page.getByText('확인할 반출 기록이 없어요.')).toBeVisible();
  await expect(warningCard).toHaveCount(0);
  await expect(
    page.locator('#outbound-history').getByText('미복용', { exact: true }),
  ).toBeVisible();
  confirmed = false;
  event.eventId = 'e2';
  event.status = 'PENDING';
  event.recordedAt = null;
  await page.goto('/schedule?out_event=e2');
  await page.reload();
  await page.getByRole('button', { name: 'Y · 복용/사용' }).click();
  await page.getByRole('spinbutton').fill('2');
  await page.getByRole('dialog').getByRole('button', { name: /저장/ }).click();
  await expect(page.getByText('확인할 반출 기록이 없어요.')).toBeVisible();
  confirmed = false;
  event.eventId = 'e3';
  event.status = 'PENDING';
  event.recordedAt = null;
  event.quantity = null;
  await page.goto('/schedule?out_event=e3');
  await page.getByRole('button', { name: '폐기', exact: true }).click();
  const disposal = page.getByRole('dialog', { name: '약품 폐기 확인' });
  await expect(disposal.getByRole('spinbutton')).toHaveCount(0);
  await disposal.getByRole('button', { name: '폐기 기록 저장' }).click();
  await expect(page.getByText('확인할 반출 기록이 없어요.')).toBeVisible();
  await expect(page.getByText('폐기 확인', { exact: true })).toBeVisible();
});

// 새 약 수량 저장과 복약 화면의 반출·복용 기록 표시를 검증한다.
test('새 약 수량을 저장하고 촬영 확인 대기는 표시하지 않는다', async function recovery({
  page,
}) {
  const medicine = {
    medicine_id: '000000001',
    product_code: '000000001',
    name: '합성 회귀 시험정',
    form: 'TABLET',
    ingredients: [],
  };
  const item = packageSchema.parse({
    package_id: 'p2',
    box_id: 'test-box',
    kind: 'OTC',
    state: 'STORED',
    name: medicine.name,
    first_registration_pending: false,
    inventory: { stock_enabled: true, initial_qty: null, estimated_qty: null },
    medicines: [medicine],
  });
  // 실제 입력을 저장한 뒤 재조회 응답에 반영한다.
  await page.route('**/api/**', async function inventory(route) {
    await route.fulfill({
      json: route.request().url().includes('/inventory')
        ? {
            box: {
              box_id: 'test-box',
              dimensions: { width: 305, depth: 165, height: 190 },
            },
            packages: [item],
            catalog_medicines: [medicine],
            catalog_complete: true,
            inventory_status: 'CONFIRMED',
          }
        : { alerts: [] },
    });
  });
  // 촬영 확인 항목이 포함된 서버 응답에서도 복용 기록만 표시한다.
  await page.route('https://activity.test/**', async function activity(route) {
    const path = new URL(route.request().url()).pathname;
    if (path === '/packages/p2/initial') {
      expect(route.request().postDataJSON()).toEqual({
        condition: 'NEW',
        actualExpiry: null,
        remainingQty: null,
      });
      item.inventory = {
        stock_enabled: true,
        initial_qty: 10,
        estimated_qty: 10,
      };
      await route.fulfill({
        json: { packageId: 'p2', firstRegistrationPending: false },
      });
    } else {
      await route.fulfill({
        json: {
          pending: [],
          history: [],
          reviews: [
            {
              eventId: 'capture-1',
              occurredAt: '2026-11-11T00:00:00Z',
              reason: 'OCR_TIMEOUT',
            },
          ],
        },
      });
    }
  });
  await page.goto('/?new_package=p2');
  await expect(
    page.getByText('식약처 포장단위가 확인되면 전체 수량이 자동으로 입력돼요.'),
  ).toBeVisible();
  await expect(page.getByRole('dialog').getByRole('spinbutton')).toHaveCount(0);
  await page.getByRole('button', { name: '기본 정보 확인' }).click();
  await expect(
    page.getByRole('button', { name: '기본 정보 확인' }),
  ).toHaveCount(0);
  await expect(
    page.getByText('전체 수량 10정', { exact: true }),
  ).toBeAttached();
  await page.goto('/schedule');
  const history = page.getByRole('region', { name: '보관함 복용 기록' });
  await expect(history.getByText('확인할 반출 기록이 없어요.')).toBeVisible();
  await expect(
    history.getByRole('heading', { name: '확인한 기록' }),
  ).toBeVisible();
  await expect(
    history.getByRole('heading', { name: /촬영 확인 대기/ }),
  ).toHaveCount(0);
});

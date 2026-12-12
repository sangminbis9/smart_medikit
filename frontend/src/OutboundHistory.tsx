import {
  useCallback,
  useEffect,
  useRef,
  useState,
  type FormEvent,
} from 'react';
import { useLocation } from 'react-router-dom';
import { z } from 'zod';
import { Badge, Dialog } from './ui';
import './outboundHistory.css';
import {
  activitySchema,
  eventSchema,
  eventId,
  activityUrl,
  type Activity,
  type OutboundEvent,
} from './activity';

// 반출 시각과 확인 시각은 한국 시간으로 구분해 표시한다.
function formatTime(value: string): string {
  return new Intl.DateTimeFormat('ko-KR', {
    timeZone: 'Asia/Seoul',
    year: 'numeric',
    month: 'short',
    day: 'numeric',
    hour: '2-digit',
    minute: '2-digit',
  }).format(new Date(value));
}

// 촬영 기록의 반출 확실성을 사용자의 복용 확인과 분리한다.
function movementLabel(item: OutboundEvent): string {
  if (item.movementCertainty === 'CONFIRMED') return '반출 확인';
  if (item.movementCertainty === 'ESTIMATED') return '반출 감지';
  return '반출 확인 필요';
}

// 보관함 반출 확인과 이력을 처방 일정과 별도로 서버에서 읽는다.
export default function OutboundHistory({
  enabled,
  onInventoryChange,
}: {
  enabled: boolean;
  onInventoryChange: () => void | Promise<void>;
}) {
  const [data, setData] = useState<Activity | null>(null);
  const [status, setStatus] = useState<'loading' | 'ready' | 'unavailable'>(
    'loading',
  );
  const [error, setError] = useState('');
  const [editing, setEditing] = useState<{
    item: OutboundEvent;
    result: 'TAKEN' | 'DISPOSED';
  } | null>(null);
  const [quantity, setQuantity] = useState('');
  const [saving, setSaving] = useState(false);
  const [formError, setFormError] = useState('');
  const request = useRef<AbortController | null>(null);
  const savingRef = useRef(false);
  const sectionRef = useRef<HTMLElement>(null);
  const scrolledId = useRef('');
  const location = useLocation();
  const selected = new URLSearchParams(location.search).get('out_event') || '';
  const selectedId = eventId.safeParse(selected).success ? selected : '';
  const baseUrl = activityUrl();
  const estimates = (data?.reviews ?? []).flatMap(
    function extractEstimate(review) {
      return review?.estimatedProduct
        ? [{ ...review, product: review.estimatedProduct }]
        : [];
    },
  );

  // 이전 요청을 취소하고 정상적인 서버 응답만 목록으로 교체한다.
  const reload = useCallback(
    async function reloadActivity() {
      request.current?.abort();
      if (!enabled || !baseUrl) {
        setStatus('unavailable');
        setData(null);
        return;
      }
      const controller = new AbortController();
      request.current = controller;
      const timeout = window.setTimeout(function abort() {
        controller.abort();
      }, 12000);
      try {
        const response = await fetch(`${baseUrl}/activity`, {
          signal: controller.signal,
          cache: 'no-store',
          headers: { Accept: 'application/json' },
        });
        if (!response.ok) throw new Error('ACTIVITY_UNAVAILABLE');
        const next = activitySchema.parse(await response.json());
        if (request.current !== controller || controller.signal.aborted) return;
        setData(next);
        setError('');
        setStatus('ready');
      } catch {
        if (request.current !== controller) return;
        setStatus('unavailable');
        setError('반출 기록을 가져오지 못했어요. 다시 시도해주세요.');
      } finally {
        window.clearTimeout(timeout);
      }
    },
    [baseUrl, enabled],
  );

  // 보이는 화면에서는 주기적으로 갱신하고 알림 클릭이나 복귀 시 즉시 재조회한다.
  useEffect(
    function observeActivity() {
      void reload();
      // 다시 온라인이 되거나 화면이 보이면 서버 상태를 확인한다.
      function refresh() {
        if (!document.hidden) void reload();
      }
      // 알림 클릭은 확인이나 복용으로 처리하지 않는다.
      function notificationOpened(event: MessageEvent) {
        if (event.data?.type === 'REFRESH') refresh();
      }
      window.addEventListener('online', refresh);
      document.addEventListener('visibilitychange', refresh);
      navigator.serviceWorker?.addEventListener('message', notificationOpened);
      const timer = window.setInterval(refresh, 30000);
      return function cleanup() {
        request.current?.abort();
        request.current = null;
        window.clearInterval(timer);
        window.removeEventListener('online', refresh);
        document.removeEventListener('visibilitychange', refresh);
        navigator.serviceWorker?.removeEventListener(
          'message',
          notificationOpened,
        );
      };
    },
    [reload],
  );

  // 알림의 반출 식별자에 해당하는 영역을 열고 최신 서버 기록만 보여준다.
  useEffect(
    function scrollToNotification() {
      if (
        status !== 'ready' ||
        !selectedId ||
        scrolledId.current === selectedId
      )
        return;
      scrolledId.current = selectedId;
      sectionRef.current?.scrollIntoView({
        behavior: 'smooth',
        block: 'start',
      });
    },
    [selectedId, status],
  );

  // 복용 수량 입력 또는 폐기 확인 대화상자를 연다.
  function begin(item: OutboundEvent, result: 'TAKEN' | 'DISPOSED') {
    setEditing({ item, result });
    setQuantity('');
    setFormError('');
  }
  // 저장 중에는 미완료 입력을 닫지 않는다.
  function close() {
    if (!savingRef.current) setEditing(null);
  }

  // 서버가 확인한 최초 응답만 대기 목록에서 제거하고 이력에 반영한다.
  async function confirm(
    item: OutboundEvent,
    result: Exclude<OutboundEvent['status'], 'PENDING'>,
    count: number | null,
  ) {
    if (savingRef.current || !baseUrl) return;
    savingRef.current = true;
    setSaving(true);
    setFormError('');
    setError('');
    const controller = new AbortController();
    const timeout = window.setTimeout(function abort() {
      controller.abort();
    }, 12000);
    try {
      const response = await fetch(
        `${baseUrl}/activity/${encodeURIComponent(item.eventId)}/confirm`,
        {
          method: 'POST',
          cache: 'no-store',
          signal: controller.signal,
          headers: {
            Accept: 'application/json',
            'Content-Type': 'application/json',
          },
          body: JSON.stringify({ result, quantity: count }),
        },
      );
      if (!response.ok) throw new Error('CONFIRM_FAILED');
      const confirmed = z
        .object({ event: eventSchema })
        .parse(await response.json()).event;
      if (
        confirmed.eventId !== item.eventId ||
        confirmed.status !== result ||
        confirmed.quantity !== count ||
        confirmed.recordedAt === null
      )
        throw new Error('INVALID_CONFIRMATION');
      setData(function apply(previous) {
        if (!previous) return previous;
        return {
          ...previous,
          pending: previous.pending.filter(function keep(entry) {
            return entry.eventId !== item.eventId;
          }),
          history: [
            confirmed,
            ...previous.history.filter(function keep(entry) {
              return entry.eventId !== item.eventId;
            }),
          ],
        };
      });
      setEditing(null);
      void onInventoryChange();
      void reload();
    } catch {
      // 시간 초과는 저장 실패를 뜻하지 않으므로 서버 상태를 다시 확인한다.
      const message =
        '저장 결과를 확인하지 못했어요. 최신 기록을 확인한 뒤 다시 시도해주세요.';
      setFormError(message);
      setError(message);
      void reload();
    } finally {
      window.clearTimeout(timeout);
      savingRef.current = false;
      setSaving(false);
    }
  }
  // 폐기는 복용 수량 없이 저장하고 복용일 때만 입력 수량을 검사한다.
  function submit(event: FormEvent) {
    event.preventDefault();
    if (!editing) return;
    const { item, result } = editing;
    const amount =
      result === 'DISPOSED' || item.unit === 'OTHER' ? null : Number(quantity);
    if (
      amount !== null &&
      (!quantity || !Number.isSafeInteger(amount) || amount <= 0)
    ) {
      setFormError('복용한 수량을 1 이상의 정수로 입력해주세요.');
      return;
    }
    void confirm(item, result, amount);
  }

  return (
    <section
      ref={sectionRef}
      id="outbound-history"
      className="outbound-history"
      aria-labelledby="outbound-history-title"
    >
      <div className="outbound-heading">
        <div>
          <h2 id="outbound-history-title">보관함 복용 기록</h2>
          <p>약을 꺼낸 뒤 실제 복용·사용 여부를 확인해주세요.</p>
        </div>
        <button
          type="button"
          className="text-button"
          onClick={reload}
          disabled={!enabled || !baseUrl || saving}
        >
          새로고침
        </button>
      </div>
      {status === 'loading' && (
        <p role="status">반출 기록을 불러오고 있어요…</p>
      )}
      {status === 'unavailable' && (
        <p role={error ? 'alert' : 'status'}>
          {error || '보관함 반출 기록 연결을 준비하고 있어요.'}
        </p>
      )}
      {status === 'ready' && data && (
        <>
          {estimates.length > 0 && (
            <>
              <h3>촬영한 약품 확인 필요</h3>
              <ul className="outbound-list">
                {estimates.map(function showEstimate({
                  eventId: id,
                  occurredAt,
                  product,
                }) {
                  return (
                    <li key={id} className="outbound-card">
                      <div>
                        <Badge tone="amber">추정 · 확인 필요</Badge>
                        <strong>{product.name}</strong>
                        <p>
                          {[
                            product.manufacturer,
                            product.dosageForm,
                            product.strength,
                          ]
                            .filter(Boolean)
                            .join(' · ')}
                        </p>
                        {occurredAt && <p>{formatTime(occurredAt)}</p>}
                        <p>실제 포장과 대조해 주세요. 재고 반영 전입니다.</p>
                        <a
                          href={`https://nedrug.mfds.go.kr/pbp/CCBBB01/getItemDetail?itemSeq=${product.productCode}`}
                          target="_blank"
                          rel="noreferrer"
                        >
                          식약처 품목 정보
                        </a>
                      </div>
                    </li>
                  );
                })}
              </ul>
            </>
          )}
          {selectedId &&
            ![...data.pending, ...data.history].some(function same(item) {
              return item.eventId === selectedId;
            }) && (
              <p role="status">
                해당 반출 기록을 찾지 못했어요. 최신 목록을 확인해주세요.
              </p>
            )}
          <h3>
            확인 대기 <span>{data.pending.length}</span>
          </h3>
          {data.pending.length === 0 ? (
            <p className="outbound-empty">확인할 반출 기록이 없어요.</p>
          ) : (
            <ul className="outbound-list">
              {data.pending.map(function pending(item) {
                // 포장 전체를 폐기할지 확인한다.
                function dispose() {
                  begin(item, 'DISPOSED');
                }
                // 클릭만으로 반출이나 복용을 확정하지 않는다.
                function yes() {
                  begin(item, 'TAKEN');
                }
                // 미복용도 서버의 확인 응답을 받은 뒤 이력으로 남긴다.
                function no() {
                  void confirm(item, 'NOT_TAKEN', null);
                }
                return (
                  <li
                    key={item.eventId}
                    className={`outbound-card ${selectedId === item.eventId ? 'outbound-selected' : ''}`}
                  >
                    <div>
                      <Badge tone="amber">복용 확인 필요</Badge>
                      <strong>{item.medicineName}</strong>
                      <p>
                        {movementLabel(item)} · {formatTime(item.occurredAt)}
                      </p>
                      {!!item.duplicateWarnings?.length && (
                        <div className="outbound-duplicate">
                          <strong>당일 중복 복용 주의</strong>
                          <ul>
                            {
                              // 앞서 복용한 약 이름과 확인된 공통 성분을 함께 표시한다.
                              item.duplicateWarnings.map(
                                function warning(entry, index) {
                                  return (
                                    <li key={index}>
                                      같은 날 {entry.medicineName} 복용 기록이
                                      있어요. 주의가 필요해요.
                                      {entry.ingredients.length > 0 &&
                                        ` 겹치는 성분은 ${entry.ingredients.join(', ')}입니다.`}
                                    </li>
                                  );
                                },
                              )
                            }
                          </ul>
                        </div>
                      )}
                    </div>
                    <div className="outbound-actions">
                      <button
                        type="button"
                        className="secondary-button outbound-dispose"
                        onClick={dispose}
                        disabled={saving}
                      >
                        폐기
                      </button>
                      <button
                        type="button"
                        className="primary-button"
                        onClick={yes}
                        disabled={saving}
                      >
                        Y · 복용/사용
                      </button>
                      <button
                        type="button"
                        className="secondary-button"
                        onClick={no}
                        disabled={saving}
                      >
                        N · 복용 안 함
                      </button>
                    </div>
                  </li>
                );
              })}
            </ul>
          )}
          <h3>확인한 기록</h3>
          {data.history.length === 0 ? (
            <p className="outbound-empty">확인한 복용 기록이 없어요.</p>
          ) : (
            <ul className="outbound-list">
              {data.history.map(function history(item) {
                return (
                  <li
                    key={item.eventId}
                    className={`outbound-card ${selectedId === item.eventId ? 'outbound-selected' : ''}`}
                  >
                    <div>
                      <Badge
                        tone={item.status === 'TAKEN' ? 'green' : 'neutral'}
                      >
                        {item.status === 'TAKEN'
                          ? '복용/사용 확인'
                          : item.status === 'DISPOSED'
                            ? '폐기 확인'
                            : '미복용'}
                      </Badge>
                      <strong>{item.medicineName}</strong>
                      <p>
                        {movementLabel(item)} · {formatTime(item.occurredAt)}
                      </p>
                      {item.status === 'TAKEN' && item.quantity !== null && (
                        <p>
                          확인 수량 {item.quantity}
                          {item.unit === 'CAPSULE' ? '캡슐' : '정'}
                        </p>
                      )}
                      {item.recordedAt && (
                        <small>확인 {formatTime(item.recordedAt)}</small>
                      )}
                    </div>
                  </li>
                );
              })}
            </ul>
          )}
        </>
      )}
      {error && status === 'ready' && (
        <p className="form-error" role="alert">
          {error}
        </p>
      )}
      {editing && (
        <Dialog
          title={
            editing.result === 'DISPOSED' ? '약품 폐기 확인' : '복용·사용 확인'
          }
          onClose={close}
          closeDisabled={saving}
        >
          <form onSubmit={submit} className="outbound-confirm">
            <p>
              <strong>{editing.item.medicineName}</strong> ·{' '}
              {formatTime(editing.item.occurredAt)}
            </p>
            <p>
              {editing.result === 'DISPOSED'
                ? '이 포장을 폐기했나요? 확인하면 보관 약품 목록에서 제외됩니다.'
                : '실제로 복용하거나 사용하셨나요?'}
            </p>
            {editing.result === 'TAKEN' && editing.item.unit !== 'OTHER' && (
              <label>
                복용한 수량 ({editing.item.unit === 'CAPSULE' ? '캡슐' : '정'})
                <input
                  type="number"
                  inputMode="numeric"
                  min="1"
                  step="1"
                  value={quantity}
                  onChange={function change(event) {
                    setQuantity(event.target.value);
                    setFormError('');
                  }}
                  required
                />
              </label>
            )}
            {formError && (
              <p className="form-error" role="alert">
                {formError}
              </p>
            )}
            <button
              className={
                editing.result === 'DISPOSED'
                  ? 'secondary-button outbound-dispose'
                  : 'primary-button'
              }
              disabled={saving}
            >
              {saving
                ? '저장 중…'
                : editing.result === 'DISPOSED'
                  ? '폐기 기록 저장'
                  : '복용/사용 기록 저장'}
            </button>
          </form>
        </Dialog>
      )}
    </section>
  );
}

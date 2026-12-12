import { useEffect, useRef, useState, type ChangeEvent } from 'react';
import { Link, useParams, useSearchParams } from 'react-router-dom';
import { careCategories, careGuides, findCareGuides } from './careGuides';
import type { Medkit } from './useMedkit';
import { Badge, EmptyState, Icon, Note } from './ui';
import CareMedicines from './CareMedicines';

const symptomIcons: Record<string, string> = {
  headache: '🤕',
  fever: '🌡️',
  'muscle-ache': '💪',
  'period-pain': '🌸',
  'joint-pain': '🦴',
  'runny-nose': '🤧',
  'blocked-nose': '👃',
  sneezing: '🤧',
  'sore-throat': '🗣️',
  'dry-cough': '😷',
  'productive-cough': '🫁',
  indigestion: '🍽️',
  heartburn: '🔥',
  bloating: '🫧',
  diarrhoea: '💧',
  constipation: '🚻',
  'motion-sickness': '🚗',
  'allergic-rhinitis': '🌼',
  hives: '✋',
  'insect-bite': '🦟',
  'mouth-ulcer': '👄',
  toothache: '🦷',
  'dry-eyes': '👁️',
  'itchy-eyes': '👀',
  'athletes-foot': '🦶',
  'contact-dermatitis': '🖐️',
  acne: '🫧',
  'cold-sore': '👄',
  cuts: '🩹',
  burns: '🔥',
  sprains: '🦵',
  sunburn: '☀️',
};

// 검색과 카테고리를 주소에 남겨 상세 화면에서 돌아와도 탐색을 유지한다.
export function CareIndex() {
  const [params, setParams] = useSearchParams();
  const urlQuery = params.get('q') || '';
  const [query, setQuery] = useState(urlQuery);
  const [composing, setComposing] = useState(false);
  const category = params.get('category') || '';
  const results = findCareGuides(query, category);
  // 뒤로 가기와 외부 링크에서 전달된 검색어를 입력창에 반영한다.
  useEffect(
    function syncQuery() {
      setQuery(urlQuery);
    },
    [urlQuery],
  );
  // 조합이 끝난 검색어만 주소에 모아 반영해 입력 중 라우팅을 줄인다.
  useEffect(
    function syncAddress() {
      if (composing || query === urlQuery) return;
      const timer = window.setTimeout(function updateAddress() {
        const next = new URLSearchParams(params);
        if (query) next.set('q', query);
        else next.delete('q');
        setParams(next, { replace: true });
      }, 250);
      return function cancelUpdate() {
        window.clearTimeout(timer);
      };
    },
    [composing, query, urlQuery, params, setParams],
  );
  const currentParams = new URLSearchParams(params);
  if (query) currentParams.set('q', query);
  else currentParams.delete('q');
  // 조합 중에도 입력창과 검색 결과는 즉시 갱신한다.
  function search(event: ChangeEvent<HTMLInputElement>) {
    setQuery(event.target.value);
  }
  // 카테고리 선택과 검색을 초기화한다.
  function reset() {
    setQuery('');
    setParams({});
  }
  return (
    <div className="standard-page care-page">
      <header className="care-intro">
        <div className="care-eyebrow">
          <Icon name="memo" /> 우리집 건강 안내
        </div>
        <h1>증상별 케어 가이드</h1>
        <p>
          어디가 불편하신가요?
          <br />
          일반적인 건강정보와 등록된 제품의 효능 원문을 살펴보세요.
        </p>
      </header>
      <label className="care-search">
        <Icon name="search" />
        <span className="sr-only">증상 검색</span>
        <input
          type="search"
          value={query}
          onChange={search}
          onCompositionStart={function startComposition() {
            setComposing(true);
          }}
          onCompositionEnd={function endComposition(event) {
            setQuery(event.currentTarget.value);
            setComposing(false);
          }}
          placeholder="증상으로 찾아보세요. 예: 두통, 코막힘"
        />
      </label>
      <nav className="care-filters" aria-label="증상 카테고리">
        <Link
          to={`/care${query ? `?q=${encodeURIComponent(query)}` : ''}`}
          aria-current={!category ? 'page' : undefined}
        >
          전체
        </Link>
        {careCategories.map(
          // 기존 검색을 유지한 채 카테고리만 전환한다.
          function filter(name) {
            const next = new URLSearchParams(currentParams);
            next.set('category', name);
            return (
              <Link
                key={name}
                to={`/care?${next}`}
                aria-current={category === name ? 'page' : undefined}
              >
                {name}
              </Link>
            );
          },
        )}
      </nav>
      {query && (
        <p className="care-result-count" role="status">
          “{query}” 검색 결과 <strong>{results.length}개</strong>
        </p>
      )}
      {!results.length && (
        <EmptyState
          title="검색한 증상을 찾지 못했어요"
          action={
            <button className="secondary-button" onClick={reset}>
              전체 증상 보기
            </button>
          }
        >
          다른 증상명으로 검색하거나 카테고리를 바꿔보세요.
        </EmptyState>
      )}
      <div className="care-category-grid">
        {careCategories.map(
          // 증상이 없는 카테고리는 검색 결과에서 숨긴다.
          function categorySection(name, index) {
            // 해당 카테고리의 증상만 묶는다.
            const items = results.filter(function belongs(item) {
              return item.category === name;
            });
            if (!items.length) return null;
            return (
              <section className="care-category-card" key={name}>
                <div className="care-category-heading">
                  <span className="care-category-number">
                    {String(index + 1).padStart(2, '0')}
                  </span>
                  <h2>{name}</h2>
                  <small>{items.length}개</small>
                </div>
                <div className="care-symptom-list">
                  {items.map(
                    // 상세 링크에 탐색 조건을 전달한다.
                    function symptom(item) {
                      return (
                        <Link
                          key={item.id}
                          to={`/care/${item.id}${currentParams.size ? `?${currentParams}` : ''}`}
                          className="care-symptom-link"
                        >
                          <span className="care-symptom-label">
                            <span
                              className="care-symptom-icon"
                              aria-hidden="true"
                            >
                              {symptomIcons[item.id] || '🩺'}
                            </span>
                            {item.name}
                          </span>
                          <Icon name="next" />
                        </Link>
                      );
                    },
                  )}
                </div>
              </section>
            );
          },
        )}
      </div>

      <Note tone="neutral">
        의료 전문가의 검토를 받지 않은 시연용 일반 건강정보이며 진단이나 개인별
        복용 지시가 아니에요. 어린이·임산부·기저질환자·다른 약을 복용 중인 분은
        의사 또는 약사와 먼저 상담하세요.
      </Note>
    </div>
  );
}

// 증상별 대처·위험 신호와 근거가 확인된 보관 제품을 같은 화면에서 보여준다.
export function CareDetail({ kit }: { kit: Medkit }) {
  const { symptomId } = useParams();
  const [params] = useSearchParams();
  const heading = useRef<HTMLHeadingElement>(null);
  // 주소의 정확한 ID만 사용하고 다른 증상으로 대체하지 않는다.
  const guide = careGuides.find(function same(item) {
    return item.id === symptomId;
  });
  useEffect(
    // 상세 이동 때 제목을 읽고 위에서부터 내용을 볼 수 있게 한다.
    function focusGuide() {
      heading.current?.focus();
    },
    [symptomId],
  );
  const back = `/care${params.size ? `?${params}` : ''}`;
  if (!guide)
    return (
      <div className="standard-page">
        <EmptyState
          title="이 증상 가이드를 찾을 수 없어요"
          action={
            <Link className="secondary-button" to="/care">
              전체 증상 보기
            </Link>
          }
        >
          증상 목록에서 다시 선택해주세요.
        </EmptyState>
      </div>
    );
  return (
    <div className="standard-page care-page care-detail">
      <Link className="care-back" to={back}>
        <Icon name="back" /> 증상 목록으로
      </Link>
      <header className="care-detail-heading">
        <Badge tone="green">{guide.category}</Badge>
        <h1 ref={heading} tabIndex={-1}>
          {guide.name}
        </h1>
        <p>{guide.description}</p>
      </header>
      <CareMedicines kit={kit} guide={guide} />
      <div className="care-detail-grid">
        <section aria-labelledby="care-steps-title">
          <div className="care-section-heading">
            <h2 id="care-steps-title">대처 방법</h2>
            <span>{guide.steps.length}단계</span>
          </div>
          <ol className="care-steps">
            {guide.steps.map(
              // 단계의 비약물 설명을 먼저 보여주고 필요한 유형만 연결한다.
              function step(item, index) {
                return (
                  <li
                    className={`care-step care-step-${index % 3}`}
                    key={item.title}
                  >
                    <span className="care-step-number" aria-hidden="true">
                      {String(index + 1).padStart(2, '0')}
                    </span>
                    <div className="care-step-content">
                      <h3>{item.title}</h3>
                      <p>{item.description}</p>
                    </div>
                  </li>
                );
              },
            )}
          </ol>
        </section>
      </div>
      <section className="care-warnings" aria-labelledby="care-warning-title">
        <h2 id="care-warning-title">이럴 때는 진료가 필요해요</h2>
        <ul>
          {guide.warningSigns.map(
            // 증상별로 확인한 진료 필요 신호를 모두 표시한다.
            function warning(text) {
              return <li key={text}>{text}</li>;
            },
          )}
        </ul>
      </section>
      <section className="care-sources">
        <h2>안내의 근거</h2>
        <p>
          출처 확인 {guide.sourceCheckedAt} · 일반 자가관리 정보와 국내 제품
          허가정보는 별도로 확인해요.
        </p>
        <ul>
          {guide.sources.map(
            // 검토한 원문을 새 탭에서 열고 현재 탐색은 보존한다.
            function source(item) {
              return (
                <li key={item.url}>
                  <a href={item.url} target="_blank" rel="noreferrer">
                    {item.title} ↗
                  </a>
                </li>
              );
            },
          )}
        </ul>
      </section>
    </div>
  );
}

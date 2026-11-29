import {
  useEffect,
  useRef,
  useState,
  type ChangeEvent,
  type FormEvent,
} from 'react';
import { Dialog } from './ui';
import type { PhotoMedicine } from './prescriptionPhoto';

const photoTypes = ['image/jpeg', 'image/png', 'image/webp'];
const maxPhotoBytes = 15 * 1024 * 1024;

// 한 장의 약봉투 사진을 선택하여 기존 등록창에 넣을 약 목록을 만든다.
export function MedicationPhotoDialog({
  onClose,
  onRead,
}: {
  onClose: () => void;
  onRead: (items: PhotoMedicine[]) => void;
}) {
  const [photo, setPhoto] = useState<{ file: File; url: string } | null>(null);
  const [working, setWorking] = useState('');
  const [error, setError] = useState('');
  const currentRequest = useRef<AbortController | null>(null);

  // 미리보기 교체·닫기 후 브라우저의 임시 이미지 참조를 해제한다.
  useEffect(
    function managePreview() {
      return function releasePreview() {
        if (photo) URL.revokeObjectURL(photo.url);
      };
    },
    [photo],
  );

  // 복약 탭에서 나갈 때 진행 중인 판독을 취소한다.
  useEffect(function cancelOnUnmount() {
    return function cancelReading() {
      const request = currentRequest.current;
      currentRequest.current = null;
      request?.abort();
    };
  }, []);

  // 한 장의 지원 이미지 파일만 메모리에 연다.
  function changePhoto(event: ChangeEvent<HTMLInputElement>) {
    const next = event.target.files?.[0];
    event.target.value = '';
    if (!next) return;
    setError('');
    setPhoto(null);
    if (
      !photoTypes.includes(next.type) ||
      !next.size ||
      next.size > maxPhotoBytes
    ) {
      setError('15 MB 이하의 JPG, PNG 또는 WebP 사진을 선택해 주세요.');
      return;
    }
    setPhoto({ file: next, url: URL.createObjectURL(next) });
  }

  // 분석은 기존 등록창의 초안만 채우며 완료 전에는 저장하지 않는다.
  async function readPhoto(event: FormEvent) {
    event.preventDefault();
    if (!photo || currentRequest.current) return;
    const request = new AbortController();
    currentRequest.current = request;
    setError('');
    setWorking('사진 판독을 준비하고 있어요…');
    const timeout = window.setTimeout(function abortSlowRead() {
      request.abort();
    }, 90000);
    try {
      const { readPrescriptionPhoto } = await import('./prescriptionPhotoOcr');
      request.signal.throwIfAborted();
      const items = await readPrescriptionPhoto(
        photo.file,
        request.signal,
        function markReading() {
          setWorking('약 이름을 읽고 있어요…');
        },
      );
      request.signal.throwIfAborted();
      if (items.length > 30) {
        setError('한 처방 묶음에 약을 30개까지 등록할 수 있어요.');
        return;
      }
      if (
        !items.some(function hasName(item) {
          return item.name !== '';
        })
      ) {
        setError(
          '약 이름을 읽지 못했어요. 약품명 제목과 목록이 선명한 사진을 선택해 주세요.',
        );
        return;
      }
      onRead(items);
    } catch {
      if (currentRequest.current !== request) return;
      setError(
        request.signal.aborted
          ? '사진을 읽는 데 시간이 오래 걸렸어요. 다시 시도해 주세요.'
          : '사진 판독을 완료하지 못했어요. 다른 사진을 선택하거나 다시 시도해 주세요.',
      );
    } finally {
      window.clearTimeout(timeout);
      if (currentRequest.current === request) {
        currentRequest.current = null;
        setWorking('');
      }
    }
  }

  // 닫은 뒤 판독 결과나 오류가 이전 화면으로 돌아오지 않게 한다.
  function close() {
    const request = currentRequest.current;
    currentRequest.current = null;
    request?.abort();
    onClose();
  }

  return (
    <Dialog
      title="사진으로 등록하기"
      className="medication-dialog"
      onClose={close}
    >
      <form
        className="medication-photo-form"
        onSubmit={readPhoto}
        aria-busy={Boolean(working)}
      >
        <p className="medication-form-intro">
          약 이름이 보이는 약봉투 사진 한 장을 선택해 주세요. 사진은 이
          기기에서만 처리돼요.
        </p>
        <label className="medication-field">
          약봉투 사진
          <input
            type="file"
            accept={photoTypes.join(',')}
            onChange={changePhoto}
            disabled={Boolean(working)}
          />
        </label>
        {photo && (
          <img
            className="medication-photo-preview"
            src={photo.url}
            alt="선택한 약봉투 사진"
          />
        )}
        {working && (
          <p className="medication-hint" role="status">
            {working}
          </p>
        )}
        {error && (
          <p className="medication-form-error" role="alert">
            {error}
          </p>
        )}
        <div className="medication-form-actions">
          <button type="button" className="secondary-button" onClick={close}>
            취소
          </button>
          <button
            type="submit"
            className="primary-button"
            disabled={!photo || Boolean(working)}
          >
            입력
          </button>
        </div>
      </form>
    </Dialog>
  );
}

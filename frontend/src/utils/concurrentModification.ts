export const CONCURRENT_MODIFICATION_ERROR = 'concurrent_modification';
export const CONCURRENT_MODIFICATION_MESSAGE =
  'This item was changed or removed elsewhere. It has been reloaded — please review and try again.';

export const isConcurrentModificationError = (error: unknown): boolean => {
  if (!error || typeof error !== 'object') return false;
  const { httpStatus, detail } = error as { httpStatus?: unknown; detail?: unknown };
  return (
    httpStatus === 409 &&
    detail !== null &&
    typeof detail === 'object' &&
    'error' in detail &&
    detail.error === CONCURRENT_MODIFICATION_ERROR
  );
};

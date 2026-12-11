export const getHttpStatus = (error: unknown): number | undefined => {
  if (!error || typeof error !== 'object' || !('httpStatus' in error)) return undefined;
  return typeof error.httpStatus === 'number' ? error.httpStatus : undefined;
};

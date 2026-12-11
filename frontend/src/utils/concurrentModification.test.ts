import { describe, expect, it } from 'vitest';
import { isConcurrentModificationError } from './concurrentModification';

describe('isConcurrentModificationError', () => {
  it.each([
    { error: 'concurrent_modification', message: 'x' },
    { error: 'concurrent_modification' },
  ])('recognizes the wire error code independently of the message', detail => {
    expect(isConcurrentModificationError({ httpStatus: 409, detail })).toBe(true);
  });

  it.each([
    { httpStatus: 409, detail: { error: 'conflict' } },
    { httpStatus: 409, detail: { error: 'federated_resource_read_only' } },
    { httpStatus: 409, detail: 'concurrent_modification' },
    { httpStatus: 409, detail: null },
    { httpStatus: 409 },
    { httpStatus: 500, detail: { error: 'concurrent_modification' } },
    null,
  ])('ignores other responses (%j)', error => {
    expect(isConcurrentModificationError(error)).toBe(false);
  });
});

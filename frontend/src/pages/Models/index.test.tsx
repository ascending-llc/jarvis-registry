// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen, within } from '@testing-library/react';
import type { ReactNode } from 'react';
import { Link, MemoryRouter } from 'react-router-dom';
import { afterEach, expect, test, vi } from 'vitest';
import type { ModelSourceDetail } from '@/services/model/type';
import { CONCURRENT_MODIFICATION_ERROR, CONCURRENT_MODIFICATION_MESSAGE } from '@/utils/concurrentModification';
import ModelsPage from './index';

const api = vi.hoisted(() => ({
  getEmbeddingReindexJobs: vi.fn().mockResolvedValue({ jobs: [] }),
  getModelSourceDetail: vi.fn(),
  updateModelSource: vi.fn(),
  deleteModelSource: vi.fn(),
}));
const showToast = vi.fn();
const refreshModelData = vi.fn();
const setModels = vi.fn();
vi.mock('@/services', () => ({ default: { MODEL: api } }));
vi.mock('@/components/Layout', () => ({ default: ({ children }: { children: ReactNode }) => children }));
vi.mock('@/contexts/AuthContext', () => ({ useAuth: () => ({ user: { scopes: ['models-write'] } }) }));
vi.mock('@/contexts/GlobalContext', () => ({ useGlobal: () => ({ showToast }) }));
vi.mock('@/contexts/ServerContext', () => ({
  useServer: () => ({ models: [], modelStats: {}, modelSelection: {}, refreshModelData, setModels }),
}));

const model: ModelSourceDetail = {
  id: 'one',
  displayName: 'First model',
  description: null,
  tags: [],
  mode: 'chat',
  providerType: 'openai',
  providerConfig: { providerType: 'openai', modelId: 'gpt-4o', baseUrl: null, hasApiKey: true },
  createdAt: '2025-01-01T00:00:00Z',
  updatedAt: '2025-01-01T00:00:00Z',
  createdBy: null,
  updatedBy: null,
};
const conflict = { httpStatus: 409, detail: { error: CONCURRENT_MODIFICATION_ERROR } };

function renderPage() {
  render(
    <MemoryRouter
      initialEntries={['/models?id=one&edit=true']}
      future={{ v7_startTransition: true, v7_relativeSplatPath: true }}
    >
      <Link to='/models?id=two&edit=true'>Open second model</Link>
      <ModelsPage />
    </MemoryRouter>,
  );
}

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

test.each([
  'update',
  'delete',
] as const)('%s conflict resets the edit form from the detail response', async operation => {
  api.getModelSourceDetail
    .mockResolvedValueOnce(model)
    .mockResolvedValueOnce({ ...model, displayName: 'Stored title' });
  const mutation = operation === 'update' ? api.updateModelSource : api.deleteModelSource;
  mutation.mockRejectedValueOnce(conflict);
  renderPage();
  fireEvent.change(await screen.findByDisplayValue(model.displayName), { target: { value: 'Edited locally' } });
  if (operation === 'update') {
    fireEvent.click(screen.getByRole('button', { name: 'Update' }));
  } else {
    fireEvent.click(screen.getByRole('button', { name: 'Delete model' }));
    fireEvent.click(within(screen.getByRole('dialog')).getByRole('button', { name: 'Delete' }));
  }
  expect(await screen.findByDisplayValue('Stored title')).toBeTruthy();
  expect(screen.queryByRole('dialog')).toBeNull();
  expect(showToast.mock.calls).toEqual([[CONCURRENT_MODIFICATION_MESSAGE, 'info']]);
  expect(api.getModelSourceDetail.mock.calls).toEqual([[model.id], [model.id]]);
  expect(mutation).toHaveBeenCalledTimes(1);
  expect(refreshModelData.mock.calls).toEqual([[true]]);
  expect(setModels).not.toHaveBeenCalled();
});

test('a late update conflict does not reload the previous model into the current form', async () => {
  let rejectUpdate!: (reason: unknown) => void;
  api.updateModelSource.mockReturnValueOnce(
    new Promise((_, reject) => {
      rejectUpdate = reject;
    }),
  );
  api.getModelSourceDetail
    .mockResolvedValueOnce(model)
    .mockResolvedValueOnce({ ...model, id: 'two', displayName: 'Second model' });
  renderPage();
  await screen.findByDisplayValue(model.displayName);
  fireEvent.click(screen.getByRole('button', { name: 'Update' }));
  fireEvent.click(screen.getByRole('link', { name: 'Open second model' }));
  await screen.findByDisplayValue('Second model');
  await act(async () => rejectUpdate(conflict));
  expect(screen.getByDisplayValue('Second model')).toBeTruthy();
  expect(api.getModelSourceDetail.mock.calls).toEqual([['one'], ['two']]);
  expect(refreshModelData.mock.calls).toEqual([[true]]);
});

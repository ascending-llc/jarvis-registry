// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import type { ReactNode } from 'react';
import { createMemoryRouter, RouterProvider } from 'react-router-dom';
import { afterEach, expect, test, vi } from 'vitest';
import type { SkillDetail } from '@/services/skill/type';
import { CONCURRENT_MODIFICATION_ERROR, CONCURRENT_MODIFICATION_MESSAGE } from '@/utils/concurrentModification';
import SkillsPage from './index';

const api = vi.hoisted(() => ({
  getSkillDetail: vi.fn(),
  updateSkill: vi.fn(),
  createSkill: vi.fn(),
  toggleSkillState: vi.fn(),
  deleteSkill: vi.fn(),
}));
const showToast = vi.fn();
const refreshSkillData = vi.fn();
const setSkills = vi.fn();
const updateSkillMetadata = vi.fn();
vi.mock('@/services', () => ({ default: { SKILL: api } }));
vi.mock('@/components/Layout', () => ({ default: ({ children }: { children: ReactNode }) => children }));
vi.mock('@/contexts/AuthContext', () => ({ useAuth: () => ({ user: { username: 'author' } }) }));
vi.mock('@/contexts/GlobalContext', () => ({ useGlobal: () => ({ showToast }) }));
vi.mock('@/contexts/ServerContext', () => ({
  useServer: () => ({ skills: [skill], setSkills, refreshSkillData, updateSkillMetadata }),
}));
vi.mock('./SkillContentPanel', () => ({ default: () => null }));
vi.mock('./useSkillScan', () => ({ default: () => ({}) }));

const skill: SkillDetail = {
  id: 'skill-1',
  name: 'review',
  displayTitle: 'Review skill',
  description: 'Review pull requests',
  category: 'Code',
  tags: [],
  version: 1,
  fileCount: 0,
  alwaysApply: false,
  enabled: true,
  author: 'author',
  authorName: 'Author',
  source: 'inline',
  createdByRegistry: true,
  origin: { kind: 'registry' },
  permissions: { VIEW: true, EDIT: true, DELETE: true, SHARE: true },
  body: 'Review the changes.',
  frontmatter: {},
  userInvocable: true,
  disableModelInvocation: false,
  files: [],
};
const conflict = { httpStatus: 409, detail: { error: CONCURRENT_MODIFICATION_ERROR } };

function renderPage(search: string) {
  const router = createMemoryRouter(
    [
      { path: '/skills', element: <SkillsPage /> },
      { path: '/models', element: <h1>Models</h1> },
    ],
    { initialEntries: [`/skills${search}`] },
  );
  render(<RouterProvider router={router} future={{ v7_startTransition: true }} />);
  return router;
}

async function submitMutation(operation: 'update' | 'toggle') {
  if (operation === 'toggle') {
    fireEvent.click(await screen.findByRole('switch'));
    return;
  }
  fireEvent.click(await screen.findByRole('button', { name: 'Edit' }));
  fireEvent.change(screen.getByLabelText('Skill name'), { target: { value: 'Local draft' } });
  fireEvent.click(screen.getByRole('button', { name: 'Save' }));
}

async function submitNewSkill() {
  fireEvent.change(await screen.findByLabelText('Skill name'), { target: { value: 'New skill' } });
  fireEvent.change(screen.getByLabelText('Skill description'), { target: { value: 'Description' } });
  fireEvent.click(screen.getByRole('button', { name: 'Save' }));
}

function pendingConflict() {
  let reject!: (reason: unknown) => void;
  const promise = new Promise<never>((_, rejectPromise) => {
    reject = rejectPromise;
  });
  return { promise, reject: () => reject(conflict) };
}

afterEach(() => {
  cleanup();
  vi.resetAllMocks();
});

test.each(['update', 'toggle'] as const)('%s conflict reloads the saved skill and list', async operation => {
  api.getSkillDetail.mockResolvedValueOnce(skill).mockResolvedValueOnce({ ...skill, displayTitle: 'Stored title' });
  const mutation = operation === 'update' ? api.updateSkill : api.toggleSkillState;
  mutation.mockRejectedValue(conflict);
  renderPage('?skill=skill-1');
  await submitMutation(operation);
  expect(await screen.findByRole('heading', { name: 'Stored title' })).toBeTruthy();
  expect(showToast.mock.calls).toEqual([[CONCURRENT_MODIFICATION_MESSAGE, 'info']]);
  expect(refreshSkillData).toHaveBeenCalledWith(true, { afterWrite: true });
  expect(api.getSkillDetail.mock.calls).toEqual([[skill.id], [skill.id]]);
  expect(mutation).toHaveBeenCalledTimes(1);
  expect(setSkills).not.toHaveBeenCalled();
  expect(updateSkillMetadata).not.toHaveBeenCalled();
});

test('a duplicate-name 409 preserves the draft and its specific error', async () => {
  api.getSkillDetail.mockResolvedValue(skill);
  api.updateSkill.mockRejectedValue({ httpStatus: 409, detail: { error: 'conflict' } });
  renderPage('?skill=skill-1');
  await submitMutation('update');
  await waitFor(() => expect(showToast.mock.calls).toEqual([['A skill with this name already exists.', 'error']]));
  expect(screen.getByDisplayValue('Local draft')).toBeTruthy();
  expect(api.getSkillDetail).toHaveBeenCalledTimes(1);
  expect(refreshSkillData).not.toHaveBeenCalled();
});

test('a toggle conflict after creation opens the new skill and reads its current detail once', async () => {
  api.createSkill.mockResolvedValue(skill);
  api.toggleSkillState.mockRejectedValue(conflict);
  api.getSkillDetail.mockResolvedValue({ ...skill, displayTitle: 'Stored title' });
  renderPage('?create=true');
  await submitNewSkill();
  expect(await screen.findByRole('heading', { name: 'Stored title' })).toBeTruthy();
  expect(api.createSkill).toHaveBeenCalledTimes(1);
  expect(api.toggleSkillState.mock.calls).toEqual([[skill.id, { enabled: false }]]);
  expect(api.getSkillDetail.mock.calls).toEqual([[skill.id]]);
  expect(updateSkillMetadata).not.toHaveBeenCalled();
  expect(refreshSkillData).toHaveBeenCalledWith(true, { afterWrite: true });
  expect(showToast.mock.calls).toEqual([[CONCURRENT_MODIFICATION_MESSAGE, 'info']]);
});

test('a late disable conflict after creation leaves the user on their current page', async () => {
  const pending = pendingConflict();
  api.createSkill.mockResolvedValue(skill);
  api.toggleSkillState.mockReturnValueOnce(pending.promise);
  const router = renderPage('?create=true');
  await submitNewSkill();
  await waitFor(() => expect(api.toggleSkillState).toHaveBeenCalledOnce());
  await act(() => router.navigate('/models'));
  await act(async () => pending.reject());

  expect(screen.getByRole('heading', { name: 'Models' })).toBeTruthy();
  expect(api.getSkillDetail).not.toHaveBeenCalled();
  expect(refreshSkillData.mock.calls).toEqual([[true, { afterWrite: true }]]);
});

test.each([
  'update',
  'toggle',
] as const)('a late %s conflict refreshes only the list after navigating back', async operation => {
  const pending = pendingConflict();
  api.getSkillDetail.mockResolvedValue(skill);
  const mutation = operation === 'update' ? api.updateSkill : api.toggleSkillState;
  mutation.mockReturnValueOnce(pending.promise);
  const router = renderPage('?skill=skill-1');
  await submitMutation(operation);
  await act(() => router.navigate('/skills'));
  await waitFor(() => expect(refreshSkillData).toHaveBeenCalledWith(true));
  refreshSkillData.mockClear();
  await act(async () => pending.reject());

  expect(screen.getByRole('button', { name: 'Delete Review skill' })).toBeTruthy();
  expect(refreshSkillData.mock.calls).toEqual([[true, { afterWrite: true }]]);
  expect(api.getSkillDetail.mock.calls).toEqual([[skill.id]]);
  expect(mutation).toHaveBeenCalledOnce();
});

test('delete conflict closes the dialog and refreshes the list without removing the row locally', async () => {
  api.deleteSkill.mockRejectedValue(conflict);
  renderPage('');
  fireEvent.click(screen.getByRole('button', { name: 'Delete Review skill' }));
  fireEvent.click(within(screen.getByRole('dialog')).getByRole('button', { name: 'Delete' }));
  await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
  expect(refreshSkillData).toHaveBeenCalledWith(true, { afterWrite: true });
  expect(showToast.mock.calls).toEqual([[CONCURRENT_MODIFICATION_MESSAGE, 'info']]);
  expect(api.deleteSkill.mock.calls).toEqual([[skill.id]]);
  expect(setSkills).not.toHaveBeenCalled();
});

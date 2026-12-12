// @vitest-environment jsdom
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { expect, test, vi } from 'vitest';
import SERVICES from '@/services';
import { CONCURRENT_MODIFICATION_ERROR, CONCURRENT_MODIFICATION_MESSAGE } from '@/utils/concurrentModification';
import WorkflowCard from './WorkflowCard';

const mocks = vi.hoisted(() => ({ showToast: vi.fn(), handleWorkflowUpdate: vi.fn(), refreshWorkflowData: vi.fn() }));
vi.mock('@/contexts/GlobalContext', () => ({ useGlobal: () => ({ showToast: mocks.showToast }) }));
vi.mock('@/contexts/ServerContext', () => ({ useServer: () => mocks }));
vi.mock('@/services', () => ({ default: { WORKFLOW: { toggleWorkflowState: vi.fn() } } }));

test('a toggle conflict reloads workflows and leaves the switch at its stored value', async () => {
  vi.mocked(SERVICES.WORKFLOW.toggleWorkflowState).mockRejectedValueOnce({
    httpStatus: 409,
    detail: { error: CONCURRENT_MODIFICATION_ERROR },
  });
  render(
    <MemoryRouter future={{ v7_startTransition: true, v7_relativeSplatPath: true }}>
      <WorkflowCard
        workflow={{
          id: 'flow-1',
          name: 'Workflow',
          description: '',
          enabled: false,
          status: 'inactive',
          nodeCount: 1,
          runCount: 0,
          permissions: { VIEW: true, EDIT: true, DELETE: false, SHARE: false },
          createdAt: '',
          updatedAt: '',
        }}
      />
    </MemoryRouter>,
  );

  const toggle = screen.getByRole<HTMLInputElement>('checkbox');
  fireEvent.click(toggle);

  await waitFor(() => expect(mocks.refreshWorkflowData).toHaveBeenCalledWith(true));
  expect(SERVICES.WORKFLOW.toggleWorkflowState).toHaveBeenCalledTimes(1);
  expect(mocks.handleWorkflowUpdate).not.toHaveBeenCalled();
  expect(mocks.showToast.mock.calls).toEqual([[CONCURRENT_MODIFICATION_MESSAGE, 'info']]);
  expect(toggle.checked).toBe(false);
});

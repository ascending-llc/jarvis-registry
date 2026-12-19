// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import type React from 'react';
import { afterEach, describe, expect, test, vi } from 'vitest';

import type { StepRequirementSummary, WorkflowRunStatusResponse } from '@/services/workflow/type';
import { GateApprovalToolbar } from './GateApprovalToolbar';

const mocks = vi.hoisted(() => ({
  showToast: vi.fn(),
  resolveRequirement: vi.fn(),
  refetchActiveRun: vi.fn(),
  runtime: {
    activeRun: null as WorkflowRunStatusResponse | null,
    canControlWorkflow: true,
    canResolveGates: true,
    triggeringUsername: 'alice' as string | null,
    getPendingConfirmation: vi.fn(),
    resolveRequirement: vi.fn(),
    refetchActiveRun: vi.fn(),
  },
}));

vi.mock('@xyflow/react', () => ({
  Position: { Top: 'top' },
  NodeToolbar: ({ isVisible, children }: { isVisible?: boolean; children?: React.ReactNode }) =>
    isVisible ? <div data-testid='node-toolbar'>{children}</div> : null,
}));

vi.mock('@/contexts/GlobalContext', () => ({
  useGlobal: () => ({ showToast: mocks.showToast }),
}));

vi.mock('../runtime/WorkflowRuntimeContext', () => ({
  useWorkflowRuntime: () => mocks.runtime,
}));

const pendingRequirement: StepRequirementSummary = {
  stepId: 'step-1',
  stepName: 'Send Email',
  requiresConfirmation: true,
  confirmationMessage: 'Approve sending email?',
  confirmed: null,
  onReject: 'cancel',
};

const makeActiveRun = (overrides: Partial<WorkflowRunStatusResponse> = {}): WorkflowRunStatusResponse => ({
  runId: 'run-1',
  workflowId: 'wf-1',
  status: 'awaiting_approval',
  triggeringUserId: 'user-alice',
  triggeringUsername: 'alice',
  pendingRequirements: [pendingRequirement],
  nodeRuns: [],
  ...overrides,
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe('GateApprovalToolbar', () => {
  test('enables Approve and Reject buttons for the triggering user with workflows-control', async () => {
    mocks.runtime.activeRun = makeActiveRun();
    mocks.runtime.canControlWorkflow = true;
    mocks.runtime.canResolveGates = true;
    mocks.runtime.triggeringUsername = 'alice';
    mocks.runtime.getPendingConfirmation.mockReturnValue(pendingRequirement);
    mocks.runtime.resolveRequirement.mockResolvedValueOnce(undefined);
    mocks.runtime.refetchActiveRun.mockResolvedValueOnce(undefined);

    render(<GateApprovalToolbar gateNodeId='gate-1' />);

    const approveBtn = screen.getByRole<HTMLButtonElement>('button', { name: /^Approve:/i });
    const rejectBtn = screen.getByRole<HTMLButtonElement>('button', { name: /^Reject:/i });
    expect(approveBtn.disabled).toBe(false);
    expect(rejectBtn.disabled).toBe(false);
    expect(screen.queryByText(/Waiting for/i)).toBeNull();

    fireEvent.click(approveBtn);

    await waitFor(() =>
      expect(mocks.runtime.resolveRequirement).toHaveBeenCalledWith(pendingRequirement, 'confirm', undefined),
    );
  });

  test('disables Approve and Reject buttons and shows triggering username for other workflows-control users', () => {
    mocks.runtime.activeRun = makeActiveRun({ triggeringUserId: 'user-alice', triggeringUsername: 'alice' });
    mocks.runtime.canControlWorkflow = true;
    mocks.runtime.canResolveGates = false;
    mocks.runtime.triggeringUsername = 'alice';
    mocks.runtime.getPendingConfirmation.mockReturnValue(pendingRequirement);

    render(<GateApprovalToolbar gateNodeId='gate-1' />);

    const approveBtn = screen.getByRole<HTMLButtonElement>('button', { name: /^Approve:/i });
    const rejectBtn = screen.getByRole<HTMLButtonElement>('button', { name: /^Reject:/i });
    expect(approveBtn.disabled).toBe(true);
    expect(rejectBtn.disabled).toBe(true);
    expect(screen.getByText('Waiting for alice')).toBeTruthy();

    fireEvent.click(approveBtn);
    fireEvent.click(rejectBtn);
    expect(mocks.runtime.resolveRequirement).not.toHaveBeenCalled();
  });

  test('falls back to generic waiting message when triggeringUsername is null', () => {
    mocks.runtime.activeRun = makeActiveRun({ triggeringUserId: null, triggeringUsername: null });
    mocks.runtime.canControlWorkflow = true;
    mocks.runtime.canResolveGates = false;
    mocks.runtime.triggeringUsername = null;
    mocks.runtime.getPendingConfirmation.mockReturnValue(pendingRequirement);

    render(<GateApprovalToolbar gateNodeId='gate-1' />);

    expect(screen.getByRole<HTMLButtonElement>('button', { name: /^Approve:/i }).disabled).toBe(true);
    expect(screen.getByRole<HTMLButtonElement>('button', { name: /^Reject:/i }).disabled).toBe(true);
    expect(screen.getByText('Waiting for the user who started this run')).toBeTruthy();
  });

  test('hides toolbar completely when user lacks workflows-control scope', () => {
    mocks.runtime.activeRun = makeActiveRun();
    mocks.runtime.canControlWorkflow = false;
    mocks.runtime.canResolveGates = false;
    mocks.runtime.triggeringUsername = 'alice';
    mocks.runtime.getPendingConfirmation.mockReturnValue(pendingRequirement);

    render(<GateApprovalToolbar gateNodeId='gate-1' />);

    expect(screen.queryByTestId('node-toolbar')).toBeNull();
  });
});

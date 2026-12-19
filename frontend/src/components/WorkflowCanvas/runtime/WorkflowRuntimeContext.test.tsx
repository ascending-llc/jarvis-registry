// @vitest-environment jsdom
import { cleanup, renderHook } from '@testing-library/react';
import type React from 'react';
import { afterEach, describe, expect, test, vi } from 'vitest';

import SERVICES from '@/services';
import type { StepRequirementSummary, WorkflowRunStatusResponse } from '@/services/workflow/type';
import { useWorkflowRuntime, WorkflowRuntimeProvider } from './WorkflowRuntimeContext';

const authState = vi.hoisted(() => ({
  user: null as { userId?: string; username: string; scopes?: string[] } | null,
}));

vi.mock('@/contexts/AuthContext', () => ({
  useAuth: () => ({ user: authState.user, logout: vi.fn(), loading: false }),
}));

vi.mock('@/services', () => ({
  default: {
    WORKFLOW: {
      approveWorkflowRun: vi.fn(),
    },
  },
}));

const pendingRequirement: StepRequirementSummary = {
  stepId: 'step-1',
  stepName: 'Send Email',
  requiresConfirmation: true,
  confirmationMessage: 'Confirm?',
  confirmed: null,
  onReject: 'cancel',
};

const makeRun = (overrides: Partial<WorkflowRunStatusResponse> = {}): WorkflowRunStatusResponse => ({
  runId: 'run-1',
  workflowId: 'wf-1',
  status: 'awaiting_approval',
  triggeringUserId: 'user-alice',
  triggeringUsername: 'alice',
  pendingRequirements: [pendingRequirement],
  nodeRuns: [],
  ...overrides,
});

const renderRuntime = (activeRun: WorkflowRunStatusResponse | null) => {
  const wrapper: React.FC<{ children: React.ReactNode }> = ({ children }) => (
    <WorkflowRuntimeProvider
      workflowId='wf-1'
      activeRun={activeRun}
      isMonitoringActive
      nodes={[]}
      edges={[]}
      refetchActiveRun={vi.fn().mockResolvedValue(undefined)}
    >
      {children}
    </WorkflowRuntimeProvider>
  );
  return renderHook(() => useWorkflowRuntime(), { wrapper });
};

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe('WorkflowRuntimeProvider gate resolution permissions', () => {
  test('grants canResolveGates and calls approveWorkflowRun for triggering user with workflows-control', async () => {
    authState.user = { userId: 'user-alice', username: 'alice', scopes: ['workflows-control'] };
    vi.mocked(SERVICES.WORKFLOW.approveWorkflowRun).mockResolvedValueOnce({
      runId: 'run-1',
      status: 'running',
      resolvedStepId: 'step-1',
      message: 'ok',
    });

    const { result } = renderRuntime(makeRun());

    expect(result.current.canControlWorkflow).toBe(true);
    expect(result.current.canResolveGates).toBe(true);
    expect(result.current.triggeringUsername).toBe('alice');

    await result.current.resolveRequirement(pendingRequirement, 'confirm');
    expect(SERVICES.WORKFLOW.approveWorkflowRun).toHaveBeenCalledWith('wf-1', 'run-1', {
      stepId: 'step-1',
      resolution: 'confirm',
      feedback: undefined,
    });
  });

  test('denies canResolveGates and rejects resolveRequirement for non-triggering user with workflows-control', async () => {
    authState.user = { userId: 'user-bob', username: 'bob', scopes: ['workflows-control'] };

    const { result } = renderRuntime(makeRun());

    expect(result.current.canControlWorkflow).toBe(true);
    expect(result.current.canResolveGates).toBe(false);
    expect(result.current.triggeringUsername).toBe('alice');

    await expect(result.current.resolveRequirement(pendingRequirement, 'confirm')).rejects.toThrow(
      'Workflow approval is not available',
    );
    expect(SERVICES.WORKFLOW.approveWorkflowRun).not.toHaveBeenCalled();
  });

  test('denies canResolveGates when activeRun has null triggeringUserId', async () => {
    authState.user = { userId: 'user-alice', username: 'alice', scopes: ['workflows-control'] };

    const { result } = renderRuntime(makeRun({ triggeringUserId: null, triggeringUsername: null }));

    expect(result.current.canResolveGates).toBe(false);
    expect(result.current.triggeringUsername).toBeNull();
    await expect(result.current.resolveRequirement(pendingRequirement, 'reject')).rejects.toThrow(
      'Workflow approval is not available',
    );
  });

  test('denies canResolveGates when user lacks workflows-control even if userId matches', () => {
    authState.user = { userId: 'user-alice', username: 'alice', scopes: ['workflows-read'] };

    const { result } = renderRuntime(makeRun());

    expect(result.current.canControlWorkflow).toBe(false);
    expect(result.current.canResolveGates).toBe(false);
  });
});

import { describe, expect, test } from 'vitest';

import { normalizeWorkflowRunStatusResponse } from './normalizers';

describe('normalizeWorkflowRunStatusResponse', () => {
  test('normalizes triggering user fields from snake_case', () => {
    const result = normalizeWorkflowRunStatusResponse({
      run_id: 'run-1',
      workflow_id: 'wf-1',
      status: 'awaiting_approval',
      triggering_user_id: 'user-1',
      triggering_username: 'alice',
      pending_requirements: [],
      node_runs: [],
    });

    expect(result.triggeringUserId).toBe('user-1');
    expect(result.triggeringUsername).toBe('alice');
  });

  test('normalizes triggering user fields from camelCase', () => {
    const result = normalizeWorkflowRunStatusResponse({
      runId: 'run-2',
      workflowId: 'wf-1',
      status: 'awaiting_approval',
      triggeringUserId: 'user-2',
      triggeringUsername: 'bob',
      pendingRequirements: [],
      nodeRuns: [],
    });

    expect(result.triggeringUserId).toBe('user-2');
    expect(result.triggeringUsername).toBe('bob');
  });

  test('normalizes missing, null, or blank triggering user fields to null', () => {
    const missing = normalizeWorkflowRunStatusResponse({
      run_id: 'run-3',
      workflow_id: 'wf-1',
      status: 'running',
      node_runs: [],
    });
    expect(missing.triggeringUserId).toBeNull();
    expect(missing.triggeringUsername).toBeNull();

    const blank = normalizeWorkflowRunStatusResponse({
      run_id: 'run-4',
      workflow_id: 'wf-1',
      status: 'running',
      triggering_user_id: '   ',
      triggering_username: '',
      node_runs: [],
    });
    expect(blank.triggeringUserId).toBeNull();
    expect(blank.triggeringUsername).toBeNull();
  });
});

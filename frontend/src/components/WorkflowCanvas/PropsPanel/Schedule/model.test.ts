import { describe, expect, test } from 'vitest';
import {
  SCHEDULE_DISABLED_REASONS,
  type ScheduleDisabledReason,
  type WorkflowSchedule,
  type WorkflowScheduleInitialInput,
} from '@/services/workflow/type';
import {
  createDefaultScheduleDraft,
  getScheduleDisabledReasonMessage,
  getScheduleDraftKey,
  scheduleDraftToRequest,
  scheduleDraftToUpdateRequest,
  scheduleToDraft,
  validateScheduleDraft,
} from './model';

const _makeSchedule = (overrides: Partial<WorkflowSchedule> = {}): WorkflowSchedule => ({
  id: 'sched-1',
  workflowDefinitionId: 'wf-1',
  workflowVersion: 2,
  runAsUserId: 'user-1',
  runAsUsername: 'alice',
  cronExpression: '0 9 * * *',
  timezone: 'UTC',
  initialInput: { env: 'prod' },
  enabled: false,
  disabledReason: null,
  nextRunAt: null,
  lastRunAt: null,
  lastRunId: null,
  lastRunStatus: null,
  createdBy: 'user-1',
  createdAt: '2026-12-18T00:00:00Z',
  updatedAt: '2026-12-18T00:00:00Z',
  permissions: { VIEW: true, EDIT: true, DELETE: true, SHARE: true },
  ...overrides,
});

describe('schedule model workflowVersion', () => {
  test('round-trips workflowVersion from schedule to draft to request', () => {
    const draft = scheduleToDraft(_makeSchedule({ workflowVersion: 3 }));
    expect(draft.workflowVersion).toBe(3);
    expect(validateScheduleDraft(draft)).toEqual({});
    expect(scheduleDraftToRequest(draft)).toEqual({
      workflowVersion: 3,
      cronExpression: '0 9 * * *',
      timezone: 'UTC',
      initialInput: { env: 'prod' },
    });
  });

  test('validates missing workflowVersion on legacy unpinned schedule', () => {
    const draft = scheduleToDraft(_makeSchedule({ workflowVersion: null }));
    expect(draft.workflowVersion).toBeNull();
    expect(validateScheduleDraft(draft).workflowVersion).toBe('Select a workflow version');
    expect(scheduleDraftToRequest(draft)).toBeNull();
  });

  test('defaults new draft to provided latest version and detects version changes in key', () => {
    const v1 = createDefaultScheduleDraft(1);
    const v2 = { ...v1, workflowVersion: 2 };
    expect(v1.workflowVersion).toBe(1);
    expect(getScheduleDraftKey(v1)).not.toBe(getScheduleDraftKey(v2));
  });
});

describe('schedule update request', () => {
  test('round-trips JSON-looking string input values without changing their type', () => {
    const initialInput = { ticket: '123', flag: 'true', none: 'null', quoted: '"x"', blank: '  ', name: 'alice' };
    const schedule = _makeSchedule({ initialInput });
    expect(scheduleDraftToRequest(scheduleToDraft(schedule))?.initialInput).toEqual(initialInput);
  });

  test('sends nothing when the draft is untouched', () => {
    const inputs: (WorkflowScheduleInitialInput | null)[] = [{ ticket: '123', nested: { a: [1, 'b'] } }, {}, null];
    for (const initialInput of inputs) {
      const schedule = _makeSchedule({ initialInput });
      expect(scheduleDraftToUpdateRequest(scheduleToDraft(schedule), schedule)).toEqual({});
    }
  });

  test('cron-only edit omits workflowVersion and initialInput', () => {
    const schedule = _makeSchedule({ initialInput: { ticket: '123' } });
    const draft = { ...scheduleToDraft(schedule), time: '10:30' };
    expect(scheduleDraftToUpdateRequest(draft, schedule)).toEqual({ cronExpression: '30 10 * * *' });
  });

  test('sends version and input only when they change', () => {
    const schedule = _makeSchedule();
    const draft = {
      ...scheduleToDraft(schedule),
      workflowVersion: 1,
      initialInputFields: [{ key: 'env', value: 'staging' }],
    };
    expect(scheduleDraftToUpdateRequest(draft, schedule)).toEqual({
      workflowVersion: 1,
      initialInput: { env: 'staging' },
    });
  });

  test('returns null for an invalid draft', () => {
    const schedule = _makeSchedule();
    expect(scheduleDraftToUpdateRequest({ ...scheduleToDraft(schedule), workflowVersion: null }, schedule)).toBeNull();
  });
});

describe('getScheduleDisabledReasonMessage', () => {
  test('maps every ScheduleDisabledReason to a non-empty message', () => {
    for (const reason of SCHEDULE_DISABLED_REASONS) {
      expect(getScheduleDisabledReasonMessage(reason, 'alice').length).toBeGreaterThan(0);
    }
  });

  test('formats access-revoked messages with runAsDisplay and falls back when null', () => {
    const cases: Array<[ScheduleDisabledReason, string | null, string]> = [
      [
        'RUN_AS_USER_NOT_FOUND',
        null,
        'The user this schedule runs as no longer exists. Re-enable it to run it as you.',
      ],
      ['WORKFLOW_ACCESS_REVOKED', 'alice', 'Disabled because alice lost access to this workflow.'],
      ['WORKFLOW_ACCESS_REVOKED', 'you', 'Disabled because you lost access to this workflow.'],
      ['WORKFLOW_ACCESS_REVOKED', null, 'Disabled because the run-as user lost access to this workflow.'],
      [
        'EXECUTOR_ACCESS_REVOKED',
        'bob',
        "Disabled because one of this workflow's tools is unavailable, or bob lost access to it.",
      ],
      [
        'EXECUTOR_ACCESS_REVOKED',
        null,
        "Disabled because one of this workflow's tools is unavailable, or the run-as user lost access to it.",
      ],
      ['VERSION_NOT_PINNED', null, 'Select a workflow version and re-enable.'],
      [
        'VERSION_NOT_FOUND',
        null,
        'Disabled because the pinned workflow version no longer exists. Select another version and re-enable.',
      ],
      [
        'WORKFLOW_UNAVAILABLE',
        null,
        'Disabled because this workflow was disabled or unavailable when the schedule fired.',
      ],
      [
        'USER_OFFBOARDED',
        null,
        'Disabled because the user this schedule ran as was offboarded. Re-enable it to run it as you.',
      ],
    ];

    for (const [reason, runAsDisplay, expected] of cases) {
      expect(getScheduleDisabledReasonMessage(reason, runAsDisplay)).toBe(expected);
    }
  });
});

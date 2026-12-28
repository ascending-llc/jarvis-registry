import type {
  CreateWorkflowScheduleRequest,
  ScheduleDisabledReason,
  UpdateWorkflowScheduleRequest,
  WorkflowSchedule,
  WorkflowScheduleInitialInput,
  WorkflowScheduleJsonValue,
  WorkflowVersionItem,
} from '@/services/workflow/type';

export type ScheduleMode = 'interval' | 'daily' | 'weekly' | 'monthly' | 'cron';
export type ScheduleIntervalUnit = 'minutes' | 'hours';
export type ScheduleInitialInputMode = 'fields' | 'json';

export interface ScheduleInputField {
  key: string;
  value: string;
}

export interface WorkflowScheduleDraft {
  workflowVersion: number | null;
  mode: ScheduleMode;
  intervalValue: string;
  intervalUnit: ScheduleIntervalUnit;
  time: string;
  weekdays: number[];
  dayOfMonth: string;
  cronExpression: string;
  timezone: string;
  initialInputMode: ScheduleInitialInputMode;
  initialInputFields: ScheduleInputField[];
  initialInputJson: string;
}

export interface ScheduleValidationErrors {
  workflowVersion?: string;
  interval?: string;
  weekdays?: string;
  time?: string;
  cronExpression?: string;
  timezone?: string;
  initialInput?: string;
}

export interface WorkflowScheduleController {
  workflowId?: string;
  schedule: WorkflowSchedule | null;
  draft: WorkflowScheduleDraft;
  versions: WorkflowVersionItem[];
  latestVersion: number | null;
  runAsUsername: string | null;
  loading: boolean;
  saving: boolean;
  toggling: boolean;
  pageBusy: boolean;
  loadError: string | null;
  isDirty: boolean;
  isNewWorkflow: boolean;
  parentEnabled: boolean;
  canEdit: boolean;
  canToggle: boolean;
  activeSummary: string | null;
  validationErrors: ScheduleValidationErrors;
  setDraftPatch: (patch: Partial<WorkflowScheduleDraft>) => void;
  retry: () => void;
  saveDraft: () => Promise<boolean>;
  toggleEnabled: (enabled: boolean) => Promise<boolean>;
}

const DEFAULT_TIME = '09:00';
const DEFAULT_CRON = '0 9 * * *';
const DEFAULT_WEEKDAYS = [1, 2, 3, 4, 5];
const FIVE_FIELD_CRON_PATTERN = /^\S+\s+\S+\s+\S+\s+\S+\s+\S+$/;

const _getDefaultTimezone = (): string => {
  try {
    return Intl.DateTimeFormat().resolvedOptions().timeZone || 'UTC';
  } catch {
    return 'UTC';
  }
};

const _pad = (value: number): string => String(value).padStart(2, '0');

const _isJsonValue = (value: unknown): value is WorkflowScheduleJsonValue => {
  if (value === null || ['boolean', 'number', 'string'].includes(typeof value)) return true;
  if (Array.isArray(value)) return value.every(_isJsonValue);
  if (typeof value !== 'object') return false;
  return Object.values(value).every(_isJsonValue);
};

const _parseInputFieldValue = (value: string): WorkflowScheduleJsonValue => {
  const trimmed = value.trim();
  if (!trimmed) return '';
  try {
    const parsed: unknown = JSON.parse(trimmed);
    return _isJsonValue(parsed) ? parsed : value;
  } catch {
    return value;
  }
};

const _jsonEqual = (left: WorkflowScheduleJsonValue, right: WorkflowScheduleJsonValue): boolean => {
  if (left === right) return true;
  if (left === null || right === null || typeof left !== 'object' || typeof right !== 'object') return false;
  if (Array.isArray(left) || Array.isArray(right)) {
    if (!Array.isArray(left) || !Array.isArray(right) || left.length !== right.length) return false;
    return left.every((item, index) => _jsonEqual(item, right[index]));
  }
  const leftKeys = Object.keys(left);
  if (leftKeys.length !== Object.keys(right).length) return false;
  return leftKeys.every(key => Object.hasOwn(right, key) && _jsonEqual(left[key], right[key]));
};

// A string is shown verbatim only when parsing it back yields the same string; otherwise
// (e.g. "123", "true", "null") it is shown JSON-quoted so a save keeps it a string.
const _inputValueToField = (item: WorkflowScheduleJsonValue): string => {
  if (typeof item !== 'string') return JSON.stringify(item);
  return _parseInputFieldValue(item) === item ? item : JSON.stringify(item);
};

const _initialInputToFields = (value: WorkflowScheduleInitialInput | null): ScheduleInputField[] => {
  if (!value || Object.keys(value).length === 0) return [{ key: '', value: '' }];
  return Object.entries(value).map(([key, item]) => ({
    key,
    value: _inputValueToField(item),
  }));
};

const _parseWeekdays = (value: string): number[] | null => {
  const days = new Set<number>();
  for (const part of value.split(',')) {
    if (/^\d$/.test(part)) {
      const day = Number(part) === 7 ? 0 : Number(part);
      if (day < 0 || day > 6) return null;
      days.add(day);
      continue;
    }
    const match = part.match(/^(\d)-(\d)$/);
    if (!match) return null;
    const start = Number(match[1]);
    const end = Number(match[2]);
    if (start < 0 || end > 6 || start > end) return null;
    for (let day = start; day <= end; day += 1) days.add(day);
  }
  return [...days].sort((left, right) => left - right);
};

const _inferScheduleFields = (cronExpression: string): Partial<WorkflowScheduleDraft> => {
  const [minute, hour, dayOfMonth, month, dayOfWeek] = cronExpression.trim().split(/\s+/);
  if (!minute || !hour || !dayOfMonth || !month || !dayOfWeek) return { mode: 'cron', cronExpression };

  const minuteInterval = minute.match(/^\*\/(\d+)$/);
  if (minuteInterval && hour === '*' && dayOfMonth === '*' && month === '*' && dayOfWeek === '*') {
    return { mode: 'interval', intervalValue: minuteInterval[1], intervalUnit: 'minutes' };
  }

  const hourInterval = hour.match(/^\*\/(\d+)$/);
  if (minute === '0' && hourInterval && dayOfMonth === '*' && month === '*' && dayOfWeek === '*') {
    return { mode: 'interval', intervalValue: hourInterval[1], intervalUnit: 'hours' };
  }

  if (/^\d+$/.test(minute) && /^\d+$/.test(hour) && month === '*') {
    const time = `${_pad(Number(hour))}:${_pad(Number(minute))}`;
    if (dayOfMonth === '*' && dayOfWeek === '*') return { mode: 'daily', time };
    if (dayOfMonth === '*') {
      const weekdays = _parseWeekdays(dayOfWeek);
      if (weekdays) return { mode: 'weekly', time, weekdays };
    }
    if (dayOfWeek === '*' && (/^\d+$/.test(dayOfMonth) || dayOfMonth === 'L')) {
      return { mode: 'monthly', time, dayOfMonth };
    }
  }

  return { mode: 'cron', cronExpression };
};

export const buildScheduleCronExpression = (draft: WorkflowScheduleDraft): string => {
  const [hour = '9', minute = '0'] = draft.time.split(':');
  if (draft.mode === 'interval') {
    return draft.intervalUnit === 'minutes' ? `*/${draft.intervalValue} * * * *` : `0 */${draft.intervalValue} * * *`;
  }
  if (draft.mode === 'daily') return `${Number(minute)} ${Number(hour)} * * *`;
  if (draft.mode === 'weekly') {
    return `${Number(minute)} ${Number(hour)} * * ${[...draft.weekdays].sort((a, b) => a - b).join(',')}`;
  }
  if (draft.mode === 'monthly') return `${Number(minute)} ${Number(hour)} ${draft.dayOfMonth} * *`;
  return draft.cronExpression.trim();
};

const _parseInitialInput = (
  draft: WorkflowScheduleDraft,
): { value: WorkflowScheduleInitialInput | null; error?: string } => {
  if (draft.initialInputMode === 'json') {
    const value = draft.initialInputJson.trim();
    if (!value) return { value: null };
    try {
      const parsed: unknown = JSON.parse(value);
      if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed) || !_isJsonValue(parsed)) {
        return { value: null, error: 'Initial input must be a JSON object' };
      }
      return { value: parsed as WorkflowScheduleInitialInput };
    } catch {
      return { value: null, error: 'Initial input must contain valid JSON' };
    }
  }

  const result: WorkflowScheduleInitialInput = {};
  for (const field of draft.initialInputFields) {
    const key = field.key.trim();
    if (!key && !field.value.trim()) continue;
    if (!key) return { value: null, error: 'Each initial input field needs a key' };
    if (Object.hasOwn(result, key)) {
      return { value: null, error: `Initial input key "${key}" is duplicated` };
    }
    result[key] = _parseInputFieldValue(field.value);
  }
  return { value: Object.keys(result).length > 0 ? result : null };
};

export const createDefaultScheduleDraft = (workflowVersion: number | null = null): WorkflowScheduleDraft => ({
  workflowVersion,
  mode: 'daily',
  intervalValue: '15',
  intervalUnit: 'minutes',
  time: DEFAULT_TIME,
  weekdays: [...DEFAULT_WEEKDAYS],
  dayOfMonth: '1',
  cronExpression: DEFAULT_CRON,
  timezone: _getDefaultTimezone(),
  initialInputMode: 'fields',
  initialInputFields: [{ key: '', value: '' }],
  initialInputJson: '',
});

export const scheduleToDraft = (schedule: WorkflowSchedule): WorkflowScheduleDraft => ({
  ...createDefaultScheduleDraft(schedule.workflowVersion),
  ..._inferScheduleFields(schedule.cronExpression),
  workflowVersion: schedule.workflowVersion,
  cronExpression: schedule.cronExpression,
  timezone: schedule.timezone,
  initialInputFields: _initialInputToFields(schedule.initialInput),
  initialInputJson: schedule.initialInput ? JSON.stringify(schedule.initialInput, null, 2) : '',
});

export const validateScheduleDraft = (draft: WorkflowScheduleDraft): ScheduleValidationErrors => {
  const errors: ScheduleValidationErrors = {};
  if (draft.workflowVersion == null || !Number.isInteger(draft.workflowVersion) || draft.workflowVersion < 1) {
    errors.workflowVersion = 'Select a workflow version';
  }
  if (draft.mode === 'interval') {
    const value = Number(draft.intervalValue);
    const maximum = draft.intervalUnit === 'minutes' ? 59 : 23;
    if (!Number.isInteger(value) || value < 1 || value > maximum) {
      errors.interval = `Enter a whole number between 1 and ${maximum}`;
    }
  }
  if (draft.mode === 'weekly' && draft.weekdays.length === 0) {
    errors.weekdays = 'Select at least one day';
  }
  if (['daily', 'weekly', 'monthly'].includes(draft.mode)) {
    const match = draft.time.match(/^(\d{2}):(\d{2})$/);
    if (!match || Number(match[1]) > 23 || Number(match[2]) > 59) {
      errors.time = 'Enter a valid time';
    }
  }
  const cronExpression = buildScheduleCronExpression(draft);
  if (!FIVE_FIELD_CRON_PATTERN.test(cronExpression)) {
    errors.cronExpression = 'Use a five-field CRON expression';
  }
  if (!draft.timezone.trim()) errors.timezone = 'Timezone is required';
  const initialInput = _parseInitialInput(draft);
  if (initialInput.error) errors.initialInput = initialInput.error;
  return errors;
};

export const scheduleDraftToRequest = (draft: WorkflowScheduleDraft): CreateWorkflowScheduleRequest | null => {
  if (Object.keys(validateScheduleDraft(draft)).length > 0 || draft.workflowVersion == null) return null;
  return {
    workflowVersion: draft.workflowVersion,
    cronExpression: buildScheduleCronExpression(draft),
    timezone: draft.timezone.trim(),
    initialInput: _parseInitialInput(draft).value,
  };
};

/**
 * Build an update payload holding only the fields that differ from the saved schedule.
 *
 * The backend rebinds the schedule's run-as user whenever `workflowVersion` or `initialInput`
 * is sent with a different value, so untouched fields must never be echoed back. Returns
 * `null` when the draft is invalid, and `{}` when nothing changed.
 */
export const scheduleDraftToUpdateRequest = (
  draft: WorkflowScheduleDraft,
  schedule: WorkflowSchedule,
): UpdateWorkflowScheduleRequest | null => {
  const request = scheduleDraftToRequest(draft);
  if (!request) return null;
  const update: UpdateWorkflowScheduleRequest = {};
  if (request.workflowVersion !== schedule.workflowVersion) update.workflowVersion = request.workflowVersion;
  if (request.cronExpression !== schedule.cronExpression) update.cronExpression = request.cronExpression;
  if (request.timezone !== schedule.timezone) update.timezone = request.timezone;
  const nextInput = request.initialInput ?? null;
  const savedInput = schedule.initialInput ?? null;
  // An empty stored object and null both render as an empty form, so treat them as equal.
  const savedInputNormalized = savedInput && Object.keys(savedInput).length === 0 ? null : savedInput;
  if (!_jsonEqual(nextInput, savedInputNormalized)) update.initialInput = nextInput;
  return update;
};

export const getScheduleDraftKey = (draft: WorkflowScheduleDraft): string => {
  const request = scheduleDraftToRequest(draft);
  return request ? JSON.stringify(request) : JSON.stringify(draft);
};

export const getScheduleSummary = (cronExpression: string, timezone: string): string => {
  const draft = { ...createDefaultScheduleDraft(), ..._inferScheduleFields(cronExpression), cronExpression, timezone };
  if (draft.mode === 'interval') {
    const unit = draft.intervalUnit === 'minutes' ? 'min' : 'hr';
    return `Every ${draft.intervalValue} ${unit} · ${timezone}`;
  }
  if (draft.mode === 'daily') return `Daily ${draft.time} · ${timezone}`;
  if (draft.mode === 'weekly') return `Weekly ${draft.time} · ${timezone}`;
  if (draft.mode === 'monthly') return `Monthly ${draft.time} · ${timezone}`;
  return `${cronExpression} · ${timezone}`;
};

export const convertInitialInputMode = (
  draft: WorkflowScheduleDraft,
  mode: ScheduleInitialInputMode,
): Partial<WorkflowScheduleDraft> | null => {
  if (mode === draft.initialInputMode) return {};
  const parsed = _parseInitialInput(draft);
  if (parsed.error) return null;
  if (mode === 'json') {
    return {
      initialInputMode: mode,
      initialInputJson: parsed.value ? JSON.stringify(parsed.value, null, 2) : '',
    };
  }
  return {
    initialInputMode: mode,
    initialInputFields: _initialInputToFields(parsed.value),
  };
};

export const getScheduleDisabledReasonMessage = (
  reason: ScheduleDisabledReason,
  runAsDisplay?: string | null,
): string => {
  const actor = runAsDisplay?.trim() || 'the run-as user';
  switch (reason) {
    case 'WORKFLOW_UNAVAILABLE':
      return 'Disabled because this workflow was disabled or unavailable when the schedule fired.';
    case 'VERSION_NOT_PINNED':
      return 'Select a workflow version and re-enable.';
    case 'VERSION_NOT_FOUND':
      return 'Disabled because the pinned workflow version no longer exists. Select another version and re-enable.';
    case 'RUN_AS_USER_NOT_FOUND':
      return 'The user this schedule runs as no longer exists. Re-enable it to run it as you.';
    case 'WORKFLOW_ACCESS_REVOKED':
      return `Disabled because ${actor} lost access to this workflow.`;
    case 'EXECUTOR_ACCESS_REVOKED':
      return `Disabled because one of this workflow's tools is unavailable, or ${actor} lost access to it.`;
    case 'USER_OFFBOARDED':
      return 'Disabled because the user this schedule ran as was offboarded. Re-enable it to run it as you.';
  }
};

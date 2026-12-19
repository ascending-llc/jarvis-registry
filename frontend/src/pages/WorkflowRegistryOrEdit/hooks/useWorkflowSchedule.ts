import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import {
  createDefaultScheduleDraft,
  getScheduleDraftKey,
  getScheduleSummary,
  scheduleDraftToRequest,
  scheduleDraftToUpdateRequest,
  scheduleToDraft,
  validateScheduleDraft,
  type WorkflowScheduleController,
  type WorkflowScheduleDraft,
} from '@/components/WorkflowCanvas/PropsPanel/Schedule/model';
import SERVICES from '@/services';
import type { WorkflowSchedule, WorkflowVersionItem } from '@/services/workflow/type';

interface UseWorkflowScheduleOptions {
  workflowId?: string;
  workflowVersion?: number;
  workflowEnabled: boolean;
  workflowCanEdit: boolean;
  isReadOnly: boolean;
  pageBusy: boolean;
  hasUnsavedWorkflowChanges: () => boolean;
  onError: (message: string) => void;
}

const _getErrorMessage = (error: unknown, fallback: string): string => {
  if (!error || typeof error !== 'object' || !('detail' in error)) return fallback;
  const detail = error.detail;
  if (typeof detail === 'string') return detail;
  if (detail && typeof detail === 'object' && 'message' in detail && typeof detail.message === 'string') {
    return detail.message;
  }
  return fallback;
};

const _sortVersionsDesc = (items: WorkflowVersionItem[]): WorkflowVersionItem[] =>
  [...items].sort((left, right) => right.version - left.version);

export const useWorkflowSchedule = ({
  workflowId,
  workflowVersion,
  workflowEnabled,
  workflowCanEdit,
  isReadOnly,
  pageBusy,
  hasUnsavedWorkflowChanges,
  onError,
}: UseWorkflowScheduleOptions): WorkflowScheduleController => {
  const [schedule, setSchedule] = useState<WorkflowSchedule | null>(null);
  const [versions, setVersions] = useState<WorkflowVersionItem[]>([]);
  const [draft, setDraft] = useState<WorkflowScheduleDraft>(() => createDefaultScheduleDraft(workflowVersion ?? null));
  const [baselineKey, setBaselineKey] = useState(() =>
    getScheduleDraftKey(createDefaultScheduleDraft(workflowVersion ?? null)),
  );
  const [loading, setLoading] = useState(false);
  const [saving, setSaving] = useState(false);
  const [toggling, setToggling] = useState(false);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [retryKey, setRetryKey] = useState(0);
  const previousWorkflowVersionRef = useRef<number | undefined>(workflowVersion);
  const scheduleRef = useRef<WorkflowSchedule | null>(schedule);
  const baselineKeyRef = useRef<string>(baselineKey);
  const draftRef = useRef<WorkflowScheduleDraft>(draft);
  scheduleRef.current = schedule;
  baselineKeyRef.current = baselineKey;
  draftRef.current = draft;

  const latestVersion = useMemo(() => {
    if (versions.length > 0) return versions[0].version;
    return workflowVersion ?? null;
  }, [versions, workflowVersion]);

  useEffect(() => {
    let active = true;
    const defaultDraft = createDefaultScheduleDraft(workflowVersion ?? null);

    if (!workflowId) {
      setSchedule(null);
      setVersions([]);
      setDraft(defaultDraft);
      setBaselineKey(getScheduleDraftKey(defaultDraft));
      setLoading(false);
      setLoadError(null);
      return () => {
        active = false;
      };
    }

    setLoading(true);
    setLoadError(null);
    void Promise.all([
      SERVICES.WORKFLOW.getWorkflowSchedules(workflowId),
      SERVICES.WORKFLOW.getWorkflowVersions(workflowId),
    ])
      .then(([schedulesResponse, versionsResponse]) => {
        if (!active) return;
        const sortedVersions = _sortVersionsDesc(versionsResponse.versions ?? []);
        const resolvedLatest = sortedVersions[0]?.version ?? workflowVersion ?? null;
        const currentSchedule = schedulesResponse.items[0] ?? null;
        const nextDraft = currentSchedule
          ? scheduleToDraft(currentSchedule)
          : createDefaultScheduleDraft(resolvedLatest);
        setVersions(sortedVersions);
        setSchedule(currentSchedule);
        setDraft(nextDraft);
        setBaselineKey(getScheduleDraftKey(nextDraft));
      })
      .catch((error: unknown) => {
        if (!active) return;
        setLoadError(_getErrorMessage(error, 'Failed to load workflow schedule'));
      })
      .finally(() => {
        if (active) setLoading(false);
      });

    return () => {
      active = false;
    };
  }, [retryKey, workflowId]);

  // Reload version list after a workflow save bumps workflowVersion, without clobbering unsaved schedule edits.
  useEffect(() => {
    const previous = previousWorkflowVersionRef.current;
    previousWorkflowVersionRef.current = workflowVersion;
    if (!workflowId || workflowVersion == null || previous == null || workflowVersion === previous) {
      return;
    }

    let active = true;
    void SERVICES.WORKFLOW.getWorkflowVersions(workflowId)
      .then(versionsResponse => {
        if (!active) return;
        const sortedVersions = _sortVersionsDesc(versionsResponse.versions ?? []);
        const resolvedLatest = sortedVersions[0]?.version ?? workflowVersion;
        setVersions(sortedVersions);
        // Only an untouched draft for a not-yet-created schedule follows the new latest version.
        const current = draftRef.current;
        if (scheduleRef.current != null || getScheduleDraftKey(current) !== baselineKeyRef.current) {
          return;
        }
        const updated = { ...current, workflowVersion: resolvedLatest };
        setDraft(updated);
        setBaselineKey(getScheduleDraftKey(updated));
      })
      .catch(() => {
        // Non-blocking refresh failure; user can still retry schedule loading if needed.
      });

    return () => {
      active = false;
    };
  }, [workflowId, workflowVersion]);

  const isDirty = useMemo(() => getScheduleDraftKey(draft) !== baselineKey, [baselineKey, draft]);
  const validationErrors = useMemo(() => validateScheduleDraft(draft), [draft]);
  const hasEditPermission = schedule ? schedule.permissions.EDIT : workflowCanEdit;
  const canEdit = Boolean(workflowId) && !isReadOnly && hasEditPermission && !loading && !loadError;
  const canToggle = canEdit && !pageBusy && !saving && !toggling;

  const setDraftPatch = useCallback((patch: Partial<WorkflowScheduleDraft>) => {
    setDraft(current => ({ ...current, ...patch }));
  }, []);

  const persistDraft = useCallback(
    async (forceCreate: boolean): Promise<WorkflowSchedule | null> => {
      if (!workflowId || !canEdit) return null;
      if (!workflowEnabled && !schedule) {
        onError('Enable the workflow before creating its schedule');
        return null;
      }
      if (schedule && !isDirty) return schedule;
      if (!schedule && !forceCreate && !isDirty) return null;

      // Updates send only changed fields: echoing an unchanged version or input back would
      // make the backend rebind the schedule's run-as user to the caller.
      const updateRequest = schedule ? scheduleDraftToUpdateRequest(draft, schedule) : null;
      const createRequest = schedule ? null : scheduleDraftToRequest(draft);
      if (!updateRequest && !createRequest) {
        onError('Fix the schedule fields before saving');
        return null;
      }

      setSaving(true);
      try {
        let savedSchedule = schedule;
        if (schedule && updateRequest && Object.keys(updateRequest).length > 0) {
          savedSchedule = await SERVICES.WORKFLOW.updateWorkflowSchedule(workflowId, schedule.id, updateRequest);
        } else if (createRequest) {
          savedSchedule = await SERVICES.WORKFLOW.createWorkflowSchedule(workflowId, createRequest);
        }
        if (!savedSchedule) return null;
        const savedDraft = scheduleToDraft(savedSchedule);
        setSchedule(savedSchedule);
        setDraft(savedDraft);
        setBaselineKey(getScheduleDraftKey(savedDraft));
        return savedSchedule;
      } catch (error: unknown) {
        onError(_getErrorMessage(error, 'Failed to save workflow schedule'));
        return null;
      } finally {
        setSaving(false);
      }
    },
    [canEdit, draft, isDirty, onError, schedule, workflowEnabled, workflowId],
  );

  const saveDraft = useCallback(async (): Promise<boolean> => {
    if (!isDirty) return true;
    return (await persistDraft(false)) !== null;
  }, [isDirty, persistDraft]);

  const toggleEnabled = useCallback(
    async (enabled: boolean): Promise<boolean> => {
      if (!workflowId || !canToggle) return false;
      if (schedule?.enabled === enabled) return true;
      if (!enabled && !schedule) return true;

      if (enabled && draft.workflowVersion == null) {
        onError('Select a workflow version before enabling this schedule');
        return false;
      }
      if (enabled && hasUnsavedWorkflowChanges()) {
        onError('Update the workflow before enabling its schedule');
        return false;
      }
      if (enabled && !workflowEnabled) {
        onError('Enable the workflow before enabling its schedule');
        return false;
      }

      const targetSchedule = enabled && (!schedule || isDirty) ? await persistDraft(true) : schedule;
      if (!targetSchedule) return false;

      setToggling(true);
      try {
        const updatedSchedule = await SERVICES.WORKFLOW.toggleWorkflowSchedule(workflowId, targetSchedule.id, {
          enabled,
        });
        setSchedule(updatedSchedule);
        return true;
      } catch (error: unknown) {
        onError(_getErrorMessage(error, `Failed to ${enabled ? 'enable' : 'disable'} workflow schedule`));
        return false;
      } finally {
        setToggling(false);
      }
    },
    [
      canToggle,
      draft.workflowVersion,
      hasUnsavedWorkflowChanges,
      isDirty,
      onError,
      persistDraft,
      schedule,
      workflowEnabled,
      workflowId,
    ],
  );

  return {
    workflowId,
    schedule,
    draft,
    versions,
    latestVersion,
    runAsUsername: schedule?.runAsUsername ?? null,
    loading,
    saving,
    toggling,
    pageBusy,
    loadError,
    isDirty,
    isNewWorkflow: !workflowId,
    parentEnabled: workflowEnabled,
    canEdit,
    canToggle,
    activeSummary: schedule?.enabled ? getScheduleSummary(schedule.cronExpression, schedule.timezone) : null,
    validationErrors,
    setDraftPatch,
    retry: () => setRetryKey(current => current + 1),
    saveDraft,
    toggleEnabled,
  };
};

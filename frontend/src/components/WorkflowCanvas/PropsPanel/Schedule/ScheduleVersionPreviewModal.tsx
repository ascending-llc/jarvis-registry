import { ArrowPathIcon, XMarkIcon } from '@heroicons/react/24/outline';
import { type Edge, ReactFlowProvider } from '@xyflow/react';
import type React from 'react';
import { useEffect, useMemo, useState } from 'react';
import SERVICES from '@/services';
import type { Workflow } from '@/services/workflow/type';
import { CanvasView } from '../../CanvasView';
import { apiNodesToCanvas } from '../../convert';
import { useWorkflowCanvas } from '../../hooks/useWorkflowCanvas';
import { WorkflowRuntimeProvider } from '../../runtime/WorkflowRuntimeContext';
import type { WorkflowNode as CanvasWorkflowNode } from '../../types';

interface ScheduleVersionPreviewModalProps {
  workflowId: string;
  version: number;
  open: boolean;
  onClose: () => void;
}

const _noop = () => {};
const _noopAsync = async () => {};

interface PreviewCanvasInnerProps {
  initialNodes: CanvasWorkflowNode[];
  initialEdges: Edge[];
  defaultViewport?: { x?: number; y?: number; zoom?: number };
}

const PreviewCanvasInner: React.FC<PreviewCanvasInnerProps> = ({ initialNodes, initialEdges, defaultViewport }) => {
  const canvas = useWorkflowCanvas(initialNodes, initialEdges, _noop, true);
  return (
    <WorkflowRuntimeProvider
      activeRun={null}
      isMonitoringActive={false}
      nodes={canvas.nodes}
      edges={canvas.edges}
      refetchActiveRun={_noopAsync}
    >
      <div className='h-full w-full'>
        <CanvasView canvas={canvas} defaultViewport={defaultViewport} isReadOnly />
      </div>
    </WorkflowRuntimeProvider>
  );
};

const ScheduleVersionPreviewModal: React.FC<ScheduleVersionPreviewModalProps> = ({
  workflowId,
  version,
  open,
  onClose,
}) => {
  const [detail, setDetail] = useState<Workflow | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    if (!open) return;
    let active = true;
    setLoading(true);
    setError(null);
    setDetail(null);

    void SERVICES.WORKFLOW.getWorkflowVersion(workflowId, version)
      .then(response => {
        if (!active) return;
        setDetail(response);
      })
      .catch((err: unknown) => {
        if (!active) return;
        const message =
          err &&
          typeof err === 'object' &&
          'detail' in err &&
          err.detail &&
          typeof err.detail === 'object' &&
          'message' in err.detail &&
          typeof err.detail.message === 'string'
            ? err.detail.message
            : 'Failed to load workflow version preview';
        setError(message);
      })
      .finally(() => {
        if (active) setLoading(false);
      });

    return () => {
      active = false;
    };
  }, [open, version, workflowId]);

  const converted = useMemo(() => {
    if (!detail) return { nodes: [] as CanvasWorkflowNode[], edges: [] as Edge[], parseError: null as string | null };
    try {
      const { nodes, edges } = apiNodesToCanvas(detail.nodes ?? []);
      return { nodes, edges, parseError: null };
    } catch (err) {
      return {
        nodes: [] as CanvasWorkflowNode[],
        edges: [] as Edge[],
        parseError: err instanceof Error ? err.message : 'Failed to render workflow version',
      };
    }
  }, [detail]);

  if (!open) return null;

  const displayError = error ?? converted.parseError;

  return (
    <div
      className='fixed inset-0 z-50 flex items-center justify-center bg-black/50 p-4 backdrop-blur-xs'
      role='dialog'
      aria-modal='true'
      aria-label={`Workflow version v${version} preview`}
    >
      <div className='flex h-[80vh] w-full max-w-5xl flex-col overflow-hidden rounded-xl border border-[color:var(--jarvis-border)] bg-[var(--jarvis-card)] shadow-2xl'>
        <div className='flex items-center justify-between border-b border-[color:var(--jarvis-border)] px-4 py-3'>
          <div>
            <h3 className='text-sm font-semibold text-[var(--jarvis-text-strong)]'>
              {detail?.name ? `${detail.name} — v${version}` : `Workflow version v${version}`}
            </h3>
            <p className='text-xs text-[var(--jarvis-muted)]'>Read-only preview of the pinned workflow definition</p>
          </div>
          <button
            type='button'
            onClick={onClose}
            aria-label='Close version preview'
            className='rounded-md p-1.5 text-[var(--jarvis-muted)] transition-colors hover:bg-[var(--jarvis-card-muted)] hover:text-[var(--jarvis-text)]'
          >
            <XMarkIcon className='h-5 w-5' />
          </button>
        </div>

        <div className='relative flex-1 bg-[var(--jarvis-bg)]'>
          {loading ? (
            <div className='flex h-full items-center justify-center gap-2 text-xs text-[var(--jarvis-muted)]'>
              <ArrowPathIcon className='h-4 w-4 animate-spin' /> Loading version v{version}…
            </div>
          ) : displayError ? (
            <div className='flex h-full items-center justify-center p-6 text-xs text-[var(--jarvis-danger-text)]'>
              {displayError}
            </div>
          ) : (
            <ReactFlowProvider>
              <PreviewCanvasInner
                key={`${workflowId}-v${version}`}
                initialNodes={converted.nodes}
                initialEdges={converted.edges}
                defaultViewport={detail?.canvas?.viewport}
              />
            </ReactFlowProvider>
          )}
        </div>
      </div>
    </div>
  );
};

export default ScheduleVersionPreviewModal;

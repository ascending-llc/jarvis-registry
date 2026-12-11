import { lazy, Suspense, useEffect, useState } from 'react';
import SERVICES from '@/services';
import { getErrorMessage } from '@/utils/getErrorMessage';

// EmbedPDF is only loaded when a PDF is actually opened.
const SkillPdfViewer = lazy(() => import('./SkillPdfViewer'));

type SkillPdfPreviewProps = {
  skillId: string;
  path: string;
};

type PdfPreviewState =
  | { status: 'loading' }
  | { status: 'ready'; url: string; bytes: Uint8Array }
  | { status: 'unavailable' | 'error'; message: string };

const SkillPdfPreview = ({ skillId, path }: SkillPdfPreviewProps) => {
  const [state, setState] = useState<PdfPreviewState>({ status: 'loading' });
  const [retry, setRetry] = useState(0);
  const filename = path.split('/').pop() || 'document.pdf';

  useEffect(() => {
    const controller = new AbortController();
    let objectUrl: string | undefined;
    setState({ status: 'loading' });

    SERVICES.SKILL.getSkillPdf(skillId, path, controller.signal)
      .then(async result => {
        if (controller.signal.aborted) return;
        if ('unavailableReason' in result) {
          setState({ status: 'unavailable', message: result.unavailableReason });
          return;
        }
        const bytes = new Uint8Array(await result.pdf.arrayBuffer());
        if (controller.signal.aborted) return;
        objectUrl = URL.createObjectURL(result.pdf);
        setState({ status: 'ready', url: objectUrl, bytes });
      })
      .catch(error => {
        if (controller.signal.aborted) return;
        setState({ status: 'error', message: getErrorMessage(error, 'Failed to load PDF.') });
      });

    return () => {
      controller.abort();
      if (objectUrl) URL.revokeObjectURL(objectUrl);
    };
  }, [path, retry, skillId]);

  if (state.status === 'loading') {
    return (
      <div
        role='status'
        className='flex min-h-72 flex-col items-center justify-center gap-3 text-sm text-[var(--jarvis-muted)]'
      >
        <div className='h-7 w-7 animate-spin rounded-full border-2 border-[color:var(--jarvis-border-strong)] border-b-[var(--jarvis-spinner)]' />
        Loading PDF...
      </div>
    );
  }

  if (state.status !== 'ready') {
    return (
      <div className='flex min-h-72 flex-col items-center justify-center gap-3 px-6 text-center'>
        <p role={state.status === 'error' ? 'alert' : 'status'} className='text-sm text-[var(--jarvis-muted)]'>
          {state.message}
        </p>
        {state.status === 'error' && (
          <button type='button' className='btn-secondary' onClick={() => setRetry(value => value + 1)}>
            Retry
          </button>
        )}
      </div>
    );
  }

  return (
    <Suspense
      fallback={
        <div role='status' className='text-sm text-[var(--jarvis-muted)]'>
          Loading PDF viewer...
        </div>
      }
    >
      <SkillPdfViewer bytes={state.bytes} url={state.url} filename={filename} />
    </Suspense>
  );
};

export default SkillPdfPreview;

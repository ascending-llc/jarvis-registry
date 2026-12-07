import { useEffect, useState } from 'react';
import SERVICES from '@/services';
import { getErrorMessage } from '@/utils/getErrorMessage';

type SkillPdfPreviewProps = {
  skillId: string;
  path: string;
};

type PdfPreviewState =
  | { status: 'loading' }
  | { status: 'ready'; url: string }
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
      .then(result => {
        if (controller.signal.aborted) return;
        if ('unavailableReason' in result) {
          setState({ status: 'unavailable', message: result.unavailableReason });
          return;
        }
        objectUrl = URL.createObjectURL(result.pdf);
        setState({ status: 'ready', url: objectUrl });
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

  const canEmbedPdf = navigator.pdfViewerEnabled !== false;
  return (
    <div>
      <div className='flex flex-wrap items-center justify-end gap-3 px-4 py-2'>
        {!canEmbedPdf && (
          <p role='status' className='mr-auto text-sm text-[var(--jarvis-muted)]'>
            Inline PDF viewing is unavailable in this browser.
          </p>
        )}
        <a href={state.url} download={filename} className='btn-secondary text-xs'>
          Download PDF
        </a>
      </div>
      {canEmbedPdf && <iframe src={state.url} title={filename} className='block h-[clamp(24rem,70vh,58rem)] w-full' />}
    </div>
  );
};

export default SkillPdfPreview;

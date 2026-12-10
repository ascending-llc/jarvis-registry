import { localEngine } from '@embedpdf/engine';
import { PageView } from '@embedpdf/react/page-view';
import { RenderLayer, renderPlugin } from '@embedpdf/react/render';
import { DocumentGate, useDocuments, usePageList, Viewer } from '@embedpdf/react/runtime';
import { Stage, stagePlugin, useStage, useStageState } from '@embedpdf/react/stage';
import {
  ArrowDownTrayIcon,
  ArrowPathIcon,
  ArrowsPointingOutIcon,
  Bars3Icon,
  MagnifyingGlassMinusIcon,
  MagnifyingGlassPlusIcon,
  PrinterIcon,
} from '@heroicons/react/24/outline';
import { useState } from 'react';

type SkillPdfViewerProps = {
  bytes: Uint8Array;
  url: string;
  filename: string;
};

const engine = localEngine();
const plugins = [stagePlugin(), renderPlugin()];

const TOOL_BUTTON =
  'rounded-md p-1.5 text-[var(--jarvis-muted)] hover:bg-[var(--jarvis-card-muted)] hover:text-[var(--jarvis-icon-hover)] disabled:opacity-50 disabled:hover:bg-transparent disabled:hover:text-[var(--jarvis-muted)]';
const ACTIVE_TOOL_BUTTON = `${TOOL_BUTTON} bg-[var(--jarvis-primary-soft)] text-[var(--jarvis-primary)]`;

const Loading = () => (
  <div
    role='status'
    className='flex flex-1 flex-col items-center justify-center gap-3 text-sm text-[var(--jarvis-muted)]'
  >
    <div className='h-7 w-7 animate-spin rounded-full border-2 border-[color:var(--jarvis-border-strong)] border-b-[var(--jarvis-spinner)]' />
    Loading PDF...
  </div>
);

const PageNumber = () => {
  const stage = useStage();
  const { currentPageIndex, pageCount } = useStageState();
  const [typed, setTyped] = useState<string | null>(null);

  return (
    <label className='flex items-center gap-1 text-sm text-[var(--jarvis-text)]'>
      <input
        inputMode='numeric'
        aria-label='Page number'
        className='w-12 rounded border border-[var(--jarvis-input-border)] bg-[var(--jarvis-input-bg)] px-1.5 py-0.5 text-center focus:outline-none'
        value={typed ?? String(currentPageIndex + 1)}
        onFocus={event => event.target.select()}
        onChange={event => setTyped(event.target.value)}
        onBlur={() => setTyped(null)}
        onKeyDown={event => {
          if (event.key !== 'Enter') return;
          const number = Number(typed);
          if (Number.isInteger(number) && number >= 1) stage.goToPage(number - 1);
          setTyped(null);
        }}
      />
      / {pageCount}
    </label>
  );
};

const ThumbnailSidebar = () => {
  const stage = useStage();
  const pages = usePageList();
  const { currentPageIndex } = useStageState();

  return (
    <aside aria-label='Thumbnails' className='w-28 shrink-0 overflow-y-auto border-r border-[var(--jarvis-border)] p-2'>
      <ul className='flex flex-col items-center gap-2'>
        {pages.map(page => (
          <li key={page.index}>
            <button
              type='button'
              aria-label={`Go to page ${page.index + 1}`}
              aria-current={currentPageIndex === page.index}
              onClick={() => stage.goToPage(page.index)}
              className={`flex flex-col items-center gap-1 rounded border p-1 text-xs text-[var(--jarvis-muted)] hover:bg-[var(--jarvis-card-muted)] ${
                currentPageIndex === page.index ? 'border-[var(--jarvis-primary)]' : 'border-transparent'
              }`}
            >
              <PageView page={page.index} width={88}>
                <RenderLayer thumbnail />
              </PageView>
              {page.index + 1}
            </button>
          </li>
        ))}
      </ul>
    </aside>
  );
};

const Toolbar = ({
  downloadUrl,
  filename,
  onToggleThumbnails,
  thumbnailsVisible,
}: {
  downloadUrl: string;
  filename: string;
  onToggleThumbnails: () => void;
  thumbnailsVisible: boolean;
}) => {
  const stage = useStage();
  const documents = useDocuments();
  const { zoomLevel, zoomMode } = useStageState();
  const fitPageActive = zoomMode === 'fit-page';

  return (
    <div
      role='toolbar'
      aria-label='PDF tools'
      className='flex items-center gap-1 border-b border-[var(--jarvis-border)] px-3 py-2'
    >
      <button
        type='button'
        aria-label='Toggle thumbnails'
        aria-pressed={thumbnailsVisible}
        onClick={onToggleThumbnails}
        className={thumbnailsVisible ? ACTIVE_TOOL_BUTTON : TOOL_BUTTON}
      >
        <Bars3Icon aria-hidden='true' className='h-4 w-4' />
      </button>

      <PageNumber />
      <span className='mx-1 h-4 w-px bg-[var(--jarvis-border)]' aria-hidden='true' />

      <button
        type='button'
        aria-label='Zoom out'
        disabled={!stage.canZoomOut()}
        onClick={() => stage.zoomOut()}
        className={TOOL_BUTTON}
      >
        <MagnifyingGlassMinusIcon aria-hidden='true' className='h-4 w-4' />
      </button>
      <output aria-label='Zoom level' className='w-10 text-center text-xs tabular-nums text-[var(--jarvis-text)]'>
        {Math.round(zoomLevel * 100)}%
      </output>
      <button
        type='button'
        aria-label='Zoom in'
        disabled={!stage.canZoomIn()}
        onClick={() => stage.zoomIn()}
        className={TOOL_BUTTON}
      >
        <MagnifyingGlassPlusIcon aria-hidden='true' className='h-4 w-4' />
      </button>

      <button
        type='button'
        aria-label='Fit page'
        aria-pressed={fitPageActive}
        onClick={() => (fitPageActive ? stage.fitAutomatic() : stage.fitPage())}
        className={fitPageActive ? ACTIVE_TOOL_BUTTON : TOOL_BUTTON}
      >
        <ArrowsPointingOutIcon aria-hidden='true' className='h-4 w-4' />
      </button>
      <button
        type='button'
        aria-label='Rotate clockwise'
        onClick={() => stage.rotateViewBy(90)}
        className={TOOL_BUTTON}
      >
        <ArrowPathIcon aria-hidden='true' className='h-4 w-4' />
      </button>

      <span className='flex-1' />

      <a
        href={downloadUrl}
        download={filename}
        aria-label='Download PDF'
        title='Download PDF'
        className={`${TOOL_BUTTON} inline-flex`}
      >
        <ArrowDownTrayIcon aria-hidden='true' className='h-4 w-4' />
      </a>
      <button type='button' aria-label='Print PDF' onClick={() => void documents.print()} className={TOOL_BUTTON}>
        <PrinterIcon aria-hidden='true' className='h-4 w-4' />
      </button>
    </div>
  );
};

const SkillPdfViewer = ({ bytes, url, filename }: SkillPdfViewerProps) => {
  const [showThumbnails, setShowThumbnails] = useState(false);

  return (
    <div className='flex h-[clamp(24rem,70vh,58rem)] flex-col'>
      <Viewer
        engine={engine}
        plugins={plugins}
        initialDocuments={[{ source: { kind: 'bytes', id: 'skill-pdf', bytes } }]}
        fallback={<Loading />}
      >
        <DocumentGate
          fallback={<Loading />}
          error={() => (
            <p role='alert' className='p-6 text-center text-sm text-[var(--jarvis-muted)]'>
              This PDF could not be opened for preview.
            </p>
          )}
        >
          <Toolbar
            downloadUrl={url}
            filename={filename}
            onToggleThumbnails={() => setShowThumbnails(value => !value)}
            thumbnailsVisible={showThumbnails}
          />
          <div className='flex min-h-0 flex-1'>
            {showThumbnails && <ThumbnailSidebar />}
            <div className='min-w-0 flex-1'>
              <Stage className='h-full'>{() => <RenderLayer />}</Stage>
            </div>
          </div>
        </DocumentGate>
      </Viewer>
    </div>
  );
};

export default SkillPdfViewer;

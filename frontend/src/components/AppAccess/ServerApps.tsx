import { Dialog, Transition } from '@headlessui/react';
import { ComputerDesktopIcon, XMarkIcon } from '@heroicons/react/24/outline';
import { Fragment, useEffect, useRef, useState } from 'react';

import { useGlobal } from '@/contexts/GlobalContext';
import { type ConsentClient, hasServerAccess, listConsentClients, revokeServerAccess } from '@/services/appAccess';
import { AppIcon, appName, Registration, Spinner } from './AppIdentity';
import { useConsentClients } from './useConsentClients';

interface ServerAppsProps {
  path: string;
  title: string;
  disabled: boolean;
}

type Action = { id: string; state: 'confirm' | 'busy' | 'failed' };
const toastOptions = { position: 'bottom-center' } as const;

function approvalNotice(client: ConsentClient) {
  if (client.category === 'user_generated')
    return 'All your interactive tokens will need approval to use this server again.';
  return `${appName(client)} will ask for approval again${client.sharedAcrossDevices ? ' on all your devices' : ''} before using this server.`;
}

interface AppRowProps {
  client: ConsentClient;
  state: Action['state'] | null;
  disabled: boolean;
  onAsk: () => void;
  onCancel: () => void;
  onRevoke: () => void;
}

function AppRow({ client, state, disabled, onAsk, onCancel, onRevoke }: AppRowProps) {
  const { clientId, category } = client;
  const name = appName(client);
  const revokeRef = useRef<HTMLButtonElement>(null);
  const cancelRef = useRef<HTMLButtonElement>(null);
  const cancelled = useRef(false);

  // Asking and cancelling swap the focused button for another one, so move focus along with it.
  useEffect(() => {
    if (state === 'confirm') cancelRef.current?.focus();
    else if (state === null && cancelled.current) revokeRef.current?.focus();
    cancelled.current = false;
  }, [state]);

  return (
    <li className='flex items-start gap-3 px-2 py-4'>
      <AppIcon client={client} />
      <div className='min-w-0 flex-1 [overflow-wrap:anywhere]'>
        <div className='flex flex-wrap items-start justify-between gap-2'>
          <div className='min-w-[7rem] flex-1'>
            <h3 className='font-semibold text-[var(--jarvis-text-strong)]'>{name}</h3>
            {client.registrationExpired && (
              <p className='mt-1 font-mono text-xs text-[var(--jarvis-muted)]'>{clientId}</p>
            )}
            <p className='mt-1 text-xs leading-[18px] text-[var(--jarvis-muted)]'>
              {category === 'user_generated' ? (
                'All interactive tokens from Generate Token share this approval. The tokens will stay valid.'
              ) : (
                <Registration client={client} />
              )}
            </p>
          </div>
          {state === 'busy' ? (
            <span role='status' className='flex items-center gap-2 py-2 text-xs text-[var(--jarvis-muted)]'>
              <Spinner />
              Revoking…
            </span>
          ) : state === 'confirm' ? (
            <div className='flex items-center gap-1 text-[13px]'>
              <button
                type='button'
                ref={cancelRef}
                onClick={() => {
                  cancelled.current = true;
                  onCancel();
                }}
                className='rounded-md px-2 py-1.5 text-[var(--jarvis-muted)] hover:bg-[var(--jarvis-border)]'
              >
                Cancel
              </button>
              <button
                type='button'
                onClick={onRevoke}
                aria-label={`Confirm revoke ${name}`}
                className='rounded-md bg-red-600 px-3 py-1.5 font-semibold text-white hover:bg-red-700'
              >
                Revoke
              </button>
            </div>
          ) : (
            state !== 'failed' && (
              <button
                type='button'
                ref={revokeRef}
                disabled={disabled}
                aria-label={`Revoke ${name}`}
                onClick={onAsk}
                className='rounded-md border border-[color:var(--jarvis-border-strong)] px-3 py-1.5 text-[13px] font-medium hover:border-[var(--jarvis-danger)] hover:text-[var(--jarvis-danger-text)] disabled:opacity-50'
              >
                Revoke
              </button>
            )
          )}
        </div>
        {state === 'confirm' && (
          <p className='mt-2 text-[13px] leading-5' role='status'>
            {approvalNotice(client)}
          </p>
        )}
        {state === 'failed' && (
          <p role='alert' className='mt-2 text-[13px] text-[var(--jarvis-danger-text)]'>
            Couldn't revoke.{' '}
            <button type='button' onClick={onRevoke} className='font-semibold text-[var(--jarvis-primary-text)]'>
              Retry
            </button>
          </p>
        )}
      </div>
    </li>
  );
}

function LoadingRows() {
  return (
    <div role='status' className='motion-safe:animate-pulse'>
      <span className='sr-only'>Loading your apps</span>
      {[1, 2, 3, 4].map(row => (
        <div className='flex items-center gap-3 px-2 py-4' key={row}>
          <div className='h-9 w-9 rounded-lg bg-[var(--jarvis-border)]' />
          <div className='flex-1 space-y-2'>
            <div className='h-3 w-1/2 rounded bg-[var(--jarvis-border)]' />
            <div className='h-2.5 w-3/4 rounded bg-[var(--jarvis-border)]' />
          </div>
          <div className='h-8 w-16 rounded bg-[var(--jarvis-border)]' />
        </div>
      ))}
    </div>
  );
}

export default function ServerApps({ path, title, disabled }: ServerAppsProps) {
  const { showToast } = useGlobal();
  const buttonRef = useRef<HTMLButtonElement>(null);
  const [open, setOpen] = useState(false);
  const [visible, setVisible] = useState(false);
  const { clients, setClients, loadFailed, refresh, reload } = useConsentClients(visible || open);
  const [action, setAction] = useState<Action | null>(null);
  const [removed, setRemoved] = useState(false);
  const apps = clients?.filter(client => hasServerAccess(client, path));
  const busy = action?.state === 'busy';

  // The consent API returns every app and resource, so load the count only once this button at the page bottom is visible.
  useEffect(() => {
    if (!buttonRef.current || !('IntersectionObserver' in window)) return;
    const observer = new IntersectionObserver(([entry]) => {
      if (!entry.isIntersecting) return;
      setVisible(true);
      observer.disconnect();
    });
    observer.observe(buttonRef.current);
    return () => observer.disconnect();
  }, []);

  const openDrawer = () => {
    setOpen(true);
    refresh();
  };

  const close = () => {
    if (busy) return;
    setOpen(false);
    setAction(null);
  };

  const revoke = async (client: ConsentClient) => {
    const id = client.clientId;
    setAction({ id, state: 'busy' });
    try {
      const status = await revokeServerAccess(id, path);
      setClients(current => current?.filter(item => item.clientId !== id) ?? null);
      setRemoved(true);
      const subject = client.category === 'user_generated' ? 'Your interactive tokens' : appName(client);
      showToast(
        status === 'revoked'
          ? `${subject} will ask for approval next time you use ${title}.`
          : 'This approval was already removed.',
        status === 'revoked' ? 'success' : 'info',
        toastOptions,
      );
    } catch {
      // The server may have completed the revoke even if the request was interrupted, so check the remaining approvals before allowing a retry.
      try {
        const latest = await listConsentClients();
        setClients(latest);
        if (latest.some(item => item.clientId === id && hasServerAccess(item, path))) {
          setAction({ id, state: 'failed' });
          return;
        }
        setRemoved(true);
        showToast('This app no longer has approval for this server.', 'info', toastOptions);
      } catch {
        reload();
        showToast('Could not verify the change. Check your approvals before trying again.', 'error', toastOptions);
      }
    }
    setAction(null);
  };

  return (
    <>
      <button
        type='button'
        className='inline-flex h-9 items-center gap-2 rounded-md border border-[color:var(--jarvis-border-strong)] bg-[var(--jarvis-surface)] px-3 text-sm font-medium text-[var(--jarvis-text)] hover:border-[var(--jarvis-primary-text)] focus-visible:ring-2 focus-visible:ring-[var(--jarvis-primary)] disabled:opacity-50'
        ref={buttonRef}
        aria-haspopup='dialog'
        aria-expanded={open}
        title="Apps you've approved to use this server"
        disabled={disabled}
        onClick={openDrawer}
      >
        <ComputerDesktopIcon className='h-4 w-4' />
        My apps
        {!!apps?.length && (
          <span className='rounded-full bg-[var(--jarvis-border)] px-2 py-0.5 text-xs text-[var(--jarvis-muted)]'>
            {apps.length}
          </span>
        )}
      </button>
      <Transition.Root show={open} as={Fragment}>
        <Dialog onClose={close} className='relative z-[60]'>
          <div className='fixed inset-0 bg-black/50' aria-hidden='true' />
          <div className='fixed inset-0 flex justify-end'>
            <Transition.Child
              as={Fragment}
              enter='motion-safe:transition-transform duration-200 ease-out'
              enterFrom='translate-x-full'
              enterTo='translate-x-0'
              leave='motion-safe:transition-transform duration-150 ease-in'
              leaveFrom='translate-x-0'
              leaveTo='translate-x-full'
            >
              <Dialog.Panel className='flex h-full w-full max-w-[460px] flex-col border-l border-[color:var(--jarvis-border)] bg-[var(--jarvis-surface)] text-sm text-[var(--jarvis-text)] shadow-2xl'>
                <header className='flex items-start gap-3 border-b border-[color:var(--jarvis-border)] p-5'>
                  <div className='min-w-0 flex-1'>
                    <Dialog.Title className='text-lg font-semibold text-[var(--jarvis-text-strong)]'>
                      My apps for this server
                    </Dialog.Title>
                    <Dialog.Description className='mt-1 text-[13px] leading-5 text-[var(--jarvis-muted)]'>
                      Apps you've approved to use{' '}
                      <span className='font-mono text-[var(--jarvis-primary-text)] [overflow-wrap:anywhere]'>
                        {title}
                      </span>{' '}
                      on your behalf. Only you can see this list.
                    </Dialog.Description>
                  </div>
                  <button
                    type='button'
                    aria-label='Close'
                    onClick={close}
                    disabled={busy}
                    className='rounded-md p-1 hover:bg-[var(--jarvis-border)] disabled:opacity-50'
                  >
                    <XMarkIcon className='h-5 w-5' />
                  </button>
                </header>
                <div className='min-h-0 flex-1 overflow-y-auto px-3 py-3 sm:px-4'>
                  {loadFailed ? (
                    <div
                      role='alert'
                      className='rounded-lg border border-red-500/30 bg-[var(--jarvis-danger-soft)] p-6 text-center'
                    >
                      <h3 className='font-semibold'>Couldn't load your apps</h3>
                      <p className='mt-2 text-[var(--jarvis-muted)]'>
                        Check your connection to Registry and try again.
                      </p>
                      <button
                        type='button'
                        className='mt-4 rounded-md border border-[color:var(--jarvis-border-strong)] px-3 py-1.5 font-medium'
                        onClick={reload}
                      >
                        Try again
                      </button>
                    </div>
                  ) : !apps ? (
                    <LoadingRows />
                  ) : apps.length === 0 ? (
                    <div
                      role='status'
                      className='rounded-lg border border-dashed border-[color:var(--jarvis-border-strong)] p-6 text-center'
                    >
                      <h3 className='font-semibold'>
                        {removed
                          ? 'No apps have access to this server now.'
                          : "You haven't approved any apps for this server"}
                      </h3>
                      <p className='mt-2 text-[var(--jarvis-muted)]'>
                        Apps appear here when you approve their access to this server.
                      </p>
                    </div>
                  ) : (
                    <>
                      <ul className='divide-y divide-[color:var(--jarvis-border)]'>
                        {apps.map(client => (
                          <AppRow
                            key={client.clientId}
                            client={client}
                            state={action?.id === client.clientId ? action.state : null}
                            disabled={busy}
                            onAsk={() => setAction({ id: client.clientId, state: 'confirm' })}
                            onCancel={() => setAction(null)}
                            onRevoke={() => revoke(client)}
                          />
                        ))}
                      </ul>
                      <p className='border-t border-[color:var(--jarvis-border)] px-2 pt-3 text-xs leading-5 text-[var(--jarvis-subtle)]'>
                        Apps supply their own names. Use the registration date to tell apps with the same name apart.
                      </p>
                    </>
                  )}
                </div>
                <footer className='border-t border-[color:var(--jarvis-border)] bg-[var(--jarvis-card-muted)] px-5 py-4 text-[13px] leading-5 text-[var(--jarvis-muted)]'>
                  A revoked app will ask for approval the next time it uses this server. It stays connected to Registry
                  and your other servers. Any sign-in to the server's service stays active.
                </footer>
              </Dialog.Panel>
            </Transition.Child>
          </div>
        </Dialog>
      </Transition.Root>
    </>
  );
}

import { Dialog } from '@headlessui/react';
import { CheckIcon, ExclamationTriangleIcon } from '@heroicons/react/24/outline';
import { useState } from 'react';

import type { ConsentClient } from '@/services/appAccess';
import { AppIcon, appName, Registration, Spinner } from './AppIdentity';
import { type RevokeOutcome, revokeAppAccess } from './revokeAppAccess';
import { useConsentClients } from './useConsentClients';

const closeStyle =
  'rounded-lg border border-[color:var(--jarvis-border-strong)] px-4 py-2 font-medium hover:bg-[var(--jarvis-border)]';
const dangerStyle = 'rounded-lg bg-red-600 px-4 py-2 font-semibold text-white hover:bg-red-700';
const doneStyle =
  'rounded-lg bg-[var(--jarvis-primary)] px-4 py-2 font-semibold text-white hover:bg-[var(--jarvis-primary-hover)]';
const titleStyle = 'text-xl font-semibold text-[var(--jarvis-text-strong)]';
const descriptionStyle = 'mt-2 text-sm leading-6 text-[var(--jarvis-muted)]';
const appCount = (count: number) => `${count} ${count === 1 ? 'app' : 'apps'}`;
const tokenMessage = 'Interactive tokens stay valid but will ask for approval again for each server and agent.';
const expiryMessage =
  'Apps with an existing access token may keep limited access until it expires, usually within an hour.';

function AppDetails({ apps }: { apps: ConsentClient[] }) {
  return (
    <div className='mt-3 max-h-48 overflow-y-auto rounded-lg border border-[color:var(--jarvis-border)] bg-[var(--jarvis-surface)] px-3'>
      <table className='w-full table-fixed text-left text-[13px]'>
        <thead className='text-xs text-[var(--jarvis-muted)]'>
          <tr>
            <th className='py-2 font-medium'>App</th>
            <th className='w-28 font-medium'>Registration</th>
          </tr>
        </thead>
        <tbody>
          {apps.map(client => (
            <tr key={client.clientId} className='border-t border-[color:var(--jarvis-border)]'>
              <td className='py-2 pr-3 [overflow-wrap:anywhere]'>
                {appName(client)}
                {client.registrationExpired && (
                  <span className='block font-mono text-xs text-[var(--jarvis-muted)]'>{client.clientId}</span>
                )}
              </td>
              <td className='py-2 text-xs text-[var(--jarvis-muted)]'>
                {client.category === 'user_generated' ? 'Tokens stay valid' : <Registration client={client} compact />}
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

function Confirmation({ clients }: { clients: ConsentClient[] }) {
  const [expanded, setExpanded] = useState(false);
  const apps = clients.filter(client => client.revokesTokens);
  const groups = new Map<string, { client: ConsentClient; count: number }>();
  for (const client of apps) {
    const name = appName(client);
    const group = groups.get(name);
    if (group) group.count++;
    else groups.set(name, { client, count: 1 });
  }

  return (
    <>
      <Dialog.Title className={titleStyle}>
        {apps.length ? 'Revoke access for all apps?' : 'Revoke interactive token approvals?'}
      </Dialog.Title>
      <Dialog.Description className={descriptionStyle}>
        {apps.length
          ? `Every connected app on all your devices will need to reconnect and ask for approval again for each server and agent. ${expiryMessage}`
          : tokenMessage}
      </Dialog.Description>
      {apps.length > 0 && (
        <section className='mt-5'>
          <h3 className='text-xs font-semibold uppercase tracking-wider text-[var(--jarvis-warning-text)]'>
            {appCount(apps.length)} will need to reconnect
          </h3>
          <ul className='mt-2 flex flex-wrap gap-2' aria-label='Apps that will need to reconnect'>
            {Array.from(groups, ([name, { client, count }]) => (
              <li
                key={name}
                className='flex min-w-0 items-center gap-2 rounded-lg border border-[color:var(--jarvis-border)] bg-[var(--jarvis-surface)] py-1 pl-1 pr-2.5 text-[13px]'
              >
                <AppIcon client={client} small />
                <span className='[overflow-wrap:anywhere]'>{name}</span>
                {count > 1 && <span className='text-xs font-semibold text-[var(--jarvis-muted)]'>×{count}</span>}
              </li>
            ))}
          </ul>
          <button
            type='button'
            aria-expanded={expanded}
            onClick={() => setExpanded(!expanded)}
            className='mt-3 text-[13px] font-medium text-[var(--jarvis-primary-text)] hover:underline'
          >
            {expanded ? 'Hide details' : 'View details'}
          </button>
          {expanded && <AppDetails apps={apps} />}
        </section>
      )}
      <section className='mt-5 text-[13px] leading-[22px] text-[var(--jarvis-muted)]'>
        <h3 className='mb-1 text-xs font-semibold uppercase tracking-wider'>Not affected</h3>
        <ul className='list-disc pl-5'>
          <li>Your Registry session in this browser. You stay signed in.</li>
          <li>Non-interactive agent tokens from Generate Token.</li>
          <li>Your sign-ins to services like GitHub.</li>
        </ul>
        {apps.length > 0 && clients.some(client => !client.revokesTokens) && <p className='mt-2'>{tokenMessage}</p>}
      </section>
    </>
  );
}

function Outcome({ pending, removed }: RevokeOutcome) {
  const count = removed.filter(client => client.revokesTokens).length;
  const tokens = removed.some(client => !client.revokesTokens);
  const total = count + pending.filter(client => client.revokesTokens).length;
  if (pending.length) {
    return (
      <>
        <div className='mb-3 inline-flex rounded-full bg-[var(--jarvis-warning-soft)] p-2 text-[var(--jarvis-warning-text)]'>
          <ExclamationTriangleIcon className='h-6 w-6' />
        </div>
        <Dialog.Title className={titleStyle}>
          {count > 0 && count < total ? `${count} of ${total} apps were revoked` : "Couldn't revoke all access"}
        </Dialog.Title>
        <Dialog.Description className={descriptionStyle}>
          These approvals are still active. Trying again will only revoke the approvals listed below.
        </Dialog.Description>
        <AppDetails apps={pending} />
      </>
    );
  }
  if (!removed.length) {
    return (
      <>
        <Dialog.Title className={titleStyle}>No apps to revoke</Dialog.Title>
        <Dialog.Description className={descriptionStyle}>
          You have no app or resource approvals to revoke. Apps appear here after you connect them to Registry.
        </Dialog.Description>
      </>
    );
  }
  return (
    <>
      <div className='mb-3 inline-flex rounded-full bg-[var(--jarvis-success-soft)] p-2 text-[var(--jarvis-success-text)]'>
        <CheckIcon className='h-6 w-6' strokeWidth={2.5} />
      </div>
      <Dialog.Title className={titleStyle}>
        {count ? `Revoked access for ${appCount(count)}` : 'Interactive token approvals revoked'}
      </Dialog.Title>
      <Dialog.Description className={descriptionStyle}>
        {count > 0 && `Each app will ask for approval when you use it next. ${expiryMessage} `}
        {tokens && tokenMessage}
      </Dialog.Description>
    </>
  );
}

export default function RevokeAllDialog({ onClose }: { onClose: () => void }) {
  const { clients, loadFailed, reload } = useConsentClients();
  const [outcome, setOutcome] = useState<RevokeOutcome | null>(null);
  const [busy, setBusy] = useState(false);
  const [unverified, setUnverified] = useState(false);

  const submit = async () => {
    if (!clients?.length || busy) return;
    setBusy(true);
    try {
      const result = await revokeAppAccess(outcome?.pending ?? clients, !!outcome);
      setOutcome({ pending: result.pending, removed: [...(outcome?.removed ?? []), ...result.removed] });
    } catch {
      setUnverified(true);
    } finally {
      setBusy(false);
    }
  };

  const refresh = () => {
    setOutcome(null);
    setUnverified(false);
    reload();
  };

  const failed = loadFailed || unverified;
  const done = outcome && !outcome.pending.length && outcome.removed.length > 0;
  const canSubmit = !failed && (outcome ? outcome.pending.length > 0 : !!clients?.length);

  return (
    <Dialog
      open
      onClose={() => {
        if (!busy) onClose();
      }}
      className='relative z-[70]'
    >
      <div className='fixed inset-0 bg-black/60' aria-hidden='true' />
      <div className='fixed inset-0 overflow-y-auto'>
        <div className='flex min-h-full items-start justify-center px-3 py-5 sm:px-6 sm:py-[60px]'>
          <Dialog.Panel className='w-full max-w-[540px] rounded-2xl border border-[color:var(--jarvis-border)] bg-[var(--jarvis-card)] p-5 text-sm text-[var(--jarvis-text)] shadow-2xl sm:p-6'>
            {failed ? (
              <div role='alert'>
                <Dialog.Title className={titleStyle}>
                  {unverified ? "Couldn't verify the changes" : "Couldn't load your apps"}
                </Dialog.Title>
                <Dialog.Description className={descriptionStyle}>
                  Reload the list to check your current approvals before trying again.
                </Dialog.Description>
              </div>
            ) : busy || !clients ? (
              <div role='status' className='py-3 text-center'>
                <Spinner />
                <Dialog.Title className='mt-3 text-lg font-semibold'>
                  {busy ? 'Revoking access…' : 'Loading your apps…'}
                </Dialog.Title>
                {busy && (
                  <Dialog.Description className={descriptionStyle}>Please keep this window open.</Dialog.Description>
                )}
              </div>
            ) : outcome || clients.length === 0 ? (
              <Outcome {...(outcome ?? { pending: [], removed: [] })} />
            ) : (
              <Confirmation clients={clients} />
            )}
            {!busy && (
              <div className='mt-5 flex flex-col-reverse justify-end gap-2.5 sm:flex-row'>
                <button type='button' onClick={onClose} className={done ? doneStyle : closeStyle}>
                  {done ? 'Done' : canSubmit && !outcome ? 'Cancel' : 'Close'}
                </button>
                {failed && (
                  <button type='button' onClick={refresh} className={closeStyle}>
                    Reload list
                  </button>
                )}
                {canSubmit && (
                  <button type='button' onClick={submit} className={dangerStyle}>
                    {outcome ? 'Try again' : 'Revoke all'}
                  </button>
                )}
              </div>
            )}
          </Dialog.Panel>
        </div>
      </div>
    </Dialog>
  );
}

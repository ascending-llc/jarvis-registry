import { KeyIcon, WindowIcon } from '@heroicons/react/24/outline';
import { SiClaude } from 'react-icons/si';

import codexIcon from '@/assets/app-access/codex.svg';
import cursorIcon from '@/assets/app-access/cursor.svg';
import type { ConsentClient } from '@/services/appAccess';

export const appName = (client: ConsentClient) =>
  client.registrationExpired && client.displayName === client.clientId ? 'Unknown app' : client.displayName;

export function Registration({ client, compact }: { client: ConsentClient; compact?: boolean }) {
  if (client.registrationExpired) return <>Registration expired</>;
  if (client.registeredAt === null) return <>{client.sharedAcrossDevices ? 'All devices' : 'Date unavailable'}</>;
  const date = new Date(client.registeredAt * 1000);
  return (
    <time dateTime={date.toISOString()} title={date.toLocaleString()}>
      {!compact && 'Registered '}
      {date.toLocaleDateString('en-US', { month: 'short', day: 'numeric', year: 'numeric' })}
    </time>
  );
}

export function AppIcon({ client, small }: { client: ConsentClient; small?: boolean }) {
  // Name matching only picks the icon; the API's category and flags determine what access the app has.
  const name = appName(client).toLowerCase();
  const size = small ? 'h-3.5 w-3.5' : 'h-5 w-5';
  let color = 'bg-[var(--jarvis-border)] text-[var(--jarvis-muted)]';
  let icon = <WindowIcon className={size} />;
  if (client.category === 'user_generated') {
    color = 'bg-[var(--jarvis-primary-soft)] text-[var(--jarvis-primary-text)]';
    icon = <KeyIcon className={size} />;
  } else if (name.includes('claude')) {
    color = 'bg-[var(--jarvis-orange-soft)] text-[#d97757]';
    icon = <SiClaude className={size} />;
  } else if (name.includes('codex') || name.includes('cursor')) {
    const codex = name.includes('codex');
    color = codex
      ? 'bg-[var(--jarvis-border)] text-[var(--jarvis-text)]'
      : 'bg-[var(--jarvis-blue-soft)] text-[var(--jarvis-info-text)]';
    const mask = `url("${codex ? codexIcon : cursorIcon}") center / contain no-repeat`;
    icon = <span className={`${size} bg-current`} style={{ mask, WebkitMask: mask }} />;
  }
  return (
    <span
      aria-hidden='true'
      className={`inline-flex shrink-0 items-center justify-center ${small ? 'h-6 w-6 rounded-md' : 'h-9 w-9 rounded-lg'} ${color}`}
    >
      {icon}
    </span>
  );
}

export function Spinner() {
  return (
    <span
      aria-hidden='true'
      className='inline-block h-4 w-4 motion-safe:animate-spin rounded-full border-2 border-current border-r-transparent'
    />
  );
}

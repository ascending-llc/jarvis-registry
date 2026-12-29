import { useEffect, useRef, useState } from 'react';
import { type ConsentClient, listConsentClients } from '@/services/appAccess';

export function useConsentClients(enabled = true) {
  const [clients, setClients] = useState<ConsentClient[] | null>(null);
  const [loadFailed, setLoadFailed] = useState(false);
  const [attempt, setAttempt] = useState(0);
  const latestRequest = useRef(0);

  useEffect(() => {
    if (!enabled) return;
    const request = ++latestRequest.current;
    listConsentClients().then(
      data => {
        if (request === latestRequest.current) setClients(data);
      },
      () => {
        if (request === latestRequest.current) setLoadFailed(true);
      },
    );
    return () => {
      if (request === latestRequest.current) latestRequest.current++;
    };
  }, [attempt, enabled]);

  // Refetch while the current list stays on screen.
  const refresh = () => {
    setLoadFailed(false);
    setAttempt(previous => previous + 1);
  };

  const reload = () => {
    setClients(null);
    refresh();
  };

  // Drop any request still in flight: it may have been read before this change and would undo it.
  const updateClients: typeof setClients = value => {
    latestRequest.current++;
    setClients(value);
  };

  return { clients, setClients: updateClients, loadFailed, refresh, reload };
}

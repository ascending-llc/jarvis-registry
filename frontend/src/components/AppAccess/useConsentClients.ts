import { useEffect, useState } from 'react';
import { type ConsentClient, listConsentClients } from '@/services/appAccess';

export function useConsentClients(enabled = true) {
  const [clients, setClients] = useState<ConsentClient[] | null>(null);
  const [loadFailed, setLoadFailed] = useState(false);
  const [attempt, setAttempt] = useState(0);

  useEffect(() => {
    if (!enabled) return;
    let current = true;
    listConsentClients().then(
      data => {
        if (current) setClients(data);
      },
      () => {
        if (current) setLoadFailed(true);
      },
    );
    return () => {
      current = false;
    };
  }, [attempt, enabled]);

  const reload = () => {
    setClients(null);
    setLoadFailed(false);
    setAttempt(previous => previous + 1);
  };

  return { clients, setClients, loadFailed, reload };
}

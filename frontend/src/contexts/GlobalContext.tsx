import { CheckCircleIcon, ExclamationCircleIcon, InformationCircleIcon, XMarkIcon } from '@heroicons/react/24/outline';
import type React from 'react';
import { createContext, type ReactNode, useCallback, useContext, useEffect, useState } from 'react';
import { createPortal } from 'react-dom';

type ToastType = 'success' | 'error' | 'info';
type ToastOptions = { persistent?: boolean; position?: 'top-right' | 'bottom-center' };

interface GlobalContextType {
  showToast: (message: string, type: ToastType, options?: ToastOptions) => void;
}

const GlobalContext = createContext<GlobalContextType | undefined>(undefined);

export const useGlobal = () => {
  const context = useContext(GlobalContext);
  if (context === undefined) {
    throw new Error('useGlobal must be used within a GlobalProvider');
  }
  return context;
};

// Toast Component (Internal)
interface ToastProps extends ToastOptions {
  message: string;
  type: ToastType;
  onClose: () => void;
}

const Toast: React.FC<ToastProps> = ({ message, type, persistent, position, onClose }) => {
  useEffect(() => {
    if (persistent) return;
    const timer = setTimeout(onClose, 4000);
    return () => clearTimeout(timer);
  }, [onClose, message, persistent]);

  return createPortal(
    <div
      className={`fixed z-[100] ${
        position === 'bottom-center'
          ? 'inset-x-4 bottom-6 mx-auto w-fit max-w-[min(36rem,calc(100vw-2rem))]'
          : `top-4 right-4 animate-slide-in-top ${persistent ? 'max-w-[min(28rem,calc(100vw-2rem))]' : 'max-w-full'}`
      }`}
      onClick={e => e.stopPropagation()}
      onMouseDown={e => e.stopPropagation()}
    >
      <div className='bg-[var(--jarvis-surface)] rounded-lg shadow-xl'>
        <div
          className={`flex items-center p-4 rounded-lg border ${
            type === 'success'
              ? 'bg-[var(--jarvis-success-soft)] border-[var(--jarvis-success)] text-[var(--jarvis-success-text)]'
              : type === 'info'
                ? 'bg-[var(--jarvis-info-soft)] border-[var(--jarvis-blue)] text-[var(--jarvis-info-text)]'
                : 'bg-[var(--jarvis-danger-soft)] border-[var(--jarvis-danger)] text-[var(--jarvis-danger-text)]'
          }`}
        >
          {type === 'success' ? (
            <CheckCircleIcon className='h-5 w-5 mr-3 flex-shrink-0' />
          ) : type === 'info' ? (
            <InformationCircleIcon className='h-5 w-5 mr-3 flex-shrink-0' />
          ) : (
            <ExclamationCircleIcon className='h-5 w-5 mr-3 flex-shrink-0' />
          )}
          <p
            role='status'
            className={`text-sm font-medium max-w-full ${persistent || position === 'bottom-center' ? 'min-w-0 break-words' : 'truncate'}`}
          >
            {message}
          </p>
          <button
            aria-label='Dismiss notification'
            onClick={e => {
              e.stopPropagation();
              onClose();
            }}
            onMouseDown={e => e.stopPropagation()}
            className='ml-3 flex-shrink-0 text-current opacity-70 hover:opacity-100'
          >
            <XMarkIcon className='h-4 w-4' />
          </button>
        </div>
      </div>
    </div>,
    document.body,
  );
};

export const GlobalProvider: React.FC<{ children: ReactNode }> = ({ children }) => {
  const [toast, setToast] = useState<Omit<ToastProps, 'onClose'> | null>(null);

  const showToast = useCallback<GlobalContextType['showToast']>((message, type, options) => {
    setToast({ message, type, ...options });
  }, []);

  const hideToast = useCallback(() => {
    setToast(null);
  }, []);

  return (
    <GlobalContext.Provider value={{ showToast }}>
      {children}
      {toast && <Toast {...toast} onClose={hideToast} />}
    </GlobalContext.Provider>
  );
};

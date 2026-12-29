// Dialogs opened from shared UI (e.g. the user menu) listen on window too, and the page's listener can run first,
// so defaultPrevented alone does not show that Escape belongs to an open dialog.
export const isEscapeForPage = (event: KeyboardEvent): boolean =>
  event.key === 'Escape' && !event.defaultPrevented && !document.querySelector('[role="dialog"]');

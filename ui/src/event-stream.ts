/** The first pause before a new stream, doubled after each failure in a row up to the longest one. */
export const FIRST_PAUSE_MS = 3_000;
export const LONGEST_PAUSE_MS = 30_000;

export interface EventStreamHandlers {
  onOpen: () => void;
  onLost: () => void;
  onMessage: (raw: string) => void;
}

/**
 * Keep an event stream open for as long as the page lives.
 *
 * The browser asks again by itself only after a lost connection. If the answer is an error, for example a 502 from
 * the reverse proxy while the server restarts, it closes the stream for good, and only a new one helps.
 */
export function keepEventStream(url: () => string | URL, handlers: EventStreamHandlers): void {
  let pause = FIRST_PAUSE_MS;
  const connect = (): void => {
    const events = new EventSource(url());
    events.addEventListener("open", () => {
      pause = FIRST_PAUSE_MS;
      handlers.onOpen();
    });
    events.addEventListener("error", () => {
      handlers.onLost();
      if (events.readyState !== EventSource.CLOSED) return; // the browser is already connecting again
      window.setTimeout(connect, pause);
      pause = Math.min(pause * 2, LONGEST_PAUSE_MS);
    });
    events.addEventListener("message", (event) => {
      handlers.onMessage(String(event.data));
    });
  };
  connect();
}

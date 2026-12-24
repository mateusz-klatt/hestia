/** Says how something went. Some screen readers only read out a change of a region that was in the page before, so the
 * region is always there and only its text comes and goes. */
export function StatusLine({ text, className = "budget-notice" }: { text: string | null; className?: string }) {
  return <div className="budget-status-region" role="status">{text === null ? null : <p className={className}>{text}</p>}</div>;
}

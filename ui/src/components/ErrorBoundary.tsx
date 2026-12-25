import { Component, useEffect, useRef, useState, type ReactNode } from "react";
import { copyText, describeError, isChunkError, shortMessage } from "../recovery";

export interface Failure {
  error: unknown;
  stack: string | null;
}

interface Props {
  children: ReactNode;
  /** What to draw in place of the children. `retry` draws them again. */
  fallback(failure: Failure, retry: () => void): ReactNode;
  onError?(failure: Failure): void;
  /** The failure clears itself when one of these changes, as for another tab or session. */
  resetKeys?: unknown[];
}

/** Contains a render failure to its children. Retry draws them again, and nothing else, so a terminal beside them is not touched. */
export class ErrorBoundary extends Component<Props, { failure: Failure | null; keys: unknown[] | undefined }> {
  state: { failure: Failure | null; keys: unknown[] | undefined } = { failure: null, keys: this.props.resetKeys };

  static getDerivedStateFromError(error: unknown) {
    return { failure: { error, stack: null } };
  }

  static getDerivedStateFromProps(props: Props, state: { failure: Failure | null; keys: unknown[] | undefined }) {
    const changed = (props.resetKeys?.length ?? 0) !== (state.keys?.length ?? 0) || (props.resetKeys ?? []).some((key, i) => !Object.is(key, state.keys?.[i]));
    return changed ? { failure: null, keys: props.resetKeys } : null;
  }

  componentDidCatch(error: unknown, info: { componentStack?: string | null }) {
    const failure = { error, stack: info.componentStack ?? null };
    console.error("A part of the page failed to render", error);
    this.setState({ failure });
    this.props.onError?.(failure);
  }

  retry = () => this.setState({ failure: null });

  render() {
    return this.state.failure ? this.props.fallback(this.state.failure, this.retry) : this.props.children;
  }
}

/**
 * A compact, themed notice for a failed piece of the page. It is an alert but takes no focus,
 * so a failure elsewhere never moves the keyboard off a healthy terminal.
 */
export function FailureNotice({
  title,
  failure,
  retry,
  onDismiss,
  className,
  takeFocus,
}: {
  title: string;
  failure: Failure;
  retry(): void;
  onDismiss?: () => void;
  className?: string;
  /** For a notice the user's own action brought up, such as a dialog that failed to open. */
  takeFocus?: boolean;
}) {
  const box = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (takeFocus) box.current?.focus();
  }, [takeFocus]);
  const [copied, setCopied] = useState<"" | "copied" | "failed">("");
  const chunk = isChunkError(failure.error);
  const details = describeError(failure.error, failure.stack);
  return (
    <div
      ref={box}
      tabIndex={takeFocus ? -1 : undefined}
      className={`failure${className ? ` ${className}` : ""}`}
      role="alert"
      data-failure
      onKeyDown={(event) => {
        if (event.key === "Escape" && onDismiss) onDismiss();
      }}
    >
      <p className="failure-title" title={title}>{title}</p>
      <p className="failure-text">{chunk ? "Part of this page could not be loaded. It may have been updated; reloading the page loads the new version." : shortMessage(failure.error)}</p>
      <div className="failure-actions">
        {chunk ? (
          <button type="button" onClick={() => location.reload()}>Reload page</button>
        ) : (
          <button type="button" onClick={retry}>Retry</button>
        )}
        <button
          type="button"
          onClick={() => void copyText(details).then((ok) => setCopied(ok ? "copied" : "failed"))}
        >
          {copied === "copied" ? "Copied" : "Copy details"}
        </button>
        {onDismiss && <button type="button" onClick={onDismiss}>Dismiss</button>}
      </div>
      {copied === "failed" && <pre className="failure-details" tabIndex={0}>{details}</pre>}
    </div>
  );
}

/** Contains a failure in a part of the app, with a notice naming it in its place. */
export function RegionBoundary({
  name,
  children,
  resetKeys,
  onDismiss,
  className,
  overlay,
}: {
  name: string;
  children?: ReactNode;
  resetKeys?: unknown[];
  onDismiss?: () => void;
  className?: string;
  /** Drawn over the page, so the notice takes no room from the panes: for a dialog. */
  overlay?: boolean;
}) {
  return (
    <ErrorBoundary
      resetKeys={resetKeys}
      fallback={(failure, retry) => (
        <FailureNotice title={`${name} failed to load`} failure={failure} retry={retry} onDismiss={onDismiss} className={overlay ? "failure-overlay" : className} takeFocus={overlay} />
      )}
    >
      {children}
    </ErrorBoundary>
  );
}

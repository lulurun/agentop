import type { ReactNode } from "react";
import { platform } from "../platform";

export function KeyValueList({ className, children }: { className?: string; children: ReactNode }) {
  return <dl className={className}>{children}</dl>;
}

/** One row of a `KeyValueList`. With `copy`, the value is a button that copies that text. */
export function KeyValueRow({ label, value, copy, children }: { label: string; value?: ReactNode; copy?: string; children?: ReactNode }) {
  const content = children ?? value;
  return (
    <div className="detail-row">
      <dt>{label}</dt>
      <dd>
        {copy ? (
          <button type="button" className="copyable" title="Copy" onClick={() => void platform.copyText(copy)}>
            {content}
          </button>
        ) : (
          content
        )}
      </dd>
    </div>
  );
}

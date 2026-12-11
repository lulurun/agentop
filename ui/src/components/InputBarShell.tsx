import type { ComponentPropsWithRef } from "react";

type Composer =
  | ({ as: "form" } & ComponentPropsWithRef<"form">)
  | ({ as: "div" } & ComponentPropsWithRef<"div">);

/** The layout shared by the composer and the locked composer; their behaviour stays with them. */
export function InputBarShell({ locked, ...composer }: Composer & { locked?: boolean }) {
  let inner;
  if (composer.as === "form") {
    const { as: _, className, ...props } = composer;
    inner = <form {...props} className={className ? `composer ${className}` : "composer"} />;
  } else {
    const { as: _, className, ...props } = composer;
    inner = <div {...props} className={className ? `composer ${className}` : "composer"} />;
  }
  return (
    <div className="input-bar" data-mode="bar" data-locked={locked ? "true" : undefined}>
      {inner}
    </div>
  );
}

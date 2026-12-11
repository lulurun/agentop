const styles = `
:host { all: initial; }
dialog, aside {
  box-sizing: border-box; color: #dce3ea; background: #1c222b; color-scheme: dark;
  border: 1px solid #93a0af; border-radius: 8px; padding: 16px;
  font: 16px/1.5 system-ui, sans-serif; inline-size: min(420px, calc(100% - 24px));
}
dialog::backdrop { background: rgba(8, 11, 16, 0.65); }
h2 { font: bold 18px/1.4 system-ui, sans-serif; margin: 0; }
p { margin: 8px 0 16px; overflow-wrap: anywhere; }
footer { display: flex; flex-wrap: wrap; gap: 8px; justify-content: flex-end; }
button {
  min-block-size: 44px; min-inline-size: 44px; font: inherit; cursor: pointer;
  color: #dce3ea; background: #262e39; border: 1px solid #93a0af; border-radius: 6px; padding: 4px 12px;
}
button:disabled { opacity: .55; cursor: wait; }
button:focus-visible { outline: 2px solid #9db2ff; outline-offset: 2px; }
aside { position: fixed; inset: auto 12px 12px auto; z-index: 10000; }
`;

function container() {
  const host = document.createElement("div");
  const root = host.attachShadow({ mode: "open" });
  const style = document.createElement("style");
  style.textContent = styles;
  root.append(style);
  document.body.append(host);
  return { host, root };
}

function button(label: string, click: () => void) {
  const element = document.createElement("button");
  element.type = "button";
  element.textContent = label;
  element.addEventListener("click", click);
  return element;
}

export function showReview(confirm: () => void, revert: () => void) {
  const { host, root } = container();
  const dialog = document.createElement("dialog");
  const title = document.createElement("h2");
  title.textContent = "Keep this theme?";
  title.id = "agentop-theme-review-title";
  dialog.setAttribute("aria-labelledby", title.id);
  const description = document.createElement("p");
  description.textContent = "Confirm within 15 seconds. Revert restores Default.";
  const footer = document.createElement("footer");
  const reset = button("Revert", revert);
  reset.autofocus = true;
  const keep = button("Confirm", confirm);
  keep.disabled = true;
  footer.append(reset, keep);
  dialog.append(title, description, footer);
  dialog.addEventListener("cancel", (event) => {
    event.preventDefault();
    revert();
  });
  root.append(dialog);
  try {
    dialog.showModal();
  } catch (error) {
    host.remove();
    throw error;
  }
  return {
    close() { dialog.close(); host.remove(); },
    ready() { keep.disabled = false; },
  };
}

let dismissNotice: (() => void) | undefined;

export function showThemeNotice(message: string) {
  dismissNotice?.();
  const { host, root } = container();
  const notice = document.createElement("aside");
  const copy = document.createElement("p");
  copy.role = "status";
  const dismiss = button("Dismiss", () => {
    host.remove();
    dismissNotice = undefined;
  });
  notice.append(copy, dismiss);
  root.append(notice);
  copy.textContent = message;
  dismissNotice = () => host.remove();
}

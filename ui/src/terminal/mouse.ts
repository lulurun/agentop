/**
 * Whether what xterm sends is only mouse reports: SGR (`ESC[<b;x;yM`), the
 * original X10 form (`ESC[M` and three bytes) or urxvt's (`ESC[b;x;yM`). A
 * terminal that isn't typed into still sends these, so wheel and finger
 * scrolling keep reaching tmux.
 */
const MOUSE = /^(?:\x1b\[<\d+;\d+;\d+[Mm]|\x1b\[M[\s\S]{3}|\x1b\[\d+;\d+;\d+M)+$/;

export function isMouseReport(data: string): boolean {
  return MOUSE.test(data);
}

const WHEEL_BUTTONS = new Set([64, 65, 66, 67]);
const SGR = /^\x1b\[<(\d+);\d+;\d+M/;
const URXVT = /^\x1b\[(\d+);\d+;\d+M/;

/** The button of the one report `data` starts with, and its length, or null if it doesn't start with a whole report. */
function firstReport(data: string): { button: number; length: number } | null {
  const sgr = SGR.exec(data);
  if (sgr) return { button: Number(sgr[1]), length: sgr[0].length };
  const urxvt = URXVT.exec(data);
  if (urxvt) return { button: Number(urxvt[1]) - 32, length: urxvt[0].length };
  if (data.startsWith("\x1b[M") && data.length >= 6) return { button: data.charCodeAt(3) - 32, length: 6 };
  return null;
}

/**
 * Whether it is only plain wheel reports, in any encoding. A human-locked terminal sends nothing else:
 * tmux pastes its buffer on a middle click and offers Paste and Type on a right click.
 */
export function isWheelReport(data: string): boolean {
  if (!data) return false;
  for (let rest = data; rest; ) {
    const report = firstReport(rest);
    if (!report || !WHEEL_BUTTONS.has(report.button)) return false;
    rest = rest.slice(report.length);
  }
  return true;
}

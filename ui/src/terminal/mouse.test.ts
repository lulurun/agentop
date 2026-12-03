import { describe, expect, it } from "vitest";
import { isMouseReport, isWheelReport } from "./mouse";

describe("isMouseReport", () => {
  it("passes wheel and clicks in every encoding", () => {
    expect(isMouseReport("\x1b[<64;10;5M")).toBe(true);
    expect(isMouseReport("\x1b[<65;10;5M\x1b[<65;10;5M")).toBe(true);
    expect(isMouseReport("\x1b[<0;3;4m")).toBe(true);
    expect(isMouseReport("\x1b[M`!!")).toBe(true);
    expect(isMouseReport("\x1b[96;10;5M")).toBe(true);
  });

  it("stops keys", () => {
    for (const data of ["a", "3", "\r", "\x1b", "\x1b[A", "\x03", "\x1b[200~hi\x1b[201~", "\x1b[<64;10;5Mx", ""]) {
      expect(isMouseReport(data)).toBe(false);
    }
  });
});

describe("isWheelReport", () => {
  const x10 = (button: number) => `\x1b[M${String.fromCharCode(32 + button)}!!`;

  it("passes wheel reports in every encoding, alone or combined", () => {
    for (const data of ["\x1b[<64;10;5M", "\x1b[<65;1;1M", "\x1b[<66;3;3M", "\x1b[<67;3;3M", "\x1b[96;10;5M", "\x1b[97;10;5M",
      x10(64), x10(65), "\x1b[<65;10;5M\x1b[<65;10;5M", `\x1b[<64;2;2M${x10(65)}\x1b[97;1;1M`]) {
      expect(isWheelReport(data)).toBe(true);
    }
  });

  it("stops clicks, drags and releases: tmux pastes on a middle click and offers Paste and Type on a right click", () => {
    for (const data of ["\x1b[<0;3;4M", "\x1b[<1;3;4M", "\x1b[<2;3;4M", "\x1b[<1;3;4m", "\x1b[<2;3;4m", "\x1b[<32;3;4M", "\x1b[<35;3;4M",
      "\x1b[33;10;5M", "\x1b[34;10;5M", x10(0), x10(1), x10(2), x10(3), x10(32),
      // Wheel with modifiers is bound to other things in some tmux setups.
      "\x1b[<68;1;1M", "\x1b[<80;1;1M"]) {
      expect(isWheelReport(data)).toBe(false);
    }
  });

  it("rejects a wheel report mixed with anything else, or cut short", () => {
    for (const data of ["", "a", "\x1b[<64;10;5Mx", "x\x1b[<64;10;5M", "\x1b[<64;10;5M\x1b[<1;3;4M", `\x1b[<64;1;1M${x10(1)}`,
      "\x1b[<64;10;5M\x1b[200~text\x1b[201~", "\x1b[<64;10;5", "\x1b[M`!", "\x1b[<64;10;5m", "\r"]) {
      expect(isWheelReport(data)).toBe(false);
    }
  });
});

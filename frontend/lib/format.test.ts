import { describe, expect, it } from "vitest";
import { ago, duration, lineRange, usd } from "./format";

const at = (s: number) => new Date(Date.UTC(2026, 0, 1) + s * 1000).toISOString();

describe("duration", () => {
  it.each([
    [1.24, "1.2 s"],
    [42.4, "42 s"],
    [119.7, "2 min 0 s"],
    [3725, "1 h 2 min"],
  ])("%s seconds", (seconds, text) => expect(duration(at(0), at(seconds))).toBe(text));
  it("shows a dash while unfinished", () => expect(duration(at(0), null)).toBe("–"));
});

describe("ago", () => {
  it.each([
    [10, "just now"],
    [50, "1 minute ago"],
    [600, "10 minutes ago"],
    [7200, "2 hours ago"],
    [86400, "yesterday"],
  ])("%s seconds", (seconds, text) => expect(ago(at(0), Date.parse(at(seconds)))).toBe(text));
});

it("does not round small costs to zero", () => {
  expect(usd(0.0042)).toBe("$0.0042");
  expect(usd(1.5)).toBe("$1.50");
  expect(usd(0)).toBe("$0.00");
});

it("formats line ranges", () => {
  expect(lineRange(4, 4)).toBe("4");
  expect(lineRange(4, 9)).toBe("4–9");
});

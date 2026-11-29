import { expect, it } from "vitest";
import { formatDuration, formatDurationSeconds } from "../src/formatDuration";

it("shows media time as mm:ss.mmm and carries into the next minute", () => {
  expect(formatDuration(0)).toBe("00:00.000");
  expect(formatDuration(3_150)).toBe("00:03.150");
  expect(formatDuration(999)).toBe("00:00.999");
  expect(formatDuration(1_000)).toBe("00:01.000");
  expect(formatDuration(59_999)).toBe("00:59.999");
  expect(formatDuration(60_000)).toBe("01:00.000");
  expect(formatDuration(322_235)).toBe("05:22.235");
  expect(formatDuration(6_000_000)).toBe("100:00.000");
});

it("preserves the sign of negative offsets", () => {
  expect(formatDuration(-150)).toBe("-00:00.150");
  expect(formatDuration(-60_250)).toBe("-01:00.250");
});

it("keeps non-media countdowns at their existing whole-second precision", () => {
  expect(formatDurationSeconds(0)).toBe("0分0秒");
  expect(formatDurationSeconds(3_150)).toBe("0分4秒");
});

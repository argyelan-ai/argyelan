import { expect, it } from "vitest";
import { testLimits } from "./vitest.limits";

const GB = 1e9;

it("a container's own limit counts, not the machine behind it", () => {
  const { workers, heapLimit } = testLimits(67 * GB, 4.3 * GB, 10);
  expect(workers).toBe(2);
  expect(workers * heapLimit * 1.3).toBeLessThan(4.3 * GB * 0.6); // room for the main process and the files
});

it.each([undefined, 0, 2 ** 64])("without a limit (%s) the machine counts, one worker per CPU as before", (none) => {
  expect(testLimits(16 * GB, none, 4)).toEqual({ workers: 4, heapLimit: 1.6 * GB });
});

it("there is always one worker", () => {
  expect(testLimits(67 * GB, 1 * GB, 10).workers).toBe(1);
});

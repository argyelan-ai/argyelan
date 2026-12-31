/** How many test workers fit, and how big one may grow before it is replaced.
 *
 *  In a container `os.totalmem()` is the machine behind it, not what the
 *  container may use: with 8 GB on a 64 GB server no worker was ever replaced,
 *  all of them ran into the end of their heap and the suite never finished. So
 *  the container's own limit counts (`process.constrainedMemory()`; 0 or a
 *  number above the machine's memory = there is none). With little memory
 *  fewer workers start, 1.5 GB each. */
export function testLimits(totalMemory: number, constrained: number | undefined, cpus: number) {
  const memory = Math.min(totalMemory, constrained || Infinity);
  const workers = Math.max(1, Math.min(cpus, Math.floor(memory / 1.5e9)));
  return { workers, heapLimit: Math.floor((memory * 0.4) / workers) };
}

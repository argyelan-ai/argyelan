"use client";

/** Which device is open, and which of its pages: in the address, so that a reload and the back button land there. */
import { usePathname, useRouter, useSearchParams } from "next/navigation";

export type DevicePage = "history" | "setup";
const PAGES: readonly string[] = ["history", "setup"];

export function useDeviceRoute() {
  const router = useRouter();
  const pathname = usePathname();
  const query = useSearchParams();
  const page = query.get("page");
  const go = (device: string | null, next: DevicePage | null = null, replace = false) => {
    const to = new URLSearchParams(query);
    to.delete("device");
    to.delete("page");
    if (device) to.set("device", device);
    if (next) to.set("page", next);
    router[replace ? "replace" : "push"](`${pathname}?${to}`, { scroll: false });
  };
  return { device: query.get("device"), page: page && PAGES.includes(page) ? (page as DevicePage) : null, go };
}

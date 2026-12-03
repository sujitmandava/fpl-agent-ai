"use client";

import Link from "next/link";
import { useAccount } from "./AccountProvider";

/** "Sign in" or "Your account", only when the planner has accounts switched on. */
export default function AccountLink({ className }: { className?: string }) {
  const { status } = useAccount();
  if (status !== "anon" && status !== "in") return null;
  return (
    <Link href="/account" className={className}>
      {status === "in" ? "Your account" : "Sign in"}
    </Link>
  );
}

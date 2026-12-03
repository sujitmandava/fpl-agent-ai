import type { Metadata } from "next";

export const metadata: Metadata = {
  title: "Your account · FPL Agent",
  robots: { index: false },
};

export default function AccountLayout({ children }: { children: React.ReactNode }) {
  return children;
}

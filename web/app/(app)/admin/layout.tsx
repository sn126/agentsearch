import type { Metadata } from "next";
import { PRODUCT } from "@/lib/brand";
import { AdminShell } from "@/components/admin/AdminShell";

export const metadata: Metadata = { title: { default: "Admin", template: `%s · Admin · ${PRODUCT}` } };

export default function Layout({ children }: { children: React.ReactNode }) {
  return <AdminShell>{children}</AdminShell>;
}

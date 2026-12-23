import type { Metadata } from "next";
import { AdminSectionGate } from "@/components/admin/AdminShell";
import { AuditScreen } from "@/components/admin/AuditScreen";

export const metadata: Metadata = { title: "Audit log" };

export default function Page() {
  return (
    <AdminSectionGate id="audit">
      <AuditScreen />
    </AdminSectionGate>
  );
}

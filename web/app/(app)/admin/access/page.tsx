import type { Metadata } from "next";
import { AdminSectionGate } from "@/components/admin/AdminShell";
import { AccessScreen } from "@/components/admin/AccessScreen";

export const metadata: Metadata = { title: "Access review" };

export default function Page() {
  return (
    <AdminSectionGate id="access">
      <AccessScreen />
    </AdminSectionGate>
  );
}

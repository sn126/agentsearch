import type { Metadata } from "next";
import { AdminSectionGate } from "@/components/admin/AdminShell";
import { PermissionsScreen } from "@/components/admin/PermissionsScreen";

export const metadata: Metadata = { title: "Connectors & permissions" };

export default function Page() {
  return (
    <AdminSectionGate id="permissions">
      <PermissionsScreen />
    </AdminSectionGate>
  );
}

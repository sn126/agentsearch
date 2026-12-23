import type { Metadata } from "next";
import { AdminSectionGate } from "@/components/admin/AdminShell";
import { SetupScreen } from "@/components/admin/SetupScreen";

export const metadata: Metadata = { title: "Setup" };

export default function Page() {
  return (
    <AdminSectionGate id="setup">
      <SetupScreen />
    </AdminSectionGate>
  );
}

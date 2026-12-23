import type { Metadata } from "next";
import { AdminSectionGate } from "@/components/admin/AdminShell";
import { OversharingScreen } from "@/components/admin/OversharingScreen";

export const metadata: Metadata = { title: "Oversharing" };

export default function Page() {
  return (
    <AdminSectionGate id="oversharing">
      <OversharingScreen />
    </AdminSectionGate>
  );
}

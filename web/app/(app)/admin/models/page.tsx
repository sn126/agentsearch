import type { Metadata } from "next";
import { AdminSectionGate } from "@/components/admin/AdminShell";
import { ModelsScreen } from "@/components/admin/ModelsScreen";

export const metadata: Metadata = { title: "Models" };

export default function Page() {
  return (
    <AdminSectionGate id="models">
      <ModelsScreen />
    </AdminSectionGate>
  );
}

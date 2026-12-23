import type { Metadata } from "next";
import { AdminSectionGate } from "@/components/admin/AdminShell";
import { CoverageScreen } from "@/components/admin/CoverageScreen";

export const metadata: Metadata = { title: "Coverage" };

export default function Page() {
  return (
    <AdminSectionGate id="coverage">
      <CoverageScreen />
    </AdminSectionGate>
  );
}

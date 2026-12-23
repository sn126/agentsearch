import type { Metadata } from "next";
import { AdminSectionGate } from "@/components/admin/AdminShell";
import { ErasureScreen } from "@/components/admin/ErasureScreen";

export const metadata: Metadata = { title: "Erasure & retention" };

export default function Page() {
  return (
    <AdminSectionGate id="erasure">
      <ErasureScreen />
    </AdminSectionGate>
  );
}

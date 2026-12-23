import type { Metadata } from "next";
import { AdminSectionGate } from "@/components/admin/AdminShell";
import { MembersScreen } from "@/components/admin/MembersScreen";

export const metadata: Metadata = { title: "Members & roles" };

export default function Page() {
  return (
    <AdminSectionGate id="members">
      <MembersScreen />
    </AdminSectionGate>
  );
}

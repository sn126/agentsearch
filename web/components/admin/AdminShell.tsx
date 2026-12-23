"use client";

import Link from "next/link";
import { usePathname, useRouter } from "next/navigation";
import { Suspense, useEffect, type ReactNode } from "react";
import { ServiceNotice, useMe } from "@/components/ScopeGate";
import { ErrorNote, RequireKey } from "@/components/ui";
import { canSee, deniedText, firstSection, ROLE_LABEL, roleOf, sectionForPath, sectionsFor, type AdminSection, type SectionId } from "@/lib/admin";
import { useSession } from "@/lib/auth";
import { isService } from "@/lib/scopes";
import type { Role } from "@/lib/types";
import { Loading } from "./bits";

/**
 * The admin console frame: left sub-navigation filtered by role, then the section. `children` is always rendered
 * (Next validates every segment for instant navigation); the sign-in and role gates live in AdminSectionGate.
 */
export function AdminShell({ children }: { children: ReactNode }) {
  const session = useSession();
  const me = useMe();
  const path = usePathname();
  const signedIn = session.status === "signed_in";
  const role = me.data && !isService(me.data) ? roleOf(me.data) : null;
  const sections = signedIn && role ? sectionsFor(role) : [];
  return (
    <div className={sections.length ? "grid gap-6 md:grid-cols-[13rem_minmax(0,1fr)] md:gap-8" : ""}>
      {sections.length > 0 && role && <AdminNav sections={sections} current={sectionForPath(path)?.id ?? null} role={role} />}
      <div className="min-w-0">{children}</div>
    </div>
  );
}

export function AdminNav({ sections, current, role }: { sections: AdminSection[]; current: SectionId | null; role: Role }) {
  return (
    <div className="md:sticky md:top-16 md:self-start">
      <p className="mb-2 hidden px-2.5 text-xs font-medium uppercase tracking-wide text-muted md:block">Admin console</p>
      <nav aria-label="Admin sections">
        <ul className="flex gap-1 overflow-x-auto pb-1 md:flex-col md:overflow-visible md:pb-0">
          {sections.map((s) => {
            const active = s.id === current;
            return (
              <li key={s.id} className="shrink-0">
                <Link
                  href={s.href}
                  aria-current={active ? "page" : undefined}
                  className={`block rounded-md px-2.5 py-1.5 text-sm ${active ? "bg-surface font-medium text-fg" : "text-muted hover:bg-surface hover:text-fg"}`}
                >
                  {s.label}
                </Link>
              </li>
            );
          })}
        </ul>
      </nav>
      <p className="mt-3 hidden px-2.5 text-xs text-muted md:block">
        Signed in as <span className="font-medium text-fg">{ROLE_LABEL[role]}</span>
      </p>
    </div>
  );
}

/**
 * Gate one section on the caller's role. A direct visit without the permission shows a notice instead of the page;
 * Setup (/admin) sends roles without it to their first allowed section.
 */
export function AdminSectionGate({ id, children }: { id: SectionId; children: ReactNode }) {
  return (
    <RequireKey>
      <Gate id={id}>{children}</Gate>
    </RequireKey>
  );
}

function Gate({ id, children }: { id: SectionId; children: ReactNode }) {
  const me = useMe();
  const router = useRouter();
  const role = me.data ? roleOf(me.data) : null;
  const allowed = role ? canSee(role, id) : false;
  const fallback = role && !allowed && id === "setup" ? firstSection(role) : null;
  useEffect(() => {
    if (fallback) router.replace(fallback.href);
  }, [fallback, router]);
  if (me.error) return <ErrorNote error={me.error} />;
  if (!me.data || !role) return <Loading />;
  if (isService(me.data)) return <ServiceNotice me={me.data} feature="settings" />;
  if (fallback) return <Loading what="Opening your first admin section…" />;
  if (!allowed) return <SectionDenied role={role} id={id} />;
  return <Suspense fallback={<Loading />}>{children}</Suspense>;
}

export function SectionDenied({ role, id }: { role: Role; id: SectionId }) {
  const first = firstSection(role);
  if (!first)
    return (
      <p role="note" data-testid="section-denied" className="card p-4 text-sm">
        The admin console is for admins, security admins and auditors. Your role ({ROLE_LABEL[role]}) has no admin sections. Ask a workspace
        admin if you need access.
      </p>
    );
  return (
    <div role="note" data-testid="section-denied" className="card space-y-2 p-4 text-sm">
      <p className="font-medium">{deniedText(role, id)}</p>
      {first && (
        <p className="text-muted">
          Go to{" "}
          <Link href={first.href} className="text-accent underline">
            {first.label}
          </Link>{" "}
          instead, or ask a workspace admin to change your role.
        </p>
      )}
    </div>
  );
}

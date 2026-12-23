import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";
import { AdminOnly, SecretOnce } from "@/components/SecretOnce";
import { ApiError } from "@/lib/api";
import { isAdmin, mapSignupError, parseGroups, secretDismiss, secretReveal, signupSchema } from "@/lib/signup";

const ok = { invite_code: "inv_demo", workspace: "acme-research", email: "A@Example.com" };

describe("signup form validation", () => {
  it("accepts a valid form", () => {
    expect(signupSchema.safeParse(ok).success).toBe(true);
  });
  it.each(["ab", "Acme", "-acme", "acme-", "has space", "under_score", "a".repeat(41)])("rejects workspace %j", (workspace) => {
    expect(signupSchema.safeParse({ ...ok, workspace }).success).toBe(false);
  });
  it.each(["abc", "a-b", "a".repeat(40), "a1-2b"])("accepts workspace %j", (workspace) => {
    expect(signupSchema.safeParse({ ...ok, workspace }).success).toBe(true);
  });
  it("requires an invite code and a valid email", () => {
    expect(signupSchema.safeParse({ ...ok, invite_code: "  " }).success).toBe(false);
    expect(signupSchema.safeParse({ ...ok, email: "nope" }).success).toBe(false);
  });
});

describe("signup error mapping", () => {
  const e = (status: number, code: string) => new ApiError(status, code, "server message");
  it("invalid_invite attaches to the invite field", () => {
    expect(mapSignupError(e(400, "invalid_invite")).field).toBe("invite_code");
  });
  it("workspace_taken attaches to the workspace field", () => {
    expect(mapSignupError(e(409, "workspace_taken")).field).toBe("workspace");
  });
  it("signup_closed is a form-level message", () => {
    const f = mapSignupError(e(403, "signup_closed"));
    expect(f.field).toBeUndefined();
    expect(f.message).toMatch(/closed/i);
  });
  it("falls back to the server message", () => {
    expect(mapSignupError(e(500, "boom")).message).toBe("server message");
    expect(mapSignupError(new Error("x")).message).toBe("x");
  });
});

describe("key shown once", () => {
  it("holds the secret until dismissed", () => {
    expect(secretReveal("ask_abc").secret).toBe("ask_abc");
    expect(secretDismiss().secret).toBeNull();
  });
  it("renders the key, a Copy button and the won't-be-shown-again line", () => {
    const html = renderToStaticMarkup(createElement(SecretOnce, { title: "Your API key", secret: "ask_SECRET123", onDone: () => {} }));
    expect(html).toContain("ask_SECRET123");
    expect(html).toContain(">Copy<");
    expect(html).toContain("will not be shown again");
    expect(html).toContain("I have saved it");
  });
});

describe("admin section gating", () => {
  const child = createElement("div", null, "MEMBERS-SECTION");
  it("hides for members, a missing role and while loading", () => {
    for (const role of ["member", undefined, ""])
      expect(renderToStaticMarkup(createElement(AdminOnly, { role }, child))).toBe("");
  });
  it("shows for admins", () => {
    expect(renderToStaticMarkup(createElement(AdminOnly, { role: "admin" }, child))).toContain("MEMBERS-SECTION");
  });
  it("isAdmin treats a missing role as member", () => {
    expect(isAdmin({ role: "admin" })).toBe(true);
    expect(isAdmin({})).toBe(false);
    expect(isAdmin(undefined)).toBe(false);
  });
});

describe("parseGroups", () => {
  it("trims, drops empties and dedupes", () => {
    expect(parseGroups(" eng, ,finance,eng ")).toEqual(["eng", "finance"]);
  });
});

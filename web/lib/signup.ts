import { z } from "zod";
import { ApiError } from "./api";
import type { Me } from "./types";

// Mirrors the API: workspace 3-40 chars, ^[a-z0-9][a-z0-9-]*[a-z0-9]$.
export const signupSchema = z.object({
  invite_code: z.string().trim().min(1, "Enter your invite code"),
  workspace: z
    .string()
    .trim()
    .min(3, "At least 3 characters")
    .max(40, "At most 40 characters")
    .regex(/^[a-z0-9][a-z0-9-]*[a-z0-9]$/, "Lower-case letters, digits and hyphens; start and end with a letter or digit"),
  email: z.string().trim().email("Enter a valid email address"),
});
export type SignupForm = z.infer<typeof signupSchema>;

export interface SignupFailure {
  /** Form field to attach the message to; undefined = show as a form-level alert. */
  field?: keyof SignupForm;
  message: string;
}

/** Map the API's error codes to what the person should see. */
export function mapSignupError(e: unknown): SignupFailure {
  if (e instanceof ApiError) {
    switch (e.code) {
      case "invalid_invite":
        return { field: "invite_code", message: "This invite code is not valid: it may be wrong, used up, expired or revoked." };
      case "workspace_taken":
        return { field: "workspace", message: "That workspace name is already taken. Try another." };
      case "signup_closed":
        return { message: "Sign-up is closed on this deployment. Ask the operator for access." };
      case "validation_error":
        return { message: e.message };
    }
    return { message: e.message };
  }
  return { message: (e as Error)?.message ?? "Sign-up failed" };
}

export const isAdmin = (me: Pick<Me, "role"> | null | undefined): boolean => me?.role === "admin";

/** "a, b ,,c" -> ["a","b","c"] (deduplicated). */
export const parseGroups = (s: string): string[] => [
  ...new Set(
    s
      .split(",")
      .map((g) => g.trim())
      .filter(Boolean),
  ),
];

/** A secret (API key, invite code) that is held only until the person confirms they saved it. */
export interface SecretOnce {
  secret: string | null;
}
export const secretReveal = (secret: string): SecretOnce => ({ secret });
export const secretDismiss = (): SecretOnce => ({ secret: null });

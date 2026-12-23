import { isRedacted } from "./redaction";
import type { Basis, FieldBasis } from "./types";

export interface FieldRow {
  path: string; // dotted; list elements are `key.0`
  value: unknown;
  redacted: boolean;
}

/** Flatten a typed output into leaf rows. A redacted subtree becomes one redacted row. */
export function flattenOutput(output: Record<string, unknown>): FieldRow[] {
  const rows: FieldRow[] = [];
  const walk = (v: unknown, path: string) => {
    if (isRedacted(v)) rows.push({ path, value: null, redacted: true });
    else if (Array.isArray(v) && v.length) v.forEach((x, i) => walk(x, `${path}.${i}`));
    else if (v && typeof v === "object" && !Array.isArray(v) && Object.keys(v).length)
      for (const [k, x] of Object.entries(v)) walk(x, path ? `${path}.${k}` : k);
    else rows.push({ path, value: v, redacted: false });
  };
  if (isRedacted(output)) return [{ path: "(output)", value: null, redacted: true }];
  walk(output, "");
  return rows;
}

/** The basis for a path, falling back to the nearest ancestor (e.g. `risks` for `risks.0`). */
export function basisFor(basis: Basis | null | undefined, path: string): FieldBasis | undefined {
  if (!basis) return undefined;
  for (let p = path; p; p = p.includes(".") ? p.slice(0, p.lastIndexOf(".")) : "") if (basis[p]) return basis[p];
  return undefined;
}

// ---------- research templates: fill the output schema for people who do not write JSON Schema ----------

type Props = Record<string, { type: string; description?: string; items?: unknown }>;
const str = (description: string) => ({ type: "string", description });
const obj = (properties: Props) => ({ type: "object", additionalProperties: false, required: Object.keys(properties), properties });
const list = (description: string, item: Props) => ({ type: "array", description, items: obj(item) });

export interface ResearchTemplate {
  id: "compare" | "contracts" | "timeline" | "custom";
  label: string;
  /** One line under the picker: what the result will contain. */
  blurb: string;
  /** Example task text put in the Task box when the template is picked. */
  example: string;
  schema: Record<string, unknown>;
}

export const RESEARCH_TEMPLATES: ResearchTemplate[] = [
  {
    id: "compare",
    label: "Compare companies or vendors",
    blurb: "One row per company: what they provide, pricing or terms, strengths, weaknesses; plus a recommendation.",
    example: "Compare the vendors we have evaluated or signed with: what each provides, pricing and terms, strengths and weaknesses.",
    schema: obj({
      companies: list("Each company or vendor found in the sources", {
        name: str("Company or vendor name"),
        what_they_provide: str("Product or service they provide to us"),
        pricing_or_terms: str("Pricing, fees or commercial terms, if stated"),
        strengths: str("Strengths named in the sources"),
        weaknesses: str("Weaknesses or risks named in the sources"),
      }),
      recommendation: str("Which option the sources favour and why, or that they do not say"),
    }),
  },
  {
    id: "contracts",
    label: "Extract key terms from contracts",
    blurb: "One row per contract: counterparty, type, dates, value, renewal and termination, notable obligations.",
    example: "Extract the key terms from our contracts and agreements.",
    schema: obj({
      contracts: list("Each contract or agreement found in the sources", {
        counterparty: str("The other party to the contract"),
        contract_type: str("Kind of contract, e.g. NDA, MSA, order form, pilot agreement"),
        effective_date: str("Effective or signature date"),
        term_or_expiry: str("Term length or expiry date"),
        value_or_fees: str("Contract value, fees or payment terms"),
        renewal_and_termination: str("Renewal and termination terms"),
        notable_obligations: str("Notable obligations, limits or unusual clauses"),
      }),
    }),
  },
  {
    id: "timeline",
    label: "Timeline of events",
    blurb: "Dated events in order, with who was involved, plus a short summary.",
    example: "Build a timeline of the main events, decisions and milestones for the project.",
    schema: obj({
      events: list("Events in chronological order", {
        date: str("Date of the event (as precise as the sources allow)"),
        event: str("What happened"),
        people_or_parties: str("People, teams or companies involved"),
      }),
      summary: str("Two-sentence summary of the timeline"),
    }),
  },
  {
    id: "custom",
    label: "Custom (JSON Schema)",
    blurb: "Write your own JSON Schema for the result.",
    example: "Summarise our Q3 financial performance and the main risks.",
    schema: {
      type: "object",
      additionalProperties: false,
      required: ["summary", "q3_revenue", "qoq_growth_pct", "key_risks"],
      properties: {
        summary: { type: "string", description: "Two-sentence summary of the quarter" },
        q3_revenue: { type: "string", description: "Q3 revenue with currency" },
        qoq_growth_pct: { type: "number", description: "Quarter-over-quarter growth in percent" },
        key_risks: { type: "array", items: { type: "string" }, description: "Top risks named in the sources" },
      },
    },
  },
];

export const templateSchemaText = (t: ResearchTemplate) => JSON.stringify(t.schema, null, 2);

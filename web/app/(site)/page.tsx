import type { Metadata } from "next";
import Link from "next/link";
import { SignedInSwap } from "@/components/site/SignedInSwap";
import { withBase } from "@/lib/basePath";
import { GITHUB_URL, PRODUCT } from "@/lib/brand";

/**
 * Public project site. Open source + Cloud: one codebase, two ways to run it, both calls to action above the fold.
 * Static server component: no API calls, no sign-in. The only client island (SignedInSwap) swaps the
 * sign-in / start calls to action for "Open app" when this browser already has a session.
 */

const CLOUD_SIGNUP = "/signup";
const CLOUD_SIGNIN = "/signin";
const APP_HOME = "/chat";

export const metadata: Metadata = {
  title: { absolute: `${PRODUCT}: open-source AI answers your team can cite` },
};

export default function SitePage() {
  return (
    <div className="site flex min-h-full flex-1 flex-col">
      <a href="#top" className="sr-only focus:not-sr-only focus:absolute focus:left-2 focus:top-2 s-btn">
        Skip to content
      </a>
      <SiteNav />
      <main id="top" className="flex-1">
        <Hero />
        <TwoWays />
        <Features />
        <HowItWorks />
        <Evals />
        <Faq />
        <FinalCta />
      </main>
      <SiteFooter />
    </div>
  );
}

function Logo({ className = "" }: { className?: string }) {
  return (
    <span className={`inline-flex items-baseline gap-0.5 font-serif text-[19px] font-semibold tracking-tight ${className}`}>
      {PRODUCT}
      <span aria-hidden className="fn !text-[10px]">1</span>
    </span>
  );
}

function GitHubIcon() {
  return (
    <svg aria-hidden viewBox="0 0 16 16" className="h-4 w-4 fill-current">
      <path d="M8 0C3.58 0 0 3.58 0 8a8 8 0 0 0 5.47 7.59c.4.07.55-.17.55-.38v-1.33c-2.23.48-2.7-1.07-2.7-1.07-.36-.92-.89-1.17-.89-1.17-.73-.5.06-.49.06-.49.8.06 1.23.83 1.23.83.72 1.22 1.87.87 2.33.66.07-.52.28-.87.5-1.07-1.78-.2-3.64-.89-3.64-3.95 0-.87.31-1.59.82-2.15-.08-.2-.36-1.02.08-2.12 0 0 .67-.22 2.2.82a7.6 7.6 0 0 1 4 0c1.53-1.04 2.2-.82 2.2-.82.44 1.1.16 1.92.08 2.12.51.56.82 1.27.82 2.15 0 3.07-1.87 3.75-3.65 3.95.29.25.54.73.54 1.48v2.2c0 .21.15.46.55.38A8 8 0 0 0 16 8c0-4.42-3.58-8-8-8Z" />
    </svg>
  );
}

function SiteNav() {
  return (
    <header className="sticky top-0 z-20 border-b border-rule bg-paper/90 backdrop-blur">
      <div className="mx-auto flex h-14 max-w-6xl items-center gap-6 px-5">
        <Link href="/" aria-label={`${PRODUCT} home`}>
          <Logo />
        </Link>
        <nav aria-label="Site" className="hidden items-center gap-5 text-[14px] text-ink-2 md:flex">
          <a href="#features" className="hover:text-ink">Features</a>
          <a href="#self-host" className="hover:text-ink">Self-host</a>
          <a href="#cloud" className="hover:text-ink">Cloud</a>
          <a href="#evals" className="hover:text-ink">Evals</a>
          <a href={withBase("/docs")} className="hover:text-ink">API docs</a>
        </nav>
        <div className="ml-auto flex items-center gap-2">
          <a href={GITHUB_URL} className="s-btn !px-3 !py-1.5 text-[14px]" rel="noopener">
            <GitHubIcon />
            <span className="hidden sm:inline">GitHub</span>
          </a>
          <SignedInSwap
            signedIn={
              <Link href={APP_HOME} className="s-btn s-btn-primary !px-3 !py-1.5 text-[14px]">
                Open app
              </Link>
            }
          >
            <Link href={CLOUD_SIGNIN} className="hidden px-2 text-[14px] text-ink-2 hover:text-ink sm:inline">
              Sign in
            </Link>
            <Link href={CLOUD_SIGNUP} className="s-btn s-btn-primary !px-3 !py-1.5 text-[14px]">
              Start on Cloud
            </Link>
          </SignedInSwap>
        </div>
      </div>
    </header>
  );
}

function Hero() {
  return (
    <section className="border-b border-rule">
      <div className="mx-auto grid max-w-6xl gap-12 px-5 pb-20 pt-16 lg:grid-cols-[1.05fr_1fr] lg:items-center lg:pt-24">
        <div>
          <p className="mb-5 inline-flex items-center gap-2 rounded-full border border-rule bg-paper-2 px-3 py-1 text-[13px] text-ink-2">
            <span className="h-1.5 w-1.5 rounded-full bg-mark" aria-hidden />
            Open source · self-host free, or use our Cloud
          </p>
          <h1 className="font-serif text-[44px] leading-[1.05] font-semibold tracking-tight text-balance sm:text-[56px]">
            Answers your team can <span className="italic">cite</span>.
          </h1>
          <p className="mt-6 max-w-xl text-[18px] text-ink-2 text-pretty">
            {PRODUCT} is an open-source AI search and research engine for your company&apos;s knowledge. It only
            reads what each person is allowed to open, and every claim comes with a footnote you can check.
          </p>
          <div className="mt-8 flex flex-wrap gap-3">
            <SignedInSwap
              signedIn={
                <Link href={APP_HOME} className="s-btn s-btn-primary">
                  Open app
                </Link>
              }
            >
              <Link href={CLOUD_SIGNUP} className="s-btn s-btn-primary">
                Start on {PRODUCT} Cloud
              </Link>
            </SignedInSwap>
            <a href={GITHUB_URL} className="s-btn" rel="noopener">
              <GitHubIcon />
              Self-host from GitHub
            </a>
          </div>
          <SignedInSwap signedIn={null}>
            <p className="mt-4 text-[13px] text-ink-2">
              Cloud is in invite-only beta.{" "}
              <Link href={CLOUD_SIGNIN} className="underline decoration-rule underline-offset-4 hover:decoration-mark">
                Already have a workspace? Sign in
              </Link>
            </p>
          </SignedInSwap>
        </div>
        <AnswerCard />
      </div>
    </section>
  );
}

/** The product's promise shown as a product shot: an answer with numbered footnotes and their sources. */
function AnswerCard() {
  return (
    <figure
      aria-label="Example answer with footnotes"
      className="relative rounded-xl border border-rule bg-paper p-6 shadow-[0_1px_0_var(--rule),0_24px_48px_-24px_rgba(27,26,23,0.25)]"
    >
      <div className="mb-4 flex items-center justify-between gap-3 text-[12px] text-ink-2">
        <span className="font-mono whitespace-nowrap">Ask · acme</span>
        <span className="whitespace-nowrap rounded border border-rule px-1.5 py-px font-mono">only sources Priya can open</span>
      </div>
      <p className="rounded-lg bg-paper-2 px-4 py-3 text-[15px]">Do contractors get paid parental leave?</p>
      <div className="mt-4 space-y-3 font-serif text-[17px] leading-relaxed">
        <p>
          Not under the standard policy. Paid parental leave covers full-time employees after 90 days of service
          <span className="fn">1</span>, and the contractor agreement excludes company benefit plans
          <span className="fn">2</span>.
        </p>
        <p>
          The Netherlands team is the exception: contractors there on contracts longer than 12 months get 10 paid days
          <span className="fn">3</span>.
        </p>
      </div>
      <figcaption className="mt-5 border-t border-rule pt-4">
        <ol className="space-y-2 text-[13px]">
          {[
            ["People handbook 2026", "Google Drive", "§ 4.2 Parental leave"],
            ["Contractor agreement template", "Google Drive", "clause 9"],
            ["NL addendum, signed", "Files · /legal/nl", "p. 3"],
          ].map(([title, where, loc], i) => (
            <li key={title} className="flex items-baseline gap-2.5">
              <span className="fn !translate-y-0 !text-[10px]">{i + 1}</span>
              <span>
                <span className="font-medium text-ink">{title}</span>
                <span className="text-ink-2"> · {where} · {loc}</span>
              </span>
            </li>
          ))}
        </ol>
      </figcaption>
    </figure>
  );
}

function TwoWays() {
  const selfHost = [
    "Free and open source, forever",
    "Runs on one machine with Docker Compose",
    "Your documents and index never leave your network",
    "Bring one Anthropic API key for the whole deployment",
    "Community support on GitHub",
  ];
  const cloud = [
    "Hosted and upgraded for you",
    "Single sign-on with Google Workspace or any OIDC provider",
    "Nightly backups, alerts and a 365-day access log",
    "Monthly spend cap per workspace, visible to admins",
    "Invite-only beta today",
  ];
  return (
    <section className="border-b border-rule bg-paper-2/60">
      <div className="mx-auto max-w-6xl px-5 py-20">
        <SectionHead kicker="One codebase, two ways to run it" title="Self-host it, or let us run it." />
        <div className="mt-10 grid gap-5 md:grid-cols-2">
          <PlanCard
            id="self-host"
            name="Self-hosted"
            price="Free"
            blurb="The open-source core under Apache-2.0, the same code that runs our Cloud."
            items={selfHost}
            cta={
              <a href={GITHUB_URL} className="s-btn" rel="noopener">
                <GitHubIcon />
                Get the code
              </a>
            }
          />
          <PlanCard
            id="cloud"
            name={`${PRODUCT} Cloud`}
            price="Beta"
            blurb="The fastest way to try it with your team. Create a workspace with an invite code."
            items={cloud}
            highlight
            cta={
              <div className="flex flex-wrap items-center gap-3">
                <Link href={CLOUD_SIGNUP} className="s-btn s-btn-primary">
                  Create a workspace
                </Link>
                <Link href={CLOUD_SIGNIN} className="text-[14px] text-ink-2 underline decoration-rule underline-offset-4 hover:text-ink">
                  Sign in
                </Link>
              </div>
            }
          />
        </div>
      </div>
    </section>
  );
}

function PlanCard(props: {
  id: string;
  name: string;
  price: string;
  blurb: string;
  items: string[];
  cta: React.ReactNode;
  highlight?: boolean;
}) {
  return (
    <div
      id={props.id}
      className={`scroll-mt-20 flex flex-col rounded-xl border bg-paper p-7 ${props.highlight ? "border-ink" : "border-rule"}`}
    >
      <div className="flex items-baseline justify-between gap-4">
        <h3 className="font-serif text-[24px] font-semibold">{props.name}</h3>
        <span className="font-mono text-[13px] text-ink-2">{props.price}</span>
      </div>
      <p className="mt-2 text-ink-2">{props.blurb}</p>
      <ul className="mt-6 flex-1 space-y-2.5 text-[15px]">
        {props.items.map((it) => (
          <li key={it} className="flex gap-3">
            <span aria-hidden className="mt-[0.6em] h-1 w-3 shrink-0 bg-mark" />
            {it}
          </li>
        ))}
      </ul>
      <div className="mt-8">{props.cta}</div>
    </div>
  );
}

function SectionHead({ kicker, title, children }: { kicker: React.ReactNode; title: string; children?: React.ReactNode }) {
  return (
    <div className="max-w-2xl">
      <p className="font-mono text-[12px] uppercase tracking-[0.14em] text-mark">{kicker}</p>
      <h2 className="mt-3 font-serif text-[34px] leading-tight font-semibold tracking-tight text-balance sm:text-[40px]">{title}</h2>
      {children && <p className="mt-4 text-[17px] text-ink-2 text-pretty">{children}</p>}
    </div>
  );
}

function Features() {
  const features: [string, string][] = [
    [
      "Permission-aware by construction",
      "Access lists are copied from each source and enforced inside the search index, so an answer can only be built from documents the asker can open.",
    ],
    [
      "Every claim has a footnote",
      "Answers cite the exact passage they rely on. Click a footnote to open the document with the passage highlighted.",
    ],
    [
      "Deep research, streamed",
      "Multi-step research runs plan, search, read and write in the open. Watch each step, stop it, or reconnect without losing progress.",
    ],
    [
      "Hybrid search that holds up",
      "Keyword and semantic search are fused and re-ranked, so exact names, codes and paraphrases are all found.",
    ],
    [
      "Monitors",
      "Save a question once and see new matching documents as they arrive, instead of asking again every week.",
    ],
    [
      "Built for admins and machines",
      "Budgets, audit log, scoped service-account keys, a REST API with OpenAPI, and an llms.txt for AI agents.",
    ],
  ];
  return (
    <section id="features" className="scroll-mt-14 border-b border-rule">
      <div className="mx-auto max-w-6xl px-5 py-20">
        <SectionHead kicker={<>Why <span className="normal-case">{PRODUCT}</span></>} title="Search that shows its work.">
          Your team gets fast answers, and can always see where they came from.
        </SectionHead>
        <div className="mt-12 grid gap-px overflow-hidden rounded-xl border border-rule bg-rule sm:grid-cols-2 lg:grid-cols-3">
          {features.map(([title, body], i) => (
            <div key={title} className="bg-paper p-7">
              <p className="font-mono text-[12px] text-mark">{String(i + 1).padStart(2, "0")}</p>
              <h3 className="mt-2 font-serif text-[20px] font-semibold">{title}</h3>
              <p className="mt-2 text-[15px] text-ink-2">{body}</p>
            </div>
          ))}
        </div>
      </div>
    </section>
  );
}

function HowItWorks() {
  const steps: [string, string][] = [
    ["Connect your sources", "Google Drive and file folders, with more connectors on the way. Permissions come along with the documents."],
    ["Ask in plain language", "Chat, search, or start a research run, from the web app or the API."],
    ["Check the footnotes", "Every answer links back to the passages it used, so you can trust it or dig deeper."],
  ];
  return (
    <section className="border-b border-rule bg-paper-2/60">
      <div className="mx-auto grid max-w-6xl gap-12 px-5 py-20 lg:grid-cols-2">
        <div>
          <SectionHead kicker="How it works" title="From your documents to a cited answer." />
          <ol className="mt-10 space-y-7">
            {steps.map(([t, b], i) => (
              <li key={t} className="flex gap-4">
                <span className="fn !h-7 !min-w-7 !translate-y-0 !text-[13px]">{i + 1}</span>
                <div>
                  <h3 className="font-serif text-[20px] font-semibold">{t}</h3>
                  <p className="mt-1 text-[15px] text-ink-2">{b}</p>
                </div>
              </li>
            ))}
          </ol>
        </div>
        <div className="space-y-5 self-center">
          <CodeBlock
            title="Run it from source"
            code={`git clone ${GITHUB_URL}
cd ${GITHUB_URL.split("/").pop()} && cp .env.example .env   # add ANTHROPIC_API_KEY
make infra-up migrate dev   # then see the README`}
          />
          <CodeBlock
            title="Or ask from code"
            code={`curl -s $AGENTSEARCH_URL/v1/search \\
  -H "Authorization: Bearer $AGENTSEARCH_KEY" \\
  -H "Content-Type: application/json" \\
  -d '{"objective": "contractor parental leave"}'`}
          />
        </div>
      </div>
    </section>
  );
}

function CodeBlock({ title, code }: { title: string; code: string }) {
  return (
    <figure className="overflow-hidden rounded-xl border border-rule bg-code-bg text-code-fg">
      <figcaption className="border-b border-white/10 px-4 py-2 font-mono text-[12px] opacity-70">{title}</figcaption>
      <pre className="overflow-x-auto px-4 py-4 font-mono text-[13px] leading-relaxed">
        <code>{code}</code>
      </pre>
    </figure>
  );
}

function Evals() {
  const rows: [string, string, string, string][] = [
    ["Lite tier", "98%", "94%", "$0.035"],
    ["Base tier", "100%", "96%", "$0.044"],
  ];
  return (
    <section id="evals" className="scroll-mt-14 border-b border-rule">
      <div className="mx-auto grid max-w-6xl gap-12 px-5 py-20 lg:grid-cols-[1fr_1.1fr] lg:items-center">
        <SectionHead kicker="Measured, not promised" title="We publish our evals.">
          Every release runs the same open evaluation set against the real model, and a release that gets worse does
          not ship. Run it yourself on your own deployment.
        </SectionHead>
        <div className="overflow-hidden rounded-xl border border-rule">
          <table className="w-full text-left text-[15px]">
            <caption className="sr-only">Evaluation results by tier</caption>
            <thead className="bg-paper-2 text-[12px] uppercase tracking-wider text-ink-2">
              <tr>
                <th scope="col" className="px-5 py-3 font-medium">Tier</th>
                <th scope="col" className="px-5 py-3 text-right font-medium">Answer accuracy</th>
                <th scope="col" className="px-5 py-3 text-right font-medium">Citation precision</th>
                <th scope="col" className="px-5 py-3 text-right font-medium">Cost per answer</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-rule">
              {rows.map(([tier, acc, cite, cost]) => (
                <tr key={tier}>
                  <th scope="row" className="whitespace-nowrap px-5 py-4 font-medium">{tier}</th>
                  <td className="px-5 py-4 text-right font-mono tabular-nums">{acc}</td>
                  <td className="px-5 py-4 text-right font-mono tabular-nums">{cite}</td>
                  <td className="px-5 py-4 text-right font-mono tabular-nums">{cost}</td>
                </tr>
              ))}
            </tbody>
          </table>
          <p className="border-t border-rule bg-paper-2/60 px-5 py-3 text-[13px] text-ink-2">
            Our current eval set, with Claude as the model. The set is small; we will publish it with the code and grow it.
          </p>
        </div>
      </div>
    </section>
  );
}

function Faq() {
  const qa: [string, React.ReactNode][] = [
    [
      "Is it really open source?",
      "Yes. Cloud runs the same Apache-2.0 core you can download. A small enterprise pack (the ee folder) is licensed commercially by sn126, Inc.",
    ],
    [
      "Where does my data go?",
      "Self-hosted, your documents and search index stay on your servers; only the passages needed for an answer are sent to the model provider. On Cloud, they live on our servers and are kept separate per workspace.",
    ],
    [
      "Which AI model does it use?",
      "Claude, through the Anthropic API. A self-hosted deployment uses one API key that you provide; workspaces never need their own.",
    ],
    [
      "Can people see answers built from documents they cannot open?",
      "No. Permissions are checked inside the search index before anything reaches the model, and every document read is recorded in the access log.",
    ],
    [
      "How do I get a Cloud invite?",
      <>
        Cloud is invite-only while in beta. If you have a code,{" "}
        <Link href={CLOUD_SIGNUP} className="underline decoration-rule underline-offset-4 hover:decoration-mark">
          create your workspace
        </Link>
        ; otherwise self-hosting is open to everyone today.
      </>,
    ],
  ];
  return (
    <section className="border-b border-rule bg-paper-2/60">
      <div className="mx-auto max-w-3xl px-5 py-20">
        <SectionHead kicker="Questions" title="Frequently asked." />
        <div className="mt-10 divide-y divide-rule border-y border-rule">
          {qa.map(([q, a]) => (
            <details key={q} className="group py-5">
              <summary className="flex cursor-pointer list-none items-center justify-between gap-6 font-serif text-[19px] font-semibold">
                {q}
                <span aria-hidden className="font-mono text-[18px] text-mark transition-transform group-open:rotate-45">+</span>
              </summary>
              <p className="mt-3 text-[15px] text-ink-2">{a}</p>
            </details>
          ))}
        </div>
      </div>
    </section>
  );
}

function FinalCta() {
  return (
    <section>
      <div className="mx-auto max-w-6xl px-5 py-20 text-center">
        <h2 className="mx-auto max-w-2xl font-serif text-[36px] leading-tight font-semibold tracking-tight text-balance sm:text-[44px]">
          Give your team answers with receipts.
        </h2>
        <div className="mt-8 flex flex-wrap justify-center gap-3">
          <Link href={CLOUD_SIGNUP} className="s-btn s-btn-primary">
            Start on {PRODUCT} Cloud
          </Link>
          <a href={GITHUB_URL} className="s-btn" rel="noopener">
            <GitHubIcon />
            Star on GitHub
          </a>
        </div>
      </div>
    </section>
  );
}

function SiteFooter() {
  const cols: [string, [string, string][]][] = [
    ["Product", [["Features", "#features"], ["Evals", "#evals"], ["Cloud sign-in", CLOUD_SIGNIN]]],
    ["Open source", [["GitHub", GITHUB_URL], ["Self-host", "#self-host"]]],
    ["Developers", [["API docs", "/docs"], ["OpenAPI", "/openapi.json"], ["llms.txt", "/llms.txt"], ["Status", "/healthz"]]],
  ];
  return (
    <footer className="border-t border-rule bg-paper-2/60">
      <div className="mx-auto grid max-w-6xl gap-10 px-5 py-12 sm:grid-cols-[1.4fr_repeat(3,1fr)]">
        <div>
          <Logo />
          <p className="mt-3 max-w-xs text-[14px] text-ink-2">Open-source AI search and research, with a footnote for every claim.</p>
        </div>
        {cols.map(([head, links]) => (
          <div key={head}>
            <p className="text-[13px] font-semibold">{head}</p>
            <ul className="mt-3 space-y-2 text-[14px] text-ink-2">
              {links.map(([label, href]) => (
                <li key={label}>
                  <a href={withBase(href)} className="hover:text-ink">{label}</a>
                </li>
              ))}
            </ul>
          </div>
        ))}
      </div>
    </footer>
  );
}

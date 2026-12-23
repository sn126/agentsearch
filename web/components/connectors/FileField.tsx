"use client";

import { useId, useRef, useState } from "react";
import { parseFieldText } from "@/lib/connect";
import type { ManifestField } from "@/lib/types";

export interface FileFieldState {
  /** Parsed value (JSON object for `parse: "json"`), set only when it passed `expect`. */
  value?: unknown;
  fileName?: string;
  summary?: string | null;
  error?: string;
}

/**
 * A `file` (or `secret`) field: a drop zone with Choose file, or "paste instead". The content is parsed and
 * checked in the browser; only the parsed value leaves this component, never echoed back to the screen.
 */
export function FileField({
  field,
  state,
  onChange,
  keepNote,
}: {
  field: ManifestField;
  state: FileFieldState;
  onChange: (s: FileFieldState) => void;
  /** Editing: a value is already saved and is kept when nothing new is chosen. */
  keepNote?: string;
}) {
  const id = useId();
  const input = useRef<HTMLInputElement>(null);
  const [over, setOver] = useState(false);
  const [pasting, setPasting] = useState(field.type === "secret");
  const [pasted, setPasted] = useState("");

  const take = (text: string, fileName?: string, fromPaste = false) => {
    const r = parseFieldText(text, field);
    onChange(r.ok ? { value: r.value, fileName, summary: r.summary } : { fileName, error: r.error });
    // An accepted pasted key leaves the screen: the drop zone shows only its summary.
    if (r.ok && fromPaste && field.type === "file") {
      setPasted("");
      setPasting(false);
    }
  };
  const readFile = async (f: File | undefined) => {
    if (!f) return;
    if (f.size > 64 * 1024) return onChange({ fileName: f.name, error: "This file is too large to be a key file. Choose the .json key Google downloaded." });
    take(await f.text(), f.name);
  };
  const errId = `${id}-err`;
  const helpId = `${id}-help`;
  const ok = state.value !== undefined && !state.error;

  return (
    <div>
      <p className="label" id={`${id}-label`}>
        {field.label}
        {!field.required && " (optional)"}
      </p>
      {field.type === "file" && !pasting && (
        <div
          onDragOver={(e) => {
            e.preventDefault();
            setOver(true);
          }}
          onDragLeave={() => setOver(false)}
          onDrop={(e) => {
            e.preventDefault();
            setOver(false);
            void readFile(e.dataTransfer.files?.[0]);
          }}
          className={`flex flex-wrap items-center gap-3 rounded-md border-2 border-dashed px-4 py-4 text-sm transition-colors ${
            over ? "border-accent bg-accent/5" : ok ? "border-ok/50 bg-ok/5" : state.error ? "border-bad/50 bg-bad/5" : "border-border bg-surface/60"
          }`}
        >
          <input
            ref={input}
            id={id}
            type="file"
            className="sr-only"
            accept={field.accept}
            aria-labelledby={`${id}-label`}
            aria-describedby={`${state.error ? errId : ""} ${helpId}`.trim()}
            aria-invalid={!!state.error}
            onChange={(e) => {
              void readFile(e.target.files?.[0]);
              e.target.value = "";
            }}
          />
          <button type="button" className="btn" onClick={() => input.current?.click()}>
            {ok ? "Choose a different file" : "Choose file"}
          </button>
          <span className="min-w-0 flex-1 text-muted">
            {ok ? (
              <span className="text-fg">
                <span className="font-medium">{state.fileName ?? "Pasted key"}</span>
                {state.summary && <span className="block text-xs text-muted">{state.summary}</span>}
              </span>
            ) : (
              <>or drop the {(field.accept ?? "").includes("json") ? ".json " : ""}file here</>
            )}
          </span>
          <button type="button" className="text-xs text-accent underline underline-offset-2" onClick={() => setPasting(true)}>
            Paste instead
          </button>
        </div>
      )}
      {pasting && (
        <div className="space-y-2">
          <textarea
            id={id}
            rows={5}
            spellCheck={false}
            autoComplete="off"
            className="input font-mono text-xs"
            placeholder={field.parse === "json" ? '{"type": "service_account", ...}' : field.placeholder}
            aria-labelledby={`${id}-label`}
            aria-describedby={`${state.error ? errId : ""} ${helpId}`.trim()}
            aria-invalid={!!state.error}
            value={pasted}
            onChange={(e) => setPasted(e.target.value)}
            onBlur={() => pasted.trim() && take(pasted, undefined, true)}
          />
          <div className="flex flex-wrap items-center gap-2">
            <button type="button" className="btn" onClick={() => take(pasted, undefined, true)} disabled={!pasted.trim()}>
              Use this
            </button>
            {field.type === "file" && (
              <button
                type="button"
                className="text-xs text-accent underline underline-offset-2"
                onClick={() => {
                  setPasting(false);
                  setPasted("");
                }}
              >
                Choose a file instead
              </button>
            )}
            {ok && (
              <span className="text-xs text-ok">
                Key accepted{state.summary ? `: ${state.summary}` : ""}
              </span>
            )}
          </div>
        </div>
      )}
      {state.error && (
        <p id={errId} role="alert" className="mt-1.5 text-xs text-bad">
          {state.fileName && <span className="font-medium">{state.fileName}: </span>}
          {state.error}
        </p>
      )}
      <p id={helpId} className="mt-1 text-xs text-muted">
        {keepNote && !ok ? keepNote : field.help ?? (field.type === "file" ? "Stays on the server, encrypted. It is never shown again." : null)}
      </p>
    </div>
  );
}

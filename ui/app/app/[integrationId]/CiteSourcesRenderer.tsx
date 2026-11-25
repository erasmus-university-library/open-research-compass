"use client";
import React, { useEffect, useState } from "react";
import { z } from "zod";
import { defineToolCallRenderer, ToolCallStatus } from "@copilotkit/react-core/v2";

interface CitedDocument {
  document_id: string;
  title?: string;
  doi?: string;
  abstract?: string;
  authors?: string;
  issued?: string;
}

// MCP tool results arrive wrapped as the standard CallToolResult envelope:
// {"content": [{"type": "text", "text": "<json per document>"}, ...], "isError": false}
const parseCitedDocuments = (result: string): CitedDocument[] => {
  try {
    const envelope = JSON.parse(result);
    if (envelope?.isError || !Array.isArray(envelope?.content)) return [];

    const docs: CitedDocument[] = [];
    for (const part of envelope.content) {
      if (typeof part?.text !== "string") continue;
      try {
        const doc = JSON.parse(part.text);
        if (doc && doc.document_id != null) docs.push(doc);
      } catch {
        // not a JSON-serialized document, skip
      }
    }
    return docs;
  } catch {
    return [];
  }
};

// APA 7th in-text style: 1 author in full, 2 joined with "&", 3+ truncated to "First et al."
const formatApaAuthors = (authors?: string): string | undefined => {
  if (!authors) return undefined;
  const names = authors
    .split(";")
    .map((name) => name.replace(/\s*\([^)]*\)\s*$/, "").trim())
    .filter(Boolean);
  if (names.length === 0) return undefined;
  if (names.length === 1) return names[0];
  if (names.length === 2) return `${names[0]} & ${names[1]}`;
  return `${names[0]} et al.`;
};

const stripHtml = (html?: string): string | undefined => {
  if (!html) return undefined;
  const text = html.replace(/<[^>]*>/g, "").trim();
  return text.length > 0 ? text : undefined;
};

const CitationCard: React.FC<{ doc: CitedDocument; index: number }> = ({ doc, index }) => {
  const [expanded, setExpanded] = useState(false);
  const authors = formatApaAuthors(doc.authors);
  const abstract = stripHtml(doc.abstract);

  return (
    <div className="rounded-xl border border-[#e3dad8] bg-white p-3 text-sm shadow-sm">
      <div className="flex items-start gap-2">
        <span className="mt-0.5 flex h-5 w-5 flex-shrink-0 items-center justify-center rounded-full bg-[#002328] font-mono text-[11px] text-white">
          {index + 1}
        </span>
        <div className="flex min-w-0 flex-col gap-1">
          <span className="leading-snug font-medium text-[#002328]">
            {doc.title ?? "Untitled publication"}
          </span>
          {authors && <span className="text-xs text-zinc-500">{authors}</span>}
          <div className="flex items-center gap-2 text-xs text-zinc-400">
            {doc.issued && <span>{doc.issued}</span>}
            {doc.doi && (
              <a
                href={`https://doi.org/${doc.doi}`}
                target="_blank"
                rel="noreferrer"
                className="truncate text-[#002328] underline decoration-[#e3dad8] hover:decoration-[#002328]"
              >
                doi.org/{doc.doi}
              </a>
            )}
          </div>
          {abstract && (
            <>
              <p className={`mt-1 text-xs leading-relaxed text-zinc-600 ${expanded ? "" : "line-clamp-3"}`}>
                {abstract}
              </p>
              <button
                type="button"
                onClick={() => setExpanded((v) => !v)}
                className="self-start text-[11px] font-medium text-[#002328] underline decoration-[#e3dad8] hover:decoration-[#002328]"
              >
                {expanded ? "Show less" : "Show more"}
              </button>
            </>
          )}
        </div>
      </div>
    </div>
  );
};

const SourcesModal: React.FC<{ docs: CitedDocument[]; onClose: () => void }> = ({ docs, onClose }) => {
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") onClose();
    };
    document.addEventListener("keydown", onKey);
    return () => document.removeEventListener("keydown", onKey);
  }, [onClose]);

  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center bg-black/30 p-4 backdrop-blur-sm"
      onClick={onClose}
      role="presentation"
    >
      <div
        className="flex max-h-[80vh] w-full max-w-2xl flex-col gap-3 rounded-2xl border border-[#e3dad8] bg-[#faf8f7] p-4 shadow-2xl"
        onClick={(e) => e.stopPropagation()}
        role="dialog"
        aria-modal="true"
        aria-label="Cited sources"
      >
        <div className="flex items-center justify-between">
          <span className="text-xs font-semibold uppercase tracking-widest text-zinc-400">
            Sources
          </span>
          <button
            type="button"
            onClick={onClose}
            aria-label="Close sources"
            className="flex h-6 w-6 items-center justify-center rounded-full text-lg leading-none text-zinc-500 hover:bg-zinc-200 hover:text-[#002328]"
          >
            ×
          </button>
        </div>
        <div className="flex flex-col gap-2 overflow-y-auto">
          {docs.map((doc, i) => (
            <CitationCard key={doc.document_id} doc={doc} index={i} />
          ))}
        </div>
      </div>
    </div>
  );
};

const CiteSourcesToolCall: React.FC<{
  status: ToolCallStatus;
  result: string | undefined;
}> = ({ status, result }) => {
  const [isOpen, setIsOpen] = useState(false);

  if (status !== ToolCallStatus.Complete || !result) return null;

  const docs = parseCitedDocuments(result);
  if (docs.length === 0) return null;

  return (
    <>
      <button
        type="button"
        onClick={() => setIsOpen(true)}
        className="my-1 flex items-center gap-1.5 self-start rounded-full border border-[#e3dad8] bg-white px-3 py-1 text-xs font-medium text-[#002328] shadow-sm transition-colors hover:bg-[#f3efed]"
      >
        <span aria-hidden>📎</span>
        {docs.length} source{docs.length === 1 ? "" : "s"}
      </button>
      {isOpen && <SourcesModal docs={docs} onClose={() => setIsOpen(false)} />}
    </>
  );
};

export const citeSourcesToolRenderer = defineToolCallRenderer({
  name: "cite_sources",
  args: z.object({ document_ids: z.array(z.string()) }),
  render: (props) => <CiteSourcesToolCall status={props.status} result={props.result} />,
});

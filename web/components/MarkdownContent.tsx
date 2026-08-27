import { Check, Copy } from "lucide-react";
import { useState, type ReactNode } from "react";
import { fromMarkdown } from "mdast-util-from-markdown";
import ReactMarkdown from "react-markdown";
import remarkGfm from "remark-gfm";

import { stripHtmlComments } from "../utils/displayText";

type MarkdownNode = {
  type?: string;
  value?: unknown;
  url?: unknown;
  identifier?: unknown;
  children?: MarkdownNode[];
};

export type MarkdownLinkResolution = {
  sourceHref: string;
  kind?: string;
  status: string;
  resolvedHref?: string;
  targetDocumentId?: string;
  fragment?: string;
  fallbackHref?: string;
  message?: string;
};

export type MarkdownLinkResolutionMap = ReadonlyMap<string, MarkdownLinkResolution>;

export function MarkdownContent({ children, citationLink, documentLinks }: {
  children: string;
  citationLink?: (index: number) => string | undefined;
  documentLinks?: MarkdownLinkResolutionMap;
}) {
  const linked = citationLink ? linkCitations(children, citationLink) : children;
  return (
    <div className="markdown-body">
      <ReactMarkdown
        remarkPlugins={[remarkGfm, remarkHideHtmlComments]}
        components={{
          a: ({ href, children: label }) => (
            <MarkdownAnchor
              href={href}
              resolution={href ? documentLinks?.get(href) : undefined}
              hasDocumentContext={documentLinks !== undefined}
            >
              {label}
            </MarkdownAnchor>
          ),
          img: () => null,
          code: ({ className, children: codeChildren, ...props }) => {
            const text = String(codeChildren).replace(/\n$/, "");
            const isBlock = Boolean(className) || text.includes("\n");
            return isBlock ? <CodeBlock className={className}>{text}</CodeBlock> : <code {...props}>{text}</code>;
          },
        }}
      >
        {linked}
      </ReactMarkdown>
    </div>
  );
}

/**
 * Parse the reassembled document once and return the unique non-HTTP link targets
 * in source order. Images are intentionally excluded because the reader hides them.
 */
export function collectDocumentLinkHrefs(content: string): string[] {
  let tree: MarkdownNode;
  try {
    tree = fromMarkdown(content) as MarkdownNode;
  } catch {
    return [];
  }

  const definitions = new Map<string, string>();
  walkMarkdown(tree, (node) => {
    if (node.type !== "definition" || typeof node.identifier !== "string" || typeof node.url !== "string") return;
    definitions.set(normalizeIdentifier(node.identifier), node.url);
  });

  const seen = new Set<string>();
  const hrefs: string[] = [];
  walkMarkdown(tree, (node) => {
    let href: string | undefined;
    if (node.type === "link" && typeof node.url === "string") {
      href = node.url;
    } else if (node.type === "linkReference" && typeof node.identifier === "string") {
      href = definitions.get(normalizeIdentifier(node.identifier));
    }
    if (!href || isSafeHttpHref(href) || seen.has(href)) return;
    seen.add(href);
    hrefs.push(href);
  });
  return hrefs;
}

function walkMarkdown(node: MarkdownNode, visitor: (node: MarkdownNode) => void) {
  visitor(node);
  for (const child of node.children ?? []) walkMarkdown(child, visitor);
}

function normalizeIdentifier(value: string) {
  return value.trim().replace(/\s+/g, " ").toLowerCase();
}

function MarkdownAnchor({
  href,
  resolution,
  hasDocumentContext,
  children,
}: {
  href: string | undefined;
  resolution: MarkdownLinkResolution | undefined;
  hasDocumentContext: boolean;
  children: ReactNode;
}) {
  const externalHref = safeHttpHref(href);
  if (externalHref) return <ExternalAnchor href={externalHref}>{children}</ExternalAnchor>;

  const directFragment = safeFragmentHref(href);
  if (directFragment) return <a href={directFragment}>{children}</a>;

  const directInternal = !hasDocumentContext ? safeInternalHref(href) : undefined;
  if (directInternal) return <a href={directInternal}>{children}</a>;

  if (resolution) {
    const kind = resolution.kind?.toLowerCase();
    const status = resolution.status.toLowerCase();
    if (kind === "same_page" || status === "same_page") {
      const samePage = safeFragmentHref(resolution.resolvedHref)
        ?? safeFragmentHref(resolution.fragment ? `#${resolution.fragment.replace(/^#/, "")}` : undefined);
      if (samePage) return <a href={samePage}>{children}</a>;
    }

    if (status === "resolved") {
      const internal = safeInternalHref(resolution.resolvedHref);
      if (internal) return <a href={internal}>{children}</a>;
    }

    if (status === "target_missing" || status === "ambiguous") {
      const fallback = safeHttpHref(resolution.fallbackHref);
      if (fallback) {
        const note = status === "ambiguous"
          ? "链接目标不唯一，打开上游原文"
          : "Wiki 未收录，打开上游原文";
        return (
          <ExternalAnchor href={fallback} title={resolution.message ?? note}>
            {children}<small className="markdown-link-notice">（{note}）</small>
          </ExternalAnchor>
        );
      }
    }
  }

  const title = resolution?.message
    ?? (hasDocumentContext ? "该链接无法安全解析" : "当前预览没有文档路径上下文");
  return <span className="markdown-link-unavailable" title={title}>{children}</span>;
}

function ExternalAnchor({ href, title, children }: { href: string; title?: string; children: ReactNode }) {
  return <a href={href} target="_blank" rel="noreferrer noopener" title={title}>{children}</a>;
}

function remarkHideHtmlComments() {
  return (tree: MarkdownNode) => removeHtmlCommentNodes(tree);
}

function removeHtmlCommentNodes(node: MarkdownNode) {
  if (!node.children) return;
  node.children = node.children.flatMap((child) => {
    if (child.type === "html" && typeof child.value === "string") {
      const visible = stripHtmlComments(child.value);
      if (!visible.trim()) return [];
      child.value = visible;
    }
    removeHtmlCommentNodes(child);
    return [child];
  });
}

function CodeBlock({ children, className }: { children: string; className?: string }) {
  const [copied, setCopied] = useState(false);
  const copy = async () => {
    await navigator.clipboard.writeText(children);
    setCopied(true);
    window.setTimeout(() => setCopied(false), 1500);
  };
  return (
    <div className="code-block">
      <div className="code-toolbar">
        <span>{className?.replace("language-", "") || "code"}</span>
        <button type="button" onClick={copy} aria-label="复制代码">
          {copied ? <Check size={14} /> : <Copy size={14} />}
          {copied ? "已复制" : "复制"}
        </button>
      </div>
      <pre><code className={className}>{children}</code></pre>
    </div>
  );
}

function safeHttpHref(value: string | undefined) {
  if (!value) return undefined;
  try {
    const url = new URL(value);
    return url.protocol === "http:" || url.protocol === "https:" ? url.href : undefined;
  } catch {
    return undefined;
  }
}

function isSafeHttpHref(value: string) {
  return safeHttpHref(value) !== undefined;
}

function safeInternalHref(value: string | undefined) {
  if (!value || !value.startsWith("/") || value.startsWith("//") || /[\u0000-\u001f]/.test(value)) return undefined;
  return value;
}

function safeFragmentHref(value: string | undefined) {
  if (!value || value === "#" || !value.startsWith("#") || /[\u0000-\u001f]/.test(value)) return undefined;
  return value;
}

function linkCitations(content: string, citationLink: (index: number) => string | undefined) {
  return content.replace(/\[(\d+)]/g, (token, raw: string) => {
    const index = Number(raw);
    const href = citationLink(index);
    return href ? `${token}(${href})` : token;
  });
}

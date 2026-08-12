import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";

import {
  collectDocumentLinkHrefs,
  MarkdownContent,
  type MarkdownLinkResolution,
} from "./MarkdownContent";

afterEach(cleanup);

describe("document Markdown links", () => {
  it("collects unique relative and unsafe targets from the full Markdown AST, but not images or HTTP links", () => {
    const markdown = [
      "[Inline](guide.md)",
      "[Duplicate](guide.md)",
      "[Reference][details]",
      "[Same page](#section)",
      "[Unsafe](javascript:alert(1))",
      "[External](https://example.com/docs)",
      "![Hidden image](figure.png)",
      "",
      "[details]: ./reference.md",
    ].join("\n");

    expect(collectDocumentLinkHrefs(markdown)).toEqual([
      "guide.md",
      "./reference.md",
      "#section",
      "javascript:alert(1)",
    ]);
  });

  it("renders resolved Wiki links, explicit upstream fallbacks, safe external links, and disabled invalid targets", () => {
    const resolutions = new Map<string, MarkdownLinkResolution>([
      ["guide.md", {
        sourceHref: "guide.md",
        kind: "relative",
        status: "resolved",
        resolvedHref: "/documents/doc-guide",
        targetDocumentId: "doc-guide",
      }],
      ["missing.md", {
        sourceHref: "missing.md",
        kind: "relative",
        status: "target_missing",
        fallbackHref: "https://upstream.example/docs/missing.md",
        message: "TARGET_NOT_INDEXED",
      }],
      ["ambiguous.md", {
        sourceHref: "ambiguous.md",
        kind: "relative",
        status: "ambiguous",
        message: "MULTIPLE_TARGETS",
      }],
      ["javascript:alert(1)", {
        sourceHref: "javascript:alert(1)",
        kind: "invalid",
        status: "invalid",
        message: "UNSAFE_SCHEME",
      }],
    ]);

    render(
      <MarkdownContent documentLinks={resolutions}>{[
        "[Guide](guide.md)",
        "[Missing](missing.md)",
        "[Ambiguous](ambiguous.md)",
        "[Unsafe](javascript:alert(1))",
        "[External](https://example.com/docs)",
        "[Section](#section)",
      ].join("\n\n")}</MarkdownContent>,
    );

    expect(screen.getByRole("link", { name: "Guide" })).toHaveAttribute("href", "/documents/doc-guide");
    const fallback = screen.getByRole("link", { name: /Missing/ });
    expect(fallback).toHaveAttribute("href", "https://upstream.example/docs/missing.md");
    expect(fallback).toHaveAttribute("target", "_blank");
    expect(fallback).toHaveAttribute("rel", expect.stringContaining("noopener"));
    expect(fallback).toHaveAttribute("title", "TARGET_NOT_INDEXED");
    expect(fallback).toHaveTextContent("Wiki 未收录，打开上游原文");

    expect(screen.getByText("Ambiguous").closest("a")).toBeNull();
    expect(screen.getByText("Ambiguous")).toHaveAttribute("title", "MULTIPLE_TARGETS");
    expect(screen.getByText("Unsafe").closest("a")).toBeNull();

    const external = screen.getByRole("link", { name: "External" });
    expect(external).toHaveAttribute("href", "https://example.com/docs");
    expect(external).toHaveAttribute("target", "_blank");
    expect(screen.getByRole("link", { name: "Section" })).toHaveAttribute("href", "#section");
    expect(document.querySelector('a[href="#"]')).not.toBeInTheDocument();
  });

  it("keeps context-free previews usable without turning relative targets into current-page links", () => {
    render(<MarkdownContent>[Relative](guide.md) [External](https://example.com)</MarkdownContent>);

    expect(screen.getByText("Relative").closest("a")).toBeNull();
    expect(screen.getByRole("link", { name: "External" })).toHaveAttribute("href", "https://example.com/");
    expect(document.querySelector('a[href="#"]')).not.toBeInTheDocument();
  });
});

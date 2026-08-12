import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import { stripHtmlComments } from "../utils/displayText";
import { MarkdownContent } from "./MarkdownContent";

describe("source-maintenance comment presentation", () => {
  it("hides HTML comments from rendered Markdown while preserving code examples", () => {
    render(
      <MarkdownContent>{[
        "<!--Kit: ArkUI-->",
        "<!--Owner: @maintainer-->",
        "正文仍然显示。",
        "",
        "`<!-- inline example -->`",
        "",
        "```html",
        "<!-- fenced example -->",
        "```",
      ].join("\n")}</MarkdownContent>,
    );

    expect(screen.queryByText(/Kit: ArkUI/)).not.toBeInTheDocument();
    expect(screen.queryByText(/Owner: @maintainer/)).not.toBeInTheDocument();
    expect(screen.getByText("正文仍然显示。")).toBeInTheDocument();
    expect(screen.getByText("<!-- inline example -->")).toBeInTheDocument();
    expect(screen.getByText("<!-- fenced example -->")).toBeInTheDocument();
  });

  it("removes complete and unfinished comments from plain-text excerpts", () => {
    expect(stripHtmlComments("开头<!--Kit: ArkUI-->正文")).toBe("开头正文");
    expect(stripHtmlComments("<!--Owner: maintainer\n仍未闭合")).toBe("");
  });
});

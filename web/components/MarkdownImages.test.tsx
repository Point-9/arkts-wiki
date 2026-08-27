import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";

import { MarkdownContent } from "./MarkdownContent";

afterEach(cleanup);

describe("Markdown images", () => {
  it("removes relative and external images from rendered content", () => {
    render(
      <MarkdownContent>{[
        "正文保留。",
        "",
        "![relative fixture](./figures/a.png)",
        "",
        "![external fixture](https://cdn.example/a.png)",
      ].join("\n")}</MarkdownContent>,
    );

    expect(screen.getByText("正文保留。")).toBeInTheDocument();
    expect(screen.queryAllByRole("img")).toHaveLength(0);
    expect(screen.queryByText("relative fixture")).not.toBeInTheDocument();
    expect(screen.queryByText("external fixture")).not.toBeInTheDocument();
  });
});

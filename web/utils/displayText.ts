const HTML_COMMENT = /<!--[\s\S]*?(?:-->|$)/g;

/** Remove source-maintenance comments before presenting plain-text excerpts. */
export function stripHtmlComments(value: string) {
  return value.replace(HTML_COMMENT, "");
}

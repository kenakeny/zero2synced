import { marked } from "marked";
import DOMPurify from "dompurify";

marked.setOptions({ breaks: true, gfm: true });

// Open links in a new tab: leaving the page would lose the chat, and the agent
// sends sign-in links in the middle of a setup.
DOMPurify.addHook("afterSanitizeAttributes", (node) => {
  if (node.tagName === "A" && node.hasAttribute("href")) {
    node.setAttribute("target", "_blank");
    node.setAttribute("rel", "noopener noreferrer");
  }
});

// Render agent markdown to sanitized HTML for dangerouslySetInnerHTML.
export function renderMarkdown(text) {
  return DOMPurify.sanitize(marked.parse(text || ""));
}

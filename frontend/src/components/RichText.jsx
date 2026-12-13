import React from "react";

/**
 * The assistant's answers, with the two pieces of Markdown the prompt allows:
 * **bold** and "- " / "1. " lists. Everything else is shown as written.
 *
 * Built from React elements only, never innerHTML, so nothing the model writes
 * can become markup. It runs on every streamed token, so it is a single pass
 * over the text and tolerates half-written syntax: an opening "**" whose
 * closing pair has not arrived yet renders its text bold rather than showing
 * the asterisks until the sentence ends.
 */

const BULLET = /^\s*[-*•]\s+(.*)$/;
// In a CV, "2025. ..." is a date. Keep the year in the text, not a list marker.
const NUMBERED = /^\s*(\d{1,3})[.)]\s+(.*)$/;
// Headings are not allowed, but a stray one should read as an emphasised line
// rather than show its hashes.
const HEADING = /^\s*#{1,6}\s+(.*)$/;

function inline(text) {
  return text.split("**").map((part, i) => {
    if (!part) return null;
    return i % 2 === 1 ? (
      <strong key={i} className="font-bold text-on-surface">{part}</strong>
    ) : part;
  });
}

/** Group lines into paragraphs and lists. */
export function parseBlocks(text) {
  const blocks = [];
  for (const raw of text.split(/\r\n?|\n/)) {
    const line = raw.trimEnd();
    const bullet = line.match(BULLET);
    const numbered = !bullet && line.match(NUMBERED);
    const heading = !bullet && !numbered && line.match(HEADING);
    const last = blocks[blocks.length - 1];
    if (bullet || numbered) {
      const kind = bullet ? "ul" : "ol";
      // The grounding check may have dropped an item in the middle.
      const item = bullet ? { text: bullet[1] } : { text: numbered[2], value: Number(numbered[1]) };
      if (last && last.kind === kind && !last.closed) {
        last.items.push(item);
      } else {
        blocks.push({ kind, items: [item], start: item.value });
      }
    } else if (!line) {
      if (last) last.closed = true;
    } else if (heading) {
      blocks.push({ kind: "heading", text: heading[1].replaceAll("**", "") });
    } else if (last && last.kind === "p" && !last.closed) {
      last.lines.push(line);
    } else {
      blocks.push({ kind: "p", lines: [line] });
    }
  }
  return blocks;
}

function RichText({ text = "", trailing = null, className = "" }) {
  // Hold a split delimiter only while streaming. A literal final "*" survives.
  const pendingStar = trailing && text.endsWith("*") && !text.endsWith("**");
  const blocks = parseBlocks(pendingStar ? text.slice(0, -1) : text);
  const lastIndex = blocks.length - 1;
  return (
    <div className={`flex flex-col gap-2 [overflow-wrap:anywhere] ${className}`}>
      {blocks.map((block, b) => {
        const tail = b === lastIndex ? trailing : null;
        if (block.kind === "p" || block.kind === "heading") {
          return (
            <p key={b} className="whitespace-pre-wrap">
              {block.kind === "heading" ? (
                <strong className="font-bold text-on-surface">{block.text}</strong>
              ) : inline(block.lines.join("\n"))}
              {tail}
            </p>
          );
        }
        const List = block.kind === "ul" ? "ul" : "ol";
        return (
          <List
            key={b}
            start={block.kind === "ol" ? block.start : undefined}
            className={`${block.kind === "ul" ? "list-disc" : "list-decimal"} pl-5 flex flex-col gap-1 marker:text-primary`}
          >
            {block.items.map((item, i) => (
              <li key={i} value={item.value}>
                {inline(item.text)}
                {i === block.items.length - 1 ? tail : null}
              </li>
            ))}
          </List>
        );
      })}
      {blocks.length === 0 && trailing}
    </div>
  );
}

// Only the active answer changes while the visitor types or tokens arrive.
export default React.memo(RichText);

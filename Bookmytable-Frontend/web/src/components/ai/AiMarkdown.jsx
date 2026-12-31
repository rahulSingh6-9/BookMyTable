import { Fragment } from "react";
import { Link } from "react-router-dom";

const LINK_CLASS =
  "font-medium text-[#741D27] underline decoration-[#C6A36A] decoration-2 underline-offset-2 transition-colors hover:text-[#A52A35] break-words";
const CODE_CLASS =
  "rounded-md bg-[#E9DDCB]/60 px-1 py-0.5 font-mono text-[11.5px] text-[#741D27]";

const HEADING_CLASSES = {
  1: "font-serif text-[21px] font-semibold leading-snug tracking-[-0.01em] text-[#252126]",
  2: "font-serif text-[18.5px] font-semibold leading-snug tracking-[-0.01em] text-[#252126]",
  3: "text-[14px] font-semibold leading-snug text-[#252126]",
  4: "text-[11px] font-semibold uppercase leading-snug tracking-[0.1em] text-[#741D27]",
};

/**
 * Only allow internal routes (single leading slash) and http(s)/mailto URLs.
 * Everything else — including javascript:, data: and protocol-relative URLs —
 * is rejected so model output can never inject an unsafe link.
 */
const resolveSafeUrl = (raw) => {
  if (typeof raw !== "string") return null;
  const url = raw.trim();
  if (!url) return null;
  if (/^\/(?!\/)/.test(url)) return { href: url, external: false };
  if (/^mailto:[^\s@]+@[^\s@]+$/i.test(url)) {
    return { href: url, external: true };
  }
  if (/^https?:\/\//i.test(url)) {
    try {
      const parsed = new URL(url);
      if (parsed.protocol === "http:" || parsed.protocol === "https:") {
        return { href: parsed.toString(), external: true };
      }
    } catch {
      return null;
    }
  }
  return null;
};

// Bold, italic, inline code and [label](url) tokens. Everything not matched is
// rendered as plain React text (never dangerouslySetInnerHTML). A fresh regex
// is created per call because link labels are parsed recursively.
const createInlinePattern = () =>
  /(\*\*[^*\n]+?\*\*|\*(?!\s)[^*\n]*?[^*\s]\*|`[^`\n]+`|\[[^\]\n]+\]\([^)\s]+\))/g;

const renderInline = (text, keyPrefix) => {
  const value = String(text ?? "");
  if (!value) return null;
  const nodes = [];
  const pattern = createInlinePattern();
  let lastIndex = 0;
  let match;
  let index = 0;

  while ((match = pattern.exec(value)) !== null) {
    if (match.index > lastIndex) {
      nodes.push(
        <Fragment key={`${keyPrefix}-t${index}`}>{value.slice(lastIndex, match.index)}</Fragment>
      );
      index += 1;
    }

    const token = match[0];
    const key = `${keyPrefix}-${index}`;
    index += 1;

    if (token.startsWith("**") && token.endsWith("**")) {
      nodes.push(
        <strong key={key} className="font-semibold text-[#252126]">
          {token.slice(2, -2)}
        </strong>
      );
    } else if (token.startsWith("`") && token.endsWith("`")) {
      nodes.push(
        <code key={key} className={CODE_CLASS}>
          {token.slice(1, -1)}
        </code>
      );
    } else if (token.startsWith("[")) {
      const link = /^\[([^\]]+)\]\(([^)\s]+)\)$/.exec(token);
      const target = link ? resolveSafeUrl(link[2]) : null;
      if (link && target) {
        const label = renderInline(link[1], `${key}-label`);
        nodes.push(
          target.external ? (
            <a
              key={key}
              href={target.href}
              target="_blank"
              rel="noopener noreferrer"
              className={LINK_CLASS}
            >
              {label}
            </a>
          ) : (
            <Link key={key} to={target.href} className={LINK_CLASS}>
              {label}
            </Link>
          )
        );
      } else {
        nodes.push(<Fragment key={key}>{token}</Fragment>);
      }
    } else if (token.startsWith("*") && token.endsWith("*")) {
      nodes.push(
        <em key={key} className="italic">
          {token.slice(1, -1)}
        </em>
      );
    } else {
      nodes.push(<Fragment key={key}>{token}</Fragment>);
    }

    lastIndex = match.index + token.length;
  }

  if (lastIndex < value.length) {
    nodes.push(<Fragment key={`${keyPrefix}-tail`}>{value.slice(lastIndex)}</Fragment>);
  }
  return nodes;
};

const flushParagraph = (blocks, paragraph) => {
  if (!paragraph.length) return;
  blocks.push({ type: "paragraph", text: paragraph.join("\n") });
  paragraph.length = 0;
};

const parseBlocks = (content) => {
  const lines = String(content ?? "")
    .replace(/\r\n?/g, "\n")
    .split("\n");
  const blocks = [];
  const paragraph = [];
  let i = 0;

  while (i < lines.length) {
    const line = lines[i].trim();

    if (!line) {
      flushParagraph(blocks, paragraph);
      i += 1;
      continue;
    }

    // Fenced code block (an unclosed fence is tolerated while streaming).
    if (/^```/.test(line)) {
      flushParagraph(blocks, paragraph);
      const language = line.slice(3).trim();
      const code = [];
      i += 1;
      while (i < lines.length && !/^```/.test(lines[i].trim())) {
        code.push(lines[i]);
        i += 1;
      }
      if (i < lines.length) i += 1;
      blocks.push({ type: "code", language, text: code.join("\n") });
      continue;
    }

    const heading = /^(#{1,4})\s+(.+?)\s*#*$/.exec(line);
    if (heading) {
      flushParagraph(blocks, paragraph);
      blocks.push({ type: "heading", level: heading[1].length, text: heading[2] });
      i += 1;
      continue;
    }

    if (/^(-{3,}|\*{3,}|_{3,})$/.test(line)) {
      flushParagraph(blocks, paragraph);
      blocks.push({ type: "hr" });
      i += 1;
      continue;
    }

    if (/^>\s?/.test(line)) {
      flushParagraph(blocks, paragraph);
      const quoteLines = [];
      while (i < lines.length && /^>\s?/.test(lines[i].trim())) {
        quoteLines.push(lines[i].trim().replace(/^>\s?/, ""));
        i += 1;
      }
      blocks.push({ type: "quote", text: quoteLines.join(" ") });
      continue;
    }

    if (/^[-*•+]\s+/.test(line)) {
      flushParagraph(blocks, paragraph);
      const items = [];
      while (i < lines.length) {
        const current = lines[i];
        const trimmed = current.trim();
        if (/^[-*•+]\s+/.test(trimmed)) {
          items.push(trimmed.replace(/^[-*•+]\s+/, ""));
          i += 1;
        } else if (
          trimmed &&
          items.length > 0 &&
          /^\s{2,}/.test(current) &&
          !/^(#{1,4}\s|>|```|\d+[.)]\s|[-*•+]\s)/.test(trimmed)
        ) {
          items[items.length - 1] = `${items[items.length - 1]} ${trimmed}`;
          i += 1;
        } else {
          break;
        }
      }
      blocks.push({ type: "ul", items });
      continue;
    }

    if (/^\d+[.)]\s+/.test(line)) {
      flushParagraph(blocks, paragraph);
      const items = [];
      while (i < lines.length && /^\d+[.)]\s+/.test(lines[i].trim())) {
        items.push(lines[i].trim().replace(/^\d+[.)]\s+/, ""));
        i += 1;
      }
      blocks.push({ type: "ol", items });
      continue;
    }

    paragraph.push(line);
    i += 1;
  }

  flushParagraph(blocks, paragraph);
  return blocks;
};

/**
 * Safe, dependency-free Markdown renderer for assistant replies.
 * Supports headings, paragraphs, ordered/unordered lists, blockquotes, fenced
 * code, inline emphasis/code and safe links. Raw HTML is always shown as text.
 */
export default function AiMarkdown({ content, className = "" }) {
  const blocks = parseBlocks(content);
  if (blocks.length === 0) return null;

  return (
    <div className={`space-y-2.5 break-words ${className}`}>
      {blocks.map((block, index) => {
        const key = `block-${index}`;

        if (block.type === "heading") {
          const level = Math.min(Math.max(block.level, 1), 4);
          const Tag = `h${level}`;
          return (
            <Tag key={key} className={HEADING_CLASSES[level]}>
              {renderInline(block.text, key)}
            </Tag>
          );
        }

        if (block.type === "ul") {
          return (
            <ul
              key={key}
              className="list-disc space-y-1 pl-5 text-[13.5px] leading-[1.65] marker:text-[#C6A36A]"
            >
              {block.items.map((item, itemIndex) => (
                <li key={`${key}-${itemIndex}`} className="pl-0.5">
                  {renderInline(item, `${key}-${itemIndex}`)}
                </li>
              ))}
            </ul>
          );
        }

        if (block.type === "ol") {
          return (
            <ol
              key={key}
              className="list-decimal space-y-1 pl-5 text-[13.5px] leading-[1.65] marker:font-semibold marker:text-[#741D27]"
            >
              {block.items.map((item, itemIndex) => (
                <li key={`${key}-${itemIndex}`} className="pl-0.5">
                  {renderInline(item, `${key}-${itemIndex}`)}
                </li>
              ))}
            </ol>
          );
        }

        if (block.type === "quote") {
          return (
            <blockquote
              key={key}
              className="border-l-2 border-[#C6A36A] pl-3 text-[13px] italic leading-relaxed text-[#6E6367]"
            >
              {renderInline(block.text, key)}
            </blockquote>
          );
        }

        if (block.type === "code") {
          return (
            <div key={key} className="overflow-hidden rounded-xl bg-[#252126]">
              {block.language && (
                <div className="border-b border-white/10 px-3 py-1.5 text-[10px] font-medium uppercase tracking-wider text-[#C6A36A]">
                  {block.language}
                </div>
              )}
              <pre className="ai-scrollbar overflow-x-auto p-3 text-[12px] leading-relaxed text-[#F8F3EB]">
                <code>{block.text}</code>
              </pre>
            </div>
          );
        }

        if (block.type === "hr") {
          return <hr key={key} className="border-[#E9DDCB]" />;
        }

        return (
          <p key={key} className="whitespace-pre-line text-[13.5px] leading-[1.68] text-[#252126]">
            {renderInline(block.text, key)}
          </p>
        );
      })}
    </div>
  );
}

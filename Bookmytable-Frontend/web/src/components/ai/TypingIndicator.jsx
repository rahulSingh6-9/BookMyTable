import AiAssistantLogo from "./AiAssistantLogo";

/** Assistant typing bubble shown while the AI backend is working. */
export default function TypingIndicator({ label = "Finding the best tables for you…" }) {
  return (
    <div
      className="ai-message-enter flex items-start gap-2.5"
      role="status"
      aria-live="polite"
      data-testid="ai-typing"
    >
      <AiAssistantLogo size="xs" className="mt-0.5" />
      <div className="rounded-2xl rounded-tl-md border border-[#E9DDCB] bg-[#FFFCF8] px-4 py-3 shadow-[0_1px_2px_rgba(37,33,38,0.04)]">
        <span className="flex items-center gap-1.5" aria-hidden="true">
          <span
            className="ai-typing-dot h-1.5 w-1.5 rounded-full bg-[#741D27]"
            style={{ animationDelay: "0ms" }}
          />
          <span
            className="ai-typing-dot h-1.5 w-1.5 rounded-full bg-[#741D27]"
            style={{ animationDelay: "160ms" }}
          />
          <span
            className="ai-typing-dot h-1.5 w-1.5 rounded-full bg-[#741D27]"
            style={{ animationDelay: "320ms" }}
          />
        </span>
        <span className="mt-1.5 block text-[11.5px] leading-snug text-[#6E6367]">{label}</span>
      </div>
    </div>
  );
}

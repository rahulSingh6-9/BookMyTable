import { useEffect, useRef, useState } from "react";
import {
  AlertCircle,
  Check,
  Copy,
  CornerDownRight,
  Pencil,
  RotateCcw,
  ThumbsDown,
  ThumbsUp,
} from "lucide-react";
import { AI_MAX_MESSAGE_LENGTH } from "@/services/aiChat.service";
import AiAssistantLogo from "./AiAssistantLogo";
import AiMarkdown from "./AiMarkdown";
import AiRecommendationCard from "./AiRecommendationCard";
import AiMenuItemCard from "./AiMenuItemCard";
import AiTableCard from "./AiTableCard";
import AiTimingsCard from "./AiTimingsCard";
import AiAvailabilityCard from "./AiAvailabilityCard";
import AiBookingSummaryCard from "./AiBookingSummaryCard";

const ACTION_BUTTON_CLASS =
  "inline-flex h-8 min-w-8 items-center justify-center gap-1 rounded-full px-2 text-[11px] font-medium text-[#7A6F72] transition-colors hover:bg-[#E9DDCB]/60 hover:text-[#741D27] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#741D27]/30 focus-visible:ring-offset-1 focus-visible:ring-offset-[#F8F3EB] disabled:cursor-not-allowed disabled:opacity-40";
const ACTIVE_BUTTON_CLASS =
  "bg-[#741D27]/10 text-[#741D27] hover:bg-[#741D27]/15 hover:text-[#741D27]";
const SECONDARY_BUTTON_CLASS =
  "rounded-full border border-[#E9DDCB] bg-[#FFFCF8] px-3 py-1 text-[11px] font-semibold text-[#252126] transition-colors hover:border-[#741D27]/30 hover:bg-[#F8F3EB] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#741D27]/30 focus-visible:ring-offset-1 focus-visible:ring-offset-[#F8F3EB] disabled:cursor-not-allowed disabled:opacity-50";
const PRIMARY_BUTTON_CLASS =
  "rounded-full bg-[#741D27] px-3.5 py-1 text-[11px] font-semibold text-[#F8F3EB] transition-colors hover:bg-[#A52A35] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#741D27]/30 focus-visible:ring-offset-1 focus-visible:ring-offset-[#F8F3EB] disabled:cursor-not-allowed disabled:opacity-50";
const FIELD_CLASS =
  "block w-full resize-none rounded-xl border border-[#E9DDCB] bg-[#F8F3EB] px-3 py-2 text-sm leading-snug text-[#252126] placeholder:text-[#8A7F82] transition-shadow focus:border-[#741D27]/60 focus:outline-none focus:ring-2 focus:ring-[#741D27]/15 disabled:cursor-not-allowed disabled:opacity-60";

const formatMessageTime = (value) => {
  if (!value) return "";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return "";
  try {
    return date.toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
  } catch {
    return date.toISOString().slice(11, 16);
  }
};

const isoTime = (value) => {
  if (!value) return undefined;
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? undefined : date.toISOString();
};

const copyTextToClipboard = async (text) => {
  if (typeof navigator !== "undefined" && navigator.clipboard?.writeText) {
    await navigator.clipboard.writeText(text);
    return;
  }
  if (typeof document === "undefined") throw new Error("Clipboard unavailable");
  const area = document.createElement("textarea");
  area.value = text;
  area.setAttribute("readonly", "");
  area.style.position = "fixed";
  area.style.opacity = "0";
  document.body.appendChild(area);
  area.select();
  let ok = false;
  try {
    ok = typeof document.execCommand === "function" && document.execCommand("copy");
  } finally {
    document.body.removeChild(area);
  }
  if (!ok) throw new Error("Copy failed");
};

/**
 * One chat bubble. User messages are right-aligned burgundy bubbles; assistant
 * messages are left-aligned ivory cards that render safe Markdown plus
 * recommendation cards, follow-up questions and clickable suggestion chips.
 *
 * Actions:
 *  - copy any message's text (with "Copied" confirmation)
 *  - edit a persisted user message (inline textarea + Save/Cancel)
 *  - regenerate a persisted assistant reply
 *  - thumbs up/down on a persisted assistant reply, with an optional reason
 *    editor for negative feedback
 *  - timestamps, plus streaming / stopped labels for assistant turns
 */
export default function ChatMessage({
  message,
  isLatest = false,
  disabled = false,
  onSuggestion,
  onEdit,
  onRegenerate,
  onFeedback,
  onBookingEdit,
  onBookingConfirmed,
  feedbackPending = false,
}) {
  const [copyState, setCopyState] = useState("idle"); // "idle" | "copied" | "error"
  const [isEditing, setIsEditing] = useState(false);
  const [editText, setEditText] = useState("");
  const [editSubmitting, setEditSubmitting] = useState(false);
  const [reasonOpen, setReasonOpen] = useState(false);
  const [reasonText, setReasonText] = useState("");
  const copyTimerRef = useRef(null);

  useEffect(
    () => () => {
      if (copyTimerRef.current) clearTimeout(copyTimerRef.current);
    },
    []
  );

  if (!message) return null;

  const content = String(message.content || "");
  const timestamp = formatMessageTime(message.at);
  const dateTime = isoTime(message.at);

  const handleCopy = async () => {
    if (!content) return;
    try {
      await copyTextToClipboard(content);
      setCopyState("copied");
    } catch {
      setCopyState("error");
    }
    if (copyTimerRef.current) clearTimeout(copyTimerRef.current);
    copyTimerRef.current = setTimeout(() => setCopyState("idle"), 1800);
  };

  const copyLabel =
    copyState === "copied" ? "Copied" : copyState === "error" ? "Copy failed" : null;

  const copyButton = (extraClassName = "") => (
    <button
      type="button"
      onClick={handleCopy}
      disabled={!content}
      className={`${ACTION_BUTTON_CLASS} ${copyState === "copied" ? "text-[#741D27]" : ""} ${extraClassName}`}
      aria-label="Copy message"
      title="Copy message"
      data-testid="ai-copy-button"
      data-copy-state={copyState}
    >
      {copyState === "copied" ? (
        <Check className="h-3.5 w-3.5" aria-hidden="true" />
      ) : (
        <Copy className="h-3.5 w-3.5" aria-hidden="true" />
      )}
      {copyLabel && (
        <span role="status" className="text-[10.5px] font-semibold">
          {copyLabel}
        </span>
      )}
    </button>
  );

  const timestampNode = (extraClassName = "") =>
    timestamp ? (
      <time
        dateTime={dateTime}
        className={`text-[10.5px] tabular-nums text-[#8A7F82] ${extraClassName}`}
        data-testid="ai-message-time"
      >
        {timestamp}
      </time>
    ) : null;

  /* ----------------------------- user bubble ----------------------------- */
  if (message.role === "user") {
    const canEdit = Boolean(message.serverId) && typeof onEdit === "function";

    const startEdit = () => {
      if (disabled || editSubmitting) return;
      setEditText(content);
      setIsEditing(true);
    };
    const cancelEdit = () => {
      if (editSubmitting) return;
      setIsEditing(false);
      setEditText("");
    };
    const submitEdit = async () => {
      const text = editText.trim();
      if (!text || disabled || editSubmitting) return;
      setEditSubmitting(true);
      let ok = false;
      try {
        ok = await onEdit(message, text);
      } catch {
        ok = false;
      }
      setEditSubmitting(false);
      if (ok) {
        setIsEditing(false);
        setEditText("");
      }
    };

    return (
      <div
        className="ai-message-enter flex flex-col items-end gap-1.5"
        data-testid="ai-user-message"
      >
        {isEditing ? (
          <div className="w-full max-w-[94%] rounded-2xl border border-[#741D27]/25 bg-[#FFFCF8] p-2.5 shadow-[0_2px_10px_-6px_rgba(37,33,38,0.2)]">
            <label htmlFor={`ai-edit-${message.id || "user"}`} className="sr-only">
              Edit message
            </label>
            <textarea
              id={`ai-edit-${message.id || "user"}`}
              data-testid="ai-edit-input"
              value={editText}
              onChange={(event) =>
                setEditText(event.target.value.slice(0, AI_MAX_MESSAGE_LENGTH))
              }
              onKeyDown={(event) => {
                if (event.key === "Enter" && !event.shiftKey) {
                  event.preventDefault();
                  submitEdit();
                } else if (event.key === "Escape") {
                  event.preventDefault();
                  cancelEdit();
                }
              }}
              rows={3}
              autoFocus
              disabled={disabled || editSubmitting}
              maxLength={AI_MAX_MESSAGE_LENGTH}
              className={`${FIELD_CLASS} max-h-40`}
            />
            <div className="mt-2 flex items-center justify-between gap-2">
              <span className="pl-0.5 text-[10.5px] text-[#7A6F72]">
                Later messages will be replaced.
              </span>
              <div className="flex shrink-0 gap-1.5">
                <button
                  type="button"
                  onClick={cancelEdit}
                  disabled={disabled || editSubmitting}
                  className={SECONDARY_BUTTON_CLASS}
                  data-testid="ai-edit-cancel"
                >
                  Cancel
                </button>
                <button
                  type="button"
                  onClick={submitEdit}
                  disabled={disabled || editSubmitting || !editText.trim()}
                  className={PRIMARY_BUTTON_CLASS}
                  data-testid="ai-edit-save"
                >
                  Save
                </button>
              </div>
            </div>
          </div>
        ) : (
          <div
            className={`max-w-[86%] whitespace-pre-line break-words rounded-2xl rounded-br-md px-4 py-2.5 text-[13.5px] leading-relaxed shadow-[0_4px_14px_-6px_rgba(116,29,39,0.45)] ${
              message.failed ? "bg-[#741D27]/70 text-white" : "bg-[#741D27] text-white"
            }`}
          >
            {Array.isArray(message.attachments) && message.attachments.length > 0 && (
              <div className="mb-1.5 flex flex-wrap gap-1.5" data-testid="ai-user-attachments">
                {message.attachments.map((att, idx) => (
                  <span
                    key={`${att?.restaurant_id || idx}`}
                    className="inline-flex items-center gap-1.5 rounded-full bg-white/15 px-2.5 py-0.5 text-[11px] font-medium text-white backdrop-blur-sm"
                  >
                    {att?.image && (
                      <img src={att.image} alt="" className="h-3.5 w-3.5 rounded-full object-cover" />
                    )}
                    <span className="max-w-[160px] truncate">
                      {att?.restaurant_name || "Restaurant"}
                    </span>
                  </span>
                ))}
              </div>
            )}
            {message.content}
          </div>
        )}

        {!isEditing && (
          <div
            className="flex items-center gap-0.5 pr-0.5"
            data-testid="ai-user-message-actions"
          >
            {timestampNode()}
            {copyButton()}
            {canEdit && (
              <button
                type="button"
                onClick={startEdit}
                disabled={disabled || editSubmitting}
                className={ACTION_BUTTON_CLASS}
                aria-label="Edit message"
                title="Edit message"
                data-testid="ai-edit-button"
              >
                <Pencil className="h-3.5 w-3.5" aria-hidden="true" />
              </button>
            )}
          </div>
        )}

        {message.failed && (
          <span className="inline-flex items-center gap-1 pr-1 text-[11px] font-medium text-[#A52A35]">
            <AlertCircle className="h-3 w-3" aria-hidden="true" />
            Not sent
          </span>
        )}
      </div>
    );
  }

  /* -------------------------- assistant message -------------------------- */
  const responseType = message.responseType || null;
  const recommendations = Array.isArray(message.recommendations) ? message.recommendations : [];
  const menuItems = Array.isArray(message.menuItems) ? message.menuItems : [];
  const tables = Array.isArray(message.tables) ? message.tables : [];
  const timings = message.timings && typeof message.timings === "object" ? message.timings : null;
  const availability =
    message.availability && typeof message.availability === "object" ? message.availability : null;
  const bookingSummary =
    message.bookingSummary && typeof message.bookingSummary === "object"
      ? message.bookingSummary
      : null;

  const showRestaurants =
    responseType === "restaurant" ||
    (!responseType &&
      recommendations.length > 0 &&
      menuItems.length === 0 &&
      tables.length === 0 &&
      !timings &&
      !bookingSummary);
  const showMenu = responseType === "menu" || (!responseType && menuItems.length > 0);
  const showTables =
    responseType === "table" ||
    responseType === "availability" ||
    (!responseType && tables.length > 0);
  const showTimings = responseType === "timings" || (!responseType && Boolean(timings));
  const showAvailability = responseType === "availability" && Boolean(availability);
  const showBookingSummary =
    responseType === "booking_summary" || (!responseType && Boolean(bookingSummary));
  const suggestions =
    isLatest && !disabled && Array.isArray(message.followUpSuggestions)
      ? message.followUpSuggestions.filter((s) => typeof s === "string" && s.trim()).slice(0, 4)
      : [];

  const persisted = Boolean(message.serverId) && !message.streaming && !message.stopped;
  const canRegenerate = persisted && typeof onRegenerate === "function";
  const canFeedback = persisted && typeof onFeedback === "function";
  const rating = message.feedback?.rating === "up" || message.feedback?.rating === "down"
    ? message.feedback.rating
    : null;
  const feedbackBusy = disabled || feedbackPending;
  const savedReason =
    typeof message.feedback?.reason === "string" && message.feedback.reason.trim()
      ? message.feedback.reason.trim()
      : "";

  const openReasonEditor = () => {
    if (feedbackBusy) return;
    setReasonText(savedReason);
    setReasonOpen(true);
  };
  const closeReasonEditor = () => {
    if (feedbackPending) return;
    setReasonOpen(false);
  };
  const submitReason = async () => {
    const reason = reasonText.trim();
    if (!reason || feedbackBusy) return;
    let ok = false;
    try {
      ok = await onFeedback(message, "down", reason);
    } catch {
      ok = false;
    }
    if (ok) setReasonOpen(false);
  };

  return (
    <div
      className="ai-message-enter flex items-start gap-2.5"
      data-testid="ai-assistant-message"
    >
      <AiAssistantLogo size="xs" className="mt-0.5" />

      <div className="min-w-0 flex-1 space-y-2.5">
        <div className="max-w-[94%] rounded-2xl rounded-tl-md border border-[#E9DDCB] bg-[#FFFCF8] px-4 py-3 text-[#252126] shadow-[0_1px_2px_rgba(37,33,38,0.04)]">
          {content ? (
            <AiMarkdown content={message.content} />
          ) : message.streaming ? (
            <span className="text-[13px] leading-relaxed text-[#7A6F72]">Thinking…</span>
          ) : null}

          {message.streaming && (
            <span
              className="ai-stream-caret ml-0.5 inline-block h-3.5 w-[2px] translate-y-0.5 rounded-full bg-[#741D27] align-middle"
              aria-hidden="true"
              data-testid="ai-stream-caret"
            />
          )}

          {message.followUpQuestion && (
            <p className="mt-3 flex items-start gap-2 border-t border-[#E9DDCB]/80 pt-2.5 text-xs font-medium leading-relaxed text-[#6E6367]">
              <CornerDownRight
                className="mt-0.5 h-3.5 w-3.5 shrink-0 text-[#A52A35]"
                aria-hidden="true"
              />
              <span>{message.followUpQuestion}</span>
            </p>
          )}
        </div>

        <div
          className="flex flex-wrap items-center gap-0.5 px-0.5"
          data-testid="ai-assistant-message-actions"
        >
          {message.streaming && (
            <span
              className="mr-1 inline-flex items-center gap-1.5 rounded-full border border-[#C6A36A]/40 bg-[#C6A36A]/10 px-2.5 py-1 text-[10px] font-semibold text-[#741D27]"
              data-testid="ai-message-streaming"
            >
              <span
                className="h-1.5 w-1.5 animate-pulse rounded-full bg-[#C6A36A]"
                aria-hidden="true"
              />
              Generating…
            </span>
          )}
          {message.stopped && (
            <span
              className="mr-1 inline-flex items-center rounded-full border border-[#E9DDCB] bg-[#E9DDCB]/50 px-2.5 py-1 text-[10px] font-semibold text-[#6E6367]"
              title="Response stopped — this partial reply was not saved to history"
              data-testid="ai-message-stopped"
            >
              Stopped
            </span>
          )}
          {!message.streaming && copyButton()}
          {canRegenerate && (
            <button
              type="button"
              onClick={() => onRegenerate(message)}
              disabled={disabled}
              className={ACTION_BUTTON_CLASS}
              aria-label="Regenerate reply"
              title="Regenerate reply"
              data-testid="ai-regenerate-button"
            >
              <RotateCcw className="h-3.5 w-3.5" aria-hidden="true" />
            </button>
          )}
          {canFeedback && (
            <>
              <button
                type="button"
                onClick={() => {
                  if (feedbackBusy) return;
                  setReasonOpen(false);
                  onFeedback(message, "up");
                }}
                disabled={feedbackBusy}
                aria-label="Helpful response"
                aria-pressed={rating === "up"}
                title="Helpful"
                className={`${ACTION_BUTTON_CLASS} ${rating === "up" ? ACTIVE_BUTTON_CLASS : ""}`}
                data-testid="ai-feedback-up"
              >
                <ThumbsUp
                  className={`h-3.5 w-3.5 ${rating === "up" ? "fill-current" : ""}`}
                  aria-hidden="true"
                />
              </button>
              <button
                type="button"
                onClick={() => {
                  if (feedbackBusy) return;
                  onFeedback(message, "down");
                }}
                disabled={feedbackBusy}
                aria-label="Not a helpful response"
                aria-pressed={rating === "down"}
                title="Not helpful"
                className={`${ACTION_BUTTON_CLASS} ${rating === "down" ? ACTIVE_BUTTON_CLASS : ""}`}
                data-testid="ai-feedback-down"
              >
                <ThumbsDown
                  className={`h-3.5 w-3.5 ${rating === "down" ? "fill-current" : ""}`}
                  aria-hidden="true"
                />
              </button>
            </>
          )}
          {timestampNode("ml-1")}
        </div>

        {canFeedback && rating === "down" && (
          <div className="px-0.5" data-testid="ai-feedback-reason">
            {reasonOpen ? (
              <div className="rounded-2xl border border-[#E9DDCB] bg-[#FFFCF8] p-3 shadow-[0_2px_10px_-6px_rgba(37,33,38,0.2)]">
                <label
                  htmlFor={`ai-feedback-reason-${message.id || "assistant"}`}
                  className="sr-only"
                >
                  What was wrong with this response?
                </label>
                <textarea
                  id={`ai-feedback-reason-${message.id || "assistant"}`}
                  data-testid="ai-feedback-reason-input"
                  value={reasonText}
                  onChange={(event) => setReasonText(event.target.value.slice(0, 300))}
                  onKeyDown={(event) => {
                    if (event.key === "Enter" && !event.shiftKey) {
                      event.preventDefault();
                      submitReason();
                    } else if (event.key === "Escape") {
                      event.preventDefault();
                      closeReasonEditor();
                    }
                  }}
                  rows={2}
                  autoFocus
                  disabled={feedbackPending}
                  maxLength={300}
                  placeholder="Tell us what went wrong (optional)"
                  className={`${FIELD_CLASS} max-h-28 text-xs`}
                />
                <div className="mt-2 flex items-center justify-end gap-1.5">
                  <button
                    type="button"
                    onClick={closeReasonEditor}
                    disabled={feedbackPending}
                    className={SECONDARY_BUTTON_CLASS}
                    data-testid="ai-feedback-reason-cancel"
                  >
                    Cancel
                  </button>
                  <button
                    type="button"
                    onClick={submitReason}
                    disabled={feedbackBusy || !reasonText.trim()}
                    className={PRIMARY_BUTTON_CLASS}
                    data-testid="ai-feedback-reason-submit"
                  >
                    Submit
                  </button>
                </div>
              </div>
            ) : (
              <div className="flex items-center gap-1.5">
                <button
                  type="button"
                  onClick={openReasonEditor}
                  disabled={feedbackBusy}
                  className="inline-flex items-center gap-1 rounded-full px-2 py-1 text-[10.5px] font-medium text-[#741D27] transition-colors hover:bg-[#741D27]/[0.06] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#741D27]/30 disabled:cursor-not-allowed disabled:opacity-40"
                  data-testid="ai-feedback-reason-open"
                >
                  <Pencil className="h-3 w-3" aria-hidden="true" />
                  {savedReason ? "Edit reason" : "Add a reason"}
                </button>
                {savedReason && (
                  <span
                    className="truncate text-[10.5px] text-[#7A6F72]"
                    title={savedReason}
                    data-testid="ai-feedback-reason-text"
                  >
                    “{savedReason}”
                  </span>
                )}
              </div>
            )}
          </div>
        )}

        {showRestaurants && recommendations.length > 0 && (
          <div className="space-y-2.5" data-testid="ai-recommendations">
            {recommendations.map((rec, index) => (
              <AiRecommendationCard
                key={`${rec?.restaurant_id || rec?.name || "rec"}-${index}`}
                recommendation={rec}
                index={index}
              />
            ))}
          </div>
        )}

        {showMenu && menuItems.length > 0 && (
          <div className="space-y-2" data-testid="ai-menu-items">
            {menuItems.map((item, index) => (
              <AiMenuItemCard
                key={`${item?.item_id || item?.name || "menu"}-${index}`}
                item={item}
              />
            ))}
          </div>
        )}

        {showAvailability && availability && (
          <AiAvailabilityCard availability={availability} />
        )}

        {showBookingSummary && bookingSummary && (
          <AiBookingSummaryCard
            summary={bookingSummary}
            disabled={disabled}
            onEditDetails={onBookingEdit}
            onBookingConfirmed={onBookingConfirmed}
          />
        )}

        {showTimings && timings && (
          <AiTimingsCard timings={timings} />
        )}

        {showTables && tables.length > 0 && (
          <div className="space-y-2" data-testid="ai-tables">
            {tables.map((table, index) => (
              <AiTableCard
                key={`${table?.table_id || table?.name || "table"}-${index}`}
                table={table}
                availability={availability}
              />
            ))}
          </div>
        )}

        {suggestions.length > 0 && (
          <div className="flex flex-wrap gap-1.5" data-testid="ai-follow-up-suggestions">
            {suggestions.map((suggestion, i) => (
              <button
                key={`${suggestion}-${i}`}
                type="button"
                onClick={() => onSuggestion?.(suggestion)}
                disabled={disabled}
                className="rounded-full border border-[#741D27]/20 bg-[#FFFCF8] px-3 py-1.5 text-[11.5px] font-medium text-[#741D27] shadow-[0_1px_2px_rgba(37,33,38,0.03)] transition-all duration-200 hover:-translate-y-0.5 hover:border-[#741D27]/40 hover:bg-[#741D27]/[0.06] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#741D27]/30 focus-visible:ring-offset-1 focus-visible:ring-offset-[#F8F3EB] disabled:cursor-not-allowed disabled:opacity-50"
              >
                {suggestion}
              </button>
            ))}
          </div>
        )}
      </div>
    </div>
  );
}

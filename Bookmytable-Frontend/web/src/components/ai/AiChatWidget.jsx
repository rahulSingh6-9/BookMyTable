import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { Link } from "react-router-dom";
import { AnimatePresence, motion } from "framer-motion";
import {
  X,
  Plus,
  History,
  ArrowLeft,
  Send,
  Trash2,
  Clock,
  LogIn,
  Loader2,
  MessageSquareText,
  RefreshCw,
  AlertCircle,
  Square,
  Search,
  Pencil,
  Check,
  MoreVertical,
  Heart,
  Wallet,
  Star,
  CalendarCheck,
  UtensilsCrossed,
  Sparkles,
  ShieldCheck,
} from "lucide-react";
import { useAuth } from "@/context/AuthContext";
import { useDroppable } from "@dnd-kit/react";
import { useAiChatContext } from "@/context/AiChatContext";
import aiAssistantLogo from "@/assets/ai-assistant-logo.png";
import useAiChat from "@/hooks/useAiChat";
import AiAssistantLogo from "./AiAssistantLogo";
import ChatMessage from "./ChatMessage";
import TypingIndicator from "./TypingIndicator";
import { AI_MAX_MESSAGE_LENGTH, AI_SUGGESTED_PROMPTS } from "@/services/aiChat.service";

// Small Lucide icon per suggested prompt. Keyed by the exact prompt strings so
// the prompts themselves stay owned by the AI service.
const PROMPT_ICONS = {
  "Find a romantic Italian dinner in Jaipur": Heart,
  "Best budget-friendly places in Kota": Wallet,
  "Recommend something based on my taste": Sparkles,
  "Show me top-rated restaurants in Mumbai": Star,
  "Check table availability for 4 this Friday": CalendarCheck,
  "Help me book a table for two tonight": UtensilsCrossed,
};

const HEADER_ICON_BUTTON =
  "relative flex h-9 w-9 items-center justify-center rounded-full text-[#6E6367] transition-colors hover:bg-[#E9DDCB]/60 hover:text-[#741D27] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#741D27]/30 focus-visible:ring-offset-1 focus-visible:ring-offset-[#F8F3EB] disabled:cursor-not-allowed disabled:opacity-40";

const formatHistoryTime = (value) => {
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return "";
  const now = new Date();
  const sameDay =
    date.getDate() === now.getDate() &&
    date.getMonth() === now.getMonth() &&
    date.getFullYear() === now.getFullYear();
  try {
    if (sameDay) {
      return date.toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
    }
    return date.toLocaleDateString([], { day: "numeric", month: "short" });
  } catch {
    return date.toISOString().slice(0, 10);
  }
};

/**
 * Global AI Restaurant Discovery chat widget.
 * Renders a floating launcher on public pages and a responsive panel
 * (full-screen on mobile, side panel on desktop) styled as a premium
 * BookMyTable dining concierge.
 */
export default function AiChatWidget() {
  const { isLoggedIn } = useAuth();
  const ctx = useAiChatContext();
  // Fall back to local hook state only when rendered outside AiChatProvider (e.g. unit tests)
  const localChat = useAiChat();
  const chat = ctx || localChat;

  const {
    isOpen,
    view,
    userId,
    conversationId,
    messages,
    isSending,
    isStreaming,
    streamStatus,
    error,
    lastFailedMessage,
    history,
    historyQuery,
    historyLoading,
    historyBusyId,
    historyError,
    isLoadingConversation,
    pendingFeedback,
    openChat,
    closeChat,
    toggleChat,
    openHistoryView,
    openChatView,
    newConversation,
    sendMessage,
    stopStreaming,
    retryLastMessage,
    dismissError,
    openConversation,
    deleteConversation,
    renameConversation,
    searchHistory,
    editMessage,
    regenerateMessage,
    sendFeedback,
  } = chat;

  const [localDraft, setLocalDraft] = useState("");
  const draft = ctx ? ctx.draft : localDraft;
  const setDraft = ctx ? ctx.setDraft : setLocalDraft;
  const attachments = ctx ? ctx.attachments : [];
  const removeAttachment = ctx ? ctx.removeAttachment : () => {};
  const clearAttachments = ctx ? ctx.clearAttachments : () => {};
  const isDraggingRestaurant = Boolean(ctx?.activeDragRestaurant);

  const { ref: dropzoneRef, isDropTarget } = useDroppable({
    id: "ai-chat-composer-dropzone",
  });

  const [renamingId, setRenamingId] = useState(null);
  const [renameDraft, setRenameDraft] = useState("");
  const [confirmDeleteId, setConfirmDeleteId] = useState(null);
  const [openMenuId, setOpenMenuId] = useState(null);
  const scrollRef = useRef(null);
  const inputRef = useRef(null);

  const canChat = Boolean(isLoggedIn && userId);
  const trimmedDraft = draft.trim();
  const canSend = canChat && !isSending && trimmedDraft.length > 0 && view === "chat";

  // Open via a custom event (`bmt:ai-chat-open`) so other surfaces can act as
  // an entry point without prop drilling.
  useEffect(() => {
    const handler = () => openChat();
    window.addEventListener("bmt:ai-chat-open", handler);
    return () => window.removeEventListener("bmt:ai-chat-open", handler);
  }, [openChat]);

  // Escape closes an open history menu first, otherwise closes the panel.
  useEffect(() => {
    if (!isOpen) return undefined;
    const onKey = (event) => {
      if (event.key === "Escape") {
        if (openMenuId) {
          event.stopPropagation();
          setOpenMenuId(null);
          return;
        }
        closeChat();
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [isOpen, openMenuId, closeChat]);

  // Close the conversation actions menu when clicking outside of it.
  useEffect(() => {
    if (!openMenuId) return undefined;
    const handleOutsideClick = (event) => {
      const target = event.target;
      if (target instanceof Element && target.closest("[data-ai-history-menu-root]")) {
        return;
      }
      setOpenMenuId(null);
    };
    document.addEventListener("mousedown", handleOutsideClick);
    document.addEventListener("touchstart", handleOutsideClick);
    return () => {
      document.removeEventListener("mousedown", handleOutsideClick);
      document.removeEventListener("touchstart", handleOutsideClick);
    };
  }, [openMenuId]);

  useEffect(() => {
    if (view !== "history") setOpenMenuId(null);
  }, [view]);

  // Lock background scrolling behind the full-screen mobile panel.
  useEffect(() => {
    if (!isOpen || typeof window === "undefined") return undefined;
    const isMobile =
      window.matchMedia?.("(max-width: 639px)")?.matches ??
      (typeof window.innerWidth === "number" ? window.innerWidth < 640 : false);
    if (!isMobile) return undefined;
    const previous = document.body.style.overflow;
    document.body.style.overflow = "hidden";
    return () => {
      document.body.style.overflow = previous;
    };
  }, [isOpen]);

  // Restore saved scroll position when reopening after route navigation,
  // otherwise keep scrolled to the newest message / typing indicator.
  const prevOpenRef = useRef(false);
  useEffect(() => {
    if (!isOpen || view !== "chat") {
      prevOpenRef.current = false;
      return;
    }
    const el = scrollRef.current;
    if (!el) return;
    if (!prevOpenRef.current && ctx?.scrollTopRef?.current > 0) {
      el.scrollTop = ctx.scrollTopRef.current;
    } else {
      el.scrollTop = el.scrollHeight;
    }
    prevOpenRef.current = true;
  }, [isOpen, view, messages, isSending, ctx]);

  // Focus the composer when the chat opens on desktop.
  useEffect(() => {
    if (isOpen && view === "chat" && canChat) {
      const id = window.setTimeout(() => inputRef.current?.focus?.(), 180);
      return () => window.clearTimeout(id);
    }
    return undefined;
  }, [isOpen, view, canChat]);

  const resizeInput = useCallback(() => {
    const el = inputRef.current;
    if (!el) return;
    el.style.height = "auto";
    el.style.height = `${Math.min(el.scrollHeight, 112)}px`;
  }, []);

  const submitText = useCallback(
    (raw) => {
      const text = String(raw ?? "").trim();
      if (!text || !canChat || isSending) return;
      const currentAttachments = attachments.slice(0, 3);
      setDraft("");
      if (currentAttachments.length > 0) clearAttachments();
      if (inputRef.current) inputRef.current.style.height = "auto";
      sendMessage(text, currentAttachments.length > 0 ? { attachments: currentAttachments } : undefined);
    },
    [canChat, isSending, sendMessage, attachments, clearAttachments, setDraft]
  );

  const handleSubmit = (event) => {
    event.preventDefault();
    submitText(draft);
  };

  const handleComposerKeyDown = (event) => {
    if (event.key === "Enter" && !event.shiftKey) {
      event.preventDefault();
      submitText(draft);
    }
  };

  const handleNewConversation = () => {
    if (isSending) return;
    newConversation();
    setRenamingId(null);
    setRenameDraft("");
    setConfirmDeleteId(null);
    setOpenMenuId(null);
    setDraft("");
    if (inputRef.current) inputRef.current.style.height = "auto";
  };

  // Stopping a stream aborts the request but keeps the prompt recoverable:
  // whatever the user submitted is put back into the composer (unless they
  // already started typing something new).
  const handleStopStreaming = useCallback(() => {
    stopStreaming();
    const lastUserMessage = [...messages].reverse().find((item) => item.role === "user");
    const submitted = String(lastUserMessage?.content || "").trim();
    if (!submitted) return;
    setDraft((current) => (current.trim() ? current : submitted.slice(0, AI_MAX_MESSAGE_LENGTH)));
    window.setTimeout(() => {
      resizeInput();
      inputRef.current?.focus?.();
    }, 0);
  }, [messages, resizeInput, stopStreaming]);

  const startRename = (entry) => {
    setOpenMenuId(null);
    setConfirmDeleteId(null);
    setRenamingId(entry.conversationId);
    setRenameDraft(entry.title || "");
  };

  const cancelRename = () => {
    if (historyBusyId) return;
    setRenamingId(null);
    setRenameDraft("");
  };

  const submitRename = async (event, conversationIdToRename) => {
    event.preventDefault();
    const title = renameDraft.trim();
    if (!title || historyBusyId) return;
    const ok = await renameConversation(conversationIdToRename, title);
    if (ok) {
      setRenamingId(null);
      setRenameDraft("");
    }
  };

  const confirmDelete = async (conversationIdToDelete) => {
    if (historyBusyId) return;
    await deleteConversation(conversationIdToDelete);
    setConfirmDeleteId((current) =>
      current === conversationIdToDelete ? null : current
    );
    setRenamingId((current) => (current === conversationIdToDelete ? null : current));
  };

  const lastAssistantIndex = useMemo(() => {
    for (let i = messages.length - 1; i >= 0; i -= 1) {
      if (messages[i]?.role === "assistant") return i;
    }
    return -1;
  }, [messages]);

  const showEmptyState = canChat && view === "chat" && messages.length === 0 && !isSending;

  return (
    <>
      {/* Floating launcher — renders the transparent logo directly on the pill (no circular disc). */}
      <AnimatePresence>
        {!isOpen && (
          <motion.button
            ref={dropzoneRef}
            key="ai-launcher"
            type="button"
            onClick={toggleChat}
            initial={{ opacity: 0, scale: 0.85, y: 12 }}
            animate={{ opacity: 1, scale: isDropTarget ? 1.08 : 1, y: 0 }}
            exit={{ opacity: 0, scale: 0.85, y: 12 }}
            transition={{ duration: 0.18 }}
            className={`group fixed bottom-5 right-5 z-[60] inline-flex items-center gap-2 rounded-full border bg-[#741D27] py-2.5 pl-3 pr-4 text-[14.5px] font-semibold text-[#F8F3EB] shadow-[0_14px_34px_-12px_rgba(37,33,38,0.55),0_6px_16px_-8px_rgba(116,29,39,0.5)] transition-all duration-200 hover:-translate-y-0.5 hover:bg-[#A52A35] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#741D27]/40 focus-visible:ring-offset-2 sm:bottom-6 sm:right-6 ${
              isDropTarget
                ? "border-[#F8F3EB] ring-4 ring-[#C6A36A]/70"
                : isDraggingRestaurant
                ? "border-[#C6A36A] ring-2 ring-[#C6A36A]/50"
                : "border-[#C6A36A]/35"
            }`}
            aria-label="Open Table Assistant — AI restaurant finder"
            data-testid="ai-chat-launcher"
          >
            <span className="relative flex h-9 w-9 shrink-0 items-center justify-center">
              <img
                src={aiAssistantLogo}
                alt=""
                aria-hidden="true"
                draggable={false}
                className="h-9 w-9 object-contain drop-shadow-[0_1px_1px_rgba(65,4,10,0.35)]"
                data-testid="ai-assistant-logo"
              />
              <span
                className="absolute -right-0.5 -top-0.5 h-2.5 w-2.5 rounded-full bg-emerald-400 ring-2 ring-[#741D27] transition-colors group-hover:ring-[#A52A35]"
                aria-hidden="true"
                data-testid="ai-status-dot"
              />
            </span>
            <span>{isDraggingRestaurant ? "Drop to ask AI" : "Ask AI"}</span>
          </motion.button>
        )}
      </AnimatePresence>

      {/* Panel */}
      <AnimatePresence>
        {isOpen && (
          <motion.div
            key="ai-panel-root"
            initial={{ opacity: 0 }}
            animate={{ opacity: 1 }}
            exit={{ opacity: 0 }}
            transition={{ duration: 0.16 }}
            className="fixed inset-x-0 bottom-0 top-[68px] z-[70] sm:inset-auto sm:bottom-6 sm:right-6 sm:top-[84px] sm:flex sm:items-end sm:justify-end"
          >
            <motion.section
              role="dialog"
              aria-modal="true"
              aria-label="Table Assistant"
              data-testid="ai-chat-panel"
              initial={{ opacity: 0, y: 18, scale: 0.98 }}
              animate={{ opacity: 1, y: 0, scale: 1 }}
              exit={{ opacity: 0, y: 18, scale: 0.98 }}
              transition={{ duration: 0.22, ease: "easeOut" }}
              className="relative flex h-full w-full flex-col overflow-hidden bg-[#F8F3EB] font-sans text-[#252126] sm:h-[min(740px,100%)] sm:w-[430px] sm:rounded-[28px] sm:border sm:border-[#E9DDCB] sm:shadow-[0_28px_70px_-24px_rgba(37,33,38,0.45),0_10px_28px_-16px_rgba(116,29,39,0.22)] md:w-[440px]"
            >
              {/* Subtle champagne-gold hairline at the top of the panel */}
              <div
                className="pointer-events-none absolute inset-x-8 top-0 z-20 h-px bg-[#C6A36A]/60"
                aria-hidden="true"
              />

              {/* Header */}
              <header className="relative z-10 flex shrink-0 items-center gap-2.5 border-b border-[#E9DDCB] bg-[#F8F3EB]/95 px-3 py-3 backdrop-blur sm:px-4">
                {view === "history" ? (
                  <button
                    type="button"
                    onClick={openChatView}
                    className={HEADER_ICON_BUTTON}
                    aria-label="Back to chat"
                  >
                    <ArrowLeft className="h-4 w-4" aria-hidden="true" />
                  </button>
                ) : (
                  <AiAssistantLogo size="md" />
                )}

                <div className="min-w-0 flex-1">
                  <div className="flex items-center gap-1.5">
                    <h3 className="truncate font-serif text-[17px] font-semibold leading-tight tracking-[-0.01em] text-[#252126]">
                      {view === "history" ? "Conversation history" : "Table Assistant"}
                    </h3>
                    {view !== "history" && (
                      <span
                        className="inline-flex shrink-0 items-center rounded-full border border-[#C6A36A]/50 bg-[#C6A36A]/15 px-1.5 py-[2px] text-[9px] font-bold uppercase leading-none tracking-[0.08em] text-[#741D27]"
                        data-testid="ai-ai-badge"
                      >
                        AI
                      </span>
                    )}
                  </div>
                  <p className="mt-1 truncate text-[11px] leading-none text-[#6E6367]">
                    {view === "history"
                      ? `${history.length} saved conversation${history.length === 1 ? "" : "s"}`
                      : "Your Personal Dining Concierge"}
                  </p>
                </div>

                <div className="flex items-center gap-0.5">
                  {view === "chat" ? (
                    <>
                      <button
                        type="button"
                        onClick={openHistoryView}
                        disabled={!canChat}
                        className={HEADER_ICON_BUTTON}
                        aria-label="Conversation history"
                        title="Conversation history"
                        data-testid="ai-history-toggle"
                      >
                        <History className="h-4 w-4" aria-hidden="true" />
                        {history.length > 0 && (
                          <span className="absolute -right-0.5 -top-0.5 flex h-4 min-w-4 items-center justify-center rounded-full bg-[#741D27] px-1 text-[9px] font-bold leading-none text-[#F8F3EB] ring-2 ring-[#F8F3EB]">
                            {history.length > 9 ? "9+" : history.length}
                          </span>
                        )}
                      </button>
                      <button
                        type="button"
                        onClick={handleNewConversation}
                        disabled={isSending || !canChat}
                        className={HEADER_ICON_BUTTON}
                        aria-label="New conversation"
                        title="New conversation"
                        data-testid="ai-new-conversation"
                      >
                        <Plus className="h-4 w-4" aria-hidden="true" />
                      </button>
                    </>
                  ) : (
                    <button
                      type="button"
                      onClick={handleNewConversation}
                      disabled={isSending}
                      className="inline-flex h-9 shrink-0 items-center gap-1.5 rounded-full border border-[#E9DDCB] bg-[#FFFCF8] px-2.5 text-[11.5px] font-semibold text-[#741D27] transition-colors hover:border-[#741D27]/30 hover:bg-[#741D27]/[0.05] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#741D27]/30 focus-visible:ring-offset-1 focus-visible:ring-offset-[#F8F3EB] disabled:cursor-not-allowed disabled:opacity-40"
                      title="New conversation"
                    >
                      <Plus className="h-3.5 w-3.5" aria-hidden="true" />
                      New chat
                    </button>
                  )}
                  <button
                    type="button"
                    onClick={closeChat}
                    className={HEADER_ICON_BUTTON}
                    aria-label="Close assistant"
                    data-testid="ai-chat-close"
                  >
                    <X className="h-4 w-4" aria-hidden="true" />
                  </button>
                </div>
              </header>

              {/* Body */}
              {view === "history" ? (
                <div
                  className="ai-scrollbar flex-1 overflow-y-auto overscroll-contain bg-[#F8F3EB] px-4 py-4"
                  data-testid="ai-history-view"
                >
                  {historyError && (
                    <div
                      role="alert"
                      className="mb-3 flex items-start gap-2 rounded-2xl border border-[#A52A35]/20 bg-[#A52A35]/[0.06] px-3.5 py-2.5 text-xs text-[#741D27]"
                    >
                      <AlertCircle className="mt-0.5 h-3.5 w-3.5 shrink-0 text-[#A52A35]" aria-hidden="true" />
                      <span>{historyError}</span>
                    </div>
                  )}

                  <div className="relative mb-3.5">
                    <Search
                      className="pointer-events-none absolute left-3 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-[#C6A36A]"
                      aria-hidden="true"
                    />
                    <label htmlFor="ai-history-search" className="sr-only">
                      Search conversations
                    </label>
                    <input
                      id="ai-history-search"
                      type="search"
                      value={historyQuery}
                      onChange={(event) => searchHistory(event.target.value)}
                      placeholder="Search conversations"
                      maxLength={80}
                      autoComplete="off"
                      data-testid="ai-history-search"
                      className="block w-full rounded-2xl border border-[#E9DDCB] bg-[#FFFCF8] py-2.5 pl-9 pr-9 text-xs text-[#252126] shadow-[0_1px_2px_rgba(37,33,38,0.03)] placeholder:text-[#8A7F82] transition-[border-color,box-shadow] focus:border-[#741D27]/50 focus:outline-none focus:ring-2 focus:ring-[#741D27]/15"
                    />
                    {historyQuery && (
                      <button
                        type="button"
                        onClick={() => searchHistory("")}
                        aria-label="Clear search"
                        title="Clear search"
                        data-testid="ai-history-search-clear"
                        className="absolute right-2 top-1/2 flex h-7 w-7 -translate-y-1/2 items-center justify-center rounded-full text-[#7A6F72] transition-colors hover:bg-[#E9DDCB]/60 hover:text-[#741D27] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#741D27]/30"
                      >
                        <X className="h-3 w-3" aria-hidden="true" />
                      </button>
                    )}
                  </div>

                  {historyLoading && history.length === 0 ? (
                    <div
                      className="flex flex-col items-center justify-center px-6 py-14 text-center"
                      data-testid="ai-history-loading"
                    >
                      <Loader2 className="h-5 w-5 animate-spin text-[#741D27]" aria-hidden="true" />
                      <p className="mt-2.5 text-xs text-[#6E6367]">Loading conversations…</p>
                    </div>
                  ) : history.length === 0 ? (
                    historyQuery.trim() ? (
                      <div
                        className="flex flex-col items-center justify-center px-6 py-14 text-center"
                        data-testid="ai-history-empty"
                      >
                        <span className="flex h-14 w-14 items-center justify-center rounded-2xl bg-[#E9DDCB]/60 text-[#741D27]">
                          <Search className="h-5 w-5" aria-hidden="true" />
                        </span>
                        <p className="mt-3.5 font-serif text-lg font-semibold text-[#252126]">
                          No conversations found
                        </p>
                        <p className="mt-1.5 max-w-[260px] text-xs leading-relaxed text-[#6E6367]">
                          No saved chat matches “{historyQuery.trim()}”. Try a different search.
                        </p>
                        <button
                          type="button"
                          onClick={() => searchHistory("")}
                          className="mt-4 inline-flex items-center gap-1.5 rounded-full border border-[#E9DDCB] bg-[#FFFCF8] px-4 py-2 text-xs font-semibold text-[#741D27] shadow-[0_1px_2px_rgba(37,33,38,0.03)] transition-colors hover:border-[#741D27]/30 hover:bg-[#741D27]/[0.04] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#741D27]/30"
                        >
                          Clear search
                        </button>
                      </div>
                    ) : (
                      <div className="flex flex-col items-center justify-center px-6 py-14 text-center">
                        <span className="flex h-14 w-14 items-center justify-center rounded-2xl bg-[#E9DDCB]/60 text-[#741D27]">
                          <Clock className="h-5 w-5" aria-hidden="true" />
                        </span>
                        <p className="mt-3.5 font-serif text-lg font-semibold text-[#252126]">
                          No conversations yet
                        </p>
                        <p className="mt-1.5 max-w-[270px] text-xs leading-relaxed text-[#6E6367]">
                          Your recent chats will show up here so you can pick up right where you left off.
                        </p>
                        <button
                          type="button"
                          onClick={openChatView}
                          className="mt-4 inline-flex items-center gap-1.5 rounded-full bg-[#741D27] px-4 py-2 text-xs font-semibold text-[#F8F3EB] shadow-[0_6px_16px_-6px_rgba(116,29,39,0.55)] transition-colors hover:bg-[#A52A35] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#741D27]/30 focus-visible:ring-offset-2 focus-visible:ring-offset-[#F8F3EB]"
                        >
                          <MessageSquareText className="h-3.5 w-3.5" aria-hidden="true" />
                          Start a conversation
                        </button>
                      </div>
                    )
                  ) : (
                    <ul className="space-y-2.5" data-testid="ai-history-list">
                      {history.map((entry) => {
                        const busy = historyBusyId === entry.conversationId;
                        const isRenaming = renamingId === entry.conversationId;
                        const isConfirmingDelete = confirmDeleteId === entry.conversationId;
                        const isMenuOpen = openMenuId === entry.conversationId;
                        return (
                          <li
                            key={entry.conversationId}
                            className={`group relative rounded-2xl border p-2.5 shadow-[0_1px_2px_rgba(37,33,38,0.03)] transition-all duration-200 ${
                              isMenuOpen || isConfirmingDelete
                                ? "border-[#741D27]/30 bg-[#FFF9F3] shadow-[0_8px_20px_-12px_rgba(116,29,39,0.35)]"
                                : "border-[#E9DDCB] bg-[#FFFCF8] hover:border-[#741D27]/25 hover:bg-[#FFF9F3] hover:shadow-[0_8px_20px_-12px_rgba(37,33,38,0.22)]"
                            }`}
                            data-testid="ai-history-item"
                          >
                            {isRenaming ? (
                              <form
                                onSubmit={(event) => submitRename(event, entry.conversationId)}
                                className="space-y-2.5"
                              >
                                <label
                                  htmlFor={`ai-history-rename-${entry.conversationId}`}
                                  className="sr-only"
                                >
                                  Conversation title
                                </label>
                                <input
                                  id={`ai-history-rename-${entry.conversationId}`}
                                  type="text"
                                  value={renameDraft}
                                  onChange={(event) =>
                                    setRenameDraft(event.target.value.slice(0, 80))
                                  }
                                  onKeyDown={(event) => {
                                    if (event.key === "Escape") {
                                      event.preventDefault();
                                      cancelRename();
                                    }
                                  }}
                                  maxLength={80}
                                  autoFocus
                                  disabled={busy}
                                  data-testid="ai-history-rename-input"
                                  className="block w-full rounded-xl border border-[#E9DDCB] bg-[#F8F3EB] px-3 py-2 text-xs text-[#252126] shadow-sm placeholder:text-[#8A7F82] focus:border-[#741D27]/60 focus:outline-none focus:ring-2 focus:ring-[#741D27]/15 disabled:cursor-not-allowed disabled:opacity-60"
                                />
                                <div className="flex items-center justify-end gap-1.5">
                                  <button
                                    type="button"
                                    onClick={cancelRename}
                                    disabled={busy}
                                    data-testid="ai-history-rename-cancel"
                                    className="rounded-full border border-[#E9DDCB] bg-[#FFFCF8] px-3 py-1 text-[11px] font-semibold text-[#252126] transition-colors hover:border-[#741D27]/30 hover:bg-[#F8F3EB] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#741D27]/30 disabled:cursor-not-allowed disabled:opacity-50"
                                  >
                                    Cancel
                                  </button>
                                  <button
                                    type="submit"
                                    disabled={busy || !renameDraft.trim()}
                                    data-testid="ai-history-rename-save"
                                    className="inline-flex items-center gap-1 rounded-full bg-[#741D27] px-3 py-1 text-[11px] font-semibold text-[#F8F3EB] transition-colors hover:bg-[#A52A35] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#741D27]/30 disabled:cursor-not-allowed disabled:opacity-50"
                                  >
                                    {busy ? (
                                      <Loader2 className="h-3 w-3 animate-spin" aria-hidden="true" />
                                    ) : (
                                      <Check className="h-3 w-3" aria-hidden="true" />
                                    )}
                                    Save
                                  </button>
                                </div>
                              </form>
                            ) : (
                              <div className="flex items-center gap-2">
                                <button
                                  type="button"
                                  onClick={() => openConversation(entry.conversationId)}
                                  disabled={busy || isSending || isLoadingConversation}
                                  data-testid="ai-history-open"
                                  className="flex min-w-0 flex-1 items-center gap-2.5 rounded-xl text-left focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#741D27]/30 disabled:opacity-60"
                                >
                                  <span className="flex h-9 w-9 shrink-0 items-center justify-center rounded-xl bg-[#741D27]/[0.07] text-[#741D27]">
                                    {busy ? (
                                      <Loader2 className="h-4 w-4 animate-spin" aria-hidden="true" />
                                    ) : (
                                      <MessageSquareText className="h-4 w-4" aria-hidden="true" />
                                    )}
                                  </span>
                                  <span className="min-w-0 flex-1">
                                    <span className="block truncate text-[12.5px] font-semibold text-[#252126]">
                                      {entry.title}
                                    </span>
                                    <span className="mt-0.5 flex min-w-0 items-center gap-1 text-[10.5px] text-[#7A6F72]">
                                      <Clock className="h-2.5 w-2.5 shrink-0 text-[#C6A36A]" aria-hidden="true" />
                                      <span className="shrink-0">
                                        {formatHistoryTime(entry.updatedAt)}
                                      </span>
                                      {entry.preview && (
                                        <span className="truncate">· {entry.preview}</span>
                                      )}
                                    </span>
                                  </span>
                                </button>
                                <div
                                  className="relative shrink-0"
                                  data-ai-history-menu-root
                                >
                                  <button
                                    type="button"
                                    onClick={(event) => {
                                      event.stopPropagation();
                                      setOpenMenuId((current) =>
                                        current === entry.conversationId
                                          ? null
                                          : entry.conversationId
                                      );
                                    }}
                                    disabled={busy || isSending}
                                    className={`flex h-8 w-8 shrink-0 items-center justify-center rounded-full transition-colors hover:bg-[#E9DDCB]/60 hover:text-[#741D27] focus-visible:opacity-100 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#741D27]/30 disabled:cursor-not-allowed disabled:opacity-40 ${
                                      isMenuOpen
                                        ? "bg-[#E9DDCB]/60 text-[#741D27] opacity-100"
                                        : "text-[#7A6F72] opacity-100 sm:opacity-0 sm:group-hover:opacity-100"
                                    }`}
                                    aria-label={`Conversation actions: ${entry.title}`}
                                    aria-haspopup="menu"
                                    aria-expanded={isMenuOpen}
                                    title="More options"
                                    data-testid="ai-history-menu-button"
                                  >
                                    {busy ? (
                                      <Loader2 className="h-3.5 w-3.5 animate-spin" aria-hidden="true" />
                                    ) : (
                                      <MoreVertical className="h-4 w-4" aria-hidden="true" />
                                    )}
                                  </button>
                                  {isMenuOpen && (
                                    <div
                                      role="menu"
                                      aria-label={`Actions for ${entry.title}`}
                                      data-testid="ai-history-menu"
                                      onClick={(event) => event.stopPropagation()}
                                      className="absolute right-0 top-9 z-30 min-w-[146px] rounded-xl border border-[#E9DDCB] bg-[#FFFCF8] p-1 shadow-[0_14px_34px_-16px_rgba(37,33,38,0.45)]"
                                    >
                                      <button
                                        type="button"
                                        role="menuitem"
                                        onClick={() => startRename(entry)}
                                        disabled={busy || isSending}
                                        className="flex w-full items-center gap-2 rounded-lg px-2.5 py-1.5 text-left text-xs font-medium text-[#252126] transition-colors hover:bg-[#F8F3EB] focus-visible:bg-[#F8F3EB] focus-visible:outline-none disabled:cursor-not-allowed disabled:opacity-40"
                                        data-testid="ai-history-rename"
                                      >
                                        <Pencil className="h-3.5 w-3.5 text-[#741D27]" aria-hidden="true" />
                                        Rename
                                      </button>
                                      <button
                                        type="button"
                                        role="menuitem"
                                        onClick={() => {
                                          setOpenMenuId(null);
                                          setRenamingId(null);
                                          setConfirmDeleteId(entry.conversationId);
                                        }}
                                        disabled={busy || isSending}
                                        className="flex w-full items-center gap-2 rounded-lg px-2.5 py-1.5 text-left text-xs font-medium text-[#A52A35] transition-colors hover:bg-[#A52A35]/[0.08] focus-visible:bg-[#A52A35]/[0.08] focus-visible:outline-none disabled:cursor-not-allowed disabled:opacity-40"
                                        data-testid="ai-history-delete"
                                      >
                                        <Trash2 className="h-3.5 w-3.5" aria-hidden="true" />
                                        Delete
                                      </button>
                                    </div>
                                  )}
                                </div>
                              </div>
                            )}

                            {isConfirmingDelete && !isRenaming && (
                              <div
                                className="mt-2.5 flex flex-wrap items-center justify-between gap-2 rounded-xl border border-[#A52A35]/20 bg-[#A52A35]/[0.06] px-3 py-2"
                                data-testid="ai-history-delete-confirm-box"
                              >
                                <span className="min-w-0 truncate text-[11px] font-medium text-[#741D27]">
                                  Delete &ldquo;{entry.title}&rdquo;?
                                </span>
                                <div className="flex items-center gap-1.5">
                                  <button
                                    type="button"
                                    onClick={() => setConfirmDeleteId(null)}
                                    disabled={busy}
                                    data-testid="ai-history-delete-cancel"
                                    className="rounded-full border border-[#E9DDCB] bg-[#FFFCF8] px-2.5 py-1 text-[11px] font-semibold text-[#252126] transition-colors hover:bg-[#F8F3EB] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#741D27]/30 disabled:cursor-not-allowed disabled:opacity-50"
                                  >
                                    Cancel
                                  </button>
                                  <button
                                    type="button"
                                    onClick={() => confirmDelete(entry.conversationId)}
                                    disabled={busy || isSending}
                                    data-testid="ai-history-delete-confirm"
                                    className="rounded-full bg-[#A52A35] px-2.5 py-1 text-[11px] font-semibold text-white transition-colors hover:bg-[#741D27] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#741D27]/30 disabled:cursor-not-allowed disabled:opacity-50"
                                  >
                                    Delete
                                  </button>
                                </div>
                              </div>
                            )}
                          </li>
                        );
                      })}
                    </ul>
                  )}
                </div>
              ) : !canChat ? (
                /* Auth gate */
                <div
                  className="ai-scrollbar flex flex-1 flex-col items-center justify-center overflow-y-auto bg-[#F8F3EB] px-7 py-10 text-center"
                  data-testid="ai-auth-gate"
                >
                  <AiAssistantLogo size="xl" />
                  <span className="mt-5 inline-flex items-center gap-1.5 text-[9.5px] font-semibold uppercase tracking-[0.18em] text-[#A52A35]">
                    <Sparkles className="h-3 w-3 text-[#C6A36A]" aria-hidden="true" />
                    Members-only concierge
                  </span>
                  <h4 className="mt-2 font-serif text-[24px] font-medium leading-tight text-[#252126]">
                    Sign in to ask Table Assistant
                  </h4>
                  <p className="mt-2.5 max-w-[300px] text-[12.5px] leading-relaxed text-[#6E6367]">
                    Get restaurant picks tailored to your taste, check table availability and jump
                    straight to booking — all in one chat.
                  </p>
                  <Link
                    to="/login"
                    onClick={closeChat}
                    className="mt-6 inline-flex items-center gap-2 rounded-full bg-[#741D27] px-6 py-2.5 text-sm font-semibold text-[#F8F3EB] shadow-[0_8px_20px_-8px_rgba(116,29,39,0.55)] transition-all duration-200 hover:bg-[#A52A35] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#741D27]/35 focus-visible:ring-offset-2 focus-visible:ring-offset-[#F8F3EB]"
                  >
                    <LogIn className="h-4 w-4" aria-hidden="true" />
                    Sign in to chat
                  </Link>
                  <p className="mt-4 text-[11.5px] text-[#6E6367]">
                    New to BookMyTable?{" "}
                    <Link
                      to="/signup"
                      onClick={closeChat}
                      className="font-semibold text-[#741D27] underline decoration-[#C6A36A] decoration-2 underline-offset-2 transition-colors hover:text-[#A52A35]"
                    >
                      Create an account
                    </Link>
                  </p>
                </div>
              ) : (
                /* Chat thread */
                <div
                  ref={scrollRef}
                  onScroll={(e) => {
                    if (ctx?.setScrollTop) ctx.setScrollTop(e.currentTarget.scrollTop);
                  }}
                  className="ai-scrollbar flex-1 space-y-5 overflow-y-auto overscroll-contain bg-[#F8F3EB] px-3.5 py-5 sm:px-5"
                  data-testid="ai-chat-scroll"
                >
                  {showEmptyState && (
                    <motion.div
                      key="ai-welcome"
                      initial={{ opacity: 0, y: 10 }}
                      animate={{ opacity: 1, y: 0 }}
                      transition={{ duration: 0.3, ease: "easeOut" }}
                      className="flex flex-col items-center px-1 pb-3 pt-3 text-center sm:pt-5"
                    >
                      <AiAssistantLogo size="xl" />
                      <span className="mt-5 inline-flex items-center gap-2 text-[9.5px] font-semibold uppercase tracking-[0.2em] text-[#A52A35]">
                        <span className="h-px w-5 bg-[#C6A36A]/70" aria-hidden="true" />
                        BookMyTable Concierge
                        <span className="h-px w-5 bg-[#C6A36A]/70" aria-hidden="true" />
                      </span>
                      <h4 className="mt-2.5 max-w-[320px] font-serif text-[27px] font-medium leading-[1.16] tracking-[-0.015em] text-[#252126] sm:text-[29px]">
                        What are you in the mood for?
                      </h4>
                      <p className="mt-2.5 max-w-[330px] text-[12.5px] leading-relaxed text-[#6E6367]">
                        From a candlelit dinner to a relaxed lunch, tell me the cuisine, vibe or
                        occasion and I&apos;ll help you discover restaurants and find the perfect
                        dining experience.
                      </p>

                      <div
                        className="mt-6 grid w-full grid-cols-1 gap-2.5 sm:grid-cols-2"
                        data-testid="ai-suggested-prompts"
                      >
                        {AI_SUGGESTED_PROMPTS.map((prompt) => {
                          const Icon = PROMPT_ICONS[prompt] || Sparkles;
                          return (
                            <button
                              key={prompt}
                              type="button"
                              onClick={() => submitText(prompt)}
                              data-testid="ai-suggested-prompt"
                              className="group flex items-start gap-2.5 rounded-2xl border border-[#E9DDCB] bg-[#FFFCF8] px-3.5 py-3 text-left shadow-[0_1px_2px_rgba(37,33,38,0.04)] transition-all duration-200 hover:-translate-y-0.5 hover:border-[#741D27]/35 hover:bg-[#741D27]/[0.045] hover:shadow-[0_8px_18px_-10px_rgba(116,29,39,0.35)] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#741D27]/30 focus-visible:ring-offset-2 focus-visible:ring-offset-[#F8F3EB] active:translate-y-0"
                            >
                              <span className="mt-px flex h-7 w-7 shrink-0 items-center justify-center rounded-xl bg-[#741D27]/[0.07] text-[#741D27] transition-colors duration-200 group-hover:bg-[#741D27] group-hover:text-[#F8F3EB]">
                                <Icon className="h-3.5 w-3.5" strokeWidth={1.9} aria-hidden="true" />
                              </span>
                              <span className="text-[12px] font-medium leading-[1.5] text-[#252126]">
                                {prompt}
                              </span>
                            </button>
                          );
                        })}
                      </div>
                    </motion.div>
                  )}

                  {messages.map((message, index) => (
                    <ChatMessage
                      key={message.id || index}
                      message={message}
                      isLatest={index === lastAssistantIndex && index === messages.length - 1}
                      disabled={isSending}
                      onSuggestion={submitText}
                      onEdit={editMessage}
                      onRegenerate={regenerateMessage}
                      onFeedback={sendFeedback}
                      onBookingEdit={() => {
                        setDraft("Change my booking: ");
                        inputRef.current?.focus();
                      }}
                      feedbackPending={Boolean(
                        message.serverId &&
                          pendingFeedback[`${conversationId}:${message.serverId}`]
                      )}
                    />
                  ))}

                  {isSending && (
                    <TypingIndicator
                      label={isStreaming && streamStatus ? streamStatus : undefined}
                    />
                  )}
                </div>
              )}

              {/* Error banner + composer (chat view, signed in) */}
              {view === "chat" && canChat && (
                <div className="shrink-0 border-t border-[#E9DDCB] bg-[#F8F3EB] px-3.5 pb-[max(0.75rem,env(safe-area-inset-bottom))] pt-3 sm:px-4">
                  {error && (
                    <div
                      role="alert"
                      className="mb-3 flex items-start gap-2.5 rounded-2xl border border-[#A52A35]/20 bg-[#A52A35]/[0.06] px-3.5 py-2.5 text-xs text-[#741D27]"
                      data-testid="ai-error-banner"
                    >
                      <AlertCircle className="mt-0.5 h-3.5 w-3.5 shrink-0 text-[#A52A35]" aria-hidden="true" />
                      <div className="min-w-0 flex-1">
                        <p className="leading-relaxed">{error}</p>
                        {lastFailedMessage && (
                          <button
                            type="button"
                            onClick={retryLastMessage}
                            disabled={isSending}
                            className="mt-2 inline-flex items-center gap-1.5 rounded-full bg-[#741D27] px-3 py-1 text-[11px] font-semibold text-[#F8F3EB] transition-colors hover:bg-[#A52A35] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#741D27]/30 focus-visible:ring-offset-2 focus-visible:ring-offset-[#F8F3EB] disabled:opacity-50"
                            data-testid="ai-retry-button"
                          >
                            <RefreshCw className="h-3 w-3" aria-hidden="true" />
                            Try again
                          </button>
                        )}
                      </div>
                      <button
                        type="button"
                        onClick={dismissError}
                        className="rounded-full p-1 text-[#A52A35]/80 transition-colors hover:bg-[#A52A35]/10 hover:text-[#741D27] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#741D27]/30"
                        aria-label="Dismiss error"
                      >
                        <X className="h-3.5 w-3.5" aria-hidden="true" />
                      </button>
                    </div>
                  )}

                  <form onSubmit={handleSubmit} ref={dropzoneRef} data-testid="ai-chat-dropzone">
                    {(isDropTarget || isDraggingRestaurant) && (
                      <div
                        className={`mb-2 rounded-xl border-2 border-dashed px-3 py-1.5 text-center text-[11px] font-semibold transition-colors ${
                          isDropTarget
                            ? "border-[#741D27] bg-[#741D27]/10 text-[#741D27]"
                            : "border-[#C6A36A] bg-[#C6A36A]/10 text-[#6E5324]"
                        }`}
                        data-testid="ai-drop-indicator"
                      >
                        Drop restaurant here to attach it to your question
                      </div>
                    )}

                    {attachments.length > 0 && (
                      <div className="mb-2 flex flex-wrap gap-1.5" data-testid="ai-composer-attachments">
                        {attachments.map((att) => (
                          <span
                            key={att.restaurant_id}
                            className="inline-flex items-center gap-1.5 rounded-full border border-[#741D27]/25 bg-[#FFFCF8] py-1 pl-1.5 pr-2 text-xs font-semibold text-[#741D27] shadow-sm"
                          >
                            {att.image && (
                              <img
                                src={att.image}
                                alt=""
                                className="h-5 w-5 rounded-full object-cover border border-[#E9DDCB]"
                              />
                            )}
                            <span className="max-w-[180px] truncate">{att.restaurant_name}</span>
                            <button
                              type="button"
                              onClick={() => removeAttachment(att.restaurant_id)}
                              aria-label={`Remove ${att.restaurant_name}`}
                              data-testid="ai-remove-attachment"
                              className="ml-0.5 rounded-full p-0.5 text-[#741D27]/70 transition-colors hover:bg-[#741D27]/10 hover:text-[#741D27]"
                            >
                              <X className="h-3 w-3" aria-hidden="true" />
                            </button>
                          </span>
                        ))}
                      </div>
                    )}

                    <div
                      className={`flex items-end gap-2 rounded-[24px] border bg-[#FFFCF8] p-1.5 pl-4 shadow-[0_2px_10px_-5px_rgba(37,33,38,0.12)] transition-[border-color,box-shadow] duration-200 focus-within:border-[#741D27]/60 focus-within:shadow-[0_0_0_3px_rgba(116,29,39,0.10),0_2px_10px_-5px_rgba(37,33,38,0.12)] ${
                        isDropTarget ? "border-[#741D27] ring-2 ring-[#741D27]/20" : "border-[#E9DDCB]"
                      }`}
                    >
                      <div className="min-w-0 flex-1 py-1">
                        <label htmlFor="ai-chat-input" className="sr-only">
                          Message Table Assistant
                        </label>
                        <textarea
                          id="ai-chat-input"
                          ref={inputRef}
                          rows={1}
                          value={draft}
                          onChange={(event) => {
                            setDraft(event.target.value.slice(0, AI_MAX_MESSAGE_LENGTH));
                            resizeInput();
                          }}
                          onKeyDown={handleComposerKeyDown}
                          placeholder={
                            isSending
                              ? "Table Assistant is thinking…"
                              : "Ask about cuisine, a mood, or a table…"
                          }
                          maxLength={AI_MAX_MESSAGE_LENGTH}
                          disabled={isSending}
                          autoComplete="off"
                          className="block max-h-28 min-h-[40px] w-full resize-none border-0 bg-transparent px-0 py-1.5 text-sm leading-relaxed text-[#252126] placeholder:text-[#8A7F82] focus:outline-none focus:ring-0 disabled:cursor-not-allowed disabled:opacity-60"
                          data-testid="ai-chat-input"
                        />
                      </div>
                      {isStreaming ? (
                        <button
                          type="button"
                          onClick={handleStopStreaming}
                          className="flex h-11 w-11 shrink-0 items-center justify-center rounded-full border border-[#E9DDCB] bg-[#E9DDCB]/60 text-[#741D27] transition-all duration-200 hover:bg-[#E9DDCB] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#741D27]/30 focus-visible:ring-offset-2 focus-visible:ring-offset-[#F8F3EB]"
                          aria-label="Stop generating"
                          title="Stop generating"
                          data-testid="ai-chat-stop"
                        >
                          <Square className="h-3.5 w-3.5 fill-current" aria-hidden="true" />
                        </button>
                      ) : (
                        <button
                          type="submit"
                          disabled={!canSend}
                          className="flex h-11 w-11 shrink-0 items-center justify-center rounded-full bg-[#741D27] text-[#F8F3EB] shadow-[0_6px_16px_-6px_rgba(116,29,39,0.55)] transition-all duration-200 hover:bg-[#A52A35] active:scale-95 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#741D27]/35 focus-visible:ring-offset-2 focus-visible:ring-offset-[#F8F3EB] disabled:cursor-not-allowed disabled:bg-[#E9DDCB] disabled:text-[#9B8F91] disabled:shadow-none"
                          aria-label="Send message"
                          data-testid="ai-chat-send"
                        >
                          {isSending ? (
                            <Loader2 className="h-4 w-4 animate-spin" aria-hidden="true" />
                          ) : (
                            <Send className="h-4 w-4" aria-hidden="true" />
                          )}
                        </button>
                      )}
                    </div>
                  </form>
                  <p className="mt-2.5 flex items-center justify-center gap-1.5 text-center text-[10px] leading-tight text-[#8A7F82]">
                    <ShieldCheck className="h-3 w-3 shrink-0 text-[#C6A36A]" aria-hidden="true" />
                    Powered by AI · Uses real BookMyTable listings and live availability. Never
                    completes a booking without you.
                  </p>
                </div>
              )}
            </motion.section>
          </motion.div>
        )}
      </AnimatePresence>
    </>
  );
}

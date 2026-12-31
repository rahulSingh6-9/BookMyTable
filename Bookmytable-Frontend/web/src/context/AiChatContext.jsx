import { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState } from "react";
import { DragDropProvider, DragOverlay } from "@dnd-kit/react";
import { UtensilsCrossed } from "lucide-react";
import useAiChat from "@/hooks/useAiChat";

const UI_STATE_STORAGE_KEY = "bmt_ai_chat_ui_state_v1";

const AiChatContext = createContext(null);

const readStoredUiState = () => {
  if (typeof window === "undefined" || !window.sessionStorage) return {};
  try {
    const raw = window.sessionStorage.getItem(UI_STATE_STORAGE_KEY);
    const parsed = raw ? JSON.parse(raw) : {};
    return parsed && typeof parsed === "object" ? parsed : {};
  } catch {
    return {};
  }
};

const writeStoredUiState = (next) => {
  if (typeof window === "undefined" || !window.sessionStorage) return;
  try {
    window.sessionStorage.setItem(UI_STATE_STORAGE_KEY, JSON.stringify(next));
  } catch {
    // ignore quota / privacy errors
  }
};

export const buildRestaurantAttachment = (restaurant) => {
  if (!restaurant || typeof restaurant !== "object") return null;
  const rawId = restaurant.restaurant_id || restaurant.restaurantId || restaurant._id || restaurant.id;
  if (!rawId) return null;
  return {
    type: "restaurant",
    restaurant_id: String(rawId),
    restaurant_name: String(restaurant.restaurant_name || restaurant.name || restaurant.branchName || "Restaurant"),
    branch_id: restaurant.branch_id
      ? String(restaurant.branch_id)
      : restaurant.restaurantId
      ? String(restaurant.restaurantId)
      : String(rawId),
    slug: restaurant.slug || null,
    image: restaurant.image || restaurant.coverImage || null,
    city: restaurant.city || restaurant.address?.city || null,
    area: restaurant.area || restaurant.address?.area || null,
  };
};

/**
 * Persistent global provider for the AI Assistant + @dnd-kit/react DragDropProvider.
 * Mounted once above all routes in App.jsx so navigating to Restaurant Detail / Booking
 * and pressing browser Back/Forward never loses chat state, scroll position, draft,
 * or attached restaurants.
 */
export function AiChatProvider({ children }) {
  const initialUi = useMemo(() => readStoredUiState(), []);
  const chat = useAiChat();

  const [draft, setDraft] = useState(() => (typeof initialUi.draft === "string" ? initialUi.draft : ""));
  const [attachments, setAttachments] = useState(() =>
    Array.isArray(initialUi.attachments)
      ? initialUi.attachments.filter((a) => a && a.type === "restaurant" && a.restaurant_id).slice(0, 1)
      : []
  );
  const [activeDragRestaurant, setActiveDragRestaurant] = useState(null);
  const scrollTopRef = useRef(Number.isFinite(Number(initialUi.scrollTop)) ? Number(initialUi.scrollTop) : 0);

  // Restore open state after navigation/reload once on mount
  const restoredOpenRef = useRef(false);
  useEffect(() => {
    if (restoredOpenRef.current) return;
    restoredOpenRef.current = true;
    if (initialUi.isOpen === true && !chat.isOpen) {
      chat.openChat();
    }
  }, [initialUi.isOpen, chat]);

  // Persist ephemeral UI state (never duplicates MongoDB conversation messages)
  useEffect(() => {
    writeStoredUiState({
      isOpen: Boolean(chat.isOpen),
      draft,
      attachments,
      scrollTop: scrollTopRef.current,
    });
  }, [chat.isOpen, draft, attachments]);

  const setScrollTop = useCallback(
    (value) => {
      const next = Math.max(0, Number(value) || 0);
      scrollTopRef.current = next;
      writeStoredUiState({
        isOpen: Boolean(chat.isOpen),
        draft,
        attachments,
        scrollTop: next,
      });
    },
    [chat.isOpen, draft, attachments]
  );

  const attachRestaurant = useCallback((restaurant) => {
    const normalized = buildRestaurantAttachment(restaurant);
    if (!normalized) return;
    // Keep one unambiguous restaurant attached at a time
    setAttachments([normalized]);
  }, []);

  const removeAttachment = useCallback((restaurantId) => {
    setAttachments((prev) => prev.filter((item) => String(item.restaurant_id) !== String(restaurantId)));
  }, []);

  const clearAttachments = useCallback(() => {
    setAttachments([]);
  }, []);

  const openWithRestaurant = useCallback(
    (restaurant) => {
      attachRestaurant(restaurant);
      chat.openChat();
    },
    [attachRestaurant, chat]
  );

  const handleDragStart = useCallback((event) => {
    const data = event?.operation?.source?.data;
    if (data?.type === "restaurant" && data?.restaurant) {
      setActiveDragRestaurant(data.restaurant);
    }
  }, []);

  const handleDragEnd = useCallback(
    (event) => {
      const sourceData = event?.operation?.source?.data;
      const targetId = event?.operation?.target?.id;
      setActiveDragRestaurant(null);

      if (event?.canceled) return;
      if (targetId === "ai-chat-composer-dropzone" && sourceData?.type === "restaurant" && sourceData?.restaurant) {
        attachRestaurant(sourceData.restaurant);
        chat.openChat();
      }
    },
    [attachRestaurant, chat]
  );

  const value = useMemo(
    () => ({
      ...chat,
      draft,
      setDraft,
      attachments,
      attachRestaurant,
      removeAttachment,
      clearAttachments,
      openWithRestaurant,
      activeDragRestaurant,
      scrollTopRef,
      setScrollTop,
    }),
    [
      chat,
      draft,
      attachments,
      attachRestaurant,
      removeAttachment,
      clearAttachments,
      openWithRestaurant,
      activeDragRestaurant,
      setScrollTop,
    ]
  );

  return (
    <AiChatContext.Provider value={value}>
      <DragDropProvider onDragStart={handleDragStart} onDragEnd={handleDragEnd}>
        {children}
        <DragOverlay dropAnimation={null}>
          {activeDragRestaurant ? (
            <div
              className="flex items-center gap-2 rounded-full border border-[#741D27]/30 bg-[#FFFCF8] px-3 py-1.5 text-xs font-semibold text-[#741D27] shadow-lg"
              data-testid="ai-drag-overlay"
            >
              {activeDragRestaurant.image ? (
                <img
                  src={activeDragRestaurant.image}
                  alt=""
                  className="h-5 w-5 rounded-full object-cover"
                />
              ) : (
                <UtensilsCrossed className="h-3.5 w-3.5" aria-hidden="true" />
              )}
              <span className="max-w-[160px] truncate">{activeDragRestaurant.restaurant_name}</span>
            </div>
          ) : null}
        </DragOverlay>
      </DragDropProvider>
    </AiChatContext.Provider>
  );
}

/**
 * Consume the shared persistent AI chat state when inside AiChatProvider,
 * or safely fall back to null so isolated unit tests can still render components.
 */
export function useAiChatContext() {
  return useContext(AiChatContext);
}

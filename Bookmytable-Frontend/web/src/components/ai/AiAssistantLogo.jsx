import aiAssistantLogo from "@/assets/ai-assistant-logo.png";

const SIZE_CLASSES = {
  xs: "h-7 w-7 p-1",
  sm: "h-8 w-8 p-1",
  md: "h-10 w-10 p-1.5",
  lg: "h-16 w-16 p-2",
  xl: "h-20 w-20 p-2.5",
};

/**
 * Round burgundy brand badge for the transparent AI assistant sparkle logo.
 *
 * The PNG artwork is ivory/gold with no background of its own, so it sits on a
 * flat deep-burgundy disc with a champagne-gold ring. This keeps the sparkle
 * crisp on ivory chat surfaces, the welcome screen and assistant avatars.
 * (The floating launcher intentionally renders the transparent logo directly.)
 */
export default function AiAssistantLogo({
  size = "md",
  className = "",
  ringClassName = "ring-[#C6A36A]/45",
  children,
}) {
  return (
    <span
      className={`relative inline-flex shrink-0 items-center justify-center rounded-full bg-[#741D27] shadow-[0_4px_12px_-4px_rgba(116,29,39,0.45)] ring-2 ${ringClassName} ${SIZE_CLASSES[size] || SIZE_CLASSES.md} ${className}`}
      data-testid="ai-assistant-logo-badge"
    >
      <img
        src={aiAssistantLogo}
        alt=""
        aria-hidden="true"
        draggable={false}
        className="h-full w-full object-contain"
        data-testid="ai-assistant-logo"
      />
      {children}
    </span>
  );
}

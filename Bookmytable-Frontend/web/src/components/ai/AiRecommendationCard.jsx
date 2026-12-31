import { useState } from "react";
import { Link } from "react-router-dom";
import {
  MapPin,
  Star,
  UtensilsCrossed,
  Sparkles,
  ArrowUpRight,
  CalendarCheck,
  CheckCircle2,
} from "lucide-react";

const safeInternalOrExternal = (url) => {
  if (typeof url !== "string") return null;
  const trimmed = url.trim();
  if (!trimmed) return null;
  if (trimmed.startsWith("/")) return { href: trimmed, external: false };
  try {
    const parsed = new URL(trimmed);
    if (parsed.protocol === "http:" || parsed.protocol === "https:") {
      return { href: parsed.toString(), external: true };
    }
  } catch {
    // invalid URL — ignore
  }
  return null;
};

const formatCost = (value) => {
  const num = Number(value);
  if (!Number.isFinite(num) || num <= 0) return null;
  return `₹${Math.round(num).toLocaleString("en-IN")} for two`;
};

const formatRating = (value) => {
  const num = Number(value);
  if (!Number.isFinite(num) || num <= 0) return null;
  return num.toFixed(1);
};

function SmartLink({ target, className, children }) {
  if (!target) return null;
  if (target.external) {
    return (
      <a href={target.href} target="_blank" rel="noopener noreferrer" className={className}>
        {children}
      </a>
    );
  }
  return (
    <Link to={target.href} className={className}>
      {children}
    </Link>
  );
}

/**
 * Restaurant card rendered inside an assistant message.
 * Uses only the real recommendation payload returned by the AI backend
 * (name, image, cuisines, rating, cost, locality, availability flags, reason,
 * matched prefs) — no invented restaurant data.
 */
export default function AiRecommendationCard({ recommendation, index = 0 }) {
  const [imageFailed, setImageFailed] = useState(false);
  const rec = recommendation && typeof recommendation === "object" ? recommendation : {};
  const name = String(rec.name || "Restaurant");
  const image = typeof rec.image === "string" && rec.image.trim() ? rec.image.trim() : null;
  const cuisines = Array.isArray(rec.cuisines)
    ? rec.cuisines.filter((c) => typeof c === "string" && c.trim()).slice(0, 3)
    : [];
  const rating = formatRating(rec.average_rating);
  const reviews = Number(rec.total_reviews);
  const cost = formatCost(rec.cost_for_two);
  const locality = [rec.area, rec.city].filter(Boolean).join(", ");
  const reason = typeof rec.reason === "string" && rec.reason.trim() ? rec.reason.trim() : null;
  const matched = Array.isArray(rec.matched_preferences)
    ? rec.matched_preferences.filter((p) => typeof p === "string" && p.trim()).slice(0, 4)
    : [];
  const detailTarget = safeInternalOrExternal(rec.detail_url);
  const bookingTarget =
    rec.reservation_enabled === false ? null : safeInternalOrExternal(rec.booking_url);

  // Availability hint derived strictly from backend flags.
  const availabilityLabel =
    rec.has_tables === true
      ? "Tables available"
      : rec.reservation_enabled === true
        ? "Reservations open"
        : null;

  return (
    <article
      className="ai-message-enter overflow-hidden rounded-2xl border border-[#E9DDCB] bg-[#FFFCF8] shadow-[0_1px_2px_rgba(37,33,38,0.04)] transition-all duration-200 hover:border-[#741D27]/25 hover:shadow-[0_10px_24px_-14px_rgba(37,33,38,0.3)]"
      data-testid="ai-recommendation-card"
      style={{ animationDelay: `${Math.min(index, 6) * 45}ms` }}
    >
      <div className="flex gap-3 p-3">
        <div className="relative h-[84px] w-[84px] shrink-0 overflow-hidden rounded-xl bg-[#E9DDCB]/55 ring-1 ring-[#E9DDCB]">
          {image && !imageFailed ? (
            <img
              src={image}
              alt={name}
              loading="lazy"
              className="h-full w-full object-cover"
              onError={() => setImageFailed(true)}
            />
          ) : (
            <div className="flex h-full w-full items-center justify-center text-[#741D27]">
              <UtensilsCrossed className="h-6 w-6" strokeWidth={1.7} aria-hidden="true" />
            </div>
          )}
        </div>

        <div className="min-w-0 flex-1">
          <div className="flex items-start justify-between gap-2">
            <h4 className="line-clamp-1 font-serif text-[15.5px] font-semibold leading-snug text-[#252126]">
              {name}
            </h4>
            {rating && (
              <span className="inline-flex shrink-0 items-center gap-0.5 rounded-full bg-[#741D27] px-2 py-0.5 text-[11px] font-semibold leading-none text-[#F8F3EB]">
                <Star className="h-3 w-3 fill-[#E7C98F] text-[#E7C98F]" aria-hidden="true" />
                {rating}
              </span>
            )}
          </div>

          {cuisines.length > 0 && (
            <p className="mt-1 line-clamp-1 text-[11.5px] text-[#6E6367]">
              {cuisines.join(" · ")}
            </p>
          )}

          <div className="mt-1.5 flex flex-wrap items-center gap-x-2.5 gap-y-1 text-[11px] text-[#6E6367]">
            {locality && (
              <span className="inline-flex items-center gap-1">
                <MapPin className="h-3 w-3 text-[#C6A36A]" aria-hidden="true" />
                {locality}
              </span>
            )}
            {cost && <span className="font-medium text-[#252126]">{cost}</span>}
            {Number.isFinite(reviews) && reviews > 0 && (
              <span>
                {Math.round(reviews).toLocaleString("en-IN")} review{reviews === 1 ? "" : "s"}
              </span>
            )}
          </div>

          {availabilityLabel && (
            <span className="mt-2 inline-flex items-center gap-1 rounded-full border border-[#C6A36A]/45 bg-[#C6A36A]/10 px-2 py-0.5 text-[10.5px] font-medium text-[#741D27]">
              <CheckCircle2 className="h-3 w-3" aria-hidden="true" />
              {availabilityLabel}
            </span>
          )}
        </div>
      </div>

      {(reason || matched.length > 0) && (
        <div className="space-y-2 px-3 pb-3">
          {reason && (
            <p className="flex items-start gap-2 rounded-xl bg-[#F8F3EB] px-3 py-2 text-xs leading-relaxed text-[#4A4246]">
              <Sparkles
                className="mt-0.5 h-3.5 w-3.5 shrink-0 text-[#C6A36A]"
                aria-hidden="true"
              />
              <span>{reason}</span>
            </p>
          )}
          {matched.length > 0 && (
            <div className="flex flex-wrap gap-1">
              {matched.map((pref, i) => (
                <span
                  key={`${pref}-${i}`}
                  className="rounded-full border border-[#E9DDCB] bg-[#F8F3EB] px-2 py-0.5 text-[10.5px] font-medium text-[#741D27]"
                >
                  {pref}
                </span>
              ))}
            </div>
          )}
        </div>
      )}

      {(detailTarget || bookingTarget) && (
        <div className="flex items-center gap-2 border-t border-[#E9DDCB]/80 bg-[#F8F3EB]/60 px-3 py-2.5">
          {detailTarget && (
            <SmartLink
              target={detailTarget}
              className="inline-flex flex-1 items-center justify-center gap-1 rounded-full border border-[#E9DDCB] bg-[#FFFCF8] px-3 py-1.5 text-xs font-semibold text-[#252126] transition-colors hover:border-[#741D27]/35 hover:bg-[#741D27]/[0.04] hover:text-[#741D27] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#741D27]/30 focus-visible:ring-offset-1 focus-visible:ring-offset-[#F8F3EB]"
            >
              View details
              <ArrowUpRight className="h-3.5 w-3.5" aria-hidden="true" />
            </SmartLink>
          )}
          {bookingTarget && (
            <SmartLink
              target={bookingTarget}
              className="inline-flex flex-1 items-center justify-center gap-1 rounded-full bg-[#741D27] px-3 py-1.5 text-xs font-semibold text-[#F8F3EB] shadow-[0_4px_12px_-5px_rgba(116,29,39,0.55)] transition-colors hover:bg-[#A52A35] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#741D27]/30 focus-visible:ring-offset-1 focus-visible:ring-offset-[#F8F3EB]"
            >
              <CalendarCheck className="h-3.5 w-3.5" aria-hidden="true" />
              Book a table
            </SmartLink>
          )}
        </div>
      )}
    </article>
  );
}

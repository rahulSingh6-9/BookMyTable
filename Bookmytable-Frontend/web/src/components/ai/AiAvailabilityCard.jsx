import { Link } from "react-router-dom";
import { CalendarCheck, Users, Clock } from "lucide-react";

export default function AiAvailabilityCard({ availability }) {
  if (!availability || typeof availability !== "object") return null;

  const name = availability.restaurant_name || "Restaurant";
  const slots = Array.isArray(availability.matched_slots) ? availability.matched_slots : [];
  const bookingUrl =
    typeof availability.booking_url === "string" && availability.booking_url.startsWith("/")
      ? availability.booking_url
      : null;

  return (
    <article
      className="rounded-2xl border border-[#E9DDCB] bg-[#FFFCF8] p-3.5 shadow-[0_1px_2px_rgba(37,33,38,0.04)] transition-all duration-200 hover:border-[#741D27]/25 hover:shadow-[0_10px_24px_-14px_rgba(37,33,38,0.3)]"
      data-testid="ai-availability-card"
    >
      <div className="flex items-start justify-between gap-2">
        <div className="min-w-0">
          <h4 className="line-clamp-1 text-sm font-semibold text-[#252126]">
            {name} — Availability
          </h4>
          <div className="mt-1 flex flex-wrap items-center gap-x-3 gap-y-0.5 text-[11px] text-[#6E6367]">
            {availability.date && (
              <span className="inline-flex items-center gap-1">
                <CalendarCheck className="h-3 w-3 text-[#C6A36A]" aria-hidden="true" />
                {availability.date}
              </span>
            )}
            {availability.guests && (
              <span className="inline-flex items-center gap-1">
                <Users className="h-3 w-3 text-[#C6A36A]" aria-hidden="true" />
                {availability.guests} guest{availability.guests === 1 ? "" : "s"}
              </span>
            )}
            {availability.preferred_time && (
              <span className="inline-flex items-center gap-1">
                <Clock className="h-3 w-3 text-[#C6A36A]" aria-hidden="true" />
                Preferred {availability.preferred_time}
              </span>
            )}
          </div>
        </div>
        <span
          className={`shrink-0 rounded-full px-2.5 py-0.5 text-[10.5px] font-semibold ${
            availability.available
              ? "bg-[#741D27]/[0.08] text-[#741D27]"
              : "bg-[#E9DDCB]/55 text-[#6E6367]"
          }`}
        >
          {availability.available ? "Available" : "No slots"}
        </span>
      </div>

      {slots.length > 0 && (
        <div className="mt-3 flex flex-wrap gap-1.5">
          {slots.map((slot) => (
            <span
              key={slot}
              className="rounded-lg border border-[#741D27]/20 bg-[#741D27]/[0.05] px-2.5 py-1 text-xs font-medium text-[#741D27]"
            >
              {slot}
            </span>
          ))}
        </div>
      )}

      {bookingUrl && (
        <Link
          to={bookingUrl}
          className="mt-3 inline-flex w-full items-center justify-center gap-1.5 rounded-full bg-[#741D27] px-3 py-2 text-xs font-semibold text-[#F8F3EB] shadow-[0_4px_12px_-5px_rgba(116,29,39,0.55)] transition-colors hover:bg-[#A52A35] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#741D27]/30 focus-visible:ring-offset-1 focus-visible:ring-offset-[#F8F3EB]"
        >
          <CalendarCheck className="h-3.5 w-3.5" aria-hidden="true" />
          Book a table
        </Link>
      )}
    </article>
  );
}

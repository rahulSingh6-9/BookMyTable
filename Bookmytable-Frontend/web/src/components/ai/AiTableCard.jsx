import { Link } from "react-router-dom";
import { Users, MapPin, CheckCircle2, CalendarCheck } from "lucide-react";

const TABLE_TYPE_LABELS = {
  indoor_dining: "Indoor Dining",
  outdoor_dining: "Outdoor Dining",
  rooftop_dining: "Rooftop Dining",
  private_room: "Private Room",
};

const formatPrice = (value) => {
  const num = Number(value);
  if (!Number.isFinite(num) || num < 0) return null;
  return `₹${Math.round(num).toLocaleString("en-IN")}`;
};

export default function AiTableCard({ table, availability = null }) {
  if (!table || typeof table !== "object") return null;

  const title = table.display_name || table.name || "Table";
  const typeLabel = TABLE_TYPE_LABELS[table.type] || table.type || null;
  const priceLabel = formatPrice(table.price);
  const minSpendLabel = formatPrice(table.minimum_spend);
  const location = [table.floor_label, table.section_label].filter(Boolean).join(" • ");
  const features = Array.isArray(table.features) ? table.features.slice(0, 5) : [];
  const slots = Array.isArray(table.available_slots) ? table.available_slots.slice(0, 4) : [];

  const restaurantSlug =
    table.restaurant_slug || availability?.restaurant_slug || table.restaurant_id || null;
  const bookingDate =
    availability?.date || new Date().toISOString().slice(0, 10);
  const bookingTime =
    (availability?.preferred_time && slots.includes(availability.preferred_time)
      ? availability.preferred_time
      : slots[0] || availability?.preferred_time || "20:00");
  const bookingGuests = Number(availability?.guests) > 0
    ? Number(availability.guests)
    : Number(table.capacity) > 0
    ? Number(table.capacity)
    : 2;

  const canBook =
    Boolean(restaurantSlug) &&
    table.is_available !== false &&
    Boolean(table.table_id);

  const bookingUrl = canBook
    ? `/restaurant/${encodeURIComponent(restaurantSlug)}/book?date=${encodeURIComponent(
        bookingDate
      )}&time=${encodeURIComponent(bookingTime)}&guests=${encodeURIComponent(
        bookingGuests
      )}&tableId=${encodeURIComponent(table.table_id)}`
    : null;

  return (
    <article
      className="rounded-2xl border border-[#E9DDCB] bg-[#FFFCF8] p-3.5 shadow-[0_1px_2px_rgba(37,33,38,0.04)] transition-all duration-200 hover:border-[#741D27]/25 hover:shadow-[0_10px_24px_-14px_rgba(37,33,38,0.3)]"
      data-testid="ai-table-card"
    >
      <div className="flex items-start justify-between gap-2">
        <div className="min-w-0">
          <h4 className="line-clamp-1 text-sm font-semibold text-[#252126]">{title}</h4>
          <div className="mt-1 flex flex-wrap items-center gap-x-2.5 gap-y-0.5 text-[11px] text-[#6E6367]">
            {typeLabel && <span>{typeLabel}</span>}
            {Number(table.capacity) > 0 && (
              <span className="inline-flex items-center gap-1">
                <Users className="h-3 w-3 text-[#C6A36A]" aria-hidden="true" />
                {table.capacity} guests
              </span>
            )}
            {location && (
              <span className="inline-flex items-center gap-1">
                <MapPin className="h-3 w-3 text-[#C6A36A]" aria-hidden="true" />
                {location}
              </span>
            )}
          </div>
        </div>

        <div className="shrink-0 text-right">
          {priceLabel ? (
            <div className="leading-tight">
              <span className="text-sm font-semibold text-[#741D27]">{priceLabel}</span>
              <p className="text-[10px] text-[#7A6F72]">table price</p>
            </div>
          ) : (
            <span className="text-[10.5px] text-[#7A6F72]">Price not set</span>
          )}
        </div>
      </div>

      <div className="mt-2.5 flex flex-wrap items-center gap-1.5 text-[10.5px]">
        <span
          className={`inline-flex items-center gap-1 rounded-full px-2 py-0.5 font-medium ${
            table.is_available === false
              ? "bg-[#E9DDCB]/55 text-[#6E6367]"
              : "bg-[#741D27]/[0.08] text-[#741D27]"
          }`}
        >
          {table.is_available !== false && <CheckCircle2 className="h-3 w-3" aria-hidden="true" />}
          {table.is_available === false ? "Unavailable" : "Available"}
        </span>
        {minSpendLabel && (
          <span className="rounded-full bg-[#F8F3EB] px-2 py-0.5 font-medium text-[#4A4246]">
            Min spend: {minSpendLabel}
          </span>
        )}
        {table.requires_deposit && (
          <span className="rounded-full border border-[#C6A36A]/45 bg-[#C6A36A]/[0.12] px-2 py-0.5 font-medium text-[#7A5A25]">
            Deposit required
          </span>
        )}
        {features.map((feat, i) => (
          <span
            key={`${feat}-${i}`}
            className="rounded-full border border-[#E9DDCB] bg-[#F8F3EB] px-2 py-0.5 text-[#5A5054]"
          >
            {String(feat).replace(/_/g, " ")}
          </span>
        ))}
      </div>

      {slots.length > 0 && (
        <div className="mt-2.5 flex flex-wrap gap-1.5">
          {slots.map((slot) => (
            <span
              key={slot}
              className="rounded-lg border border-[#741D27]/20 bg-[#741D27]/[0.05] px-2 py-0.5 text-[10.5px] font-medium text-[#741D27]"
            >
              {slot}
            </span>
          ))}
        </div>
      )}

      {bookingUrl && (
        <Link
          to={bookingUrl}
          state={{
            preselectedTable: {
              tableId: String(table.table_id),
              tableName: table.name || title,
              date: bookingDate,
              time: bookingTime,
              guests: bookingGuests,
            },
          }}
          data-testid="ai-table-book-button"
          className="mt-3 inline-flex w-full items-center justify-center gap-1.5 rounded-full bg-[#741D27] px-3 py-1.5 text-xs font-semibold text-[#F8F3EB] shadow-[0_4px_12px_-5px_rgba(116,29,39,0.55)] transition-colors hover:bg-[#A52A35] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#741D27]/30 focus-visible:ring-offset-1 focus-visible:ring-offset-[#F8F3EB]"
        >
          <CalendarCheck className="h-3.5 w-3.5" aria-hidden="true" />
          Book Table
        </Link>
      )}
    </article>
  );
}

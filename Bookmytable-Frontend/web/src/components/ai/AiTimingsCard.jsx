import { Clock } from "lucide-react";

export default function AiTimingsCard({ timings }) {
  if (!timings || typeof timings !== "object") return null;

  const name = timings.restaurant_name || "Restaurant";
  const days = Array.isArray(timings.days) ? timings.days : [];
  const isOpen = timings.is_open_now;

  return (
    <article
      className="rounded-2xl border border-[#E9DDCB] bg-[#FFFCF8] p-3.5 shadow-[0_1px_2px_rgba(37,33,38,0.04)] transition-all duration-200 hover:border-[#741D27]/25 hover:shadow-[0_10px_24px_-14px_rgba(37,33,38,0.3)]"
      data-testid="ai-timings-card"
    >
      <div className="flex items-start justify-between gap-2">
        <div className="flex min-w-0 items-center gap-2">
          <span className="flex h-8 w-8 shrink-0 items-center justify-center rounded-xl bg-[#741D27]/[0.07] text-[#741D27]">
            <Clock className="h-4 w-4" aria-hidden="true" />
          </span>
          <div className="min-w-0">
            <h4 className="line-clamp-1 text-sm font-semibold text-[#252126]">{name} — Hours</h4>
            {timings.timezone && (
              <p className="mt-0.5 text-[11px] text-[#6E6367]">{timings.timezone}</p>
            )}
          </div>
        </div>
        {typeof isOpen === "boolean" && (
          <span
            className={`shrink-0 rounded-full px-2.5 py-0.5 text-[10.5px] font-semibold ${
              isOpen
                ? "bg-[#741D27]/[0.08] text-[#741D27]"
                : "bg-[#A52A35]/[0.08] text-[#A52A35]"
            }`}
          >
            {isOpen ? "Open now" : "Closed now"}
          </span>
        )}
      </div>

      {timings.today_summary && (
        <p className="mt-2.5 rounded-xl bg-[#F8F3EB] px-3 py-2 text-xs font-medium text-[#252126]">
          Today ({timings.current_day || "Today"}): {timings.today_summary}
        </p>
      )}

      {days.length > 0 ? (
        <div className="mt-2.5 divide-y divide-[#E9DDCB]/70 text-xs">
          {days.map((d) => {
            const isToday = timings.current_day && d.label === timings.current_day;
            return (
              <div
                key={d.day}
                className={`flex items-center justify-between py-1.5 ${
                  isToday ? "font-semibold text-[#741D27]" : "text-[#6E6367]"
                }`}
              >
                <span>{d.label}</span>
                <span>
                  {d.is_closed
                    ? "Closed"
                    : d.open_time && d.close_time
                      ? `${d.open_time} – ${d.close_time}`
                      : "Not specified"}
                </span>
              </div>
            );
          })}
        </div>
      ) : (
        <p className="mt-2.5 text-xs text-[#6E6367]">Operating hours are not listed.</p>
      )}
    </article>
  );
}

import { useState } from "react";
import { UtensilsCrossed, Star } from "lucide-react";

// Food-type badges use palette surfaces with a tiny semantic dietary dot.
const FOOD_TYPE_DOTS = {
  veg: "bg-[#3F7A56]",
  vegan: "bg-[#3F7A56]",
  jain: "bg-[#3F7A56]",
  non_veg: "bg-[#A52A35]",
  egg: "bg-[#C6A36A]",
};

const FOOD_TYPE_LABELS = {
  veg: "Veg",
  vegan: "Vegan",
  jain: "Jain",
  non_veg: "Non-Veg",
  egg: "Egg",
};

const formatPrice = (value) => {
  const num = Number(value);
  if (!Number.isFinite(num) || num < 0) return null;
  return `₹${Math.round(num).toLocaleString("en-IN")}`;
};

export default function AiMenuItemCard({ item }) {
  const [imageFailed, setImageFailed] = useState(false);
  if (!item || typeof item !== "object") return null;

  const name = String(item.name || "Menu item");
  const image = typeof item.image === "string" && item.image.trim() ? item.image.trim() : null;
  const foodType = String(item.food_type || "").toLowerCase();
  const basePrice = formatPrice(item.price);
  const discountedPrice =
    item.discounted_price != null && Number(item.discounted_price) < Number(item.price)
      ? formatPrice(item.discounted_price)
      : null;

  return (
    <article
      className="flex gap-3 rounded-2xl border border-[#E9DDCB] bg-[#FFFCF8] p-3 shadow-[0_1px_2px_rgba(37,33,38,0.04)] transition-all duration-200 hover:border-[#741D27]/25 hover:shadow-[0_10px_24px_-14px_rgba(37,33,38,0.3)]"
      data-testid="ai-menu-item-card"
    >
      <div className="h-[68px] w-[68px] shrink-0 overflow-hidden rounded-xl bg-[#E9DDCB]/55 ring-1 ring-[#E9DDCB]">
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
            <UtensilsCrossed className="h-5 w-5" strokeWidth={1.7} aria-hidden="true" />
          </div>
        )}
      </div>

      <div className="min-w-0 flex-1">
        <div className="flex items-start justify-between gap-2">
          <div className="min-w-0">
            <h4 className="line-clamp-1 text-sm font-semibold text-[#252126]">{name}</h4>
            {item.category && (
              <p className="mt-0.5 text-[11px] text-[#6E6367]">{item.category}</p>
            )}
          </div>
          <div className="shrink-0 text-right">
            {discountedPrice ? (
              <div className="flex flex-col items-end leading-tight">
                <span className="text-sm font-semibold text-[#741D27]">{discountedPrice}</span>
                {basePrice && (
                  <span className="text-[10.5px] text-[#8A7F82] line-through">{basePrice}</span>
                )}
              </div>
            ) : basePrice ? (
              <span className="text-sm font-semibold text-[#741D27]">{basePrice}</span>
            ) : null}
          </div>
        </div>

        {item.description && (
          <p className="mt-1 line-clamp-2 text-xs leading-relaxed text-[#6E6367]">
            {item.description}
          </p>
        )}

        <div className="mt-2 flex flex-wrap items-center gap-1.5 text-[10.5px]">
          {foodType && FOOD_TYPE_LABELS[foodType] && (
            <span className="inline-flex items-center gap-1 rounded-full border border-[#E9DDCB] bg-[#F8F3EB] px-2 py-0.5 font-medium text-[#4A4246]">
              <span
                className={`h-1.5 w-1.5 rounded-full ${FOOD_TYPE_DOTS[foodType] || "bg-[#C6A36A]"}`}
                aria-hidden="true"
              />
              {FOOD_TYPE_LABELS[foodType]}
            </span>
          )}
          {item.is_recommended && (
            <span className="inline-flex items-center gap-0.5 rounded-full border border-[#C6A36A]/45 bg-[#C6A36A]/[0.14] px-2 py-0.5 font-medium text-[#7A5A25]">
              <Star className="h-2.5 w-2.5 fill-current" aria-hidden="true" />
              Recommended
            </span>
          )}
          {item.is_chef_special && (
            <span className="rounded-full bg-[#741D27]/[0.08] px-2 py-0.5 font-medium text-[#741D27]">
              Chef&apos;s special
            </span>
          )}
          <span
            className={`rounded-full px-2 py-0.5 font-medium ${
              item.is_available === false
                ? "bg-[#E9DDCB]/55 text-[#6E6367]"
                : "bg-[#741D27]/[0.08] text-[#741D27]"
            }`}
          >
            {item.is_available === false ? "Unavailable" : "Available"}
          </span>
        </div>
      </div>
    </article>
  );
}

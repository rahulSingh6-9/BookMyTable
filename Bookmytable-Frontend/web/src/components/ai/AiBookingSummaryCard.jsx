import { useRef, useState } from "react";
import { Link } from "react-router-dom";
import {
  AlertTriangle,
  CalendarCheck,
  CheckCircle2,
  Clock,
  CreditCard,
  Loader2,
  MapPin,
  Pencil,
  ShieldAlert,
  Users,
  UtensilsCrossed,
} from "lucide-react";
import { useAuth } from "@/context/AuthContext";
import { initiateBookingHold, releaseBookingHold } from "@/services/booking.service";
import { verifyRazorpayPayment } from "@/services/payment.service";

const formatINR = (amount) => {
  const num = Number(amount || 0);
  if (!Number.isFinite(num)) return "₹0";
  return `₹${num.toLocaleString("en-IN", { maximumFractionDigits: 2 })}`;
};

const makeIdempotencyKey = (summary) => {
  const rand =
    typeof crypto !== "undefined" && crypto.randomUUID
      ? crypto.randomUUID()
      : `${Date.now()}_${Math.random().toString(36).slice(2, 10)}`;
  return `ai_bmt_${summary.restaurant_id}_${summary.table_id}_${rand}`.slice(0, 120);
};

export default function AiBookingSummaryCard({
  summary,
  disabled = false,
  onEditDetails,
  onBookingConfirmed,
}) {
  const { user } = useAuth();
  const [status, setStatus] = useState("idle"); // idle | holding | checkout | verifying | confirmed | error | phone_required
  const [errorMsg, setErrorMsg] = useState("");
  const [confirmedData, setConfirmedData] = useState(null);
  const submittingRef = useRef(false);
  const idempotencyKeyRef = useRef(null);

  if (!summary || typeof summary !== "object") return null;

  const menuItems = Array.isArray(summary.menu_items) ? summary.menu_items : [];
  const isBusy = status === "holding" || status === "checkout" || status === "verifying";
  const locality = [summary.area, summary.city].filter(Boolean).join(", ");

  const handleConfirmAndPay = async () => {
    if (disabled || submittingRef.current || isBusy || status === "confirmed") return;
    submittingRef.current = true;
    setErrorMsg("");
    setStatus("holding");

    if (!idempotencyKeyRef.current) {
      idempotencyKeyRef.current = makeIdempotencyKey(summary);
    }

    try {
      if (typeof window === "undefined" || typeof window.Razorpay !== "function") {
        throw new Error(
          "Payment gateway is still loading. Please refresh the page or try again in a moment."
        );
      }

      // 1. Authoritative backend availability revalidation, 10-min TableLock & Razorpay order creation
      const holdPayload = {
        restaurantId: summary.restaurant_id,
        date: summary.booking_date,
        time: summary.time_slot,
        guests: Number(summary.guest_count),
        tables: [
          {
            tableId: summary.table_id,
            tableName: summary.table_name,
            tableType: summary.table_type || "indoor_dining",
            sectionLabel: summary.section_label,
            floorLabel: summary.floor_label,
          },
        ],
        cartItems: menuItems.map((item) => ({
          menuItemId: item.menu_item_id || undefined,
          _id: item.menu_item_id || undefined,
          name: item.name,
          quantity: Number(item.quantity || 1),
        })),
        paymentMethod: "upi",
        idempotencyKey: idempotencyKeyRef.current,
      };

      const holdRes = await initiateBookingHold(holdPayload);
      const holdData = holdRes?.data?.data;
      if (!holdData?.bookingId || !holdData?.orderId || !holdData?.keyId) {
        throw new Error("Could not initialize payment order. Please try again.");
      }

      const currentBookingId = holdData.bookingId;
      setStatus("checkout");

      const options = {
        key: holdData.keyId,
        amount: holdData.amount,
        currency: holdData.currency || "INR",
        name: "BookMyTable",
        description: `${summary.restaurant_name} — Table ${summary.table_name} on ${summary.booking_date} at ${summary.time_slot}`,
        order_id: holdData.orderId,
        handler: async (response) => {
          setStatus("verifying");
          try {
            // 2. Authoritative backend signature verification & confirmation
            const verifyRes = await verifyRazorpayPayment({
              bookingId: currentBookingId,
              razorpay_order_id: response.razorpay_order_id,
              razorpay_payment_id: response.razorpay_payment_id,
              razorpay_signature: response.razorpay_signature,
            });
            const verifyData = verifyRes?.data?.data || {};
            if (verifyData.status !== "confirmed" && verifyData.paymentStatus !== "paid") {
              throw new Error(
                "Payment is being processed. Please check My Bookings in a moment before retrying."
              );
            }
            const confirmedPayload = {
              bookingId: verifyData.bookingId || currentBookingId,
              restaurantName: summary.restaurant_name,
              date: summary.booking_date,
              time: summary.time_slot,
              guests: summary.guest_count,
              tableName: summary.table_name,
              tableCapacity: summary.table_capacity,
              amountPaid:
                holdData.amountDisplay != null ? holdData.amountDisplay : summary.grand_total,
              currency: holdData.currency || summary.currency || "INR",
            };
            setConfirmedData(confirmedPayload);
            setStatus("confirmed");
            onBookingConfirmed?.(confirmedPayload);
          } catch (verifyErr) {
            setStatus("error");
            setErrorMsg(
              verifyErr?.response?.data?.message ||
                verifyErr?.message ||
                "Payment verification failed. Your booking was not confirmed — please check My Bookings or contact support."
            );
          } finally {
            submittingRef.current = false;
          }
        },
        prefill: {
          name: user?.name || "",
          email: user?.email || "",
          contact: user?.phone?.e164 || user?.phone?.number || "",
        },
        theme: { color: "#741D27" },
        modal: {
          ondismiss: async () => {
            try {
              await releaseBookingHold(currentBookingId);
            } catch {
              // hold auto-expires after 10 minutes
            }
            idempotencyKeyRef.current = null;
            submittingRef.current = false;
            setStatus("idle");
            setErrorMsg("Payment cancelled. Your temporary table hold has been released.");
          },
        },
      };

      const rzp = new window.Razorpay(options);
      rzp.on("payment.failed", async (resp) => {
        try {
          await releaseBookingHold(currentBookingId);
        } catch {
          // hold auto-expires after 10 minutes
        }
        idempotencyKeyRef.current = null;
        submittingRef.current = false;
        setStatus("error");
        setErrorMsg(
          `Payment failed: ${resp?.error?.description || "Transaction declined"}. Your temporary table hold has been released.`
        );
      });
      rzp.open();
    } catch (err) {
      submittingRef.current = false;
      const errCode = err?.response?.data?.code || err?.data?.code;
      const errStatus = Number(err?.response?.status || err?.status);
      const errMessage =
        err?.response?.data?.message ||
        err?.data?.message ||
        err?.message ||
        "Could not hold this table right now.";

      if (errCode === "PHONE_VERIFICATION_REQUIRED" || errStatus === 403) {
        setStatus("phone_required");
        setErrorMsg("Please verify your phone number before completing a table booking.");
        return;
      }

      if (errCode === "TABLE_UNAVAILABLE" || errStatus === 409) {
        idempotencyKeyRef.current = null;
        setStatus("error");
        setErrorMsg(
          "This table is no longer available for the selected slot. Ask me to find an alternative table or time."
        );
        return;
      }

      idempotencyKeyRef.current = null;
      setStatus("error");
      setErrorMsg(errMessage);
    }
  };

  /* -------------------- Confirmed Booking State -------------------- */
  if (status === "confirmed" && confirmedData) {
    return (
      <article
        className="rounded-2xl border border-[#2E7D32]/30 bg-[#F4FAF4] p-4 shadow-[0_2px_12px_-6px_rgba(46,125,50,0.2)]"
        data-testid="ai-booking-confirmation-card"
      >
        <div className="flex items-start gap-2.5">
          <div className="flex h-9 w-9 shrink-0 items-center justify-center rounded-full bg-[#2E7D32]/15 text-[#2E7D32]">
            <CheckCircle2 className="h-5 w-5" aria-hidden="true" />
          </div>
          <div className="min-w-0 flex-1">
            <h4 className="text-sm font-bold text-[#1B5E20]">Booking Confirmed</h4>
            <p className="mt-0.5 text-[11.5px] text-[#2E7D32]">
              Payment verified and your table is reserved.
            </p>
          </div>
        </div>

        <dl className="mt-3 grid grid-cols-2 gap-x-3 gap-y-2 rounded-xl border border-[#2E7D32]/15 bg-white/80 p-3 text-[11.5px]">
          <div>
            <dt className="text-[#6E6367]">Restaurant</dt>
            <dd className="font-semibold text-[#252126]">{confirmedData.restaurantName}</dd>
          </div>
          <div>
            <dt className="text-[#6E6367]">Table</dt>
            <dd className="font-semibold text-[#252126]">
              {confirmedData.tableName} ({confirmedData.tableCapacity} seats)
            </dd>
          </div>
          <div>
            <dt className="text-[#6E6367]">Date & Time</dt>
            <dd className="font-semibold text-[#252126]">
              {confirmedData.date} · {confirmedData.time}
            </dd>
          </div>
          <div>
            <dt className="text-[#6E6367]">Guests</dt>
            <dd className="font-semibold text-[#252126]">{confirmedData.guests}</dd>
          </div>
          <div>
            <dt className="text-[#6E6367]">Amount Paid</dt>
            <dd className="font-bold text-[#1B5E20]">{formatINR(confirmedData.amountPaid)}</dd>
          </div>
          <div>
            <dt className="text-[#6E6367]">Booking ID</dt>
            <dd className="truncate font-mono text-[10.5px] text-[#252126]">
              {String(confirmedData.bookingId).slice(-10).toUpperCase()}
            </dd>
          </div>
        </dl>

        <Link
          to="/profile/bookings"
          className="mt-3 inline-flex w-full items-center justify-center gap-1.5 rounded-full bg-[#2E7D32] px-4 py-2 text-xs font-semibold text-white transition-colors hover:bg-[#1B5E20]"
        >
          View My Bookings
        </Link>
      </article>
    );
  }

  /* -------------------- Summary & Confirm State -------------------- */
  return (
    <article
      className="overflow-hidden rounded-2xl border border-[#E9DDCB] bg-[#FFFCF8] shadow-[0_2px_10px_-6px_rgba(37,33,38,0.18)]"
      data-testid="ai-booking-summary-card"
    >
      {/* Header with optional restaurant image */}
      <div className="flex items-center gap-3 border-b border-[#E9DDCB]/80 bg-[#F8F3EB]/70 p-3.5">
        {summary.restaurant_image ? (
          <img
            src={summary.restaurant_image}
            alt={summary.restaurant_name}
            className="h-12 w-12 shrink-0 rounded-xl object-cover border border-[#E9DDCB]"
          />
        ) : (
          <div className="flex h-12 w-12 shrink-0 items-center justify-center rounded-xl bg-[#741D27]/10 text-[#741D27]">
            <UtensilsCrossed className="h-5 w-5" aria-hidden="true" />
          </div>
        )}
        <div className="min-w-0 flex-1">
          <div className="flex items-center gap-1.5">
            <span className="rounded-full bg-[#741D27]/10 px-2 py-0.5 text-[10px] font-semibold uppercase tracking-wide text-[#741D27]">
              Booking Summary
            </span>
          </div>
          <h4 className="mt-0.5 line-clamp-1 text-sm font-bold text-[#252126]">
            {summary.restaurant_name}
          </h4>
          {locality && (
            <p className="flex items-center gap-1 text-[11px] text-[#6E6367]">
              <MapPin className="h-3 w-3 shrink-0 text-[#C6A36A]" aria-hidden="true" />
              <span className="line-clamp-1">{locality}</span>
            </p>
          )}
        </div>
      </div>

      {/* Key details */}
      <div className="space-y-3 p-3.5">
        <div className="grid grid-cols-2 gap-2.5 rounded-xl border border-[#E9DDCB]/80 bg-[#F8F3EB]/50 p-2.5 text-[11.5px]">
          <div className="flex items-center gap-1.5 text-[#252126]">
            <CalendarCheck className="h-3.5 w-3.5 shrink-0 text-[#C6A36A]" aria-hidden="true" />
            <span className="font-medium">{summary.booking_date}</span>
          </div>
          <div className="flex items-center gap-1.5 text-[#252126]">
            <Clock className="h-3.5 w-3.5 shrink-0 text-[#C6A36A]" aria-hidden="true" />
            <span className="font-medium">{summary.time_slot}</span>
          </div>
          <div className="flex items-center gap-1.5 text-[#252126]">
            <Users className="h-3.5 w-3.5 shrink-0 text-[#C6A36A]" aria-hidden="true" />
            <span className="font-medium">
              {summary.guest_count} guest{summary.guest_count === 1 ? "" : "s"}
            </span>
          </div>
          <div className="min-w-0 text-[#252126]">
            <span className="font-semibold">Table {summary.table_name}</span>
            <span className="ml-1 text-[10.5px] text-[#6E6367]">
              ({summary.table_capacity} seats)
            </span>
          </div>
        </div>

        {/* Capacity mismatch disclosure */}
        {summary.capacity_mismatch_notice && (
          <div
            className="flex items-start gap-2 rounded-xl border border-[#C6A36A]/50 bg-[#C6A36A]/10 px-3 py-2 text-[11px] leading-relaxed text-[#5D4318]"
            data-testid="ai-capacity-mismatch-notice"
          >
            <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0 text-[#B0833B]" aria-hidden="true" />
            <span>{summary.capacity_mismatch_notice}</span>
          </div>
        )}

        {/* Optional menu items */}
        {menuItems.length > 0 && (
          <div className="space-y-1.5 border-t border-[#E9DDCB]/70 pt-2.5">
            <p className="text-[10.5px] font-semibold uppercase tracking-wide text-[#6E6367]">
              Selected Menu Items
            </p>
            {menuItems.map((item, idx) => (
              <div
                key={`${item.menu_item_id || item.name}-${idx}`}
                className="flex items-center justify-between text-[11.5px] text-[#252126]"
              >
                <span className="truncate pr-2">
                  {item.quantity}× {item.name}
                </span>
                <span className="shrink-0 tabular-nums font-medium">
                  {formatINR(item.subtotal)}
                </span>
              </div>
            ))}
          </div>
        )}

        {/* Price breakdown */}
        <div className="space-y-1 border-t border-[#E9DDCB]/70 pt-2.5 text-[11.5px]">
          <div className="flex justify-between text-[#6E6367]">
            <span>Table booking charge</span>
            <span className="tabular-nums">{formatINR(summary.table_price)}</span>
          </div>
          {Number(summary.food_total || 0) > 0 && (
            <div className="flex justify-between text-[#6E6367]">
              <span>Menu items subtotal</span>
              <span className="tabular-nums">{formatINR(summary.food_total)}</span>
            </div>
          )}
          <div className="flex justify-between text-[#6E6367]">
            <span>Taxes (5%)</span>
            <span className="tabular-nums">{formatINR(summary.tax)}</span>
          </div>
          <div className="flex justify-between border-t border-[#E9DDCB]/70 pt-1.5 text-sm font-bold text-[#252126]">
            <span>Total payable</span>
            <span className="tabular-nums text-[#741D27]">{formatINR(summary.grand_total)}</span>
          </div>
        </div>

        <p className="text-[10.5px] leading-snug text-[#7A6F72]">
          No table is held yet. Clicking confirm holds your table for{" "}
          {summary.hold_duration_minutes || 10} minutes while you complete Razorpay payment.
        </p>

        {/* Phone verification required banner */}
        {status === "phone_required" && (
          <div className="rounded-xl border border-amber-300 bg-amber-50 p-2.5 text-[11.5px] text-amber-900">
            <div className="flex items-start gap-2">
              <ShieldAlert className="mt-0.5 h-4 w-4 shrink-0 text-amber-600" aria-hidden="true" />
              <div>
                <p className="font-semibold">Phone verification required</p>
                <p className="mt-0.5 text-[11px]">{errorMsg}</p>
                <Link
                  to="/profile/settings/contact-verification"
                  className="mt-1.5 inline-block font-semibold text-[#741D27] underline"
                >
                  Verify phone number →
                </Link>
              </div>
            </div>
          </div>
        )}

        {/* General error banner */}
        {errorMsg && status !== "phone_required" && (
          <div
            role="alert"
            className="rounded-xl border border-[#A52A35]/30 bg-[#A52A35]/10 px-3 py-2 text-[11px] text-[#741D27]"
          >
            {errorMsg}
          </div>
        )}

        {/* Actions */}
        <div className="flex flex-col gap-2 pt-1 sm:flex-row">
          <button
            type="button"
            onClick={() => onEditDetails?.(summary)}
            disabled={isBusy || disabled}
            data-testid="ai-booking-edit-button"
            className="inline-flex flex-1 items-center justify-center gap-1.5 rounded-full border border-[#E9DDCB] bg-[#FFFCF8] px-3.5 py-2 text-xs font-semibold text-[#252126] transition-colors hover:border-[#741D27]/35 hover:bg-[#F8F3EB] disabled:cursor-not-allowed disabled:opacity-50"
          >
            <Pencil className="h-3.5 w-3.5" aria-hidden="true" />
            Edit Details
          </button>
          <button
            type="button"
            onClick={handleConfirmAndPay}
            disabled={isBusy || disabled}
            data-testid="ai-booking-confirm-button"
            className="inline-flex flex-[1.5] items-center justify-center gap-1.5 rounded-full bg-[#741D27] px-4 py-2 text-xs font-semibold text-[#F8F3EB] shadow-[0_4px_12px_-5px_rgba(116,29,39,0.55)] transition-colors hover:bg-[#A52A35] disabled:cursor-not-allowed disabled:opacity-60"
          >
            {isBusy ? (
              <>
                <Loader2 className="h-3.5 w-3.5 animate-spin" aria-hidden="true" />
                {status === "verifying"
                  ? "Verifying payment…"
                  : status === "checkout"
                  ? "Complete payment…"
                  : "Holding table…"}
              </>
            ) : (
              <>
                <CreditCard className="h-3.5 w-3.5" aria-hidden="true" />
                Confirm &amp; Proceed to Payment
              </>
            )}
          </button>
        </div>
      </div>
    </article>
  );
}

import mongoose from "mongoose";

const bookingSchema = new mongoose.Schema(
  {
    // 👤 USER
    userId: {
      type: mongoose.Schema.Types.ObjectId,
      required: true,
      index: true,
    },

    // 🏪 RESTAURANT
    restaurantId: {
      type: mongoose.Schema.Types.ObjectId,
      ref: "RestaurantBranch",
      required: true,
      index: true,
    },

    // 📅 DATE
    date: {
      type: String, // "YYYY-MM-DD"
      required: true,
      index: true,
    },

    // ⏰ TIME (e.g. "19:00")
    time: {
      type: String, 
      required: true,
    },

    // 👥 GUESTS
    guests: {
      type: Number,
      required: true,
    },

    // 📌 STATUS
    status: {
      type: String,
      enum: ["pending", "payment_pending", "confirmed", "checked_in", "cancelled", "completed", "expired", "payment_failed", "no_show"],
      default: "payment_pending",
      index: true,
    },
    
    // 🪑 TABLE METADATA (Legacy Singular Fields for backwards compatibility)
    tableType: {
      type: String,
      default: "indoor_dining"
    },
    tableId: {
      type: mongoose.Schema.Types.ObjectId,
      index: true,
    },
    tableName: {
      type: String,
    },
    sectionLabel: {
      type: String,
    },
    floorLabel: {
      type: String,
    },

    // 🪑 NEW MULTI-TABLE SUPPORT
    tables: [
      {
        tableId: { type: mongoose.Schema.Types.ObjectId, required: true },
        tableName: { type: String, required: true },
        tableType: { type: String, default: "indoor_dining" },
        tablePrice: { type: Number, default: 0 },
        sectionLabel: { type: String },
        floorLabel: { type: String },
      }
    ],

    // 🍽️ OPTIONAL PRE-SELECTED MENU ITEMS (Authoritatively validated & priced server-side)
    menuItems: [
      {
        menuItemId: { type: mongoose.Schema.Types.ObjectId, ref: "MenuItem" },
        name: { type: String, required: true },
        price: { type: Number, required: true, min: 0 },
        quantity: { type: Number, required: true, min: 1 },
        foodType: { type: String },
        subtotal: { type: Number, required: true, min: 0 },
      }
    ],

    // 🔑 OPTIONAL IDEMPOTENCY KEY (Prevents duplicate hold/order creation on double-click or retry)
    idempotencyKey: {
      type: String,
      trim: true,
      maxlength: 128,
      sparse: true,
      index: true,
    },

    // 💰 FINANCIAL DATA
    tablePrice: {
      type: Number,
      required: true,
      default: 0,
    },
    foodTotal: {
      type: Number,
      required: true,
      default: 0,
    },
    tax: {
      type: Number,
      required: true,
      default: 0,
    },
    grandTotal: {
      type: Number,
      required: true,
      default: 0,
    },
    currency: {
      type: String,
      default: "INR",
    },

    // 💳 PAYMENT
    paymentStatus: {
      type: String,
      enum: ["pending", "paid", "refunded", "failed", "refund_pending"],
      default: "pending",
      index: true,
    },
    paymentMethod: {
      type: String,
      enum: ["pay_at_restaurant", "upi", "card", "netbanking", "wallet", "razorpay", "none"],
      default: "none",
    },

    // ⏳ TEMPORARY TABLE HOLD
    holdExpiresAt: {
      type: Date,
      index: true,
    },

    // 🔗 RAZORPAY & PAYMENT LINKAGE
    razorpayOrderId: {
      type: String,
      index: true,
    },
    razorpayPaymentId: {
      type: String,
    },
    razorpaySignature: {
      type: String,
    },
    paymentId: {
      type: mongoose.Schema.Types.ObjectId,
      ref: "Payment",
    },

    // 📧 EMAIL CONFIRMATION STATUS
    emailSent: {
      type: Boolean,
      default: false,
    },
    emailSentAt: {
      type: Date,
    },

    // ❌ CANCELLATION METADATA
    cancelledAt: {
      type: Date,
    },
    cancellationReason: {
      type: String,
      default: "",
    },

    specialRequests: {
      type: String,
      default: ""
    },

    // 📲 QR CODE & CHECK-IN METADATA
    qrCode: {
      token: {
        type: String,
      },
      tokenHash: {
        type: String,
        index: true,
        sparse: true,
      },
      status: {
        type: String,
        enum: ["valid", "used", "expired", "revoked"],
        default: "valid",
      },
      generatedAt: {
        type: Date,
      },
      checkedInAt: {
        type: Date,
      },
      checkedInBy: {
        type: mongoose.Schema.Types.ObjectId,
        ref: "User",
      },
    },

    // ⭐ REVIEW LINKAGE
    review: {
      type: mongoose.Schema.Types.ObjectId,
      ref: "Review",
    },
    hasReviewed: {
      type: Boolean,
      default: false,
      index: true,
    }
  },
  { timestamps: true }
);

bookingSchema.index({
  restaurantId: 1,
  date: 1,
  time: 1,
  status: 1,
});

bookingSchema.index({
  "tables.tableId": 1,
  date: 1,
  status: 1,
});

bookingSchema.index({
  userId: 1,
  createdAt: -1,
});

export default mongoose.models.Booking || mongoose.model("Booking", bookingSchema);

import mongoose from "mongoose";

const SHA256_REGEX = /^[a-f0-9]{64}$/i;

const isSafeHttpsUrl = (value) => {
  if (typeof value !== "string" || !value.trim()) return false;
  try {
    const parsed = new URL(value.trim());
    return parsed.protocol === "https:" && Boolean(parsed.hostname);
  } catch {
    return false;
  }
};

const appVersionSchema = new mongoose.Schema(
  {
    platform: {
      type: String,
      enum: ["android"],
      default: "android",
      required: true,
      lowercase: true,
      trim: true,
    },
    versionName: {
      type: String,
      required: true,
      trim: true,
      maxlength: 40,
    },
    versionCode: {
      type: Number,
      required: true,
      min: 1,
      validate: {
        validator: Number.isInteger,
        message: "versionCode must be a positive integer",
      },
    },
    downloadUrl: {
      type: String,
      required: true,
      trim: true,
      validate: {
        validator: isSafeHttpsUrl,
        message: "downloadUrl must be a valid HTTPS URL",
      },
    },
    releaseNotes: {
      type: String,
      default: "",
      trim: true,
      maxlength: 4000,
    },
    isMandatory: {
      type: Boolean,
      default: false,
    },
    minSupportedVersionCode: {
      type: Number,
      default: 1,
      min: 1,
      validate: {
        validator: Number.isInteger,
        message: "minSupportedVersionCode must be a positive integer",
      },
    },
    checksum: {
      type: String,
      required: true,
      trim: true,
      lowercase: true,
      validate: {
        validator: (value) => SHA256_REGEX.test(value),
        message: "checksum must be a valid 64-character SHA-256 hex digest",
      },
    },
    isActive: {
      type: Boolean,
      default: true,
    },
    publishedAt: {
      type: Date,
      default: Date.now,
    },
    createdBy: {
      type: mongoose.Schema.Types.ObjectId,
      ref: "User",
      default: null,
    },
  },
  {
    collection: "app_versions",
    timestamps: true,
  }
);

// Prevent duplicate versionCode per platform
appVersionSchema.index({ platform: 1, versionCode: 1 }, { unique: true });

// Ensure only one active release per platform
appVersionSchema.index(
  { platform: 1, isActive: 1 },
  {
    unique: true,
    partialFilterExpression: { isActive: true },
  }
);

const AppVersion =
  mongoose.models.AppVersion || mongoose.model("AppVersion", appVersionSchema);

export default AppVersion;

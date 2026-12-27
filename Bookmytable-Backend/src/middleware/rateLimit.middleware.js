import redis, { isRedisReady } from "../config/redis.js";

const DEFAULT_MAX_LOCAL_BUCKETS = 5000;

const sendRateLimited = (res, retryAfter) => {
  const seconds = Math.max(1, Math.ceil(Number(retryAfter) || 1));
  res.setHeader("Retry-After", String(seconds));
  return res.status(429).json({
    success: false,
    message: "Too many requests. Please try again later.",
    retryAfter: seconds,
  });
};

/**
 * Create a rate limiter backed by Redis when it is ready, with a bounded
 * in-process fixed-window fallback when Redis is unconfigured, not ready, or
 * a Redis command fails. The fallback never grows without bound and still
 * enforces the configured request limit.
 */
export const createRateLimiter = ({
  limit = 20,
  duration = 60,
  redisClient = redis,
  readyCheck = isRedisReady,
  now = () => Date.now(),
  maxLocalBuckets = DEFAULT_MAX_LOCAL_BUCKETS,
} = {}) => {
  const safeLimit = Math.max(1, Number(limit) || 20);
  const safeDuration = Math.max(1, Number(duration) || 60);
  const bucketCap = Math.max(1, Number(maxLocalBuckets) || DEFAULT_MAX_LOCAL_BUCKETS);
  const localBuckets = new Map();

  const localCheck = (key) => {
    const nowMs = now();
    let bucket = localBuckets.get(key);
    if (bucket && bucket.resetAt <= nowMs) {
      localBuckets.delete(key);
      bucket = undefined;
    }
    if (!bucket) {
      if (localBuckets.size >= bucketCap) {
        for (const [bucketKey, entry] of localBuckets) {
          if (entry.resetAt <= nowMs) localBuckets.delete(bucketKey);
        }
        while (localBuckets.size >= bucketCap) {
          const oldestKey = localBuckets.keys().next().value;
          if (oldestKey === undefined) break;
          localBuckets.delete(oldestKey);
        }
      }
      bucket = { count: 0, resetAt: nowMs + safeDuration * 1000 };
      localBuckets.set(key, bucket);
    }

    bucket.count += 1;
    const remainingMs = Math.max(0, bucket.resetAt - nowMs);
    return {
      allowed: bucket.count <= safeLimit,
      retryAfter: Math.max(1, Math.ceil(remainingMs / 1000)),
    };
  };

  const redisCheck = async (key) => {
    const current = await redisClient.incr(key);
    if (current === 1) {
      await redisClient.expire(key, safeDuration);
    }
    if (current <= safeLimit) {
      return { allowed: true, retryAfter: 0 };
    }
    let retryAfter = safeDuration;
    try {
      const ttl = await redisClient.ttl(key);
      if (Number.isFinite(ttl) && ttl > 0) retryAfter = Math.ceil(ttl);
    } catch {
      // Keep the configured window as a safe upper bound.
    }
    return { allowed: false, retryAfter };
  };

  return async (req, res, next) => {
    const userId = req.headers["x-user-id"] || req.user?._id || req.ip;
    if (!userId) return next();

    const key = `rate_limit:${userId}:${req.path}`;
    let result;
    if (readyCheck()) {
      try {
        result = await redisCheck(key);
      } catch {
        // Redis became unavailable or the command failed: do not fail open.
        result = localCheck(key);
      }
    } else {
      result = localCheck(key);
    }

    if (!result.allowed) {
      return sendRateLimited(res, result.retryAfter);
    }
    return next();
  };
};

export const rateLimiter = (limit = 20, duration = 60) =>
  createRateLimiter({ limit, duration });

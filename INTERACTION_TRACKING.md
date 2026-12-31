# User Interaction Tracking

Additive analytics/personalization event log for BookMyTable. It records real,
successful user actions in `bookmytable.user_interactions` (MongoDB) without changing
existing auth, booking, payment, Razorpay webhook, Socket.IO, or admin behavior.

---

## 1. What is tracked

| Action | Reported by | Trigger |
|---|---|---|
| `restaurant_view` | Browser tracker | Restaurant detail page loaded (once per restaurant per browser session) |
| `restaurant_details_open` | Browser tracker | Restaurant detail "details/overview" tab opened (once per session) |
| `restaurant_card_click` | Browser tracker | User clicks a restaurant card (home/discover/search lists) |
| `restaurant_search` | Browser tracker | Search executed from SmartSearch / Discover |
| `search_filter_apply` | Browser tracker | Filter changed in Discover |
| `menu_item_view` | Browser tracker | User opens a menu item on the restaurant/booking menu tabs |
| `favorite_add` | Server hook | `addFavoriteService` succeeds |
| `favorite_remove` | Server hook | `removeFavoriteService` succeeds |
| `booking_complete` | Server hook | Payment reconciliation succeeds (including Razorpay webhook path) |
| `booking_cancel` | Server hook | Customer or staff cancellation succeeds / is already cancelled |

Server-only actions (`favorite_*`, `booking_*`) are rejected from client requests.
Existing pages, routes, API contracts, auth, booking, payment, Razorpay webhook,
Socket.IO and admin behavior are unchanged apart from these additive hooks.

---

## 2. Backend

### Files

```
Bookmytable-Backend/src/models/userInteraction.model.js      (new)
Bookmytable-Backend/src/models/index.js                      (export model)
Bookmytable-Backend/src/modules/interaction/
  interaction.joi.js                                         (validation + metadata sanitizer)
  interaction.service.js                                     (persist, safe wrapper, trusted hooks)
  interaction.controller.js                                  (POST handler)
  interaction.routes.js                                      (route + optional auth + rate limit)
Bookmytable-Backend/src/routes/api.router.js                 (mount /api/interactions)
Bookmytable-Backend/src/modules/user/user.service.js         (favorite hooks)
Bookmytable-Backend/src/modules/payments/payment.service.js  (booking_complete hooks)
Bookmytable-Backend/src/modules/booking/booking.service.js   (booking_cancel hooks)
Bookmytable-Backend/tests/interaction.tracking.test.mjs      (new, 20 mocked tests)
Bookmytable-Backend/package.json                             (test script includes new test)
```

### Endpoint: `POST /api/interactions`

- Public endpoint with **optional auth** (`optionalProtect`): if a valid JWT is present,
  `user_id` is derived **only** from the verified token. Identity headers
  (`x-user-id`, `x-user-roles`, `x-permissions`, `x-scope`) are stripped for anonymous
  requests so they cannot spoof the rate limiter or downstream logic.
- Anonymous visitors must send a validated `anonymous_id` in the body or
  `x-anonymous-id` header: `[A-Za-z0-9_-]{8,64}`.
- Rate limit: `rateLimiter(60, 60)` (60 events / 60 s per authenticated user or IP for
  anonymous requests).
- Validation (`createInteractionSchema`, Joi with `stripUnknown`):
  - `action`: one of the six client actions (server-only actions rejected -> `400`).
  - `restaurant_id`: required for `restaurant_view`, `restaurant_card_click`,
    `restaurant_details_open`, `menu_item_view`; optional otherwise; max 128 chars,
    pattern `[A-Za-z0-9][A-Za-z0-9_-]{0,127}` (ObjectId or slug).
  - `menu_item_id`: required for `menu_item_view`; ObjectId hex (24 chars) if provided.
  - `search_query`: optional, trimmed, max 150 chars.
  - `anonymous_id`: optional, pattern `[A-Za-z0-9_-]{8,64}`.
  - `client_event_id`: optional, pattern `[A-Za-z0-9_-]{8,64}` (for idempotent retries).
  - `metadata`: optional flat object of primitives; max 25 keys; keys must match
    `[A-Za-z][A-Za-z0-9_]{0,49}` and must not contain
    `pass|token|secret|email|phone|card|payment|authorization|password|otp|cvv`;
    string values trimmed to 300 chars; finite numbers/booleans only.
- Responses (always JSON envelope):
  - `201` `{ success: true, data: { recorded: true, duplicate: false, id } }`
  - `200` `{ success: true, data: { recorded: false, duplicate: true } }` for a
    duplicate `dedupe_key` or `client_event_id`
  - `202` `{ success: true, data: { recorded: false, duplicate: false } }` when
    persistence fails (tracking isolation)
  - `400` / `422` for invalid payloads/auth/anonymous id (from validation/handler)
  - `429` from the shared rate limiter

Server timestamp is always UTC (`new Date()`), `source` is always `"web"` for client
events and `"server"` for hooks; clients cannot set `user_id`, `source`, `timestamp` or
`dedupe_key` (stripped by Joi).

### Document schema (`user_interactions`)

```
{
  action: enum(INTERACTION_ACTIONS),
  user_id: ObjectId | null,          // from verified JWT / trusted booking/favorite owner
  anonymous_id: string | null,
  restaurant_id: string | null,      // branch ObjectId string or slug
  menu_item_id: string | null,
  search_query: string | null,
  source: "web" | "server",
  metadata: flat primitives (optional),
  dedupe_key: string (optional; only idempotent events),
  timestamp: Date (UTC),
  createdAt / updatedAt: Date        // schema timestamps
}
```

Indexes (created by Mongoose `autoIndex` on the model; purely additive):

| Name / fields | Purpose |
|---|---|
| `{ action: 1, timestamp: -1 }` | action mix over time |
| `{ user_id: 1, timestamp: -1 }` | recent activity per user |
| `{ anonymous_id: 1, timestamp: -1 }` | recent activity per anonymous browser |
| `{ restaurant_id: 1, action: 1, timestamp: -1 }` | restaurant-level analytics |
| `{ timestamp: -1 }` | chronological scans |
| `uniq_dedupe_key_string` on `{ dedupe_key: 1 }`, `unique`, `partialFilterExpression: { dedupe_key: { $type: "string" } }` | at-most-once persistence for deduped events |

If an existing collection lacks the indexes (e.g. production DB with `autoIndex`
disabled), run a one-off `UserInteraction.syncIndexes()` or build the unique partial
index manually. No destructive migration is needed.

### Dedupe keys

- `booking_complete:<bookingId>`
- `booking_cancel:<bookingId>`
- `favorite_add:<favoriteId>`
- `favorite_remove:<favoriteId>`
- Client retries with `client_event_id`: `client:<u|a>:<identity>:<clientEventId>`

Duplicate key errors (`11000` / `11001`) are returned as success (`duplicate: true`),
not as failures.

### Failure isolation

- All server hooks (`trackFavoriteAdded`, `trackFavoriteRemoved`,
  `trackBookingComplete`, `trackBookingCancel`) go through `recordInteractionSafe`,
  which logs a warning and resolves `{ recorded: false, failed: true }` on any error;
  they are awaited after the primary action succeeds but never throw.
- The client endpoint uses `recordInteractionSafe` and returns `202` on persistence
  failure, so a tracking outage cannot break or slow a user-facing action.
- Primary booking/payment/Razorpay webhook/favorite/cancel logic is unchanged apart
  from awaiting these safe hooks after the real state transition.

---

## 3. Frontend (`Bookmytable-Frontend/web`)

### New files

- `src/services/interaction.service.js` - reusable fire-and-forget tracker.
- `src/services/interaction.service.test.js` - 11 Vitest tests.

### Tracker API

```js
import { trackInteraction, trackOncePerSession, getAnonymousId } from "@/services/interaction.service";

trackInteraction("restaurant_card_click", {
  restaurant_id: "650f...",
  metadata: { position: 2, list_source: "home" },
});

trackOncePerSession("restaurant_view", "650f...", { restaurant_id: "650f..." });
```

- Uses the existing shared API client (`@/lib/api`) -> `apiClient.post("/interactions", body, { timeout: 5000 })`, so the auth token is attached automatically.
- Never throws/rejects: always resolves to the server's `data` payload or `null`.
- Client-side dedupe:
  - in-memory 1500 ms window keyed by action + restaurant/menu/search/filter/tab;
  - `trackOncePerSession(action, scopeKey, payload)` stores `bmt_tracked:<action>:<scopeKey>`
    in `sessionStorage` with in-memory fallback (one event per browser session per scope).
- Guest identity: `getAnonymousId()` returns a stable `anon_<24 chars>` identifier
  stored in `localStorage` (`bmt_anonymous_id`) with `sessionStorage`/in-memory fallbacks.
- Only API-accepted fields are sent (`action`, `anonymous_id`, `client_event_id`,
  optional `restaurant_id`, `menu_item_id`, `search_query`, sanitized `metadata`);
  identity/source/timestamp fields cannot be spoofed from callers.
- Demo/mock entries are skipped (`isDemo: true`).
- Unknown actions (including server-only booking/favorite actions) resolve to `null`.
- `metadata` is sanitized like the backend (flat primitives, safe keys only, 25 keys,
  300-char strings; forbidden fragments dropped).
- `buildInteractionRequestBody(action, payload)` and `resetInteractionTracker()` are
  exported for tests.

### Instrumented UI components/pages (no redesign)

| File | Event(s) |
|---|---|
| `src/components/RestaurantCard.jsx` | `restaurant_card_click` on real card click/navigation |
| `src/modules/customer/pages/CustomerHome.jsx` | `restaurant_card_click` on home card navigation |
| `src/components/SmartSearch.jsx` | `restaurant_search` on executed search |
| `src/pages/Discover.jsx` | `restaurant_search`, `search_filter_apply` |
| `src/pages/RestaurantDetail.jsx` | `restaurant_view` once per session, `restaurant_details_open` once per session |
| `src/components/restaurant/RestaurantMenuTabs.jsx` | `menu_item_view` when a real menu item is opened/viewed |
| `src/pages/RestaurantBooking.jsx` | passes `restaurantId` to `RestaurantMenuTabs` so item views on the booking page carry the restaurant context |

Booking completion/cancellation and favorites are intentionally **not** tracked from
the browser; they are recorded by the trusted backend hooks (in the payment webhook,
payment reconciliation, cancel service, and favorite service).

### Build/tests

```powershell
cd Book-My-Table\Bookmytable-Frontend\web
npx vitest run        # 16/16 passed (11 tracker + 4 socket + 1 example)
npm run build         # succeeded
```

---

## 4. Backend tests

```powershell
cd Book-My-Table\Bookmytable-Backend
node --test tests/interaction.tracking.test.mjs
```

Latest result: **20/20 passed** (mocked Mongoose, no DB needed). Covers:

- client payload building, JWT-only identity, anonymous id validation, metadata
  sanitization/forbidden keys, server-only action rejection;
- duplicate-key success handling, record failure isolation;
- server hooks for favorites, booking completion, customer/staff cancellation
  (including populated refs and shared dedupe keys);
- hooks never throwing when persistence fails and skipping malformed input;
- regression checks that primary actions still behave when tracking fails.

`npm test` in the backend also runs `db.test.mjs`, `rest.integration.test.mjs`,
`socket.integration.test.mjs`, `socket.cross-instance.test.mjs`, which require a real
MongoDB/Redis environment; do not run them against production. The new mocked test is
also listed in the `test` script for CI environments that provide those services.

---

## 5. Operational notes / risks

- On first backend start with `autoIndex` enabled, Mongoose builds the indexes on
  `user_interactions` (including the unique partial index on `dedupe_key`). If the
  collection already exists with duplicate non-unique `dedupe_key` values, index
  creation could fail; the collection is new, so this is only relevant after manual
  data imports.
- Events are append-only; no retention/TTL is configured yet. Add a TTL index or
  archival job when volume grows.
- Client-side tracking is best-effort (fire-and-forget with a 5 s timeout); dropped
  events are expected and acceptable for analytics/personalization.
- `trackOncePerSession` marks the session key before the request resolves, so a failed
  first attempt is not retried automatically in the same session.
- Rate limiting uses the existing shared limiter and `req.user?.id` / IP key; confirm
  the deployment proxy forwards client IPs correctly for anonymous tracking.
- No new environment variables are required for interaction tracking in either app.
- No frontend API paths or existing endpoints were renamed; the only new backend route
  is `POST /api/interactions`.

# TaskNest smoke test

Scope: sign-up, settings and list flows, run in Chrome against a local test server (isolated profile).
Result: 15/16 checks passed, 1 failed.

## What is broken

- **'Weekly digest' persists after reload** (settings): expected `True`, observed `False`.
  - Server log: the browser sent `weekly_digest=true` in `POST /api/settings`, the server answered ok, but the stored value is `false`. The save endpoint silently drops this field; the UI still says "Settings saved".

## What worked

- signup: bad Username is rejected with a message; bad Email is rejected with a message; bad Password is rejected with a message; bad Confirm password is rejected with a message; client-side validation blocks the request; old client-side messages clear once fields are corrected; server-side check: username 'admin' is taken; valid sign-up shows welcome page
- settings: page shows signed-in user; save gives feedback; 'Email notifications' persists after reload; 'Public profile' persists after reload; 'Language' persists after reload
- list: added item is listed; deleted item is gone

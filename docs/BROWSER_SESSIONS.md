# Browser login

## Registration and password recovery

The sign-in dialog offers **Create account** and **Forgot password?**. Registration
requires a unique username, email address and a 12–128 character password with at
least one letter (`A–Z` or `a–z`) and one number (`0–9`). This policy applies to new
web registrations, password changes and recovery resets. Existing passwords and
normal sign-in remain valid without changing the stored credentials. Email
syntax is checked, but mailbox ownership is not verified and no email is sent.
Every new account has the ordinary capabilities of the bootstrap account while
conversations, orders and tickets remain scoped to their owner. The separately
configured order administrator is unchanged; registration grants no administrative
override and does not assign another user's demo data.

After registration, save the recovery code in a password manager or download it.
It is displayed once, contains 160 random bits and is stored only as a SHA-256
digest. **Forgot password?** accepts the username, saved code and a new password.
Successful recovery atomically consumes the code, issues a replacement, revokes
all existing sessions and requires normal sign-in. Codes have no short expiry;
they remain usable until consumed or replaced. Losing both the password and code
requires a maintainer to verify ownership independently and use the existing
`admin set-password` command. An unverified email address is not ownership proof.

The lower-left account button opens **Change password**, **Recovery code** and
**Log out**. Change password requires the current password, signs out every device
and replaces the recovery code. Recovery code requires the current password and
creates a replacement without ending the current session. This also lets existing
personal accounts set up recovery without changing their password.
The admin password-reset command invalidates the saved recovery code; users can
create another after signing in.

The configured `BOOTSTRAP_USERNAME` (default `developer`) is the shared grader
login. Its password and recovery credentials are operator-managed: self-service
password changes and recovery-code generation return `403`, and even a previously
issued recovery code cannot reset this account. The account menu hides those
actions and retains logout. Login, chats, Demo Tools and ordinary permissions
remain available. `/auth/login` and `/me` expose `can_manage_credentials` so the
browser follows the server's policy, including with a custom bootstrap username.
The existing bootstrap command records this policy in the database, so API
replicas do not need a new environment setting or Manager script to identify a
custom shared login. Bootstrap preserves existing passwords and sessions.
Operators retain the `admin set-password` path and must privately synchronize
the configured bootstrap credential before smoke checks. This restriction does
not reset passwords that were changed before the fix; operators must restore a
compromised shared credential and clear its recovery code with that command.

Migration `0011_account_recovery` adds nullable email/recovery fields and a shared
PostgreSQL throttle table. Existing credentials, browser sessions and business
records are preserved. Migration `0012_merge_accounts_demo` joins this migration
with `0011_demo_order_batches`; either previously deployed branch can upgrade to
the same head without changing already-applied migrations or removing data.
Migration `0013_shared_accounts` adds the shared-account flag. The normal deployment
already runs migrations and bootstrap before replacing API/worker containers;
this also marks an existing shared login without changing its credentials.
Demo Tools' **Create Account** opens the same registration and recovery-code flow;
its order generation, listing, refund shortcuts and ownership checks are preserved.
Configured bootstrap and order-administrator names remain reserved.
Registration has no IP-based attempt limit. Recovery allows 10 attempts per
username per 15 minutes. Password/code
changes allow 10 attempts per account per 15 minutes. Counters are atomic across
API replicas and failures count; expired counters are removed on subsequent attempts.
Throttling does not disable ordinary login and does not use client IP addresses
or forwarding headers. Users behind one proxy do not share these account limits;
obsolete IP counters from earlier versions are ignored. Registration is therefore
not protected by an application attempt quota.

This feature uses the existing migration/bootstrap and image rollout. No new
Caddy setting, proxy CIDR, Manager installation or delivery-config update is
required.

New endpoints: `POST /auth/register`, `/auth/recover`, `/auth/change-password`, and
`/auth/recovery-code`. All require `X-AgentHub-Request: 1`; signed-in operations also
preserve the account header check. Secret responses use `Cache-Control: no-store`.
Authentication validation errors also use `no-store` and include only the field,
error type and message, never the submitted input or validator context.
Passwords and recovery codes are not stored in browser storage or application logs.
If a successful secret response is lost in transit, sign in with the new password
and create another recovery code. No extra service, provider or dependency is used.

## Existing session behavior

The web client signs in through `POST /auth/login` and restores the account through
`GET /me` on page load. The HTTP-only `agenthub_session` cookie lasts **24 hours
from sign-in**; page reloads do not extend that deadline. Closing and reopening
the browser retains login if it retains cookies. Private browsing or clearing site
data may end the session earlier. JavaScript never stores passwords or session
tokens in localStorage.

Migration `0010_browser_sessions` adds an `auth_sessions` table containing only a
token digest, user ID, password fingerprint, creation time, and absolute expiry.
All API replicas share this state. Every authenticated request checks expiry and
account status. Password changes and account deactivation invalidate sessions.
Login rotates the current browser's token and clears expired records without
revoking other devices. Logout revokes the server record and expires the cookie;
the client reports failures instead of pretending logout succeeded. Open SSE
streams recheck sessions before polling for further events.

Cookies use HttpOnly, SameSite=Lax, and Path=/. HTTPS sets Secure, and the cloud API
explicitly sets `SESSION_COOKIE_SECURE=true` because Caddy terminates TLS. Local
Compose supports loopback HTTP. An HTTP-only Swarm rehearsal can explicitly set
`SESSION_COOKIE_SECURE=false`; public HTTPS deployments must keep it true.

Login, logout, and cookie-authenticated writes require `X-AgentHub-Request: 1`.
Cross-site forms cannot supply this non-simple header; the API does not enable
credentialed cross-origin CORS. The client also sends `X-AgentHub-Account` so a
stale tab cannot silently act as another account after a different tab signs in.
401 errors omit the Basic challenge so the browser does not open a second prompt.
Explicit HTTP Basic API clients remain supported. Invalid explicit credentials
never fall back to another account's cookie. Ownership, approvals, queue ordering,
and submission idempotency are unchanged.
HTTP Basic credentials use UTF-8, matching browser sign-in for passwords with
additional non-ASCII characters. Password changes and recovery work with both
entry points. Malformed Base64 or UTF-8 credentials return the same quiet `401`.
An expired session in account settings closes the form and opens sign-in even
without an active chat stream, retaining drafts for the same account.

Run the additive migration before updating APIs. Older images ignore the new
table. Image rollback may require signing in again through the old client; do
not downgrade the database during an application-only rollback.

# ADR 0006: Rate limits in the application, and the client address behind Render

**Status:** Accepted

## Context

On Render (ADR 0005) nothing limits how often a client can call `POST /auth/login`, `POST /auth/password-reset/request`, `POST /auth/password-reset/confirm` or `POST /tickets/import`. Render offers no per-route rate limiting, and no other proxy sits in front of the service. That leaves password guessing, reset-email flooding and repeated imports unlimited on a public URL. A later review found that `POST /auth/change-password` was unlimited too, although it checks the current password, so anyone holding a stolen token could guess that password.

A per-IP limit needs the real client address. On Render every connection comes from Render's own proxy, so the address Uvicorn sees on the socket is the proxy's, not the client's. The client's address arrives only in the `X-Forwarded-For` header.

What Render documents about that header is thin. Its article on DDoS protection (https://render.com/articles/how-render-handles-ddos-attacks) says traffic passes through Cloudflare and Render's load balancers, that the app sees the proxy's address by default, and that the real client address is in `x-forwarded-for`. A Render founder wrote in 2021 that "we set the first IP in the list to the real client IP" (https://feedback.render.com/features/p/send-the-correct-xforwardedfor). A user reported on the same page in 2024 that Render "does not clear or reset any passed-in X-Forwarded-For header (it only appends to it)". Render publishes no address ranges for its proxies.

Uvicorn 0.53 (`uvicorn/middleware/proxy_headers.py`) replaces the client address from `X-Forwarded-For` only when the connecting peer is in `--forwarded-allow-ips` (or the `FORWARDED_ALLOW_IPS` variable, default `127.0.0.1,::1`). With a list of trusted proxies it walks the header from the right and takes the first entry that is not a trusted proxy. With `*` it takes the leftmost entry.

## Options considered

- **Keep Uvicorn's default.** Render's proxy is not `127.0.0.1`, so the header is ignored and every request appears to come from the proxy. All clients would then share one per-IP count, and ten failed logins a minute from anyone would lock everyone out.
- **Trust only Render's proxy addresses**, so Uvicorn takes the rightmost untrusted entry, which a client cannot forge. Render does not publish those addresses, and a wrong guess fails in the same way as the default.
- **Trust every peer (`FORWARDED_ALLOW_IPS="*"`).** Uvicorn takes the leftmost entry, which Render says is the real client. If Render keeps a value the client sent, the client can choose its own address.
- **Read `CF-Connecting-IP`**, which Cloudflare sets. Render does not document that header or promise to keep Cloudflare in front, and reading it would mean custom header parsing in the app.
- **A rate-limiting proxy or CDN in front of Render.** It solves the address problem, but adds another service, account and cost for a small team.

## Decision

Rate-limit in the application with a small in-memory fixed-window limiter (`src/core/rate_limit.py`), checked in each route before any password hashing or database work (`src/api/rate_limit.py`).

- Every login and reset limit has a per-IP key. An IPv6 client is counted by its /64 prefix, because one subscriber usually holds a whole /64. Login also counts the submitted username, and the reset request counts the submitted email. The import counts the admin's user id.
- `POST /auth/change-password` is counted per authenticated user, 5 in 15 minutes by default, before the current password is verified. Without it a stolen token would allow unlimited guesses at the current password at bcrypt speed for the rest of the token's 60-minute life. With it, that is about 20 guesses.
- Login also has one global count across all clients, 60 a minute by default. A bcrypt check took 0.43 s on one laptop core and the Starter instance has half a CPU, so this is about what that instance can check anyway. The free plan's 0.1 CPU checks fewer, so there logins queue before the cap is reached. It bounds a flood of made-up usernames from forged addresses, which would pass every per-IP and per-username limit.
- Checks run in the order address, then global (login only), then username or email. A request refused by one check is not counted by the later ones, so a client that is already refused cannot use up another key's count.
- A full limiter never drops a key that has reached its limit. It drops the open window closest to ending, and when every window is at its limit it refuses new keys with `429` until one ends. Otherwise a flood of made-up names could push out a victim's full window and reset its count.
- A successful login clears that username's count. Only someone who knows the password can do that, and it means the owner's own logins leave no window whose early `429` or short `Retry-After` would tell others the name was used recently. Every attempt is still counted on arrival, before the password check, so parallel requests cannot exceed the limit.
- On Render, `FORWARDED_ALLOW_IPS="*"` is set in both `render.yaml` and `render.production.yaml`. The app reads only `request.client`, never the header itself.

The per-IP limits are treated as a convenience that stops a careless client, not as a security boundary, because their address may be forgeable. The per-username and per-email limits do not depend on the address, and the global login cap and the eviction rule keep a flood of other keys from resetting them.

## Consequences

- **Brute force is bounded.** One account can be tried at most 10 times in 15 minutes by default, from any number of addresses, which is about 1,000 guesses a day.
- **A forged address defeats the per-IP limits only.** If Render keeps a client's own `X-Forwarded-For` value, a client can spread attempts over invented addresses. That allows password spraying (one common password tried against many usernames) up to the global cap of 60 logins a minute, and it lets a client spend another address's count.
- **The per-username limit cannot be flushed.** The global cap admits at most 900 logins in a 15-minute window, far below the 50,000 keys a limiter holds, so the username table never fills.
- **The per-email limit can be flushed only before it is reached.** Reset requests have no global cap. A client with forged addresses could send enough made-up emails to push out a victim's open window, which buys it at most 4 more emails to that inbox for each flood of up to 50,000 requests. A victim at the limit keeps its window. Filling the whole table with windows at their limit (250,000 accepted requests within an hour) would make the app refuse reset requests for new addresses until windows end. That is accepted, and a proxy in front would be the fix.
- **Anyone can hold up logins for everyone.** A client that sends 60 logins a minute uses up the global cap, and every other login is refused until the minute ends. Without the cap the same traffic would queue behind bcrypt and slow every login instead, so the cap changes how the overload shows rather than creating it. A client that can forge addresses can also fill the per-IP table with addresses at their limit, which refuses logins from every new address until those windows end. That is the same denial of service by another route.
- **Account lockout is possible.** Anyone who knows a username can use up its 10 attempts and keep the owner out for up to 15 minutes at a time. Counting only failed logins would avoid that, but the count would then be checked before and recorded after the password check, and parallel requests could all pass the check first. That was rejected in favour of a count that cannot be raced.
- **Reset requests still show recent use.** The per-email count is not cleared, because no reset request proves who sent it. An early `429` or a short `Retry-After` for an address therefore shows that someone requested a reset for it recently, though not who or whether the account exists.
- **Counters are per process and reset on restart.** That fits the single instance both Blueprints run, although the free web service also resets them each time it sleeps. A second instance would double every limit, and scaling out would need a shared store such as Redis.
- **Memory is bounded.** Expired keys are dropped on every check, keys are stored as 16-byte hashes rather than the submitted text, and each limiter holds at most 50,000 keys (about 9 MB measured).
- **To check after deploying.** Send 11 failed logins within a minute, each with a different username and a different `X-Forwarded-For` value. Use IPv4 values, or IPv6 values in different /64 prefixes, because addresses in one /64 share a count. If the 11th is refused with `429`, Render overwrites the header and the per-IP limits hold. If it is not, the header is forgeable, as assumed above.

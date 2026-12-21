---
status: accepted
---

# The public address is a path on a host name shared through a reverse proxy

On the owner's machine this server's public address is a path on the host name `subaru-mcp` already uses, and nginx on loopback routes each request to the right server. Claude connects to a custom connector on port 443 only (Anthropic's help article "Get started with custom connectors using remote MCP", section "Network requirements", read 2026-12-20), and a Tailscale machine has one public name, so the two servers cannot be told apart by port. The owner chose the reverse proxy on 2026-12-20, after a first attempt on port 8443 was reachable from the internet but never contacted by Claude.

The server used to refuse a base URL with a path. It now accepts a plain path prefix, which the proxy strips before forwarding, and still refuses a base URL that ends in `/mcp`, a query, a fragment or credentials.

## Considered options

- **A Funnel port of its own (8443)**: tried first. Claude does not connect to it.
- **A second Tailscale instance inside WSL**, for a second host name on 443: no code change, but Tailscale advises against running it in WSL beside the Windows client, and it adds a device to the tailnet.
- **Another tunnel provider** for this server only: a new account and a new dependency.
- **Path rules in the Funnel itself** instead of nginx: fewer parts, but the rules would live only in Tailscale's state on Windows, outside this repository.

## Consequences

Every public request to either server now passes through nginx: if it stops, both are unreachable from outside. `subaru-mcp` was at first left unchanged and served at the root; see the last section for where it is now.

Three sign-in discovery addresses fall outside the prefix, because RFC 9728 and RFC 8414 put `.well-known` before the path (the third is the OpenID alias of the second). The proxy needs a rule for each, or those requests fall through to the catch-all and get 404, and a client cannot find where to sign in. (Until 2026-12-20, when `subaru-mcp` was served at the root, they would have gone to `subaru-mcp`, which cannot answer for this server, and a client that ignores the path would have been given its sign-in details.) The proxy also has to refuse an address under the prefix that ends in a slash: the server answered one with a redirect that had lost the prefix. (Since 2026-12-20 the server answers 404 for such an address itself, and the proxy rule stays as a second guard.)

The GitHub OAuth app's callback URL carries the prefix. A prefix that is one of the server's own addresses, such as `/auth` or `/token`, is refused, because it would take that address away from the server at the root.

## Where the proxy's files live (2026-12-20)

At first nginx read its rules from this repository's checkout (`deploy/`), so a branch without the file would have taken both servers off the internet at the next restart. The owner moved the proxy's files out of this repository into a folder of their own on the same day. This repository now holds only what the proxy must do for this server (README, "Sharing one host name") and a test that pins the three discovery addresses against the server itself. The proxy's rules are still plain files under version control, unlike rules kept in the Funnel's state.

## `subaru-mcp` moves under a prefix too (2026-12-20)

On the owner's decision, `subaru-mcp` is now served under `/subaru`, and the proxy answers 404 for every address that is not under one of the two prefixes or one of their discovery addresses, the root included. Nothing in this server changed: its prefix, its three discovery rules and its answers are the same.

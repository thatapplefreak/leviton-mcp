# Security

This server can cut the power to a circuit and turn on an open-flame appliance in a
real home, so reports are taken seriously.

## Reporting a problem

Please do not open a public issue for a security problem. Use GitHub's private
reporting instead: the repository's **Security** tab, then **Report a
vulnerability**. Include what you did, what happened and what you expected.

Never include a My Leviton login, a token, a home, device or circuit ID, a serial
number, an address, or a real device, room or circuit name in a report, an issue or a
pull request. Redact logs before pasting them.

## What counts

- Reaching any tool over HTTP without signing in as the allowed GitHub account.
- This server fetching a client's description from a host other than `claude.ai`,
  `chatgpt.com` and the hosts of your own extra callbacks.
- A sign-in that can be completed to an address that is not on the redirect list. The
  list is the built-in callbacks of Claude, Grok, Grok Bot and Cursor, ChatGPT, Gemini
  and Muse (README, "Clients") plus `LEVITON_MCP_EXTRA_REDIRECT_URIS`. A built-in
  address that turns out to be wrong, or to let one user of a platform receive another
  user's code, counts. The Gemini entry is from operator reports only. Only Claude
  and Grok Bot have been run against the server.
- A secret, a token, the account's e-mail address, or an ID, serial number, address
  or coordinate of the home or its devices appearing in a tool result, an error
  message or a log line. Device, room, panel and circuit names are in tool results by
  design.
- The server sending the My Leviton cloud any request that is not on its confirmed
  list (see "Safety properties" in the README), or sending one command request more
  than once.
- A device command reaching a device outside its target, or a circuit command
  reaching any circuit but the one named.
- A switch-off warning or a flame warning missing from a result that should carry it.
- The history, the token cache or any other state file this server writes being
  readable by another user of the machine.

## What is out of scope

- The My Leviton service itself, Leviton's devices and apps, FastMCP, Tailscale,
  nginx and GitHub. Report those to their owners.
- Anything that needs the account the server runs as, root on its machine, or its
  1Password vault.
- The owner approving a sign-in they did not start. Anyone can start one, and the
  consent page for it is genuine; the README says to approve only a sign-in you opened
  yourself ("Only approve a sign-in you started"). A way to complete a sign-in
  *without* the owner's approval does count.
- What a signed-in assistant chooses to do with the tools. There is no setting that
  turns commands off: every client you connect can send them.

## Supported versions

Only the latest commit on `main`.

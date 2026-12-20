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
- A sign-in that can be completed to an address that is not on the redirect list.
- A secret, a token, the account's e-mail address, or an identifier of the home or
  its devices appearing in a tool result, an error message or a log line.
- The server sending the My Leviton cloud any request that is not on its confirmed
  list (see "Safety properties" in the README), or sending one command request more
  than once.
- A command reaching a device or circuit other than the one named, or reaching more
  than one circuit.
- A switch-off warning or a flame warning missing from a result that should carry it.
- The history, the token cache or any other state file being written where another
  user of the machine can read it.

## What is out of scope

- The My Leviton service itself, Leviton's devices and apps, FastMCP, Tailscale,
  nginx and GitHub. Report those to their owners.
- Anything that needs access to the machine the server runs on, or to its 1Password
  vault.
- What a signed-in assistant chooses to do with the tools. There is no setting that
  turns commands off: every client you connect can send them.

## Supported versions

Only the latest commit on `main`.

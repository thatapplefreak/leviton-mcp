---
status: superseded by ADR-0004
---

# Commands wait for the device's own message and may report "unconfirmed"

Leviton's cloud accepts a command instantly, which proves only that the cloud recorded it. The owner chose that after sending a command the server waits a few seconds for the device's own follow-up message and reports the result as unconfirmed when none arrives, rather than reporting every accepted command as sent or done.

## Considered options

- **Report "sent"** as soon as the cloud accepts: always fast and never wrong about what it claims, but says nothing about the device.
- **Report "done"**: reads best, but claims something the server cannot know.

## Consequences

Commands need the live connection to Leviton while they run. In testing, the device's message arrived for only about two thirds of commands that visibly worked, and it appears to depend on an unrelated reading changing, so "unconfirmed" will be reported for commands that succeeded. An unconfirmed command is never resent. Finding a more reliable signal is an open item; if none exists, this decision should be revisited with the owner.

---
status: accepted
---

# Commands report what the cloud accepted and do not wait for the device

ADR 0003 had every command wait for the device's own message and report "unconfirmed" without it. A live test on 2026-12-12 (41 commands on one light and one fan) showed that message is unrelated to the command: it arrived only when the device's signal-strength reading happened to change (36 of 36 commands checked against a full before/after record), which was 41% of commands, and never for a command matching the current state. Nothing in the cloud's record or its messages distinguishes a command the device applied from one it did not. The owner therefore decided that a command returns as soon as the cloud answers, and its result says only that the cloud accepted it and what the cloud now records.

## Considered options

- **Keep waiting** (ADR 0003): "confirmed" would appear at random for about four commands in ten, and each unconfirmed command costs about seven seconds.
- **Keep the wait but relabel it** as "the device checked in": more honest wording, same delay, still no information about the command.

## Consequences

Command results are fast and never say "confirmed". The server cannot detect a device that silently failed to act; an assistant that needs certainty has to ask the owner. Commands no longer need a live connection. The always-on connection planned for history and occupancy is a separate matter and still records the changes it sees.

# Talk to the My Leviton cloud directly, from our own reverse engineering

Leviton publishes no API. The owner chose to work out the cloud's HTTP and websocket interface from the My Leviton web app and build on that directly, instead of depending on an existing unofficial library or putting Home Assistant in between. `research/API.md` is the record of what is known and what was confirmed against a real account.

## Considered options

- **An existing unofficial client library** (for example `aioleviton`): faster to start, but its behaviour would be taken on trust and it covers the panel side more than the switches.
- **Home Assistant as the device layer**, with its MCP server: covers many brands at once, but adds a large system to run and a far wider tool surface than the owner wants assistants to have.

## Consequences

The interface can change without notice and nothing obliges Leviton to keep it working. Every request the server sends must first be verified against the real service, and its shape pinned by tests, because the cloud does not validate what it is sent.

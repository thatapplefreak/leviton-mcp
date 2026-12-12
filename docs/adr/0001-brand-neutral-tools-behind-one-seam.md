# Brand-neutral tools behind one internal seam

The server is named leviton-mcp and supports only Leviton, but the owner intends to add other lighting brands to it later. So the tools and the vocabulary in `GLOSSARY.md` are brand-neutral (lights, fans, rooms, circuits, never Leviton's own names), and all Leviton-specific code sits behind one internal interface.

## Considered options

- **Leviton only, one brand per server** (as `subaru-mcp` does): simplest, but a second brand would mean a second server or a rewrite of the tool surface.
- **Full multi-brand design now** (plugin mechanism, shared rooms, per-brand settings): rejected as design work for brands that are not being added yet.
- **Rename to a neutral name now**: offered while it was free; the owner chose to keep `leviton-mcp`.

## Consequences

No plugin system, no multi-brand settings and no second brand are built. If a second brand arrives, the package, settings and service names will say "leviton" while serving more than Leviton, or will need renaming.

"""Extract (HTTP verb, path, SDK method name) from the generated API client in the bundles."""
import re, sys, pathlib, json, collections
src = pathlib.Path(sys.argv[1])
call = re.compile(r'this\.http\.(get|post|put|patch|delete|head)\(("[^"]+"|`[^`]+`)')
meth = re.compile(r'([A-Za-z_$][\w$]*)\(([^(){}]*)\)\{')
found = {}
for f in sorted(src.glob("*.js")):
    t = f.read_text(errors="ignore")
    if "this.http." not in t: continue
    for m in call.finditer(t):
        verb, path = m.group(1).upper(), m.group(2)[1:-1]
        if not path.startswith("/"): continue
        # nearest method header before the call
        head = None
        for h in meth.finditer(t, max(0, m.start() - 400), m.start()):
            head = h
        name = head.group(1) if head else "?"
        args = head.group(2) if head else ""
        # name path params from position: first ${x} -> {id}, second -> {fk}
        n = [0]
        def sub(_):
            n[0] += 1
            return "{id}" if n[0] == 1 else "{fk}" if n[0] == 2 else "{p%d}" % n[0]
        norm = re.sub(r'\$\{[^}]+\}', sub, path)
        found.setdefault((verb, norm), set()).add(name)
by_model = collections.defaultdict(list)
for (verb, path), names in sorted(found.items(), key=lambda x: (x[0][1], x[0][0])):
    by_model[path.split("/")[1]].append((verb, path, sorted(names)))
out = pathlib.Path(sys.argv[2])
lines = ["# My Leviton cloud API endpoints", "", "Base URL: `https://my.leviton.com/api`. Extracted from the web app's generated client (%d endpoints, %d models)." % (len(found), len(by_model)), ""]
for model in sorted(by_model):
    lines += ["## " + model, ""]
    for verb, path, names in by_model[model]:
        lines.append("- `%s %s` — %s" % (verb, path, ", ".join(names)))
    lines.append("")
out.write_text("\n".join(lines))
print(len(found), "endpoints,", len(by_model), "models")
for model in sorted(by_model): print("%4d %s" % (len(by_model[model]), model))

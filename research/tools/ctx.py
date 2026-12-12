"""Show context around a regex across the bundles: ctx.py <dir> <regex> [before] [after] [max_hits]"""
import re, sys, pathlib
d, pat = pathlib.Path(sys.argv[1]), re.compile(sys.argv[2])
b = int(sys.argv[3]) if len(sys.argv) > 3 else 300
a = int(sys.argv[4]) if len(sys.argv) > 4 else 600
mx = int(sys.argv[5]) if len(sys.argv) > 5 else 4
n = 0
for f in sorted(d.glob("*.js")):
    t = f.read_text(errors="ignore")
    for m in pat.finditer(t):
        print("--- %s @%d" % (f.name, m.start()))
        print(t[max(0, m.start() - b): m.end() + a])
        n += 1
        if n >= mx: sys.exit()

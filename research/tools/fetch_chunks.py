"""Download the My Leviton web app's JS bundles, following chunk imports."""
import re, sys, urllib.request, pathlib, concurrent.futures as cf
base = "https://myapp.leviton.com/"
out = pathlib.Path(sys.argv[1])
index = pathlib.Path(sys.argv[2]).read_text(errors="ignore")
pat = re.compile(r'["\'](?:\./)?((?:chunk|main|polyfills)-[A-Z0-9]{6,}\.js)["\']')
todo = set(pat.findall(index)); done = set()
def get(name):
    req = urllib.request.Request(base + name, headers={"User-Agent": "Mozilla/5.0"})
    try:
        data = urllib.request.urlopen(req, timeout=30).read()
    except Exception as e:
        return name, None, str(e)
    (out / name).write_bytes(data)
    return name, data.decode(errors="ignore"), None
while todo:
    batch = list(todo); todo = set()
    with cf.ThreadPoolExecutor(16) as ex:
        for name, text, err in ex.map(get, batch):
            done.add(name)
            if err: print("FAIL", name, err); continue
            for n in pat.findall(text):
                if n not in done: todo.add(n)
    todo -= done
print("downloaded", len(done))

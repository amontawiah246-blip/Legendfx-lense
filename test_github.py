import urllib.request
import json

req = urllib.request.Request("https://api.github.com/repos/fakeowner/fakerepo")
req.add_header("User-Agent", "tradelens-research-memory")
try:
    with urllib.request.urlopen(req) as resp:
        print(resp.status)
except Exception as e:
    print(str(e))

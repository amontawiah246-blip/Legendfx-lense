import urllib.request
import json
import os

os.environ['GITHUB_MEMORY_TOKEN'] = "fake"
os.environ['GITHUB_MEMORY_REPO'] = "fake/repo"

req = urllib.request.Request("https://api.github.com/repos/fake/repo")
req.add_header("Authorization", "Bearer fake")
req.add_header("Accept", "application/vnd.github+json")
req.add_header("X-GitHub-Api-Version", "2022-11-28")
req.add_header("User-Agent", "tradelens-research-memory")
try:
    with urllib.request.urlopen(req) as resp:
        print(resp.status)
except Exception as e:
    print(str(e))

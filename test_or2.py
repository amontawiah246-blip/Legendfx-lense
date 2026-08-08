import urllib.request, json
req = urllib.request.Request("https://openrouter.ai/api/v1/chat/completions", method="POST")
req.add_header("Authorization", "Bearer invalid")
req.add_header("Content-Type", "application/json")
data = json.dumps({"model": "google/gemma-4-31b-it:free", "messages": [{"role": "user", "content": "hi"}]}).encode()
try:
    with urllib.request.urlopen(req, data=data) as f:
        print(f.read().decode())
except Exception as e:
    print(str(e))
    try:
        print(e.read().decode())
    except:
        pass

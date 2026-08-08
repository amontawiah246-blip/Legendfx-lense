import json, urllib.request

try:
    with urllib.request.urlopen("https://openrouter.ai/api/v1/models") as resp:
        data = json.loads(resp.read().decode())
        free_models = [m['id'] for m in data['data'] if m['pricing']['prompt'] == '0' and m['pricing']['completion'] == '0' and m['id'].endswith(':free') and 'qwen' in m['id'].lower()]
        print("\n".join(free_models))
except Exception as e:
    print(str(e))

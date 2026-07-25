import httpx
import time

time.sleep(3)  # wait for server to boot

r = httpx.post(
    'http://127.0.0.1:8000/api/search',
    json={
        'prompt': 'Cari anime fantasi dengan MC super kuat tapi sengaja menyembunyikan kekuatannya dari teman-temannya.',
        'media_type': 'anime'
    },
    timeout=120  # 2 minutes — Grok + AniList metadata fetches need time
)
print('HTTP Status:', r.status_code)
if r.status_code == 200:
    data = r.json()
    results = data.get('results', [])
    meta = data.get('search_meta', {})
    print(f"Engine: {meta.get('engine', 'local-fallback')}")
    print(f"Results count: {len(results)}")
    print()
    for x in results[:6]:
        print(f"  [{x.get('match_score', 0)}%] {x.get('title', '')}")
        print(f"       Why: {x.get('why_it_matches', '')[:130]}")
        print(f"       Image: {(x.get('image_url') or 'No image')[:60]}")
        print()
else:
    print('Error:', r.text[:400])

# Known-hit fixture for rules/ast-grep/outbound-fetch-through-safe-fetch.yml (3 hits).
async def fetch(client, s, url):
    r = await client.get(url, follow_redirects=True, timeout=10.0)
    h = await client.head(url, timeout=5.0, follow_redirects=True)
    c = await s.get(url, max_redirects=5)
    ok = await client.get(url, follow_redirects=False)  # not a hit
    return r, h, c, ok

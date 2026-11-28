"""Download public ISS documentation only, over HTTP, without redirects.

No prices, personal files, credentials or database access. Run explicitly;
artifacts are ignored by Git. Not used by the application or test suite.
"""
from pathlib import Path
from urllib.request import HTTPRedirectHandler, Request, build_opener


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise RuntimeError("ISS documentation redirect refused: HTTP only")


def main():
    targets = {f"reference-{number}.html": f"reference/{number}"
               for number in (359, 353, 381, 531, 441)}
    for market in ("shares", "bonds"):
        targets[f"{market}-columns.json"] = f"engines/stock/markets/{market}/securities/columns.json"
        targets[f"{market}-history-columns.json"] = f"history/engines/stock/markets/{market}/securities/columns.json"
    folder = Path(__file__).resolve().parents[1] / "artifacts/md03/research"
    folder.mkdir(parents=True, exist_ok=True)
    opener = build_opener(NoRedirect())
    for name, path in targets.items():
        target = folder / name
        if target.exists():
            continue
        url = f"http://iss.moex.com/iss/{path}"
        request = Request(url, headers={"User-Agent": "CapitalObservatory/MD03-documentation"})
        with opener.open(request, timeout=12) as response:
            payload = response.read(2_000_001)
            if response.status != 200 or len(payload) > 2_000_000:
                raise RuntimeError("Unexpected documentation response")
        target.write_bytes(payload)
        print(f"HTTP 200: {url}; {len(payload)} bytes", flush=True)


if __name__ == "__main__":
    main()

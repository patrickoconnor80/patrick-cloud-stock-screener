#!/usr/bin/env python3
"""
Browser login for the Schwab API. Run on your Mac the first time, then once a
week (Schwab's refresh token lasts 7 days; the whale-flow email warns a day
ahead):

    python3 schwab_login.py

It opens Schwab's login page. Log in, pick the account, allow access. The
browser then lands on https://127.0.0.1:8182/?code=... and shows "can't
connect"; that is expected. Copy that whole address from the address bar and
paste it here. The tokens go straight to Secrets Manager (schwab/tokens) and are
never printed.

Needs only the Python standard library and the AWS CLI (logged in to the
patrick-cloud account). The app key and secret are read from schwab/api.
"""

import base64
import gzip
import json
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser

REGION = "us-east-1"
API_SECRET = "schwab/api"
TOKEN_SECRET = "schwab/tokens"
CALLBACK = "https://127.0.0.1:8182"
AUTH_URL = "https://api.schwabapi.com/v1/oauth/authorize"
TOKEN_URL = "https://api.schwabapi.com/v1/oauth/token"


def aws(*args, stdin=None):
    return subprocess.run(["aws", "--region", REGION, *args], input=stdin,
                          capture_output=True, text=True)


def main():
    r = aws("secretsmanager", "get-secret-value", "--secret-id", API_SECRET,
            "--query", "SecretString", "--output", "text")
    if r.returncode:
        sys.exit(f"Could not read {API_SECRET}: {r.stderr.strip()}")
    api = json.loads(r.stdout)

    url = AUTH_URL + "?" + urllib.parse.urlencode({"client_id": api["client_id"], "redirect_uri": CALLBACK})
    print("Opening Schwab login. If no browser opens, go to:\n  " + url + "\n")
    webbrowser.open(url)
    pasted = input("After allowing access, paste the full https://127.0.0.1:8182/?code=... address:\n> ").strip()
    code = urllib.parse.parse_qs(urllib.parse.urlparse(pasted).query).get("code", [None])[0]
    if not code:
        sys.exit("No ?code= in that address. Run it again and paste the whole URL.")

    basic = base64.b64encode(f"{api['client_id']}:{api['client_secret']}".encode()).decode()
    req = urllib.request.Request(
        TOKEN_URL, method="POST",
        data=urllib.parse.urlencode({"grant_type": "authorization_code", "code": code,
                                     "redirect_uri": CALLBACK}).encode(),
        headers={"Authorization": "Basic " + basic, "Content-Type": "application/x-www-form-urlencoded"})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            j = json.loads(resp.read())
    except urllib.error.HTTPError as e:
        body = e.read()
        if body[:2] == b"\x1f\x8b":   # Schwab gzips error bodies even unasked
            body = gzip.decompress(body)
        sys.exit(f"Token exchange failed ({e.code}): {body.decode(errors='replace')[:300]}\n"
                 "The code is only valid for ~30 seconds; run it again and paste quickly.")

    now = time.time()
    tokens = json.dumps({"access_token": j["access_token"], "refresh_token": j["refresh_token"],
                         "access_expires": now + int(j.get("expires_in", 1800)), "refresh_issued": now})
    # Secret value goes in on stdin so it never shows up in the process list.
    r = aws("secretsmanager", "put-secret-value", "--secret-id", TOKEN_SECRET,
            "--secret-string", "file:///dev/stdin", stdin=tokens)
    if r.returncode and "ResourceNotFoundException" in r.stderr:
        r = aws("secretsmanager", "create-secret", "--name", TOKEN_SECRET,
                "--description", "Schwab API OAuth tokens, written by schwab_login.py",
                "--secret-string", "file:///dev/stdin", stdin=tokens)
    if r.returncode:
        sys.exit(f"Could not save {TOKEN_SECRET}: {r.stderr.strip()}")
    expires = time.strftime("%a %b %d %I:%M %p", time.localtime(now + 7 * 86400))
    print(f"Saved to {TOKEN_SECRET}. Login good until about {expires}.")


if __name__ == "__main__":
    main()

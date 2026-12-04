"""
Minimal Schwab Market Data client for the Lambdas.

Credentials live in Secrets Manager, never in code or Terraform:
  schwab/api     {"client_id": ..., "client_secret": ...}       set by hand
  schwab/tokens  {"access_token", "refresh_token",
                  "access_expires", "refresh_issued"}            written by schwab_login.py

The access token lasts 30 minutes and is refreshed here as needed. The refresh
token lasts 7 days and can only be renewed by a browser login, so
schwab_login.py has to be run once a week; refresh_age_days() lets the
handlers warn before it lapses.
"""

import base64
import json
import os
import threading
import time

import boto3
import requests

API_SECRET = os.environ.get("SCHWAB_API_SECRET", "schwab/api")
TOKEN_SECRET = os.environ.get("SCHWAB_TOKEN_SECRET", "schwab/tokens")
TOKEN_URL = "https://api.schwabapi.com/v1/oauth/token"
BASE = "https://api.schwabapi.com/marketdata/v1"
REFRESH_TTL_DAYS = 7


class AuthExpired(Exception):
    """The 7-day refresh token is gone; someone has to run schwab_login.py."""


class Schwab:
    def __init__(self, rate_per_min=110):
        self.sm = boto3.client("secretsmanager")
        self.api = json.loads(self.sm.get_secret_value(SecretId=API_SECRET)["SecretString"])
        try:
            self.tok = json.loads(self.sm.get_secret_value(SecretId=TOKEN_SECRET)["SecretString"])
        except self.sm.exceptions.ResourceNotFoundException:
            raise AuthExpired(f"{TOKEN_SECRET} missing: schwab_login.py has never been run")
        self.http = requests.Session()
        self.lock = threading.Lock()
        self.gap = 60.0 / rate_per_min   # Schwab allows ~120 market-data calls a minute
        self.next_slot = 0.0

    # ---- auth
    def refresh_age_days(self):
        return (time.time() - self.tok.get("refresh_issued", 0)) / 86400

    def _basic(self):
        raw = f"{self.api['client_id']}:{self.api['client_secret']}".encode()
        return "Basic " + base64.b64encode(raw).decode()

    def _refresh(self):
        r = self.http.post(TOKEN_URL, headers={"Authorization": self._basic()},
                           data={"grant_type": "refresh_token", "refresh_token": self.tok["refresh_token"]},
                           timeout=30)
        if r.status_code in (400, 401):
            raise AuthExpired(f"refresh rejected ({r.status_code}): {r.text[:200]}")
        r.raise_for_status()
        j = r.json()
        self.tok["access_token"] = j["access_token"]
        self.tok["access_expires"] = time.time() + int(j.get("expires_in", 1800))
        if j.get("refresh_token"):
            self.tok["refresh_token"] = j["refresh_token"]
        self.sm.put_secret_value(SecretId=TOKEN_SECRET, SecretString=json.dumps(self.tok))

    def _token(self):
        with self.lock:
            if time.time() > self.tok.get("access_expires", 0) - 120:
                self._refresh()
            return self.tok["access_token"]

    # ---- requests
    def _wait_slot(self):
        with self.lock:
            now = time.monotonic()
            slot = max(now, self.next_slot)
            self.next_slot = slot + self.gap
        if slot > now:
            time.sleep(slot - now)

    def get(self, path, params, retries=3):
        for attempt in range(retries + 1):
            self._wait_slot()
            r = self.http.get(BASE + path, params=params, timeout=60,
                              headers={"Authorization": f"Bearer {self._token()}"})
            if r.status_code == 401 and attempt < retries:
                self.tok["access_expires"] = 0   # force a refresh and retry
                continue
            if r.status_code in (429, 500, 502, 503, 504) and attempt < retries:
                time.sleep(2 * (attempt + 1))
                continue
            r.raise_for_status()
            return r.json()

    def chain(self, symbol, from_date=None, to_date=None):
        p = {"symbol": symbol, "contractType": "ALL", "includeUnderlyingQuote": "true"}
        if from_date:
            p["fromDate"] = from_date
        if to_date:
            p["toDate"] = to_date
        return self.get("/chains", p)

    def quotes(self, symbols):
        """Quotes keyed by symbol; option symbols are the padded OCC form Schwab returns."""
        out = {}
        for i in range(0, len(symbols), 100):
            out.update(self.get("/quotes", {"symbols": ",".join(symbols[i:i + 100]), "fields": "quote"}))
        return out

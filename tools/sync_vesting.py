#!/usr/bin/env python3
"""
Automated Total Rewards stock vesting exporter & syncer for Dividend Tracker.

Designed to run monthly via Windows Task Scheduler (see
tools/register_vesting_task.ps1) with Python stdlib only — no pip packages.

Modes:
  1. Default (automated): opens https://totalrewards.azurefd.net/stock in a
     dedicated Microsoft Edge profile (so Windows Entra ID SSO works and it
     never collides with your main Edge window), clicks "Download stock details
     (Excel)", parses StockExport.xlsx, and pushes the vesting schedule to the
     Cloudflare Worker's POST /vesting/push endpoint.
  2. File mode (--file path/to/StockExport.xlsx|.csv|.json): parses a local
     export directly and pushes it to the worker.
  3. Dry run (--dry-run): parses and prints the normalized schedule without
     uploading anything.
"""
from __future__ import annotations

import argparse
import base64
import csv
import datetime as dt
import hashlib
import json
import os
import re
import socket
import struct
import subprocess
import sys
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from typing import Any

TOTAL_REWARDS_URL = "https://totalrewards.azurefd.net/stock"
TOTAL_REWARDS_CASH_URL = "https://totalrewards.azurefd.net/cash"
DEFAULT_ORIGIN = "https://michaelens.github.io"
REPO_ROOT = Path(__file__).resolve().parent.parent
APP_DATA_DIR = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "DivTracker"
LOG_PATH = APP_DATA_DIR / "vesting-sync.log"
CONFIG_PATH = APP_DATA_DIR / "vesting-sync.json"
DPAPI_KEY_PATH = APP_DATA_DIR / "sync-key.dpapi"
EDGE_PROFILE_DIR = APP_DATA_DIR / "EdgeProfile"
DOWNLOAD_DIR = APP_DATA_DIR / "Downloads"

EXCEL_EPOCH = dt.date(1899, 12, 30)  # Excel 1900 date system (with Lotus leap bug)

NS_MAIN = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
NS_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
NS_PKG_REL = "http://schemas.openxmlformats.org/package/2006/relationships"


def log(message: str) -> None:
    ts = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{ts}] {message}"
    print(line, flush=True)
    try:
        APP_DATA_DIR.mkdir(parents=True, exist_ok=True)
        with LOG_PATH.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except OSError:
        pass


def normalize_passphrase(value: str) -> str:
    """Matches worker/src/auth.js and docs/app.js normalizePassphrase."""
    import unicodedata

    folded = unicodedata.normalize("NFKD", value or "").lower()
    return re.sub(r"[^a-z0-9]+", "", folded)


def read_worker_base_from_repo() -> str:
    cfg = REPO_ROOT / "docs" / "config.js"
    if not cfg.exists():
        return ""
    text = cfg.read_text(encoding="utf-8")
    m = re.search(r'WORKER_BASE\s*:\s*["\']([^"\']+)["\']', text)
    return m.group(1).rstrip("/") if m else ""


def load_local_config() -> dict[str, Any]:
    if CONFIG_PATH.exists():
        try:
            return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            pass
    return {}


def read_dpapi_sync_key() -> str:
    if not DPAPI_KEY_PATH.exists():
        return ""
    try:
        hex_blob = DPAPI_KEY_PATH.read_text(encoding="utf-8-sig").strip()
        blob_bytes = bytes.fromhex(hex_blob)
    except (OSError, ValueError):
        return ""
    if os.name != "nt":
        return ""
    import ctypes
    from ctypes import wintypes

    class DATA_BLOB(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_byte))]

    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32
    in_buf = ctypes.create_string_buffer(blob_bytes, len(blob_bytes))
    in_blob = DATA_BLOB(len(blob_bytes), ctypes.cast(in_buf, ctypes.POINTER(ctypes.c_byte)))
    out_blob = DATA_BLOB()
    if not crypt32.CryptUnprotectData(
        ctypes.byref(in_blob), None, None, None, None, 0, ctypes.byref(out_blob)
    ):
        return ""
    try:
        raw = ctypes.string_at(out_blob.pbData, out_blob.cbData)
        return raw.decode("utf-16-le").strip()
    finally:
        kernel32.LocalFree(out_blob.pbData)


def resolve_sync_key(cli_key: str | None) -> str:
    for candidate in (
        cli_key,
        os.environ.get("DIVTRACKER_SYNC_KEY"),
        read_dpapi_sync_key(),
    ):
        if candidate and candidate.strip():
            return candidate.strip()
    return ""


# ---------------------------------------------------------------- XLSX parser


def _col_to_index(cell_ref: str) -> int:
    letters = "".join(ch for ch in cell_ref if ch.isalpha()).upper()
    idx = 0
    for ch in letters:
        idx = idx * 26 + (ord(ch) - ord("A") + 1)
    return max(0, idx - 1)


def _parse_date_value(raw: Any) -> str | None:
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    # Excel serial number (e.g., 46123 or 46123.0)
    if re.fullmatch(r"\d+(\.\d+)?", text):
        serial = float(text)
        if 20000 <= serial <= 90000:
            return (EXCEL_EPOCH + dt.timedelta(days=int(round(serial)))).isoformat()
    # ISO YYYY-MM-DD (with optional time)
    m = re.match(r"^(\d{4})-(\d{2})-(\d{2})", text)
    if m:
        return f"{m.group(1)}-{m.group(2)}-{m.group(3)}"
    # US M/D/YYYY or MM/DD/YYYY
    m = re.match(r"^(\d{1,2})/(\d{1,2})/(\d{4})", text)
    if m:
        return f"{int(m.group(3)):04d}-{int(m.group(1)):02d}-{int(m.group(2)):02d}"
    for fmt in ("%b %d, %Y", "%B %d, %Y", "%d-%b-%Y", "%d-%b-%y"):
        try:
            return dt.datetime.strptime(text, fmt).date().isoformat()
        except ValueError:
            continue
    return None


def _parse_float(raw: Any) -> float | None:
    if raw is None:
        return None
    cleaned = re.sub(r"[$,\s]", "", str(raw).strip())
    if not cleaned:
        return None
    try:
        val = float(cleaned)
        return val if val > 0 else None
    except ValueError:
        return None


def _read_xlsx_sheets(path: Path) -> list[tuple[str, list[list[str]]]]:
    """Read all worksheets from an .xlsx file using Python stdlib only."""
    with zipfile.ZipFile(path, "r") as zf:
        shared_strings: list[str] = []
        if "xl/sharedStrings.xml" in zf.namelist():
            ss_root = ET.fromstring(zf.read("xl/sharedStrings.xml"))
            for si in ss_root.findall(f"{{{NS_MAIN}}}si"):
                parts = [t.text or "" for t in si.iter(f"{{{NS_MAIN}}}t")]
                shared_strings.append("".join(parts))

        rels_map: dict[str, str] = {}
        rels_path = "xl/_rels/workbook.xml.rels"
        if rels_path in zf.namelist():
            rels_root = ET.fromstring(zf.read(rels_path))
            for rel in rels_root.findall(f"{{{NS_PKG_REL}}}Relationship"):
                rid = rel.attrib.get("Id", "")
                target = rel.attrib.get("Target", "").lstrip("/")
                if not target.startswith("xl/"):
                    target = "xl/" + target
                rels_map[rid] = target

        wb_root = ET.fromstring(zf.read("xl/workbook.xml"))
        sheets_meta: list[tuple[str, str]] = []
        for sheet in wb_root.findall(f".//{{{NS_MAIN}}}sheet"):
            name = sheet.attrib.get("name", "Sheet")
            rid = sheet.attrib.get(f"{{{NS_REL}}}id", "")
            target = rels_map.get(rid, "")
            if target and target in zf.namelist():
                sheets_meta.append((name, target))

        result: list[tuple[str, list[list[str]]]] = []
        for name, target in sheets_meta:
            root = ET.fromstring(zf.read(target))
            rows: list[list[str]] = []
            for row_el in root.findall(f".//{{{NS_MAIN}}}sheetData/{{{NS_MAIN}}}row"):
                cells_by_col: dict[int, str] = {}
                max_col = -1
                for cell in row_el.findall(f"{{{NS_MAIN}}}c"):
                    ref = cell.attrib.get("r", "")
                    col_idx = _col_to_index(ref) if ref else (max_col + 1)
                    max_col = max(max_col, col_idx)
                    ctype = cell.attrib.get("t", "")
                    val = ""
                    if ctype == "s":
                        v_el = cell.find(f"{{{NS_MAIN}}}v")
                        if v_el is not None and v_el.text is not None:
                            s_idx = int(v_el.text)
                            if 0 <= s_idx < len(shared_strings):
                                val = shared_strings[s_idx]
                    elif ctype == "inlineStr":
                        val = "".join(t.text or "" for t in cell.iter(f"{{{NS_MAIN}}}t"))
                    else:
                        v_el = cell.find(f"{{{NS_MAIN}}}v")
                        if v_el is not None and v_el.text is not None:
                            val = v_el.text
                    cells_by_col[col_idx] = val
                if max_col >= 0:
                    row_list = [cells_by_col.get(i, "") for i in range(max_col + 1)]
                    if any(c.strip() for c in row_list):
                        rows.append(row_list)
            result.append((name, rows))
        return result


DATE_HEADER_RE = re.compile(r"^(vest(\s*date)?|vesting\s*date|date)$", re.I)
SHARES_HEADER_RE = re.compile(
    r"^(shares|quantity|qty|unvested\s*shares|shares\s*vesting|number\s*of\s*shares|vest(ing)?\s*shares)$",
    re.I,
)
SYMBOL_HEADER_RE = re.compile(r"^(symbol|ticker)$", re.I)
AWARD_HEADER_RE = re.compile(
    r"^(award(\s*type|\s*name|\s*number|\s*id)?|grant(\s*name|\s*id|\s*type)?)$",
    re.I,
)
STATUS_HEADER_RE = re.compile(r"^status$", re.I)


def extract_vests_from_rows(
    rows: list[list[str]], default_symbol: str = "MSFT"
) -> list[dict[str, Any]]:
    header_idx = -1
    date_col = shares_col = symbol_col = award_col = status_col = -1

    for i, row in enumerate(rows[:30]):
        cleaned = [c.strip() for c in row]
        d_col = next((j for j, c in enumerate(cleaned) if DATE_HEADER_RE.match(c)), -1)
        q_col = next((j for j, c in enumerate(cleaned) if SHARES_HEADER_RE.match(c)), -1)
        if d_col != -1 and q_col != -1:
            header_idx = i
            date_col, shares_col = d_col, q_col
            symbol_col = next((j for j, c in enumerate(cleaned) if SYMBOL_HEADER_RE.match(c)), -1)
            award_col = next((j for j, c in enumerate(cleaned) if AWARD_HEADER_RE.match(c)), -1)
            status_col = next((j for j, c in enumerate(cleaned) if STATUS_HEADER_RE.match(c)), -1)
            break

    if header_idx == -1:
        return []

    vests: list[dict[str, Any]] = []
    for row in rows[header_idx + 1 :]:
        if len(row) <= max(date_col, shares_col):
            continue
        if status_col != -1 and status_col < len(row):
            if re.search(r"cancel|forfeit", row[status_col], re.I):
                continue
        date_iso = _parse_date_value(row[date_col])
        shares = _parse_float(row[shares_col])
        if not date_iso or shares is None:
            continue
        symbol = (
            row[symbol_col].strip().upper()
            if (symbol_col != -1 and symbol_col < len(row) and row[symbol_col].strip())
            else default_symbol.upper()
        )
        award = (
            row[award_col].strip()
            if (award_col != -1 and award_col < len(row))
            else ""
        )
        entry: dict[str, Any] = {
            "date": date_iso,
            "symbol": symbol,
            "shares": round(shares, 4),
        }
        if award:
            entry["award"] = award[:80]
        vests.append(entry)

    vests.sort(key=lambda v: (v["date"], v["symbol"], v.get("award", "")))
    return vests


def parse_vesting_file(path: Path, default_symbol: str = "MSFT") -> dict[str, Any]:
    suffix = path.suffix.lower()
    vests: list[dict[str, Any]] = []

    if suffix == ".xlsx":
        sheets = _read_xlsx_sheets(path)
        # Prefer the "Vest Schedules" sheet from Total Rewards StockExport.xlsx.
        ordered = sorted(
            sheets,
            key=lambda item: (0 if "vest" in item[0].lower() else 1),
        )
        for _name, rows in ordered:
            vests = extract_vests_from_rows(rows, default_symbol)
            if vests:
                break
    elif suffix == ".json":
        parsed = json.loads(path.read_text(encoding="utf-8"))
        raw_list = (
            parsed
            if isinstance(parsed, list)
            else (parsed.get("schedule", parsed).get("vests", []))
        )
        for item in raw_list:
            date_iso = _parse_date_value(item.get("date"))
            shares = _parse_float(item.get("shares"))
            if not date_iso or shares is None:
                continue
            entry: dict[str, Any] = {
                "date": date_iso,
                "symbol": str(item.get("symbol") or default_symbol).strip().upper(),
                "shares": round(shares, 4),
            }
            if item.get("award"):
                entry["award"] = str(item["award"]).strip()[:80]
            vests.append(entry)
        vests.sort(key=lambda v: (v["date"], v["symbol"], v.get("award", "")))
    else:
        with path.open("r", encoding="utf-8-sig", newline="") as fh:
            rows = list(csv.reader(fh))
        vests = extract_vests_from_rows(rows, default_symbol)

    if not vests:
        raise ValueError(f"No valid vesting rows found in {path.name}.")

    return {
        "symbol": default_symbol.upper(),
        "updatedAt": dt.datetime.now(dt.timezone.utc).isoformat().replace("+00:00", "Z"),
        "source": "Total Rewards",
        "vests": vests,
    }


# ------------------------------------------- Minimal stdlib CDP / Edge client


class _SimpleWebSocket:
    """Minimal RFC 6455 text WebSocket client over localhost for Edge CDP."""

    def __init__(self, host: str, port: int, path: str, timeout: float = 15.0) -> None:
        self.sock = socket.create_connection((host, port), timeout=timeout)
        self.sock.settimeout(timeout)
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        req = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host}:{port}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n"
        )
        self.sock.sendall(req.encode("ascii"))
        resp = b""
        while b"\r\n\r\n" not in resp:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise RuntimeError("WebSocket handshake closed prematurely.")
            resp += chunk
        if b"101" not in resp.split(b"\r\n", 1)[0]:
            raise RuntimeError(f"WebSocket upgrade rejected: {resp[:120]!r}")
        self._buf = resp.split(b"\r\n\r\n", 1)[1]

    def _recv_exact(self, n: int) -> bytes:
        while len(self._buf) < n:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise RuntimeError("WebSocket connection closed.")
            self._buf += chunk
        out, self._buf = self._buf[:n], self._buf[n:]
        return out

    def send_text(self, text: str) -> None:
        payload = text.encode("utf-8")
        mask = os.urandom(4)
        header = bytearray([0x81])
        length = len(payload)
        if length < 126:
            header.append(0x80 | length)
        elif length < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", length))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", length))
        header.extend(mask)
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        self.sock.sendall(bytes(header) + masked)

    def recv_text(self) -> str:
        while True:
            b1, b2 = self._recv_exact(2)
            opcode = b1 & 0x0F
            length = b2 & 0x7F
            if length == 126:
                length = struct.unpack("!H", self._recv_exact(2))[0]
            elif length == 127:
                length = struct.unpack("!Q", self._recv_exact(8))[0]
            data = self._recv_exact(length)
            if opcode == 0x8:
                raise RuntimeError("WebSocket closed by browser.")
            if opcode == 0x9:
                # Ping -> respond with Pong
                continue
            if opcode == 0x1:
                return data.decode("utf-8", errors="replace")

    def close(self) -> None:
        try:
            self.sock.close()
        except OSError:
            pass


def _find_edge_binary() -> str:
    candidates = [
        Path(os.environ.get("PROGRAMFILES(X86)", "")) / "Microsoft/Edge/Application/msedge.exe",
        Path(os.environ.get("PROGRAMFILES", "")) / "Microsoft/Edge/Application/msedge.exe",
        Path(os.environ.get("LOCALAPPDATA", "")) / "Microsoft/Edge/Application/msedge.exe",
    ]
    for path in candidates:
        if path.is_file():
            return str(path)
    raise FileNotFoundError("Could not find msedge.exe on this machine.")


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _cdp_call(ws: _SimpleWebSocket, call_id: int, method: str, params: dict | None = None) -> dict:
    ws.send_text(json.dumps({"id": call_id, "method": method, "params": params or {}}))
    while True:
        msg = json.loads(ws.recv_text())
        if msg.get("id") == call_id:
            return msg


CLICK_EXPORT_JS = r"""
(() => {
  const candidates = Array.from(document.querySelectorAll('a, button, [role="button"]'));
  const match = candidates.find((el) => {
    const text = (el.innerText || el.textContent || '').trim();
    const label = (el.getAttribute('aria-label') || el.getAttribute('title') || '').trim();
    const combined = `${text} ${label}`;
    return /download\s+stock\s+details|stockexport|export.*excel/i.test(combined);
  });
  if (!match) return { found: false, url: location.href, title: document.title };
  match.click();
  return { found: true, text: (match.innerText || match.getAttribute('aria-label') || '').trim() };
})()
"""


READ_CASH_LINES_JS = r"""
(() => {
  const text = (document.body && document.body.innerText) || '';
  return text.split(/\r?\n/).map((s) => s.trim()).filter(Boolean);
})()
"""


def parse_annual_base_pay_from_lines(lines: list[str]) -> tuple[float, str] | None:
    """Extract (annual_salary, currency) from Total Rewards /cash text lines."""
    amount_re = re.compile(r"^\$?\s*([\d,]+(?:\.\d{1,2})?)\s*([A-Z]{3})?$", re.I)
    for i, line in enumerate(lines):
        if not re.fullmatch(r"annual\s+base\s+pay", line.strip(), re.I):
            continue
        # On Total Rewards /cash, the amount card renders directly above the
        # "Annual base pay" caption (e.g. "250,000\u00a0USD"). Check nearby
        # lines before and after in case layout changes.
        for offset in (-1, -2, 1, 2):
            j = i + offset
            if 0 <= j < len(lines):
                candidate = lines[j].replace("\u00a0", " ").strip()
                m = amount_re.match(candidate)
                if m:
                    val = float(m.group(1).replace(",", ""))
                    if val >= 1000:
                        currency = (m.group(2) or "USD").upper()
                        return (round(val, 2), currency)
    return None


def export_from_total_rewards(timeout_seconds: int = 180) -> tuple[Path, tuple[float, str] | None]:
    edge_bin = _find_edge_binary()
    port = _free_port()
    EDGE_PROFILE_DIR.mkdir(parents=True, exist_ok=True)
    DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)

    # Clear previous exports in our dedicated download directory.
    for old in DOWNLOAD_DIR.glob("StockExport*"):
        try:
            old.unlink()
        except OSError:
            pass

    log(f"Launching Edge to {TOTAL_REWARDS_URL} (timeout {timeout_seconds}s)...")
    proc = subprocess.Popen(
        [
            edge_bin,
            f"--remote-debugging-port={port}",
            f"--user-data-dir={EDGE_PROFILE_DIR}",
            "--no-first-run",
            "--no-default-browser-check",
            TOTAL_REWARDS_URL,
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )

    ws: _SimpleWebSocket | None = None
    try:
        deadline = time.monotonic() + timeout_seconds
        ws_url = None
        while time.monotonic() < deadline and not ws_url:
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/json", timeout=2) as resp:
                    targets = json.loads(resp.read().decode("utf-8"))
                for t in targets:
                    if t.get("type") == "page" and t.get("webSocketDebuggerUrl"):
                        ws_url = t["webSocketDebuggerUrl"]
                        break
            except Exception:
                time.sleep(0.5)

        if not ws_url:
            raise TimeoutError("Timed out waiting for Edge debugging port.")

        ws_path = "/" + ws_url.split("://", 1)[1].split("/", 1)[1]
        ws = _SimpleWebSocket("127.0.0.1", port, ws_path, timeout=15.0)
        call_id = 1
        _cdp_call(
            ws,
            call_id,
            "Browser.setDownloadBehavior",
            {"behavior": "allow", "downloadPath": str(DOWNLOAD_DIR)},
        )
        call_id += 1

        clicked = False
        downloaded_path: Path | None = None
        while time.monotonic() < deadline:
            if not clicked:
                res = _cdp_call(
                    ws,
                    call_id,
                    "Runtime.evaluate",
                    {"expression": CLICK_EXPORT_JS, "returnByValue": True},
                )
                call_id += 1
                val = (res.get("result") or {}).get("result", {}).get("value") or {}
                if val.get("found"):
                    clicked = True
                    log(f"Clicked export control: {val.get('text')!r}")

            # Check for a completed .xlsx file in DOWNLOAD_DIR.
            xlsx_files = [
                p for p in DOWNLOAD_DIR.glob("*.xlsx") if not p.name.endswith(".crdownload")
            ]
            if xlsx_files:
                newest = max(xlsx_files, key=lambda p: p.stat().st_mtime)
                size1 = newest.stat().st_size
                time.sleep(0.6)
                if newest.exists() and newest.stat().st_size == size1 and size1 > 0:
                    log(f"Downloaded {newest.name} ({size1} bytes).")
                    downloaded_path = newest
                    break

            time.sleep(1.5)

        if downloaded_path is None:
            raise TimeoutError(
                f"Timed out after {timeout_seconds}s waiting for StockExport.xlsx from Total Rewards. "
                "If Entra ID login/MFA was required, complete sign-in in the Edge window or run with --file."
            )

        # Best-effort: also capture Annual base pay from /cash in the same SSO session.
        salary_info: tuple[float, str] | None = None
        try:
            _cdp_call(ws, call_id, "Page.navigate", {"url": TOTAL_REWARDS_CASH_URL})
            call_id += 1
            cash_deadline = min(deadline, time.monotonic() + 25)
            while time.monotonic() < cash_deadline:
                time.sleep(1.5)
                res = _cdp_call(
                    ws,
                    call_id,
                    "Runtime.evaluate",
                    {"expression": READ_CASH_LINES_JS, "returnByValue": True},
                )
                call_id += 1
                lines = (res.get("result") or {}).get("result", {}).get("value")
                if isinstance(lines, list):
                    salary_info = parse_annual_base_pay_from_lines(lines)
                    if salary_info:
                        log(f"Captured annual base pay from Total Rewards /cash ({salary_info[1]}).")
                        break
        except Exception as exc:
            log(f"Note: could not read annual base pay from /cash ({exc}); continuing with vesting only.")

        return downloaded_path, salary_info
    finally:
        if ws is not None:
            ws.close()
        try:
            proc.terminate()
            proc.wait(timeout=5)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass


# -------------------------------------------------------------- Worker upload


def push_to_worker(
    schedule: dict[str, Any], worker_base: str, sync_key: str, origin: str
) -> dict[str, Any]:
    url = worker_base.rstrip("/") + "/vesting/push"
    body = json.dumps(schedule).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Origin": origin,
            "X-Sync-Key": normalize_passphrase(sync_key),
            "User-Agent": "DivTracker-VestingSync/1.0",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"Worker returned HTTP {exc.code}: {detail}") from exc


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Export Total Rewards vesting schedule and push it to the Dividend Tracker worker."
    )
    parser.add_argument(
        "--file",
        type=Path,
        help="Parse a local StockExport.xlsx, CSV, or JSON file instead of launching Edge.",
    )
    parser.add_argument("--symbol", default="MSFT", help="Default ticker symbol (default: MSFT).")
    parser.add_argument("--worker-base", help="Override Cloudflare Worker base URL.")
    parser.add_argument("--origin", help="Override Origin header (must match ALLOWED_ORIGINS).")
    parser.add_argument("--sync-key", help="Override SYNC_PASSPHRASE.")
    parser.add_argument("--timeout", type=int, default=180, help="Edge export timeout in seconds.")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Parse and print the normalized vesting JSON without pushing to the worker.",
    )
    args = parser.parse_args(argv)

    cfg = load_local_config()
    worker_base = (
        args.worker_base
        or os.environ.get("DIVTRACKER_WORKER_BASE")
        or cfg.get("workerBase")
        or read_worker_base_from_repo()
    )
    origin = (
        args.origin
        or os.environ.get("DIVTRACKER_ORIGIN")
        or cfg.get("origin")
        or DEFAULT_ORIGIN
    )

    try:
        salary_info: tuple[float, str] | None = None
        if args.file:
            export_path = args.file
        else:
            export_path, salary_info = export_from_total_rewards(args.timeout)
        schedule = parse_vesting_file(export_path, default_symbol=args.symbol)
        if salary_info:
            schedule["annualSalary"] = salary_info[0]
            schedule["salaryCurrency"] = salary_info[1]
        log(f"Parsed {len(schedule['vests'])} vest entries from {export_path.name}.")

        if args.dry_run:
            print(json.dumps(schedule, indent=2))
            return 0

        if not worker_base:
            raise RuntimeError("WORKER_BASE is not configured. Set it in docs/config.js or pass --worker-base.")
        sync_key = resolve_sync_key(args.sync_key)
        if not sync_key:
            raise RuntimeError(
                "SYNC_PASSPHRASE not found. Run tools\\register_vesting_task.ps1 -Configure "
                "or set DIVTRACKER_SYNC_KEY."
            )

        resp = push_to_worker(schedule, worker_base, sync_key, origin)
        log(f"Pushed {resp.get('count', len(schedule['vests']))} vests to {worker_base}/vesting/push.")
        return 0
    except Exception as exc:
        log(f"ERROR: {exc}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
"""
Günlük Türkiye ortalama pompa akaryakıt fiyatlarını (Ankara referans)
Opet resmi JSON API ve Petrol Ofisi resmi tablosundan çekip
repo kökündeki `yakit_fiyatlari.json` dosyasına yazar.

Yalnızca Python standart kütüphanesi kullanır (harici paket gerekmez).
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import pathlib
import re
import sys
import urllib.error
import urllib.request
from typing import Any

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
OUTPUT_PATH = REPO_ROOT / "yakit_fiyatlari.json"

OPET_ANKARA_URL = (
    "https://api.opet.com.tr/api/fuelprices/prices"
    "?ProvinceCode=06&IncludeAllProducts=true"
)
PETROL_OFISI_ANKARA_URL = (
    "https://www.petrolofisi.com.tr/akaryakit-fiyatlari/ankara-akaryakit-fiyatlari"
)

USER_AGENT = (
    "Mozilla/5.0 (compatible; RotalinkFuelBot/1.0; +https://rotalink.tr)"
)

BOUNDS: dict[str, tuple[float, float]] = {
    "benzin": (20.0, 500.0),
    "motorin": (20.0, 500.0),
    "lpg": (10.0, 300.0),
    "elektrik_kwh": (2.0, 100.0),
}

DEFAULT_ELEKTRIK_KWH = 12.50
MAX_DAILY_JUMP_RATIO = 0.35


def _http_get_text(url: str, timeout: int = 20) -> str:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "application/json, text/html;q=0.9, */*;q=0.8",
            "Accept-Language": "tr-TR,tr;q=0.9",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        charset = resp.headers.get_content_charset() or "utf-8"
        return resp.read().decode(charset, errors="replace")


def _parse_float(raw: Any) -> float | None:
    if isinstance(raw, (int, float)):
        val = float(raw)
        return val if val > 0 else None
    if not isinstance(raw, str):
        return None
    cleaned = raw.strip().replace(",", ".")
    try:
        val = float(cleaned)
        return val if val > 0 else None
    except ValueError:
        return None


def _in_bounds(key: str, value: float | None) -> bool:
    if value is None:
        return False
    lo, hi = BOUNDS[key]
    return lo <= value <= hi


def fetch_opet() -> dict[str, float]:
    """Opet resmi JSON API'den Ankara Benzin 95 ve Motorin fiyatlarını çeker."""
    raw = _http_get_text(OPET_ANKARA_URL)
    data = json.loads(raw)
    if not isinstance(data, list) or not data:
        raise ValueError("Opet API boş liste döndürdü")

    # Çankaya veya ilk ilçe kaydını al (Ankara merkez fiyatları eşittir).
    selected = next(
        (d for d in data if str(d.get("districtName", "")).upper() == "ÇANKAYA"),
        data[0],
    )
    prices = selected.get("prices") or []
    out: dict[str, float] = {}
    for item in prices:
        code = str(item.get("productCode", "")).upper()
        name = str(item.get("productName", "")).lower()
        amount = _parse_float(item.get("amount"))
        if amount is None:
            continue
        if (code == "A100" or "benzin 95" in name) and "benzin" not in out:
            if _in_bounds("benzin", amount):
                out["benzin"] = round(amount, 2)
        elif (code in {"A128", "A121"} or "motorin" in name) and "motorin" not in out:
            if _in_bounds("motorin", amount):
                out["motorin"] = round(amount, 2)
    return out


def fetch_petrol_ofisi() -> dict[str, float]:
    """Petrol Ofisi Ankara resmi fiyat tablosundan Benzin, Motorin ve LPG çeker."""
    html = _http_get_text(PETROL_OFISI_ANKARA_URL)

    thead_match = re.search(r"<thead[^>]*>(.*?)</thead>", html, re.S | re.I)
    if not thead_match:
        raise ValueError("Petrol Ofisi tablo başlığı bulunamadı")
    headers = [
        re.sub(r"<[^>]+>", "", h).strip().lower()
        for h in re.findall(r"<th[^>]*>(.*?)</th>", thead_match.group(1), re.S | re.I)
    ]

    # İlk fiyat satırını bul (`with-tax` span değerleri sütun sırasıyla gelir;
    # ilk sütun şehir/ilçe adıdır, fiyat sütunları headers[1:] ile hizalıdır).
    row_match = re.search(
        r'<tr[^>]*class="[^"]*price-row[^"]*"[^>]*>(.*?)</tr>',
        html,
        re.S | re.I,
    )
    if not row_match:
        raise ValueError("Petrol Ofisi fiyat satırı bulunamadı")

    tax_values = re.findall(
        r'class="[^"]*with-tax[^"]*"[^>]*>\s*([0-9]+(?:[.,][0-9]+)?)\s*<',
        row_match.group(1),
        re.S | re.I,
    )
    if not tax_values:
        raise ValueError("Petrol Ofisi KDV dahil fiyat değerleri bulunamadı")

    price_headers = headers[1:] if headers and "şehir" in headers[0] else headers
    out: dict[str, float] = {}
    for col_name, raw_val in zip(price_headers, tax_values):
        val = _parse_float(raw_val)
        if val is None:
            continue
        if ("kurşunsuz" in col_name or "benzin" in col_name) and "benzin" not in out:
            if _in_bounds("benzin", val):
                out["benzin"] = round(val, 2)
        elif ("diesel" in col_name or "motorin" in col_name) and "motorin" not in out:
            if _in_bounds("motorin", val):
                out["motorin"] = round(val, 2)
        elif ("otogaz" in col_name or "lpg" in col_name) and "lpg" not in out:
            if _in_bounds("lpg", val):
                out["lpg"] = round(val, 2)
    return out


def _load_existing() -> dict[str, Any]:
    if not OUTPUT_PATH.exists():
        return {}
    try:
        data = json.loads(OUTPUT_PATH.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _check_jump(key: str, new_val: float, old_val: float | None, force: bool) -> bool:
    if force or old_val is None or old_val <= 0:
        return True
    ratio = abs(new_val - old_val) / old_val
    return ratio <= MAX_DAILY_JUMP_RATIO


def main() -> int:
    parser = argparse.ArgumentParser(description="Güncel akaryakıt fiyatlarını güncelle")
    parser.add_argument("--dry-run", action="store_true", help="Dosyaya yazmadan sonucu göster")
    parser.add_argument("--force", action="store_true", help="Günlük sıçrama limitini yoksay")
    args = parser.parse_args()

    existing = _load_existing()
    sources_used: list[str] = []

    opet: dict[str, float] = {}
    po: dict[str, float] = {}

    try:
        opet = fetch_opet()
        if opet:
            sources_used.append("Opet")
    except (urllib.error.URLError, TimeoutError, ValueError, json.JSONDecodeError) as exc:
        print(f"[WARN] Opet çekilemedi: {exc}", file=sys.stderr)

    try:
        po = fetch_petrol_ofisi()
        if po:
            sources_used.append("Petrol Ofisi")
    except (urllib.error.URLError, TimeoutError, ValueError) as exc:
        print(f"[WARN] Petrol Ofisi çekilemedi: {exc}", file=sys.stderr)

    if not opet and not po:
        print("[ERROR] Hiçbir kaynaktan fiyat alınamadı; mevcut dosya korundu.", file=sys.stderr)
        return 1

    def resolve_avg(key: str) -> float | None:
        vals = [d[key] for d in (opet, po) if key in d]
        if vals:
            candidate = round(sum(vals) / len(vals), 2)
            old_val = _parse_float(existing.get(key))
            if _in_bounds(key, candidate) and _check_jump(key, candidate, old_val, args.force):
                return candidate
            print(
                f"[WARN] {key} değeri güvenlik kontrolünden geçmedi: yeni={candidate}, eski={old_val}",
                file=sys.stderr,
            )
            return old_val
        return _parse_float(existing.get(key))

    benzin = resolve_avg("benzin")
    motorin = resolve_avg("motorin")
    lpg = resolve_avg("lpg")
    elektrik = _parse_float(existing.get("elektrik_kwh")) or DEFAULT_ELEKTRIK_KWH

    if benzin is None or motorin is None or lpg is None:
        print(
            f"[ERROR] Eksik temel yakıt fiyatı: benzin={benzin}, motorin={motorin}, lpg={lpg}",
            file=sys.stderr,
        )
        return 1

    prices_changed = (
        _parse_float(existing.get("benzin")) != benzin
        or _parse_float(existing.get("motorin")) != motorin
        or _parse_float(existing.get("lpg")) != lpg
        or _parse_float(existing.get("elektrik_kwh")) != round(elektrik, 2)
    )

    today_tr = dt.datetime.now(dt.timezone(dt.timedelta(hours=3))).date().isoformat()
    payload = {
        "guncelleme": today_tr if (prices_changed or not existing.get("guncelleme")) else existing["guncelleme"],
        "kaynak": f"{' & '.join(sources_used)} (Ankara ref.)",
        "benzin": benzin,
        "motorin": motorin,
        "lpg": lpg,
        "elektrik_kwh": round(elektrik, 2),
    }

    formatted = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    print(formatted)

    if args.dry_run:
        return 0

    if not prices_changed and OUTPUT_PATH.exists():
        print("Fiyatlarda değişiklik yok; dosya güncellenmedi.")
        return 0

    OUTPUT_PATH.write_text(formatted, encoding="utf-8")
    print(f"Güncellendi: {OUTPUT_PATH}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

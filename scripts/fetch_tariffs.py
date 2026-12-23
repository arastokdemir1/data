#!/usr/bin/env python3
"""Karayolları'nın resmî tarife PDF'lerini Türkiye'den indirip `tarife-pdf/` içine koyar.

GitHub sunucuları KGM'ye bağlanamadığı için bu betik Türkiye'deki bir bilgisayarda çalışır.
Fiyatı burada DEĞİŞTİRMEZ; okuma, doğrulama, imzalama ve yayın GitHub'daki işin görevidir.

    python3 scripts/fetch_tariffs.py --root .            # yalnız indir
    python3 scripts/fetch_tariffs.py --root . --push     # indir, commit'le, gönder
"""
from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import update_toll_prices as toll


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", default=".")
    parser.add_argument("--push", action="store_true")
    args = parser.parse_args()
    root = Path(args.root).resolve()

    def git(*command: str) -> None:
        subprocess.run(["git", "-C", str(root), *command], check=True, timeout=120)

    if args.push:
        git("pull", "-q", "--rebase", "origin", "main")
    toll.prefetch(toll.all_tariff_urls(root))      # biri bile inmezse hata: yarım kopya yazılmaz
    changed = toll.save_store(root)
    print(f"Değişen dosya: {', '.join(changed) if changed else 'yok'}")
    if args.push:
        git("add", "--sparse", "-A", toll.STORE_DIR)
        git("commit", "-q", "-m", "Resmî tarife kopyası: " + (", ".join(changed) if changed else "kontrol edildi, değişiklik yok"))
        git("pull", "-q", "--rebase", "origin", "main")
        git("push", "-q", "origin", "HEAD:main")
    return 0


if __name__ == "__main__":
    sys.exit(main())

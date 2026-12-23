#!/usr/bin/env python3
"""Akış bozulunca GitHub'da tek bir kayıt (issue) açar, düzelince kapatır.

GitHub, atanan kişiye e-posta/bildirim gönderir. Neden: Kasım 2026'da yakıt akışı bir ay
boyunca hata verdi ve kimse fark etmedi. Aynı akış için aynı anda en fazla bir açık kayıt
olur; bu yüzden yarım saatte bir bildirim gelmez.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from typing import Callable


def gh(*args: str) -> str:
    return subprocess.run(["gh", *args], check=True, capture_output=True, text=True, timeout=60).stdout


def consecutive_failures(runs: list[dict]) -> int:
    """En yeniden geriye, biten koşularda üst üste kaç başarısızlık var."""
    count = 0
    for run in runs:
        if run.get("status") != "completed":
            continue
        if run.get("conclusion") == "success":
            break
        count += 1
    return count


def decide(*, ok: bool, warning: str, previous_failures: int, threshold: int, has_open: bool) -> str:
    """'ac', 'kapat' veya 'bekle'."""
    if ok and not warning:
        return "kapat" if has_open else "bekle"
    if has_open:
        return "bekle"
    if ok:  # çalıştı ama bir fiyat doğrulanamadı
        return "ac"
    return "ac" if previous_failures + 1 >= threshold else "bekle"


def main(run: Callable[..., str] = gh) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--workflow", required=True, help="iş akışı dosyasının adı")
    parser.add_argument("--name", required=True, help="kayıt başlığında görünecek ad")
    parser.add_argument("--status", required=True, help="job.status")
    parser.add_argument("--warning", default="")
    parser.add_argument("--threshold", type=int, default=3)
    args = parser.parse_args()

    ok = args.status == "success"
    title = f"{args.name} akışı ilgi istiyor"
    issues = json.loads(run("issue", "list", "--state", "open", "--limit", "100", "--json", "number,title"))
    number = next((issue["number"] for issue in issues if issue["title"] == title), None)
    failures = 0
    if not ok:
        failures = consecutive_failures(json.loads(run(
            "run", "list", "--workflow", args.workflow, "--limit", "20", "--json", "status,conclusion")))
    action = decide(ok=ok, warning=args.warning, previous_failures=failures,
                    threshold=args.threshold, has_open=number is not None)
    print(f"durum={args.status} önceki_hata={failures} açık_kayıt={number} → {action}")
    if action == "kapat":
        run("issue", "close", str(number), "--comment", "Akış yeniden sorunsuz çalıştı, kapatıldı.")
    elif action == "ac":
        link = (f"{os.getenv('GITHUB_SERVER_URL')}/{os.getenv('GITHUB_REPOSITORY')}"
                f"/actions/runs/{os.getenv('GITHUB_RUN_ID')}")
        reason = args.warning if ok else f"Üst üste {failures + 1} koşu başarısız oldu; yayındaki fiyatlar eskiyor."
        run("issue", "create", "--title", title, "--assignee", os.environ["GITHUB_REPOSITORY_OWNER"],
            "--body", f"{reason}\n\nSon koşu: {link}\n\nAkış düzelince bu kayıt kendiliğinden kapanır.")
    return 0


if __name__ == "__main__":
    sys.exit(main())

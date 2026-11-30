#!/usr/bin/env python3
from __future__ import annotations

import argparse
import ipaddress
import json
import os
import re
import shutil
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Optional

SECRETS_DIR = Path("/root/.secrets/certbot")
CLOUDFLARE_INI = SECRETS_DIR / "cloudflare.ini"
RENEW_SCRIPTS_DIR = Path("/root")
MANUAL_CERTS_BASE = Path("/etc/ssl/custom")
LOG_DIR = Path("/var/log")


def check_root() -> None:
    if os.geteuid() != 0:
        print("❌ Запусти скрипт от root: sudo python3 wildcard_ssl.py")
        sys.exit(1)


def run_cmd(
    cmd: list[str],
    check: bool = True,
) -> subprocess.CompletedProcess:
    return subprocess.run(
        cmd,
        text=True,
        capture_output=True,
        check=check,
    )


def is_valid_domain(domain: str) -> bool:
    """Проверяет обычное DNS-имя, без схемы, пути и wildcard-префикса."""
    if not domain or len(domain) > 253:
        return False

    domain = domain.rstrip(".")
    if domain.startswith("*."):
        return False

    labels = domain.split(".")
    if len(labels) < 2:
        return False

    label_pattern = re.compile(
        r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?$"
    )

    return all(label_pattern.fullmatch(label) for label in labels)


def cf_api_request(
    method: str,
    endpoint: str,
    token: str,
    payload: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    url = f"https://api.cloudflare.com/client/v4{endpoint}"
    headers = {
        "Authorization": f"Bearer {token.strip()}",
        "Content-Type": "application/json",
    }

    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    request = urllib.request.Request(
        url,
        data=data,
        headers=headers,
        method=method.upper(),
    )

    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            result = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as error:
        body = error.read().decode("utf-8", errors="replace")
        raise RuntimeError(
            f"Cloudflare API HTTP {error.code}: {body}"
        ) from error
    except urllib.error.URLError as error:
        raise RuntimeError(
            f"Ошибка подключения к Cloudflare API: {error.reason}"
        ) from error
    except json.JSONDecodeError as error:
        raise RuntimeError("Cloudflare API вернул некорректный JSON.") from error

    if not isinstance(result, dict):
        raise RuntimeError("Неожиданный формат ответа Cloudflare API.")

    return result


def find_cf_zone(domain: str, token: str) -> tuple[str, str]:
    """
    Ищет наиболее подходящую существующую Cloudflare-зону.
    Для example.com должна быть найдена зона example.com.
    """
    labels = domain.split(".")

    for index in range(len(labels) - 1):
        candidate = ".".join(labels[index:])
        query = urllib.parse.urlencode({"name": candidate})
        response = cf_api_request("GET", f"/zones?{query}", token)

        if response.get("success") and response.get("result"):
            zone = response["result"][0]
            zone_name = zone.get("name", "")
            zone_id = zone.get("id", "")

            if zone_name and zone_id and (
                domain == zone_name or domain.endswith("." + zone_name)
            ):
                return zone_id, zone_name

    raise RuntimeError(
        f"Не найдена зона Cloudflare для {domain}. "
        "Проверь, что домен добавлен в Cloudflare, NS у регистратора "
        "указывают на Cloudflare, а токен имеет Zone:Read."
    )


def save_cloudflare_token(token: str) -> None:
    SECRETS_DIR.mkdir(parents=True, exist_ok=True)
    os.chmod(SECRETS_DIR, 0o700)

    CLOUDFLARE_INI.write_text(
        f"dns_cloudflare_api_token = {token.strip()}\n",
        encoding="utf-8",
    )
    os.chmod(CLOUDFLARE_INI, 0o600)
    print(f"🔐 Cloudflare token сохранён: {CLOUDFLARE_INI} (права 600)")


def ensure_cf_dns_records(
    domain: str,
    token: str,
    ipv4: str,
    proxied: bool = False,
) -> None:
    """
    Создаёт или обновляет:
      A <domain>       -> ipv4
      A *.<domain>     -> ipv4

    Например, для example.com:
      example.com
      *.example.com
    """
    try:
        parsed_ip = ipaddress.ip_address(ipv4)
    except ValueError as error:
        raise RuntimeError(f"Некорректный IP-адрес: {ipv4}") from error

    if parsed_ip.version != 4:
        raise RuntimeError(
            "Для A-записи нужен IPv4. IPv6 настраивается отдельными AAAA-записями."
        )

    zone_id, zone_name = find_cf_zone(domain, token)
    print(f"🔍 Найдена зона Cloudflare: {zone_name}")

    names = [domain, f"*.{domain}"]

    for record_name in names:
        query = urllib.parse.urlencode(
            {
                "type": "A",
                "name": record_name,
                "per_page": 100,
            }
        )
        existing_response = cf_api_request(
            "GET",
            f"/zones/{zone_id}/dns_records?{query}",
            token,
        )

        if not existing_response.get("success"):
            raise RuntimeError(
                f"Не удалось получить DNS-запись {record_name}: "
                f"{existing_response.get('errors')}"
            )

        existing_records = existing_response.get("result", [])
        payload = {
            "type": "A",
            "name": record_name,
            "content": str(parsed_ip),
            "ttl": 1,  # 1 = Auto
            "proxied": bool(proxied),
        }

        if existing_records:
            # Обновляем первую точную запись. Остальные не удаляем автоматически,
            # чтобы не затронуть неизвестные настройки пользователя.
            record_id = existing_records[0]["id"]
            response = cf_api_request(
                "PUT",
                f"/zones/{zone_id}/dns_records/{record_id}",
                token,
                payload,
            )
            action = "Обновлена"
            if len(existing_records) > 1:
                print(
                    f"⚠️ Для {record_name} найдено несколько A-записей. "
                    "Обновлена первая; остальные оставлены без изменений."
                )
        else:
            response = cf_api_request(
                "POST",
                f"/zones/{zone_id}/dns_records",
                token,
                payload,
            )
            action = "Создана"

        if not response.get("success"):
            raise RuntimeError(
                f"Ошибка при записи {record_name}: {response.get('errors')}"
            )

        cloud = "Proxied" if proxied else "DNS only"
        print(
            f"✅ {action}: A {record_name} → {parsed_ip} "
            f"(TTL Auto, {cloud})"
        )


def ensure_cf_ssl_strict(domain: str, token: str) -> None:
    """Включает Full (strict) для найденной зоны Cloudflare."""
    print("🔍 Проверка SSL/TLS режима Cloudflare...")
    zone_id, zone_name = find_cf_zone(domain, token)

    response = cf_api_request(
        "GET",
        f"/zones/{zone_id}/settings/ssl",
        token,
    )
    current_mode = response.get("result", {}).get("value", "unknown")
    print(f"ℹ️ Зона: {zone_name} | Текущий режим: {current_mode}")

    if current_mode == "strict":
        print("✅ Уже установлен Full (strict).")
        return

    response = cf_api_request(
        "PATCH",
        f"/zones/{zone_id}/settings/ssl",
        token,
        {"value": "strict"},
    )

    if not response.get("success"):
        raise RuntimeError(
            "Не удалось включить Full (strict): "
            f"{response.get('errors')}"
        )

    print("✅ Cloudflare SSL/TLS переключён на Full (strict).")


def ensure_dependencies() -> None:
    print("📦 Проверка и установка Certbot и Cloudflare DNS-плагина...")

    try:
        run_cmd(["apt-get", "update", "-qq"])
        run_cmd(
            [
                "apt-get",
                "install",
                "-y",
                "-qq",
                "certbot",
                "python3-certbot-dns-cloudflare",
            ]
        )
    except subprocess.CalledProcessError as error:
        raise RuntimeError(
            "Не удалось установить зависимости через apt:\n"
            f"{error.stderr or error.stdout}"
        ) from error


def reload_nginx_if_present() -> None:
    if shutil.which("nginx") is None:
        print("ℹ️ Nginx не найден — reload пропущен.")
        return

    test = run_cmd(["nginx", "-t"], check=False)
    if test.returncode != 0:
        print(
            "⚠️ nginx -t завершился с ошибкой. Reload не выполнен:\n"
            f"{test.stderr}"
        )
        return

    reload_result = run_cmd(
        ["systemctl", "reload", "nginx"],
        check=False,
    )
    if reload_result.returncode == 0:
        print("🔄 Nginx успешно перезагружен.")
    else:
        print(
            "⚠️ Не удалось перезагрузить Nginx:\n"
            f"{reload_result.stderr}"
        )


def issue_letsencrypt_wildcard(domain: str) -> None:
    print(
        f"🚀 Запрос Let's Encrypt сертификата для "
        f"{domain} и *.{domain}..."
    )

    command = [
        "certbot",
        "certonly",
        "--dns-cloudflare",
        "--dns-cloudflare-credentials",
        str(CLOUDFLARE_INI),
        "--dns-cloudflare-propagation-seconds",
        "30",
        "-d",
        domain,
        "-d",
        f"*.{domain}",
        "--agree-tos",
        "--non-interactive",
        "--register-unsafely-without-email",
        "--keep-until-expiring",
        "--server",
        "https://acme-v02.api.letsencrypt.org/directory",
    ]

    result = run_cmd(command, check=False)
    if result.returncode != 0:
        raise RuntimeError(
            "Ошибка выпуска сертификата Certbot:\n"
            f"{result.stdout}\n{result.stderr}"
        )

    cert_dir = Path("/etc/letsencrypt/live") / domain
    if not (cert_dir / "fullchain.pem").is_file() or not (
        cert_dir / "privkey.pem"
    ).is_file():
        raise RuntimeError(
            f"Certbot завершился, но файлы сертификата не найдены: {cert_dir}"
        )

    print("✅ Сертификат успешно получен:")
    print(f"   Fullchain: {cert_dir / 'fullchain.pem'}")
    print(f"   Privkey:   {cert_dir / 'privkey.pem'}")


def setup_renewal_and_cron(domain: str) -> None:
    renew_script = RENEW_SCRIPTS_DIR / f"{domain}-ssl-renew.sh"
    log_file = LOG_DIR / f"{domain}-ssl-renew.log"

    script_content = f"""#!/usr/bin/env bash
set -Eeuo pipefail

certbot renew --cert-name {domain!r} --non-interactive --quiet

if command -v nginx >/dev/null 2>&1 && nginx -t >/dev/null 2>&1; then
    systemctl reload nginx
fi
"""
    renew_script.write_text(script_content, encoding="utf-8")
    os.chmod(renew_script, 0o700)
    print(f"📝 Скрипт обновления создан: {renew_script}")

    cron_line = f"5 4 */7 * * {renew_script} >>{log_file} 2>&1"
    current = run_cmd(["crontab", "-l"], check=False)
    existing_lines = (
        current.stdout.splitlines() if current.returncode == 0 else []
    )

    filtered = [
        line for line in existing_lines
        if str(renew_script) not in line
    ]
    filtered.append(cron_line)

    result = subprocess.run(
        ["crontab", "-"],
        input="\n".join(filtered).strip() + "\n",
        text=True,
        capture_output=True,
    )

    if result.returncode != 0:
        raise RuntimeError(
            f"Не удалось обновить crontab:\n{result.stderr}"
        )

    print("⏰ Cron настроен: запуск раз в 7 дней в 04:05.")


def mode_manual(domain: str) -> None:
    print("\n--- Режим 1: ручная установка сертификата ---")
    fullchain_src = input(
        "Путь к fullchain.pem / cert.crt: "
    ).strip()
    privkey_src = input(
        "Путь к privkey.pem / private.key: "
    ).strip()

    fullchain_path = Path(fullchain_src)
    private_key_path = Path(privkey_src)

    if not fullchain_path.is_file() or not private_key_path.is_file():
        raise RuntimeError("Один или оба файла сертификата не найдены.")

    target_dir = MANUAL_CERTS_BASE / domain
    target_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(target_dir, 0o755)

    target_fullchain = target_dir / "fullchain.pem"
    target_privkey = target_dir / "privkey.pem"

    shutil.copy2(fullchain_path, target_fullchain)
    shutil.copy2(private_key_path, target_privkey)
    os.chmod(target_fullchain, 0o644)
    os.chmod(target_privkey, 0o600)

    print(f"✅ Сертификаты установлены в {target_dir}:")
    print(f"   ssl_certificate     {target_fullchain};")
    print(f"   ssl_certificate_key {target_privkey};")
    reload_nginx_if_present()


def mode_letsencrypt(
    domain: str,
    token: str,
    ipv4: str,
    proxied: bool,
) -> None:
    ensure_dependencies()
    save_cloudflare_token(token)

    # Сначала создаём DNS A-записи, затем запрашиваем сертификат.
    ensure_cf_dns_records(domain, token, ipv4, proxied=proxied)
    issue_letsencrypt_wildcard(domain)
    setup_renewal_and_cron(domain)

    if proxied:
        ensure_cf_ssl_strict(domain, token)

    reload_nginx_if_present()


def main() -> None:
    check_root()

    parser = argparse.ArgumentParser(
        description="Wildcard SSL + Cloudflare DNS Manager"
    )
    parser.add_argument(
        "--mode",
        choices=["1", "2", "3"],
        help="1 — ручной сертификат; 2 — DNS only; 3 — Cloudflare Proxy",
    )
    parser.add_argument(
        "--domain",
        help="Домен, например example.com",
    )
    parser.add_argument(
        "--token",
        help="Cloudflare API Token (не рекомендуется передавать в аргументе CLI)",
    )
    parser.add_argument(
        "--ip",
        help="Публичный IPv4 сервера для A и wildcard A записей",
    )
    args = parser.parse_args()

    mode = args.mode
    if not mode:
        print("\n=== WILDCARD SSL + CLOUDFLARE DNS MANAGER ===")
        print("1) Ручная установка готового сертификата")
        print("2) Let's Encrypt Wildcard + Cloudflare DNS only (серое облако)")
        print("3) Let's Encrypt Wildcard + Cloudflare Proxy (оранжевое облако)")
        mode = input("\nВыберите режим [1/2/3]: ").strip()

    if mode not in {"1", "2", "3"}:
        raise RuntimeError("Некорректный режим. Допустимые значения: 1, 2, 3.")

    domain = (
        args.domain or input(
            "Введите домен (например, example.com): "
        ).strip()
    ).strip().lower().rstrip(".")

    if domain.startswith("*."):
        domain = domain[2:]

    if not is_valid_domain(domain):
        raise RuntimeError(f"Некорректное имя домена: {domain}")

    if mode == "1":
        mode_manual(domain)
        return

    token = args.token or input("Введите Cloudflare API Token: ").strip()
    if not token:
        raise RuntimeError("Cloudflare API Token не может быть пустым.")

    ipv4 = args.ip or input(
        "Введите публичный IPv4 этого сервера: "
    ).strip()

    # Проверяем IP до установки пакетов и изменения DNS.
    try:
        parsed_ip = ipaddress.ip_address(ipv4)
    except ValueError as error:
        raise RuntimeError(f"Некорректный IP-адрес: {ipv4}") from error

    if parsed_ip.version != 4:
        raise RuntimeError("Укажи IPv4-адрес для A-записей.")

    proxied = mode == "3"

    if proxied:
        print(
            "\n⚠️ ВНИМАНИЕ: режим 3 включает Cloudflare Proxy "
            "(оранжевое облако)."
        )
        print(
            "Он подходит для HTTP/HTTPS, но не для прямого DNS "
            "на порту 53, IMAP/SMTP и произвольных TCP/UDP-сервисов."
        )
        confirmation = input(
            "Продолжить с Cloudflare Proxy? [y/N]: "
        ).strip().lower()
        if confirmation not in {"y", "yes", "д", "да"}:
            print("Отменено. Выбери режим 2 для DNS only.")
            return

    mode_letsencrypt(
        domain=domain,
        token=token,
        ipv4=str(parsed_ip),
        proxied=proxied,
    )

    print("\n✅ ГОТОВО")
    print(f"Домен: {domain}")
    print(f"Wildcard: *.{domain}")
    print(f"DNS A: {domain} → {parsed_ip}")
    print(f"DNS A: *.{domain} → {parsed_ip}")
    print(
        "Режим Cloudflare: "
        + ("Proxied (оранжевое облако)" if proxied else "DNS only (серое облако)")
    )


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\n⛔ Операция прервана пользователем.")
        sys.exit(130)
    except Exception as error:
        print(f"\n❌ ОШИБКА: {error}")
        sys.exit(1)

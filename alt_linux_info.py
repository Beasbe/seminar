#!/usr/bin/env python3
"""
alt_linux_info.py — сбор информации о железе и пакетах на ALT Linux.
Запуск: python3 alt_linux_info.py [--json] [--out report.txt]
"""

import argparse
import json
import os
import platform
import re
import shutil
import subprocess
import sys
from datetime import datetime


# ─────────────────────────────── helpers ────────────────────────────────────

def run(cmd: str | list, *, shell: bool = False, sudo: bool = False) -> str:
    """Запустить команду и вернуть stdout (пустую строку при ошибке)."""
    if sudo and os.geteuid() != 0:
        if isinstance(cmd, list):
            cmd = ["sudo"] + cmd
        else:
            cmd = "sudo " + cmd
    try:
        result = subprocess.run(
            cmd,
            shell=shell,
            capture_output=True,
            text=True,
            timeout=30,
        )
        return result.stdout.strip()
    except Exception:
        return ""


def read_file(path: str) -> str:
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read().strip()
    except OSError:
        return ""


def which(cmd: str) -> bool:
    return shutil.which(cmd) is not None


def section(title: str) -> str:
    bar = "═" * 60
    return f"\n{bar}\n  {title}\n{bar}\n"


# ──────────────────────────── collectors ────────────────────────────────────

def collect_os() -> dict:
    info = {
        "hostname": platform.node(),
        "os_release": {},
        "kernel": platform.release(),
        "arch": platform.machine(),
        "uptime": "",
        "datetime": datetime.now().isoformat(timespec="seconds"),
    }

    # /etc/os-release
    for line in read_file("/etc/os-release").splitlines():
        if "=" in line:
            k, _, v = line.partition("=")
            info["os_release"][k.strip()] = v.strip().strip('"')

    # uptime
    uptime_raw = read_file("/proc/uptime").split()
    if uptime_raw:
        secs = int(float(uptime_raw[0]))
        h, m = divmod(secs // 60, 60)
        d, h = divmod(h, 24)
        info["uptime"] = f"{d}д {h}ч {m}м"

    return info


def collect_cpu() -> dict:
    cpuinfo = read_file("/proc/cpuinfo")
    info: dict = {}
    cores_physical, cores_logical = set(), 0
    model = ""
    for line in cpuinfo.splitlines():
        if ":" not in line:
            continue
        k, _, v = line.partition(":")
        k, v = k.strip(), v.strip()
        if k == "model name" and not model:
            model = v
        if k == "physical id":
            cores_physical.add(v)
        if k == "processor":
            cores_logical += 1
        if k == "cpu MHz" and "freq_mhz" not in info:
            info["freq_mhz"] = v
        if k == "cache size" and "cache" not in info:
            info["cache"] = v
        if k == "flags" and "flags" not in info:
            info["flags_sample"] = " ".join(v.split()[:12]) + " …"

    info["model"] = model
    info["sockets"] = len(cores_physical) or 1
    info["logical_cpus"] = cores_logical

    # lscpu для дополнения
    lscpu = run("lscpu")
    for line in lscpu.splitlines():
        if "Thread(s) per core" in line:
            info["threads_per_core"] = line.split(":")[-1].strip()
        if "Core(s) per socket" in line:
            info["cores_per_socket"] = line.split(":")[-1].strip()
        if "Virtualization" in line:
            info["virtualization"] = line.split(":")[-1].strip()

    return info


def collect_memory() -> dict:
    meminfo = {}
    for line in read_file("/proc/meminfo").splitlines():
        if ":" in line:
            k, _, v = line.partition(":")
            meminfo[k.strip()] = v.strip()

    def kb(key):
        val = meminfo.get(key, "0 kB").split()[0]
        return int(val) * 1024

    total = kb("MemTotal")
    free = kb("MemFree")
    available = kb("MemAvailable")
    cached = kb("Cached")
    buffers = kb("Buffers")
    swap_total = kb("SwapTotal")
    swap_free = kb("SwapFree")

    def fmt(b):
        for unit in ("B", "KB", "MB", "GB"):
            if b < 1024:
                return f"{b:.1f} {unit}"
            b /= 1024
        return f"{b:.1f} TB"

    return {
        "total": fmt(total),
        "free": fmt(free),
        "available": fmt(available),
        "used": fmt(total - available),
        "cached": fmt(cached),
        "buffers": fmt(buffers),
        "swap_total": fmt(swap_total),
        "swap_used": fmt(swap_total - swap_free),
    }


def collect_disks() -> list[dict]:
    disks = []
    lsblk = run("lsblk -o NAME,SIZE,TYPE,FSTYPE,MOUNTPOINT,MODEL -J")
    if lsblk:
        try:
            data = json.loads(lsblk)
            for dev in data.get("blockdevices", []):
                disks.append({
                    "name": dev.get("name"),
                    "size": dev.get("size"),
                    "type": dev.get("type"),
                    "model": dev.get("model", "").strip(),
                    "children": [
                        {
                            "name": c.get("name"),
                            "size": c.get("size"),
                            "fstype": c.get("fstype"),
                            "mountpoint": c.get("mountpoint"),
                        }
                        for c in dev.get("children", [])
                    ],
                })
        except json.JSONDecodeError:
            pass

    # df для использования
    df_out = run("df -h --output=source,size,used,avail,pcent,target")
    df_lines = []
    for line in df_out.splitlines()[1:]:
        parts = line.split()
        if len(parts) >= 6 and parts[0].startswith("/dev/"):
            df_lines.append({
                "device": parts[0],
                "size": parts[1],
                "used": parts[2],
                "avail": parts[3],
                "use_pct": parts[4],
                "mount": parts[5],
            })

    return {"block_devices": disks, "filesystems": df_lines}


def collect_network() -> list[dict]:
    ifaces = []
    ip_out = run("ip -o addr show")
    seen = {}
    for line in ip_out.splitlines():
        parts = line.split()
        if len(parts) < 4:
            continue
        iface = parts[1]
        family = parts[2]
        addr = parts[3]
        seen.setdefault(iface, {"name": iface, "addrs": []})
        seen[iface]["addrs"].append({"family": family, "addr": addr})

    # MAC-адреса
    ip_link = run("ip link show")
    cur_iface = None
    for line in ip_link.splitlines():
        m = re.match(r"\d+:\s+(\S+):", line)
        if m:
            cur_iface = m.group(1).rstrip("@")
        if cur_iface and "link/ether" in line:
            mac = line.split()[1]
            if cur_iface in seen:
                seen[cur_iface]["mac"] = mac

    return list(seen.values())


def collect_gpu() -> list[dict]:
    gpus = []
    if which("lspci"):
        out = run("lspci | grep -iE 'VGA|3D|Display'", shell=True)
        for line in out.splitlines():
            gpus.append({"pci_info": line.strip()})
    # nvidia-smi
    if which("nvidia-smi"):
        smi = run(
            "nvidia-smi --query-gpu=name,driver_version,memory.total,temperature.gpu "
            "--format=csv,noheader"
        )
        for line in smi.splitlines():
            parts = [p.strip() for p in line.split(",")]
            if len(parts) >= 4:
                gpus.append({
                    "name": parts[0],
                    "driver": parts[1],
                    "vram": parts[2],
                    "temp_c": parts[3],
                })
    return gpus


def collect_pci() -> list[str]:
    if which("lspci"):
        return run("lspci").splitlines()
    return []


def collect_usb() -> list[str]:
    if which("lsusb"):
        return run("lsusb").splitlines()
    return []


def collect_dmi() -> dict:
    """DMI/BIOS info через dmidecode (требует root)."""
    if not which("dmidecode"):
        return {"error": "dmidecode не найден"}
    info = {}
    for dmi_type, label in [
        ("system", "system"),
        ("baseboard", "motherboard"),
        ("bios", "bios"),
        ("chassis", "chassis"),
    ]:
        out = run(["dmidecode", "-t", dmi_type], sudo=True)
        info[label] = out if out else "нет данных (требуется root?)"
    return info


def collect_packages() -> dict:
    """Установленные пакеты через APT/RPM (ALT Linux использует rpm + apt)."""
    pkgs = {"total": 0, "manager": "", "list": []}

    # ALT Linux: rpm
    if which("rpm"):
        pkgs["manager"] = "rpm"
        out = run("rpm -qa --qf '%{NAME}|%{VERSION}-%{RELEASE}|%{ARCH}|%{SUMMARY}\\n'")
        for line in out.splitlines():
            parts = line.split("|", 3)
            if len(parts) == 4:
                pkgs["list"].append({
                    "name": parts[0],
                    "version": parts[1],
                    "arch": parts[2],
                    "summary": parts[3],
                })
        pkgs["total"] = len(pkgs["list"])

    # Дополнительно — apt (если есть)
    if which("apt"):
        pkgs["apt_available"] = True

    return pkgs


def collect_services() -> list[dict]:
    """Список запущенных сервисов (systemd)."""
    if not which("systemctl"):
        return []
    out = run(
        "systemctl list-units --type=service --state=running --no-pager --no-legend"
    )
    services = []
    for line in out.splitlines():
        parts = line.split(None, 4)
        if len(parts) >= 4:
            services.append({
                "unit": parts[0],
                "load": parts[1],
                "active": parts[2],
                "sub": parts[3],
                "description": parts[4] if len(parts) > 4 else "",
            })
    return services


# ─────────────────────────── форматирование ─────────────────────────────────

def render_text(data: dict) -> str:
    lines = []

    lines.append("╔══════════════════════════════════════════════════════════╗")
    lines.append("║          ALT Linux — Системный отчёт                    ║")
    lines.append("╚══════════════════════════════════════════════════════════╝")

    # ОС
    lines.append(section("🖥  Операционная система"))
    os_ = data["os"]
    rel = os_["os_release"]
    lines.append(f"  Имя хоста   : {os_['hostname']}")
    lines.append(f"  ОС          : {rel.get('PRETTY_NAME', rel.get('NAME', '?'))}")
    lines.append(f"  Ядро        : {os_['kernel']}")
    lines.append(f"  Архитектура : {os_['arch']}")
    lines.append(f"  Uptime      : {os_['uptime']}")
    lines.append(f"  Дата/время  : {os_['datetime']}")

    # CPU
    lines.append(section("⚙️  Процессор"))
    cpu = data["cpu"]
    lines.append(f"  Модель      : {cpu.get('model', '?')}")
    lines.append(f"  Сокеты      : {cpu.get('sockets', '?')}")
    lines.append(f"  Ядра/сокет  : {cpu.get('cores_per_socket', '?')}")
    lines.append(f"  Потоков/ядро: {cpu.get('threads_per_core', '?')}")
    lines.append(f"  Логич. CPU  : {cpu.get('logical_cpus', '?')}")
    lines.append(f"  Частота МГц : {cpu.get('freq_mhz', '?')}")
    lines.append(f"  Кэш         : {cpu.get('cache', '?')}")
    if "virtualization" in cpu:
        lines.append(f"  Виртуализ.  : {cpu['virtualization']}")

    # RAM
    lines.append(section("💾  Оперативная память"))
    mem = data["memory"]
    lines.append(f"  Всего       : {mem['total']}")
    lines.append(f"  Использовано: {mem['used']}")
    lines.append(f"  Доступно    : {mem['available']}")
    lines.append(f"  Кэш         : {mem['cached']}")
    lines.append(f"  Буферы      : {mem['buffers']}")
    lines.append(f"  Своп всего  : {mem['swap_total']}")
    lines.append(f"  Своп исп.   : {mem['swap_used']}")

    # Диски
    lines.append(section("💿  Дисковая подсистема"))
    disk_data = data["disks"]
    for dev in disk_data["block_devices"]:
        model_str = f" [{dev['model']}]" if dev.get("model") else ""
        lines.append(f"  /dev/{dev['name']}  {dev['size']}  ({dev['type']}){model_str}")
        for child in dev.get("children", []):
            lines.append(
                f"    └─ {child['name']}  {child['size']}  "
                f"fs={child['fstype'] or '—'}  mount={child['mountpoint'] or '—'}"
            )
    if disk_data["filesystems"]:
        lines.append("")
        lines.append("  Файловые системы:")
        lines.append(f"  {'Устройство':<20} {'Размер':>7} {'Исп.':>7} {'Своб.':>7} {'%':>5}  Точка монтиров.")
        lines.append("  " + "─" * 60)
        for fs in disk_data["filesystems"]:
            lines.append(
                f"  {fs['device']:<20} {fs['size']:>7} {fs['used']:>7} "
                f"{fs['avail']:>7} {fs['use_pct']:>5}  {fs['mount']}"
            )

    # Сеть
    lines.append(section("🌐  Сетевые интерфейсы"))
    for iface in data["network"]:
        mac = iface.get("mac", "")
        lines.append(f"  {iface['name']}  {('MAC: ' + mac) if mac else ''}")
        for addr in iface.get("addrs", []):
            lines.append(f"    {addr['family']:8} {addr['addr']}")

    # GPU
    if data.get("gpu"):
        lines.append(section("🎮  Видеокарта"))
        for g in data["gpu"]:
            if "pci_info" in g:
                lines.append(f"  {g['pci_info']}")
            else:
                lines.append(
                    f"  {g.get('name')}  VRAM={g.get('vram')}  "
                    f"Драйвер={g.get('driver')}  Темп={g.get('temp_c')}"
                )

    # PCI
    if data.get("pci"):
        lines.append(section("🔌  PCI-устройства"))
        for line in data["pci"]:
            lines.append(f"  {line}")

    # USB
    if data.get("usb"):
        lines.append(section("🔌  USB-устройства"))
        for line in data["usb"]:
            lines.append(f"  {line}")

    # Пакеты
    lines.append(section("📦  Установленные пакеты"))
    pkgs = data["packages"]
    lines.append(f"  Менеджер    : {pkgs['manager']}")
    lines.append(f"  Всего пакетов: {pkgs['total']}")
    if pkgs["list"]:
        lines.append(f"\n  {'Пакет':<40} {'Версия':<30} {'Арх'}")
        lines.append("  " + "─" * 80)
        for p in sorted(pkgs["list"], key=lambda x: x["name"].lower())[:200]:
            lines.append(
                f"  {p['name']:<40} {p['version']:<30} {p['arch']}"
            )
        if pkgs["total"] > 200:
            lines.append(f"  … и ещё {pkgs['total'] - 200} пакетов (в JSON-режиме — полный список)")

    # Сервисы
    if data.get("services"):
        lines.append(section("🔧  Запущенные сервисы"))
        for svc in data["services"]:
            lines.append(f"  {svc['unit']:<45} {svc['description']}")

    lines.append("\n" + "═" * 62)
    lines.append(f"  Отчёт сформирован: {data['os']['datetime']}")
    lines.append("═" * 62 + "\n")

    return "\n".join(lines)


# ────────────────────────────────── main ────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(
        description="Сбор информации о железе и пакетах на ALT Linux"
    )
    parser.add_argument(
        "--json", action="store_true",
        help="Вывести результат в формате JSON"
    )
    parser.add_argument(
        "--out", metavar="FILE",
        help="Сохранить отчёт в файл (по умолчанию — вывод в консоль)"
    )
    parser.add_argument(
        "--no-dmi", action="store_true",
        help="Пропустить сбор DMI/BIOS (не требует sudo)"
    )
    parser.add_argument(
        "--no-packages", action="store_true",
        help="Пропустить сбор списка пакетов"
    )
    args = parser.parse_args()

    print("⏳ Сбор данных…", file=sys.stderr)

    data = {
        "os": collect_os(),
        "cpu": collect_cpu(),
        "memory": collect_memory(),
        "disks": collect_disks(),
        "network": collect_network(),
        "gpu": collect_gpu(),
        "pci": collect_pci(),
        "usb": collect_usb(),
        "dmi": {} if args.no_dmi else collect_dmi(),
        "packages": {"total": 0, "manager": "", "list": []} if args.no_packages else collect_packages(),
        "services": collect_services(),
    }

    if args.json:
        output = json.dumps(data, ensure_ascii=False, indent=2)
    else:
        output = render_text(data)

    if args.out:
        with open(args.out, "w", encoding="utf-8") as f:
            f.write(output)
        print(f"✅ Отчёт сохранён: {args.out}", file=sys.stderr)
    else:
        print(output)


if __name__ == "__main__":
    main()

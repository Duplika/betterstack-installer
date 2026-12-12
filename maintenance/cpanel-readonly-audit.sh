#!/bin/bash
set -u
export LC_ALL=C
export PATH=/usr/sbin:/usr/bin:/sbin:/bin
errors=0
echo "Servidor: $(hostname -f) | Kernel: $(uname -r)"
cpanel_version=$(cat /usr/local/cpanel/version 2>/dev/null) || cpanel_version=""
if [[ $cpanel_version =~ ^(11\.)?[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
  echo "cPanel: ${cpanel_version#11.}"
else
  echo "cPanel: Sin verificar"
fi
echo "Actualizaciones disponibles:"
if command -v dnf >/dev/null; then
  packages=dnf
else
  packages=yum
fi
budget=180
if [[ $(hostname -f) == iesso.duplika.com ]]; then budget=300; fi
timeout -k 10 "$budget" "$packages" -q --setopt='*.skip_if_unavailable=False' check-update
case $? in
  0) echo "Paquetes al día";;
  100) echo "Hay actualizaciones disponibles";;
  124|137) echo "Tiempo agotado consultando repositorios ($budget s)"; errors=1;;
  *) echo "Error consultando repositorios"; errors=1;;
esac
reboot_report=$(timeout -k 5 30 needs-restarting -r 2>&1)
rc=$?
echo "$reboot_report"
case "$rc:$reboot_report" in
  0:*) echo "Reinicio: no indicado";;
  1:*Reboot\ is\ required*) echo "Reinicio: requerido";;
  *) echo "Reinicio: indeterminado"; errors=1;;
esac
unit=duplika-betterstack-cloudlinux.service
for candidate in "$unit" vector.service duplika-betterstack.service; do
  if systemctl is-active --quiet "$candidate"; then unit=$candidate; break; fi
done
if systemctl is-active --quiet "$unit"; then
  pid=$(systemctl show -p MainPID "$unit")
  pid=${pid#MainPID=}
  exe=$(readlink "/proc/$pid/exe")
  case "$exe" in
    */vector|*/vector\ \(deleted\)) "/proc/$pid/exe" --version || errors=1;;
    *) echo "No se pudo identificar el ejecutable de Vector"; errors=1;;
  esac
  echo "$unit activo"
else
  echo "$unit inactivo"; errors=1
fi
# Keep package and service checks usable if JetBackup is absent or unavailable.
if jb_version=$(timeout -k 5 20 /usr/bin/jetbackup5 --version 2>/dev/null); then
  printf '%s\n' "$jb_version" | sed -n '/^JetBackup - Base /{p;q;}'
fi
# Compare only the vendor's version for the configured tier in the fleet report.
# jetapps --info can clean all enabled repos. Preserve partial DNF metadata for the retry.
if (( errors == 0 )) && jet_info=$(timeout -k 5 35 /usr/bin/jetapps --info jetbackup5-cpanel 2>/dev/null); then
  printf '%s\n' "$jet_info" | sed -nE '/^(Package|Available Tiers|Current Tier|Installed Version): /s/^/JetApps /p'
fi
exit "$errors"

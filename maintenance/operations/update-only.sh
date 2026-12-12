#!/bin/bash
set -euo pipefail
export LC_ALL=C PATH=/usr/sbin:/usr/bin:/sbin:/bin
defer() { echo "DIFERIDO: $*"; exit 75; }
[[ $# == 1 ]] || exit 64
[[ ! -e /etc/duplika-semaphore-no-managed-backup && ! -L /etc/duplika-semaphore-no-managed-backup ]] || defer "contrato de respaldo no válido"
[[ -f /etc/duplika-semaphore-backup-job && ! -L /etc/duplika-semaphore-backup-job &&
   $(stat -c '%u:%a' /etc/duplika-semaphore-backup-job) == 0:600 ]] || defer "falta configurar el respaldo diario"
health() {
  systemctl is-active --quiet httpd
  mysqladmin --connect-timeout=5 ping --silent
  local services=(exim dovecot cpanel duplika-betterstack-cloudlinux)
  if [[ $(hostname -f) != *.duplika.com ]]; then
    local collector=duplika-betterstack-cloudlinux
    if ! systemctl is-active --quiet "$collector"; then collector=vector; fi
    if ! systemctl is-active --quiet "$collector"; then collector=duplika-betterstack; fi
    services=(exim dovecot cpanel "$collector" imunify360)
  fi
  for service in "${services[@]}"; do systemctl is-active --quiet "$service"; done
  echo ACTUALIZACION_CON_RESPALDO_V1
  echo SOLO_LOTE_APROBADO_V1
  echo "SALUD_OK $(cat /proc/sys/kernel/random/boot_id) $(awk '$1=="btime"{print $2}' /proc/stat)"
}
check_daily_backup() {
  local config=/etc/duplika-semaphore-backup-job job ended epoch now midnight started report
  [[ -f $config && ! -L $config && $(stat -c '%u:%a' "$config") == 0:600 ]] || defer "falta configurar el respaldo diario"
  read -r job < "$config" && [[ $job =~ ^[[:xdigit:]]{24}$ ]] || defer "identificador de respaldo inválido"
  report=$(timeout -k 5 45 jetbackup5api -F listLogs -D "find[type]=1&find[info.ID]=$job&sort[start_time]=-1&limit=1" -O json |
    jq -er --arg id "$job" 'select(.success == 1) | .data.logs | select(length == 1) | .[0] |
      select(.type == 1 and .info.ID == $id and .status == 1 and (.info["Total Accounts"] | tonumber) > 0) |
      [.start_time,.end_time] | select(all(.[]; type=="string" and length>0)) | @tsv') || defer "el último respaldo diario no terminó correctamente"
  IFS=$'\t' read -r started ended <<< "$report"
  epoch=$(date -d "$ended" +%s) || defer "fecha de respaldo inválida"
  now=$(date +%s)
  midnight=$(TZ=America/Argentina/Buenos_Aires date -d 'today 00:00' +%s)
  if [[ $(hostname -f) == zeus.duplika.com ]]; then
    local slot actual
    slot=$(TZ=America/Argentina/Buenos_Aires date -d 'today 22:00' +%s)
    if (( slot > now )); then slot=$((slot - 86400)); fi
    actual=$(date -d "$started" +%s) || defer "fecha de inicio de respaldo inválida"
    (( actual >= slot && actual < slot + 3600 && epoch >= actual && epoch <= now )) ||
      defer "el respaldo diario aún no terminó hoy: ciclo de las 22:00 Argentina"
    return
  fi
  (( epoch >= midnight && epoch <= now )) || defer "el respaldo diario aún no terminó hoy"
}
guard() {
  for name in dnf yum rpm upcp; do pgrep -x "$name" >/dev/null && defer "$name en ejecución"; done
  pgrep -f '^(/[^ ]*/perl[^ ]* )?(/usr/local/cpanel/scripts|/scripts)/upcp([[:space:]]|$)|^cPanel Update' >/dev/null && defer "actualización de cPanel"
  local state
  state=$(timeout -k 5 45 jetbackup5api -F getDashboardDetails -O json | jq -er '
    select(.success == 1) | [.data.statistics.total_backup_jobs_running,.data.queue_summary.processing,.data.queue_summary.pending] |
    if all(.[];type=="number" and . >= 0) then add else error("estado incompleto") end') || defer "estado de JetBackup desconocido"
  [[ $state == 0 ]] || defer "JetBackup tiene trabajo activo o pendiente ($state)"
  check_daily_backup
}
jetapps_state() {
  local info
  info=$(timeout 45 /usr/bin/jetapps --info jetbackup5-cpanel) || return 1
  awk '
    /^Package: / {package=$2; np++}
    /^Current Tier: / {tier=$3; nt++}
    /^Installed Version: / {installed=$3; sub(/-.*/, "", installed); ni++}
    /^Available Tiers: / {for(i=3;i<=NF;i++) offers[++count]=$i}
    END {
      if (np!=1 || nt!=1 || ni!=1 || package!="jetbackup5-cpanel" || tier!~/^(release|stable)$/) exit 1
      for(i=1;i<=count;i++) if(offers[i] ~ ("^"tier"[-=]")) {
        available=substr(offers[i],length(tier)+2); matches++
      }
      version="^[0-9]+[.][0-9]+[.][0-9]+[.][0-9]+$"
      if(matches!=1 || installed!~version || available!~version) exit 1
      print tier, installed, available
    }' <<< "$info"
}
update_jetbackup() {
  local before tier installed offered after newtier newinstalled newoffered
  before=$(jetapps_state) || defer "versión o canal de JetApps sin verificar"
  read -r tier installed offered <<< "$before"
  if [[ $installed == "$offered" ]]; then echo AL_DIA; return; fi
  [[ $(printf '%s\n' "$installed" "$offered" | sort -V | head -1) == "$installed" ]] || defer "la versión instalada supera la ofrecida"
  guard update
  health
  /usr/bin/jetapps -u jetbackup5-cpanel "$tier"
  after=$(jetapps_state) || { echo "No se pudo verificar JetApps después de instalar" >&2; return 1; }
  read -r newtier newinstalled newoffered <<< "$after"
  [[ $newtier == "$tier" && $newinstalled == "$offered" ]] || { echo "JetApps no confirmó la versión prevista" >&2; return 1; }
  timeout 45 jetbackup5api -F getDashboardDetails -O json | jq -e '.success == 1' >/dev/null
  health
  echo ACTUALIZADO
}
need_reboot() {
  local rc=0 out
  out=$(timeout -k 5 30 needs-restarting -r 2>&1) || rc=$?
  if [[ $rc == 0 ]]; then echo SIN_REINICIO; return 1; fi
  [[ $rc == 1 && $out == *"Reboot is required"* ]] || { echo "Estado de reinicio indeterminado" >&2; exit 2; }
  return 0
}
case "${1-}" in
  health) health; exit;;
  update|jetbackup) ;;
  *) exit 64;;
esac
exec 9>/run/duplika-semaphore-maintenance.lock
flock -n 9 || defer "otra tarea de mantenimiento"
if [[ $1 == jetbackup ]]; then
  update_jetbackup
  if need_reboot; then echo REINICIO_PENDIENTE; fi
elif [[ $1 == update ]]; then
  guard update
  health
  rc=0
  timeout -k 10 300 dnf -q --refresh --setopt='*.skip_if_unavailable=False' check-update || rc=$?
  case $rc in
    0) echo AL_DIA;;
    100)
      guard update
      dnf -y --setopt=exit_on_lock=True --setopt='*.skip_if_unavailable=False' upgrade
      dnf history info last
      health
      echo ACTUALIZADO;;
    *) exit "$rc";;
  esac
  if need_reboot; then echo REINICIO_PENDIENTE; fi
fi

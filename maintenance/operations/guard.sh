#!/bin/bash
set -euo pipefail
export LC_ALL=C PATH=/usr/sbin:/usr/bin:/sbin:/bin
defer() { echo "DIFERIDO: $*"; exit 75; }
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
  if without_managed_backup; then echo "MANTENIMIENTO_SIN_RESPALDO $(hostname -f)"; fi
  echo ACTUALIZACION_CON_RESPALDO_V1
  echo POLITICA_RESPALDO_V2
  echo "SALUD_OK $(cat /proc/sys/kernel/random/boot_id) $(awk '$1=="btime"{print $2}' /proc/stat)"
}
without_managed_backup() {
  local file=/etc/duplika-semaphore-no-managed-backup
  [[ -f $file && ! -L $file && $(stat -c '%u:%a' "$file") == 0:600 &&
     $(cat "$file") == "$(hostname -f)" && ! -e /etc/duplika-semaphore-backup-job ]]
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
  if without_managed_backup; then
    pgrep -f '^(/[^ ]*/perl[^ ]* )?(/usr/local/cpanel/bin/backup|/usr/local/cpanel/scripts/cpbackup|/scripts/cpbackup)([[:space:]]|$)' >/dev/null && defer "respaldo de cPanel en ejecución"
    if ! command -v jetbackup5api >/dev/null; then
      if rpm -q jetbackup5-cpanel >/dev/null 2>&1; then defer "estado de JetBackup desconocido"; fi
      return 0
    fi
  fi
  local state
  state=$(timeout 45 jetbackup5api -F getDashboardDetails -O json | jq -er '
    select(.success == 1) | [.data.statistics.total_backup_jobs_running,.data.queue_summary.processing,.data.queue_summary.pending] |
    if all(.[];type=="number" and . >= 0) then add else error("estado incompleto") end') || defer "estado de JetBackup desconocido"
  [[ $state == 0 ]] || defer "JetBackup tiene trabajo activo o pendiente ($state)"
  if without_managed_backup; then return 0; fi
  if [[ $1 == update || ( $1 == reboot && ( -f /etc/duplika-semaphore-reboot.daily || -f /etc/duplika-semaphore-backup-job ) ) ]]; then
    check_daily_backup
  elif [[ $1 == reboot || $(hostname -f) == cloud.ciudad-muebles.com.ar ]]; then
    local job item recent=0
    while IFS= read -r job; do
      tail -20 "$job" | grep -q 'Sending backup job completed alert' || continue
      for item in "${job%.log}"/*.log; do
        [[ -f $item ]] || continue
        if tail -8 "$item" | grep -q 'Backup Completed'; then recent=1; break 2; fi
      done
    done < <(find /usr/local/jetapps/var/log/jetbackup5/queue -maxdepth 1 -type f -name '1_*.log' -mmin -1080)
    [[ $recent == 1 ]] || defer "sin trabajo de respaldo con cuentas completado en las últimas 18 horas"
  fi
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
  out=$(needs-restarting -r 2>&1) || rc=$?
  if [[ $rc == 0 ]]; then echo SIN_REINICIO; return 1; fi
  [[ $rc == 1 && $out == *"Reboot is required"* ]] || { echo "Estado de reinicio indeterminado" >&2; exit 2; }
  return 0
}
case "${1-}" in
  health) health; exit;;
  update|jetbackup|reboot|check-reboot) ;;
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
  dnf -q --refresh --setopt='*.skip_if_unavailable=False' check-update || rc=$?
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
else
  if ! need_reboot; then exit 0; fi
  guard reboot
  health
  if [[ $1 == check-reboot ]]; then echo APTO_PARA_REINICIO; exit; fi
  # The operator grants each window locally; failed or delayed runs never widen it.
  daily=/etc/duplika-semaphore-reboot.daily
  if [[ -f $daily ]]; then
    # Opt-in belongs to this machine. A copied file cannot authorize a different host.
    [[ ! -L $daily && $(stat -c '%u:%a' "$daily") == 0:600 ]] || defer "política diaria inválida"
    read -r target start stop zone extra < "$daily" || defer "política diaria incompleta"
    [[ $target == "$(hostname -f)" && -z $extra ]] || defer "destino de política incorrecto"
    [[ $start =~ ^([01][0-9]|2[0-3]):[0-5][0-9]$ && $stop =~ ^([01][0-9]|2[0-3]):[0-5][0-9]$ ]] || defer "horario inválido"
    case "${zone:-America/Argentina/Buenos_Aires}" in
      America/Argentina/Buenos_Aires|Europe/Madrid) export TZ=${zone:-America/Argentina/Buenos_Aires};;
      *) defer "zona horaria no autorizada";;
    esac
    today=$(date +%F)
    begin=$(date -d "$today $start" +%s)
    end=$(date -d "$today $stop" +%s)
    stamp=/var/lib/duplika-semaphore-reboot.last
    [[ ! -e $stamp || $(cat "$stamp") != "$today" ]] || defer "ya utilizado hoy"
  else
    read -r begin end < /etc/duplika-semaphore-reboot.window || defer "sin ventana autorizada"
  fi
  [[ $begin =~ ^[0-9]{10}$ && $end =~ ^[0-9]{10}$ ]] || defer "ventana inválida"
  now=$(date +%s)
  (( begin <= now && now + 5 < end && end - begin <= 7200 )) || defer "fuera de ventana"
  if [[ -f $daily ]]; then
    (umask 077; printf '%s\n' "$today" > "$stamp.tmp"; mv -T "$stamp.tmp" "$stamp")
  else
    mv -T /etc/duplika-semaphore-reboot.window /etc/duplika-semaphore-reboot.window.used
  fi
  systemd-run --on-active=5s --unit=duplika-semaphore-reboot /usr/bin/systemctl reboot
  echo REINICIO_PROGRAMADO
fi

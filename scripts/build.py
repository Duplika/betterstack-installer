#!/usr/bin/env python3
"""Deterministic, allowlisted build. No runtime configuration is included."""
import argparse
import base64
import gzip
import hashlib
import io
import json
from pathlib import Path
import re
import tarfile

ROOT = Path(__file__).resolve().parents[1]
AGENT = ('upgrade_rc27.json', 'essential_upgrade.py', 'upgrade_rc26.json', 'upgrade_rc24.json', 'upgrade_rc23.json', 'upgrade_rc22.json', 'upgrade_rc21.json', 'upgrade_rc20.json', 'error_aggregation.py', 'upgrade_rc19.json', 'upgrade_rc18.json', 'upgrade_rc10.json', 'upgrade_rc17.json', 'legacy_upgrade.py', 'upgrade_rc15.json', 'storage.py', 'upgrade_rc13.json', 'capabilities.py', 'collector.py', 'config.py', 'health.py', 'identity.py', 'install_base.py', 'installer.py', 'context_cleanup.py', 'partial_recovery.py', 'recovery_rc11.json', 'upgrade_rc3.json', 'upgrade_rc4.json', 'upgrade_rc5.json', 'upgrade_rc6.json', 'upgrade_rc7.json', 'upgrade_rc12.json')
LEGACY = ('legacy_identity.py', 'legacy_cloud_config.py', 'legacy_cloud_collector.py',
          'legacy_alma_profile.py', 'legacy_alma_acl.py', 'legacy_context_reference.py',
          'legacy_context_acl.py', 'legacy_context_reader.py')
AGENT = ('upgrade_rc41.json', 'upgrade_rc40.json', 'upgrade_rc39.json', 'upgrade_rc38.json', 'upgrade_rc37.json', 'upgrade_rc36.json', 'base_monitoring.py', 'upgrade_rc35.json', 'minimal_host.py', 'upgrade_rc34.json', 'upgrade_rc33.json', 'upgrade_rc32.json', 'upgrade_rc31.json', 'upgrade_rc30.json', 'legacy_essential.py', 'upgrade_rc29.json', 'upgrade_rc28.json', *AGENT)
AGENT = ('exporter_memory.py', 'upgrade_rc75.json', 'upgrade_rc74.json', 'upgrade_rc73.json', 'upgrade_rc71.json', 'upgrade_rc70.json', 'upgrade_rc69.json', 'upgrade_rc68.json', 'upgrade_rc67.json', 'upgrade_rc66.json', 'upgrade_rc65.json', 'upgrade_rc64.json', 'upgrade_rc63.json', 'upgrade_rc62.json', 'upgrade_rc61.json', 'upgrade_rc60.json', 'upgrade_rc59.json', 'upgrade_rc58.json', 'upgrade_rc57.json', 'upgrade_rc56.json', 'upgrade_rc55.json', 'upgrade_rc54.json', 'filesystem_aliases.py', 'upgrade_rc53.json', 'upgrade_rc52.json', 'upgrade_rc51.json', 'upgrade_rc50.json', 'upgrade_rc49.json', 'upgrade_rc48.json', 'upgrade_rc47.json', 'upgrade_rc46.json', 'upgrade_rc45.json', 'upgrade_rc44.json', 'upgrade_rc43.json', 'upgrade_rc42.json', *AGENT)


def version():
    value = re.search(r"^VERSION = '([^']+)'$", (ROOT/'src/agent/capabilities.py').read_text(), re.M)[1]
    if not re.fullmatch(r'[0-9]+\.[0-9]+\.[0-9]+(?:-rc[0-9]+)?', value):
        raise ValueError('Invalid release version')
    return value


def build(directory):
    collector_release = re.search(r"^COLLECTOR_RELEASE = '([^']+)'$",
                                  (ROOT/'src/agent/collector.py').read_text(), re.M)
    if not collector_release or collector_release[1] != version():
        raise ValueError('Collector release must match installer version')
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    output = directory/'installer.sh'
    if any((directory/name).exists() for name in ('installer.sh','manifest.json','SHA256SUMS')):
        raise ValueError('Build output is immutable; choose an empty directory')
    files = {name:(ROOT/'src/agent'/name).read_bytes() for name in AGENT}
    files.update({name:(ROOT/'src/legacy'/name).read_bytes() for name in LEGACY})
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode='w') as archive:
        for name, data in sorted(files.items()):
            info = tarfile.TarInfo(name)
            info.size, info.mode, info.mtime = len(data), 0o600, 0
            archive.addfile(info, io.BytesIO(data))
    payload = gzip.compress(stream.getvalue(), mtime=0)
    # RFC 1952 OS byte varies across Python releases; canonicalize to unknown.
    payload = payload[:9] + bytes([255]) + payload[10:]
    payload_sha = hashlib.sha256(payload).hexdigest()
    script = '''#!/bin/bash
# Duplika Better Stack __VERSION__. Public code; no credentials embedded.
set +x
set -euo pipefail
umask 077
export PATH=/usr/sbin:/usr/bin:/sbin:/bin
export PYTHONDONTWRITEBYTECODE=1
[[ $EUID -eq 0 ]] || { echo 'Ejecutar como root.' >&2; exit 1; }
bs4_python=''
for bs4_candidate in /usr/bin/python3 /usr/bin/python3.12 /usr/bin/python3.11 /usr/bin/python3.9; do
  if [[ -x "$bs4_candidate" ]] && "$bs4_candidate" -I -c 'import sys; sys.exit(not ((3, 9) <= sys.version_info[:2] < (3, 13)))'; then
    bs4_python="$bs4_candidate"
    break
  fi
done
[[ -n "$bs4_python" ]] || { echo 'Se requiere Python 3.9 a 3.12; no se modifica el Python del sistema.' >&2; exit 1; }
bs4_work=$(mktemp -d /root/duplika-release4.XXXXXX)
trap 'rm -rf -- "$bs4_work"' EXIT
base64 --decode > "$bs4_work/payload.tgz" <<'DUPLIKA_4_PAYLOAD'
__PAYLOAD__DUPLIKA_4_PAYLOAD
printf '%s  %s\\n' '__PAYLOAD_SHA__' "$bs4_work/payload.tgz" | sha256sum --check --status
tar -xzf "$bs4_work/payload.tgz" -C "$bs4_work"
rm "$bs4_work/payload.tgz"
"$bs4_python" -E -s -B "$bs4_work/installer.py" "$@"
'''.replace('__VERSION__',version()).replace('__PAYLOAD__',base64.encodebytes(payload).decode()).replace('__PAYLOAD_SHA__',payload_sha)
    output.write_text(script); output.chmod(0o600)
    digest = hashlib.sha256(output.read_bytes()).hexdigest()
    manifest = {'version':version(),'channel':'candidate' if '-rc' in version() else 'stable',
        'contains_credentials':False,'remote_verified':False,'installer_sha256':digest,
        'payload_sha256':payload_sha,'files':{name:hashlib.sha256(data).hexdigest() for name,data in sorted(files.items())}}
    (directory/'manifest.json').write_text(json.dumps(manifest,indent=2)+'\n')
    (directory/'SHA256SUMS').write_text(digest+'  installer.sh\n')
    return manifest


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output',required=True,type=Path)
    print(json.dumps(build(parser.parse_args().output),indent=2))

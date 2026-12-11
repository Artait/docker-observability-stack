#!/usr/bin/env python3
"""Assemble a host-specific collector ZIP from the local PoC CA and template."""
import os
from pathlib import Path
import re
import sys
from tempfile import TemporaryDirectory
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

sys.dont_write_bytecode = True
from pki import CA, LABEL, ROOT, env, host_kind, issue, openssl


def archive_entry(zip_file, name, content, mode):
    entry = ZipInfo(name)
    entry.create_system = 3
    entry.external_attr = (0o100000 | mode) << 16
    zip_file.writestr(entry, content, compress_type=ZIP_DEFLATED)


def package(config):
    endpoint = env(config, {'TELEMETRY_INSTANCE', 'TELEMETRY_SERVER'})
    name = endpoint['TELEMETRY_INSTANCE']
    if not re.fullmatch(LABEL, name):
        raise ValueError('TELEMETRY_INSTANCE must be a lowercase DNS label (letters, digits, hyphens).')
    registry = ROOT / 'pki' / 'endpoints' / name
    target = ROOT / 'packages' / f'{name}.zip'
    if os.path.lexists(registry) or os.path.lexists(target):
        raise ValueError(f'Endpoint already generated: {name}. Nothing changed.')
    server = endpoint['TELEMETRY_SERVER']
    host, separator, port = server.rpartition(':')
    if not separator or not re.fullmatch(r'[0-9]{1,5}', port) or not 1 <= int(port) <= 65535:
        raise ValueError('TELEMETRY_SERVER must be DNS:port or IPv4:port (no https:// or path).')
    verify_host = '-verify_ip' if host_kind(host) == 'IP' else '-verify_hostname'
    stack = env(ROOT / '.env', {'MONITORING_STACK_ID', 'TELEMETRY_INSTANCE'})
    if name == stack['TELEMETRY_INSTANCE']:
        raise ValueError(f'Endpoint name reserved for the central node: {name}')
    if not re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9_.-]{0,62}', stack['MONITORING_STACK_ID']):
        raise ValueError('Invalid MONITORING_STACK_ID in the central .env.')
    if not (CA / 'ca.key').is_file() or not (CA / 'ca.crt').is_file():
        raise ValueError('PoC CA not found. Run python3 scripts/pki.py first.')
    openssl('verify', '-CAfile', CA / 'ca.crt', '-purpose', 'sslserver', verify_host, host,
            ROOT / 'receiver/tls/server.crt')
    target.parent.mkdir(mode=0o700, exist_ok=True)
    registry.parent.mkdir(mode=0o700, exist_ok=True)
    try:
        registry.mkdir(mode=0o700)
    except FileExistsError:
        raise ValueError(f'Endpoint already generated: {name}. Nothing changed.') from None
    issued = registry / 'agent.crt'
    try:
        with TemporaryDirectory(prefix='.package-', dir=target.parent) as temporary:
            stage = Path(temporary)
            crt, key = stage / 'agent.crt', stage / 'agent.key'
            issue(stage, crt, key, name)
            zout = stage / 'collector.zip'
            with ZipFile(zout, 'x') as z:
                files = [('collector/' + f, f) for f in ('compose.yaml', 'config.alloy', 'docker-api.cfg')]
                files += [(f, f) for f in ('README.md', 'architecture.drawio', 'architecture.png', 'LICENSE', 'NOTICE')]
                for source, member in files:
                    archive_entry(z, member, (ROOT / source).read_bytes(), 0o644)
                values = {'COMPOSE_PROJECT_NAME': f'monitoring-{name}', 'MONITORING_STACK_ID': stack['MONITORING_STACK_ID'],
                          'TELEMETRY_INSTANCE': name, 'TELEMETRY_SERVER': server, 'DOCKER_SOCKET_GID': '', 'TELEMETRY_TLS_GID': ''}
                archive_entry(z, '.env', ''.join(f'{k}={v}\n' for k, v in values.items()), 0o600)
                archive_entry(z, 'tls/agent.crt', crt.read_bytes(), 0o644)
                archive_entry(z, 'tls/agent.key', key.read_bytes(), 0o440)
                archive_entry(z, 'tls/server-ca.crt', (CA / 'ca.crt').read_bytes(), 0o644)
            os.link(crt, issued)
            os.link(zout, target)  # publish once, never truncate an existing ZIP
    except BaseException:
        issued.unlink(missing_ok=True)
        registry.rmdir()
        raise
    print(f'Generated {target.relative_to(ROOT)} (contains a private key; transfer over SSH/SFTP).')


if __name__ == '__main__':
    os.umask(0o077)
    try:
        if len(sys.argv) > 2:
            raise ValueError('Usage: python3 scripts/package-collector.py [collector.env]')
        package(Path(sys.argv[1]) if len(sys.argv) == 2 else ROOT / 'collector.env')
    except (ValueError, OSError) as exc:
        sys.exit(str(exc))

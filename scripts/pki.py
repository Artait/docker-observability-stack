#!/usr/bin/env python3
"""Bootstrap the disposable project PKI without overwriting existing certificates."""
from datetime import date, datetime, timezone
import ipaddress
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parent.parent
CA = ROOT / 'pki' / 'ca'
LABEL = r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?'


def env(path, required):
    data = {}
    for n, line in enumerate(path.read_text().splitlines(), 1):
        line = line.strip()
        if not line or line.startswith('#'):
            continue
        key, sep, value = line.partition('=')
        key = key.strip()
        if not sep or not re.fullmatch(r'[A-Za-z_][A-Za-z_0-9]*', key):
            raise ValueError(f'{path}:{n}: expected KEY=VALUE')
        if key in required:
            if key in data:
                raise ValueError(f'{path}:{n}: duplicate {key}')
            data[key] = value.split(' #', 1)[0].strip()
    for key in required:
        if not data.get(key):
            raise ValueError(f'{path}: set {key}')
    return data


def host_kind(value):
    try:
        addr = ipaddress.ip_address(value)
    except ValueError:
        if (len(value) > 253 or not all(re.fullmatch(LABEL, p, re.I) for p in value.split('.'))
                or re.fullmatch(r'[0-9.]+', value)):
            raise ValueError(f'Invalid DNS or IPv4 host: {value}') from None
        return 'DNS'
    if addr.version != 4:
        raise ValueError(f'Use a DNS name or IPv4 address: {value}')
    return 'IP'


def openssl(*args):
    result = subprocess.run(['openssl', *args], stdin=subprocess.DEVNULL,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    if result.returncode:
        raise ValueError(f'openssl {args[0]}: {result.stderr.strip() or result.stdout.strip()}')


def validity_days(*, root=False):
    # OpenSSL 3.0 supports -days but not -not_after. Leave a day of headroom
    # before the end of year 9999 and keep leaf validity shorter than CA validity.
    target = date(9999, 12, 30 if root else 29)
    days = (target - datetime.now(timezone.utc).date()).days
    if days < 1:
        raise ValueError('Cannot calculate a valid PoC certificate lifetime.')
    return str(days)


def issue(folder, cert, key, name, *, ca=CA, host=None):
    public = folder / 'public.pem'
    extensions = folder / 'extensions.cnf'
    openssl('genpkey', '-algorithm', 'EC', '-pkeyopt', 'ec_paramgen_curve:prime256v1', '-out', key)
    openssl('pkey', '-in', key, '-pubout', '-out', public)
    profile = 'serverAuth' if host else 'clientAuth'
    extensions.write_text('basicConstraints=critical,CA:FALSE\nkeyUsage=critical,digitalSignature\n'
                          f'extendedKeyUsage={profile}\nsubjectKeyIdentifier=hash\n'
                          'authorityKeyIdentifier=keyid,issuer\n'
                          + (f'subjectAltName={host_kind(host)}:{host}\n' if host else ''))
    openssl('x509', '-new', '-force_pubkey', public, '-CA', ca / 'ca.crt', '-CAkey', ca / 'ca.key',
            '-passin', 'pass:', '-set_serial', '0x01' + secrets.token_hex(16), '-subj', f'/CN={name}',
            '-sha256', '-days', validity_days(), '-extfile', extensions, '-out', cert)
    openssl('verify', '-CAfile', ca / 'ca.crt', '-purpose', 'sslserver' if host else 'sslclient', cert)
    public.unlink()
    extensions.unlink()


def bootstrap():
    config = env(ROOT / '.env', {'GRAFANA_HOST', 'INGEST_HOST'})
    for host in config.values():
        host_kind(host)
    outputs = ('secrets/grafana.crt', 'secrets/grafana.key', 'receiver/tls/server.crt',
               'receiver/tls/server.key', 'receiver/tls/clients-ca.crt', 'pki/ca/ca.key', 'pki/ca/ca.crt')
    for rel in outputs:
        if os.path.lexists(ROOT / rel):
            raise ValueError(f'Already exists; no certificate replaced: {rel}')
    pki = ROOT / 'pki'
    pki.mkdir(mode=0o700, exist_ok=True)
    lock = pki / '.bootstrap'
    lock.mkdir(mode=0o700)
    installed = []
    try:
        with TemporaryDirectory(prefix='.bootstrap-', dir=pki) as temp:
            staged = Path(temp)
            ca = staged / 'pki/ca'
            ca.mkdir(parents=True)
            openssl('req', '-x509', '-newkey', 'ec', '-pkeyopt', 'ec_paramgen_curve:prime256v1',
                    '-noenc', '-sha256', '-days', validity_days(root=True), '-subj', '/CN=Monitoring PoC Root CA',
                    '-addext', 'basicConstraints=critical,CA:TRUE,pathlen:0',
                    '-addext', 'keyUsage=critical,keyCertSign,cRLSign',
                    '-keyout', ca / 'ca.key', '-out', ca / 'ca.crt')
            for service, prefix, setting in (('grafana', 'secrets/grafana', 'GRAFANA_HOST'),
                                             ('receiver', 'receiver/tls/server', 'INGEST_HOST')):
                crt, key = (staged / f'{prefix}.{ext}' for ext in ('crt', 'key'))
                crt.parent.mkdir(parents=True, exist_ok=True)
                issue(staged, crt, key, service, ca=ca, host=config[setting])
            os.link(ca / 'ca.crt', staged / 'receiver/tls/clients-ca.crt')
            for rel in outputs:
                target = ROOT / rel
                target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                os.link(staged / rel, target)  # atomic, fails if target exists
                installed.append(target)
    except BaseException:
        for path in installed:
            path.unlink()
        raise
    finally:
        lock.rmdir()
    print('PoC CA and both server certificates installed: pki/ca, secrets, receiver/tls')


if __name__ == '__main__':
    os.umask(0o077)
    try:
        if len(sys.argv) != 1:
            raise ValueError('Usage: python3 scripts/pki.py')
        bootstrap()
    except (ValueError, OSError) as exc:
        sys.exit(str(exc))

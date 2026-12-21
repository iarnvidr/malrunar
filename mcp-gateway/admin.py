#!/usr/bin/env python3
"""Operator CLI for the MCP gateway API keys. Run as the user the gateway runs as (the key file is private to that user):

    /opt/malrunar/mcp-gateway/bin/malrunar-mcp-gateway-admin create --label "laptop"
    ... list | revoke KEY_ID | rotate KEY_ID [--grace 3600] | mcps
    ... oauth-deny | oauth-allow | oauth-list   (stop or re-allow an OAuth subject, client or single token at once)

The plaintext key is printed once, by create and rotate, and nowhere else: not to a file, not to a log. Only its
salted HMAC is stored (0600, in the secrets directory). Changes are live at once: the gateway re-reads the file
on every request and closes the sessions of a revoked key within seconds.
"""
import argparse
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import catalog as catalog_module  # noqa: E402
import keystore  # noqa: E402
import oauthdeny  # noqa: E402

ENV_PREFIX = 'MALRUNAR_MCP_GATEWAY_'
EX_CONFIG = 78


def parse_duration(text):
    units = {'s': 1, 'm': 60, 'h': 3600, 'd': 86400}
    text = text.strip().lower()
    if text and text[-1] in units and text[:-1].isdigit():
        return int(text[:-1]) * units[text[-1]]
    if text.isdigit():
        return int(text)
    raise argparse.ArgumentTypeError('use seconds or a number with s, m, h or d (for example 90d)')


def stamp(epoch):
    return '-' if not epoch else time.strftime('%Y-%m-%d %H:%M', time.localtime(epoch))


def audit(state_dir, **record):
    """Key lifecycle events: ids and labels only, never a key."""
    try:
        os.makedirs(state_dir, mode=0o700, exist_ok=True)
        line = json.dumps({'ts': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()), 'event': 'key_admin', **record})
        fd = os.open(os.path.join(state_dir, 'audit.jsonl'), os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        with os.fdopen(fd, 'a', encoding='utf-8') as handle:
            handle.write(line + '\n')
    except OSError:
        pass


def show_new(key, token, verb):
    flags = ''.join((' read-only' if key.readonly else '', ' url-allowed' if key.path_token else ''))
    print(f'{verb} key {key.id}  label: {key.label}  scope: {",".join(key.scopes)}{flags}  '
          f'expires: {stamp(key.expires) if key.expires else "never"}')
    if key.path_token:
        print('This key may be used in the URL path: /mcp/<name>/<key>. URLs are logged by proxies; keep it read-only,\n'
              'scoped to what the client needs, short-lived, and revoke it when the connector is removed.')
    print('Copy the key now. It is shown once and cannot be recovered; only a salted hash is stored.')
    print()
    print(token)


def main(argv=None, env=None):
    env = os.environ if env is None else env
    parser = argparse.ArgumentParser(prog='mcp-gateway-admin', description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--secrets-dir', default=env.get(ENV_PREFIX + 'SECRETS_DIR', ''), help=f'default: {ENV_PREFIX}SECRETS_DIR')
    parser.add_argument('--state-dir', default=env.get(ENV_PREFIX + 'STATE_DIR', ''), help=f'default: {ENV_PREFIX}STATE_DIR')
    parser.add_argument('--catalog', default=env.get(ENV_PREFIX + 'CATALOG', ''), help=f'default: {ENV_PREFIX}CATALOG')
    parser.add_argument('--key-prefix', default=env.get(ENV_PREFIX + 'KEY_PREFIX', keystore.DEFAULT_PREFIX),
                        help=f'default: {ENV_PREFIX}KEY_PREFIX, else {keystore.DEFAULT_PREFIX}')
    sub = parser.add_subparsers(dest='command', required=True)
    create = sub.add_parser('create', help='make a new key (printed once)')
    create.add_argument('--label', required=True, help='who or what holds the key, for example "Codex laptop"')
    create.add_argument('--scope', default='all', help='comma-separated MCP names, or all (default)')
    create.add_argument('--readonly', action='store_true',
                        help='the key only sees and can only call tools that are classified as read-only')
    create.add_argument('--path-token', action='store_true', dest='path_token',
                        help='the key may also be put in the URL path (/mcp/<name>/<key>) for clients that cannot send '
                             'a header, such as ChatGPT; implies --readonly, and only MCPs whose catalog entry sets allow_path_token. '
                             'See README.md for the risks')
    create.add_argument('--expires', type=parse_duration, metavar='DURATION', help='for example 90d; default: never')
    listing = sub.add_parser('list', help='keys, scopes, state and last use (never the keys)')
    listing.add_argument('--json', action='store_true')
    revoke = sub.add_parser('revoke', help='stop a key now; its open sessions end within seconds')
    revoke.add_argument('key_id')
    rotate = sub.add_parser('rotate', help='new key with the same label and scope; the old one stops')
    rotate.add_argument('key_id')
    rotate.add_argument('--grace', type=parse_duration, default=0, metavar='DURATION',
                        help='keep the old key working for this long (default: stop at once)')
    sub.add_parser('mcps', help='the MCP names a key can be scoped to')
    for verb, text in (('oauth-deny', 'refuse this OAuth subject, client or token id at once (sessions end within seconds)'),
                       ('oauth-allow', 'undo an oauth-deny')):
        deny = sub.add_parser(verb, help=text)
        target = deny.add_mutually_exclusive_group(required=True)
        target.add_argument('--subject', help="the issuer's subject (sub claim) of a person")
        target.add_argument('--client', help="an OAuth client id (client_id / azp claim), for example the ChatGPT client")
        target.add_argument('--jti', help='one access token id (jti claim)')
    sub.add_parser('oauth-list', help='what oauth-deny currently refuses')
    args = parser.parse_args(argv)

    if os.geteuid() == 0:
        print('Run this as the user the gateway runs as: a key file owned by root would be refused by the gateway.', file=sys.stderr)
        return 2
    missing = [f'{option} (or {ENV_PREFIX}{setting})' for option, setting, value in (
        ('--secrets-dir', 'SECRETS_DIR', args.secrets_dir), ('--state-dir', 'STATE_DIR', args.state_dir),
        ('--catalog', 'CATALOG', args.catalog)) if not value]
    if missing:
        print(f'Error: configuration is missing: {", ".join(missing)}', file=sys.stderr)
        return EX_CONFIG
    try:
        known = catalog_module.load(args.catalog)
        admin = keystore.KeyAdmin(args.secrets_dir, known, prefix=args.key_prefix,
                                  path_token_mcps=[name for name, definition in known.items() if definition.allow_path_token])
    except ValueError as problem:
        print(f'Error: {problem}', file=sys.stderr)
        return EX_CONFIG
    try:
        if args.command == 'mcps':
            for name, definition in sorted(known.items()):
                print(f'{name}\t{definition.description}')
        elif args.command == 'create':
            scopes = tuple('*' if part.strip() == 'all' else part.strip() for part in args.scope.split(',') if part.strip())
            expires = int(time.time()) + args.expires if args.expires else None
            key, token = admin.create(args.label, scopes, expires, args.readonly, args.path_token)
            audit(args.state_dir, action='create', key=key.id, label=key.label, scopes=list(key.scopes),
                  readonly=key.readonly, path_token=key.path_token)
            show_new(key, token, 'Created')
        elif args.command == 'list':
            rows = admin.list()
            now = time.time()
            if args.json:
                print(json.dumps([{**key.public(), 'last_used': used, 'active': key.active(now)} for key, used in rows],
                                 indent=2))
            else:
                print(f'{"ID":<17}{"LABEL":<28}{"SCOPE":<24}{"STATE":<9}{"CREATED":<18}{"LAST USED":<18}EXPIRES')
                for key, used in rows:
                    state = 'revoked' if key.revoked else ('expired' if not key.active(now) else 'active')
                    scope = ",".join(key.scopes) + (' ro' if key.readonly else '') + (' url' if key.path_token else '')
                    print(f'{key.id:<17}{key.label[:26]:<28}{scope[:22]:<24}{state:<9}'
                          f'{stamp(key.created):<18}{stamp(used):<18}{stamp(key.expires)}')
                if not rows:
                    print('(no keys yet: create one)')
        elif args.command == 'revoke':
            key = admin.revoke(args.key_id)
            audit(args.state_dir, action='revoke', key=key.id, label=key.label)
            print(f'Revoked {key.id} ({key.label}).')
        elif args.command == 'rotate':
            key, token = admin.rotate(args.key_id, args.grace)
            audit(args.state_dir, action='rotate', key=key.id, replaces=args.key_id, grace_s=args.grace)
            show_new(key, token, 'Rotated to')
            print(f'\nThe old key {args.key_id} ' + (f'stops in {args.grace} s.' if args.grace else 'is revoked.'))
        elif args.command in ('oauth-deny', 'oauth-allow'):
            kind, value = (('subjects', args.subject) if args.subject else ('clients', args.client) if args.client
                           else ('jtis', args.jti))
            changed = oauthdeny.DenyAdmin(args.secrets_dir).change(kind, value, args.command == 'oauth-deny')
            audit(args.state_dir, action=args.command, kind=kind, value=value)
            print(('Now refused: ' if args.command == 'oauth-deny' else 'Allowed again: ') + f'{kind[:-1]} {value}'
                  + ('' if changed else ' (no change)'))
        elif args.command == 'oauth-list':
            current = oauthdeny.DenyAdmin(args.secrets_dir).listing()
            for kind in oauthdeny.KINDS:
                for value in current[kind]:
                    print(f'{kind[:-1]}\t{value}')
            if not any(current.values()):
                print('(nothing is denied)')
    except KeyError as problem:
        print(f'No active key {problem.args[0]}.', file=sys.stderr)
        return 1
    except (ValueError, PermissionError, OSError) as problem:
        print(f'Error: {problem}', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())

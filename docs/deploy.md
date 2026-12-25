# Running Hangar for other people

Hangar listens on `127.0.0.1` only and does not do TLS itself. To let others reach it, run it behind a proxy on the same machine that does, and tell Hangar the address they use.

> **Status:** tested by sending Hangar the requests a proxy would send. It has not been run behind a real proxy on a real domain.

## Start it

```
hangar user add alice --admin
hangar serve --url https://git.example.com
```

or set `HANGAR_URL`. The address must be `https` and have no path.

With a public address:

- Only that host name is answered, sign-in cookies are marked `Secure`, and clone addresses use it.
- **The workspace is off.** Behind a proxy every visitor looks local, and the workspace runs git on your own folders.
- Failed sign-ins are counted by the address the proxy puts last in `X-Forwarded-For`.

## The proxy

It must keep the `Host` header and add the client's address to `X-Forwarded-For`.

Caddy does both by itself and gets certificates:

```
git.example.com {
    reverse_proxy 127.0.0.1:8470
}
```

nginx:

```
location / {
    proxy_pass http://127.0.0.1:8470;
    proxy_set_header Host $http_host;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    client_max_body_size 500m;
    proxy_request_buffering off;
    proxy_buffering off;
}
```

## Pages

Published sites run other people's scripts, so they need a **domain of their own**, not a subdomain of Hangar's:

```
hangar serve --url https://git.example.com --pages-url https://pages.example.net
```

A repository `demo` is then served at `https://demo.pages.example.net/`. Point a wildcard record `*.pages.example.net` at the machine and give the proxy a wildcard certificate (this needs the DNS challenge). Without `--pages-url`, nothing is published.

## As a service (Linux, systemd)

```
[Unit]
Description=Hangar
After=network.target

[Service]
User=hangar
Environment=HANGAR_HOME=/var/lib/hangar
Environment=HANGAR_URL=https://git.example.com
ExecStart=/opt/hangar/bin/hangar serve
Restart=on-failure
NoNewPrivileges=yes
ProtectSystem=strict
ReadWritePaths=/var/lib/hangar
PrivateTmp=yes

[Install]
WantedBy=multi-user.target
```

`/opt/hangar` here is a virtual environment with Hangar installed (`python -m venv /opt/hangar && /opt/hangar/bin/pip install .`). Run administration commands as the same user with the same `HANGAR_HOME`.

Actions need Docker. **Adding the `hangar` user to the `docker` group gives it the power of root** on the machine; leave Actions off unless you accept that.

## Limits

| Setting | Default | What it limits |
| --- | --- | --- |
| `HANGAR_MAX_PUSH_MB` | 500 | One git push or fetch request, also after unpacking |
| `HANGAR_MAX_PACKAGE_MB` | 200 | One package file |

An idle connection is closed after two minutes. Git commands that Hangar runs to show or merge things are stopped after ten; a clone, push or fork is not timed. There is no limit on the total disk used, on repositories per account or on requests per second: set those in the proxy and the operating system if strangers can get accounts.

## Backups

```
hangar backup /backups/hangar-2026-01-01          # into an empty folder, then checked
HANGAR_HOME=/var/lib/hangar-new hangar restore /backups/hangar-2026-01-01
```

It can run while the server is up. It copies the database, the repositories and the package files, not your workspace folders. A backup holds private code and password hashes: keep it as safe as the server, and try a restore now and then.

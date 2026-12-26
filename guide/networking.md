# Networking

How to put MusicGrabber behind a reverse proxy, serve it from a subpath, or run it
inside a VPN container's network. For a plain install on Docker's ordinary bridge,
`ports: ["38274:8080"]` is all you need and none of this applies.

## Reverse proxy

### Caddy, on its own subdomain

```
music.yourdomain.com {
    reverse_proxy music-grabber:8080
}
```

### Tell MusicGrabber which proxy to believe

When Caddy (or nginx, or Traefik) runs in a separate container, MusicGrabber sees it
connecting from a Docker bridge address rather than localhost, so by default it
ignores the forwarded headers. Every visitor then shares the proxy's one rate-limit
bucket, login lockouts land on everyone at once, and `HTTPS_ONLY=true` turns
everybody away. Tell MusicGrabber which proxy to believe:

```yaml
environment:
  - TRUSTED_PROXIES=172.16.0.0/12   # or the proxy's exact IP, or your compose network's subnet
```

Entries can be single IPs or CIDRs, comma-separated. Only list proxies you control:
anything listed here can claim to be any client address. Forwarded addresses are
read from the right, skipping trusted proxies, so a client cannot simply prepend
somebody else's address. MusicGrabber reads `X-Forwarded-For` and
`X-Forwarded-Proto`; Caddy sends both by default.

### nginx

> **Not tested here.** The nginx examples on this page were written from nginx's
> documentation rather than a running proxy; reports welcome in a GitLab issue.

nginx needs telling to pass those headers on. The Tracks search streams its results
as each source answers, and asks nginx not to buffer them; `proxy_buffering off`
makes sure of it on setups that buffer anyway, so results never arrive all at once
behind the slowest source.

```nginx
location / {
    proxy_pass http://music-grabber:8080;
    proxy_set_header Host $host;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto $scheme;
    proxy_buffering off;
}
```

### Extra authentication in front

For access from outside your network, a proxy can add its own login in front of
MusicGrabber's, for example basic auth in Caddy:

```
music.yourdomain.com {
    basicauth * {
        username $2a$14$hashed_password_here
    }
    reverse_proxy music-grabber:8080
}
```

See [Multi-User and Security](security.md) before exposing it to the internet.

## Serving from a subpath

To serve MusicGrabber from `/musicgrabber` instead of a subdomain, set:

```yaml
environment:
  - ROOT_PATH=/musicgrabber
```

Then configure your reverse proxy to strip that prefix before forwarding the request
to MusicGrabber. In Caddy:

```caddy
my-domain.com {
    handle_path /musicgrabber/* {
        reverse_proxy music-grabber:8080
    }
}
```

In nginx, the trailing slash on `proxy_pass` is what strips the prefix:

```nginx
location /musicgrabber/ {
    proxy_pass http://music-grabber:8080/;
    proxy_set_header Host $host;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto $scheme;
    proxy_buffering off;
}
```

Notes:
- `ROOT_PATH` should include the leading slash, for example `/musicgrabber`
- The proxy must remove that prefix before passing the request upstream
- Without `ROOT_PATH`, MusicGrabber assumes it lives at the domain root
- Static assets, frontend API calls, and generated download URLs all respect this prefix

## VPN-container networking

`LISTEN_PORT` sets the port MusicGrabber listens on **inside** its network
namespace, default `8080`; use a whole number from `1` to `65535`. It is a startup
environment variable, not a saved UI setting. Settings shows the configured bind
under **Server networking**, and container logs print the port and mapping hints.
After changing container environment variables, recreate the container; a plain
`docker restart` keeps the old environment.

With ordinary Docker bridge networking, `ports: ["38274:8080"]` means browser port
`38274` reaches internal port `8080`. If you set `LISTEN_PORT=18080`, change the
mapping to `38274:18080` as well.

With `network_mode: "service:vpn"` or `"container:your-vpn-container"`, MusicGrabber
shares the VPN container's network namespace. Publish its internal port on the
**VPN container**, remove MusicGrabber's own `ports` and `networks` entries, and
choose a port no other service in that namespace uses. Keep `LISTEN_ADDR=0.0.0.0`
for access through a published port; `127.0.0.1` only accepts connections from
within that shared namespace. Docker's
[container networking documentation](https://docs.docker.com/engine/network/#container-networks)
describes these restrictions.

For an **existing VPN service in the same Compose file**, merge the following into
your configuration. Keep its existing VPN image, credentials, devices and other
settings; `vpn` is the example service name:

```yaml
services:
  vpn:
    # Keep the existing VPN configuration and other published ports here.
    ports:
      - "38274:18080/tcp"
  music-grabber:
    image: g33kphr33k/musicgrabber:latest
    restart: unless-stopped
    shm_size: '2gb'
    network_mode: "service:vpn"
    # No ports or networks on this service.
    environment:
      - LISTEN_ADDR=0.0.0.0
      - LISTEN_PORT=18080
      - MUSIC_DIR=/music
      - DB_PATH=/data/music_grabber.db
    volumes:
      - /path/to/your/music:/music
      - ./data:/data
```

Allow TCP `18080` through your VPN container's local input firewall, using its own
documented setting. For Gluetun this is `FIREWALL_INPUT_PORTS=18080`, retaining any
other ports already in that comma-separated list; see its
[firewall options](https://github.com/qdm12/gluetun-wiki/blob/main/setup/options/firewall.md)
and [port-mapping guide](https://github.com/qdm12/gluetun-wiki/blob/main/setup/port-mapping.md).
This is local web access; it does not require port forwarding from your VPN
provider. Other OpenVPN images have different firewall settings.

Apply changes with `docker compose up -d vpn music-grabber`, then open
`http://your-server:38274`. If the VPN container is recreated separately later,
recreate MusicGrabber too so it joins the replacement namespace:
`docker compose up -d --force-recreate music-grabber`. For a VPN container managed
outside this Compose project, use `network_mode: "container:your-vpn-container"`
instead and publish the port in that container's configuration.

The image's health check follows `LISTEN_PORT` automatically. If it is healthy but
the browser cannot connect, check the VPN container's published port and input
firewall. An "address already in use" error means something in the shared namespace
already listens on your chosen internal port; changing the host port alone will not
fix that collision.

### Unraid with a VPN container

1. In MusicGrabber's template, choose Network Type **Container**, then select your
   running VPN container under **Container Network**. Remove any old `--net` or
   `--network` override from **Extra Parameters** so there is only one network
   choice. This uses `container:<vpn-container-name>` networking; Unraid's
   [template editor](https://github.com/unraid/webgui/blob/master/emhttp/plugins/dynamix.docker.manager/include/CreateDocker.php)
   provides these selectors.
2. Add a **Variable** with Key `LISTEN_PORT` and Value `18080` to MusicGrabber. Keep
   `LISTEN_ADDR` unset or set it to `0.0.0.0`. Remove MusicGrabber's own Port
   entries; they cannot publish ports in this network mode.
3. On the **VPN container**, add a TCP Port entry mapping Host Port `38274` to
   Container Port `18080`, and allow `18080` in that image's local input firewall.
4. Apply both templates so the containers are recreated. Set MusicGrabber's WebUI
   URL to `http://[IP]:38274/` and open `http://your-unraid-server:38274`. Recreate
   MusicGrabber after replacing the VPN container later too.

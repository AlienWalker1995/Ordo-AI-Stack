# Immich: a photo and video library over the photos you already have

[Immich](https://immich.app) is a self-hosted photo and video library: a timeline, albums, search
by content and by face, a map, and phone apps that back up the camera roll. In this stack it
indexes the photo folders you already have **in place and read-only**, so the originals stay
where they are and nothing here can change them.

It is **optional and opt-in** (`default: false`): `plugins: auto` never enables it. It needs
storage that you name, and it adds a standing footprint (see [Resources](#resources)).

## What runs

Four containers behind the `immich` compose profile, every image pinned by tag and digest. This is
upstream's own set for release v3.4.2.

| Service | Role | Runs as | Limits |
|---|---|---|---|
| `immich-server` | The web UI, the API and the background jobs (thumbnails, transcoding, library scans). | root | 4 CPUs, 4 GB |
| `immich-machine-learning` | Search and face models, on CPU. | root | 4 CPUs, 4 GB |
| `immich-db` | Upstream's Postgres build with the vector extensions Immich requires. | `postgres` (uid 999) | 2 CPUs, 2 GB |
| `immich-redis` | Valkey: the job queue. | `valkey` (uid 999) | 1 CPU, 1 GB |

`immich-db` and `immich-redis` sit on a network private to the plugin with no route out. Only
`immich-server` reaches them.

## Storage

Three kinds of storage, each with its own rule.

| What | Where | Rule |
|---|---|---|
| Your existing photos | `site: IMMICH_LIBRARIES` | Mounted read-only at `/libraries/<name>`. |
| Everything Immich writes: phone uploads, thumbnails, encoded video, profile images, its database dumps | `site: IMMICH_UPLOAD_LOCATION` (required) | Mounted at `/data`. Local disk or network storage. |
| The Postgres database | the stack volume `immich-db-data` | The Docker host's local disk. No key moves it. |

**The database never goes on a network share.** Upstream supports neither NFS nor SMB for
Postgres: it needs a local filesystem with Unix ownership, ideally an SSD.

Optional keys move the two folders of generated media to other storage (upstream's custom
locations): `IMMICH_THUMBS_LOCATION` (`/data/thumbs`) and `IMMICH_ENCODED_VIDEO_LOCATION`
(`/data/encoded-video`).

### A value is a host folder or a Docker volume

Each of these keys takes one of two forms (`ordo/render/operator_mounts.py`):

- **An absolute host path** (`/srv/photos`, `D:/photos`): a bind mount of that folder.
- **The name of a Docker volume you created** (`immich-upload`): the form for network storage.
  The render declares it `external`, so compose uses your volume by its own name and never
  creates one.

`IMMICH_LIBRARIES` is a comma-separated list of `name=source`. Each one is mounted at
`/libraries/<name>`; the name is lowercase letters, digits, `-` and `_`.

Local folders:

```yaml
plugins: [immich]          # plus the plugins you already run
site:
  IMMICH_UPLOAD_LOCATION: /srv/immich
  IMMICH_LIBRARIES: family=/srv/photos/family,scans=/srv/photos/scans
```

Network storage (NFS). Create the volumes once on the Docker host, with your server's address and
export paths in place of the placeholders:

```bash
# The photo library: mounted read-only by the volume itself, as well as by the plugin.
docker volume create --driver local \
  --opt type=nfs --opt o=addr=192.0.2.10,nfsvers=4.1,ro \
  --opt device=:/export/photos photos-family

# Everything Immich writes.
docker volume create --driver local \
  --opt type=nfs --opt o=addr=192.0.2.10,nfsvers=4.1,rw \
  --opt device=:/export/immich immich-upload
```

```yaml
site:
  IMMICH_UPLOAD_LOCATION: immich-upload
  IMMICH_LIBRARIES: family=photos-family
```

`docker volume create` contacts nothing: a wrong address or path shows only when a container
first mounts the volume. A volume's options cannot be edited: remove it and create it again
(`docker volume rm` deletes the definition, never the files on the server).

### It fails closed when the storage is missing

Use a Docker volume, not a host path, for network storage. A volume cannot be silently replaced by
local disk:

- **The volume does not exist:** compose refuses to start anything
  (`external volume "immich-upload" not found`).
- **The server cannot be reached or refuses the export:** Docker fails to mount the volume and the
  container is not started. Nothing is written anywhere.
- **The mounted folder is not the one Immich used before:** on its first start Immich writes a
  `.immich` marker file in each of `upload`, `library`, `thumbs`, `encoded-video`, `profile` and
  `backups`, and on every later start it refuses to run when a marker is missing or the folder is
  not writable. Do not set `IMMICH_IGNORE_MOUNT_CHECK_ERRORS`.

A host path gives none of the first two protections. If the path is a mount point on the host and
the share is not mounted, Docker binds the empty local folder underneath (and creates the folder
when it does not exist), and a first start would write to local disk.

### Ownership, and exports that map every user to one id

`immich-server` runs as root (uid 0). What that means on NFS:

- **An export that maps every user to one uid and gid (`all_squash`):** every read and write
  arrives as that one id. The read-only library works when that id can read the files and list the
  folders. The upload location works when that id owns the exported folder, or can otherwise write
  to it. Files Immich creates are owned by that id.
- **The default `root_squash`:** root arrives as the export's anonymous user (often `nobody`), so
  the same rule applies with that id.
- **`no_root_squash`:** root arrives as root. It works, and it is the least safe choice.

The plugin mounts your volumes `nocopy`, so Docker neither copies the image's files into an empty
volume nor changes the owner of its root, both of which an id-mapping export refuses.

### Expected sizes

From upstream's requirements for this release:

- **Thumbnails and encoded video:** 10 to 20 percent of the size of the library.
- **Postgres:** typically 1 to 3 GB.
- **Images:** about 4.7 GB for the four, plus the models `immich-machine-learning` downloads on
  first use into the `immich-model-cache` volume.

## Resources

- **Memory:** limits total 11 GB (4 + 4 + 2 + 1). Upstream asks for 6 GB at least and recommends
  8 GB. Idle, the four containers use about 1.4 GB.
- **CPU:** limits total 11 CPUs; the two that work hard, the server and machine learning, are
  capped at 4 each.
- **The first scan of a large library takes hours on CPU, possibly days.** Metadata and thumbnails
  come first and the timeline is usable while they run; search and face recognition fill in last.

### Concurrency

`immich-config.json` sets how many jobs of each kind run at once: thumbnails 2, and 1 each for
search, face detection, OCR and video conversion. Upstream's defaults are higher (3, 2, 2, 1, 1)
and assume the machine is Immich's alone. Raise a number there to finish a first scan sooner at
the cost of everything else on the host; the server's `CPU_CORES` and CPU limit in `plugin.yaml`
bound the total either way.

### No GPU

No service reserves a GPU: machine learning uses upstream's CPU image and video is transcoded in
software (`ffmpeg.accel: disabled`). That is deliberate. The GPU of this stack is held by one
tenant at a time under the scheduler's lease, and a container that took it on the side would
share it with whatever holds the lease.

The sanctioned route to GPU acceleration is a manifest change, not a site key: the service
declares `gpu_arbitration:` (`ordo/render/gpu.py`) so that it enters the scheduler's queue before
it touches the card, with upstream's `-cuda` machine learning image pinned by digest. Both Immich
workloads start whenever a job arrives, so they need the admission gate (`enforcement: gate`),
and nothing here implements one for Immich. Until someone builds that, it stays on CPU.

## Enabling it

1. Prepare the storage above, and add `immich` to `plugins:` and the `site:` keys to `ordo.yaml`.
2. `ordo secrets set IMMICH_DB_PASSWORD --generate`
3. `ordo apply`

A render without `IMMICH_UPLOAD_LOCATION` is refused.

## Where it lives

`https://photos.<your tailnet>.ts.net/` with the `tailnet-names` plugin, otherwise
`https://<CADDY_TAILNET_HOSTNAME>:8451/`. Without the edge: `http://127.0.0.1:8451` on the host.
The `photos` tailnet node (the `tailnet-photos` sidecar) exists only while both plugins are enabled.

The render derives that URL as `IMMICH_PUBLIC_URL` (`ordo/render/engine.py::immich_public_url`).
Set `site.IMMICH_PUBLIC_URL` only to serve Immich on an address of your own as well, which locks
sign-in to Google: [Serving it on a public address](#serving-it-on-a-public-address).

Immich is **not behind the stack's Google sign-in gate**. Its phone apps talk to this address
directly and cannot pass a browser gate, so Immich authenticates every request itself. It is
reachable by whatever can reach the edge (your tailnet, by default), and by nothing else unless
you set `site.IMMICH_PUBLIC_URL` and run an ingress for it.

## Signing in

**First visit: create the admin account.** Open the URL, choose "Getting Started", and register
with **the email address of your Google account** and a password. Do this straight after the first
start: until an admin exists, whoever opens the page first becomes the admin.

**Password login stays on**, so the admin can always get in.

**Google sign-in** turns on by itself when the edge's Google client (`OAUTH2_PROXY_CLIENT_ID`,
`OAUTH2_PROXY_CLIENT_SECRET`) is in the secret store and the public URL is known. Add these
**Authorized redirect URIs** to that client in the Google Cloud console, with your own address:

```
https://photos.<your tailnet>.ts.net/auth/login
https://photos.<your tailnet>.ts.net/user-settings
https://photos.<your tailnet>.ts.net/api/oauth/mobile-redirect
```

The first two are the web app (sign-in, and linking an account in its settings). The third is the
phone apps: Google refuses the apps' own `app.immich:///oauth-callback` address, so Immich's
mobile redirect override is on and sends them through that URL.

**Google creates no accounts** (`autoRegister: false`). A Google sign-in succeeds only for an
email address that already has an Immich account, and is refused otherwise. To add a person,
create their user under Administration > Users with their Google email address.

### How the client secret reaches Immich

Immich reads its OAuth client secret from its settings only: there is no environment variable or
secret file for it. So `immich-server` starts through `write-config.mjs`, which reads the tracked,
secret-free `immich-config.json`, adds the client from the two secret files and writes the result
to `/tmp/immich-config.json` inside the container, owner-only. The secret is in no rendered file
and not in `docker inspect`.

**The settings are read-only in the admin UI** as a result (Immich locks them when a config file
is in use). Change a setting in `immich-config.json`; `ordo apply` recreates the server.

## Serving it on a public address

**Off by default, and your choice.** With `site: IMMICH_PUBLIC_URL` set, Immich is told that it
lives at an https address you serve yourself, and sign-in is locked to Google. The stack publishes
no port and creates no listener, DNS record, certificate or tunnel for that address: you run the
ingress. **This puts Immich's login page and its whole API on the public internet.**

### What the key changes

`IMMICH_PUBLIC_URL` must be an https origin: `https://photos.example.com`, optionally with a port.
Anything else (http, a path, a trailing slash, a query, a fragment, credentials) refuses the render.

| Setting | With the key | Why |
|---|---|---|
| Password login (`passwordLogin.enabled`) | off | Google sign-in is the only way in |
| Passkeys (`passkey.enabled`) | off | the same |
| Google sign-in (`oauth.enabled`) | on, or Immich does not start | see below |
| New accounts from Google (`oauth.autoRegister`) | off | only an account an admin created for that Google address signs in |
| Login page (`oauth.autoLaunch`) | goes straight to Google | nothing else is left to offer |
| External domain (`server.externalDomain`), so share links | the public address | links you send work for people outside your network |
| Phone apps' Google redirect (`oauth.mobileRedirectUri`) | `<public address>/api/oauth/mobile-redirect` | reachable from anywhere |
| Admin setup (`IMMICH_ALLOW_SETUP=false`) | off | no admin sign-up by the first visitor, no database restore from the first-visit screen |

**The lock is the whole instance, not one address.** Immich has one configuration, so password
login is off on the private address too.

**None of it can be changed from the web UI.** The configuration is a file
(`IMMICH_CONFIG_FILE`), so the admin settings pages are read-only and the API answers "Cannot
update configuration while IMMICH_CONFIG_FILE is in use". The server's own
`immich-admin enable-password-login` command reports success and changes nothing, because it
writes the database copy that the file replaces.

**It never starts half-configured.** With the key set, the Google client
(`OAUTH2_PROXY_CLIENT_ID`, `OAUTH2_PROXY_CLIENT_SECRET`) stops being optional: `ordo apply` stops
at its preflight on a blank value, and if the container is started anyway `write-config.mjs`
exits instead of writing a config, so Immich runs neither open (password login) nor locked (no
way in). The render itself cannot make this check: it never sees a secret's value.

API keys and existing sessions keep working: they are credentials a signed-in user created.

### Enabling it

1. **Finish the private setup first.** Run the plugin without the key, create the admin account
   with the email address of your Google account, register the private redirect URIs
   ([Signing in](#signing-in)), and sign in with Google once. Create every other person's account
   under Administration > Users with their Google address. After the key is set, no admin can be
   created and nobody without an account gets in, which is the point.
2. **Register the public redirect URIs** on the same Google client, with your own address:

   ```
   https://photos.example.com/auth/login
   https://photos.example.com/user-settings
   https://photos.example.com/api/oauth/mobile-redirect
   ```

   Keep the two private web URIs (`/auth/login`, `/user-settings`). The private
   `/api/oauth/mobile-redirect` is no longer used.
3. **Set the key and apply:**

   ```yaml
   site:
     IMMICH_PUBLIC_URL: https://photos.example.com
   ```

   `ordo apply` recreates `immich-server`. Its log says
   `write-config: Google sign-in only (password login and passkeys off)`.
4. **Point your ingress at `http://immich-server:2283`** on the stack's Docker network,
   `ordo-net`. A tunnel connector or reverse proxy container that you run outside this stack and
   attach to that network reaches the service by that name. It must serve the address over https,
   pass WebSocket upgrades, and set or append `X-Forwarded-For`. Do not put a browser sign-in
   gate in front of it: the phone apps cannot pass one.

### The private address keeps working

The edge still serves `https://photos.<your tailnet>.ts.net/` (or the `:8451` port), and Google
sign-in works there as before: the web app sends Google back to whichever address the browser
used. In the phone app, under Settings > Networking, turn on automatic URL switching and list
the private address above the public one under External network: the app uses the first
address it can reach, so
uploads go over your private network whenever the phone is on it. A phone signing in with Google
is sent through the public address whichever one it uses, so the public address must be up.

### Client addresses in the log

Immich believes `X-Forwarded-For` only from a peer on a loopback, link-local or private address
(its default for `IMMICH_TRUSTED_PROXIES`, left in place). On the stack network that is your
ingress container and the edge, so the address Immich records is the last one your ingress
added: the real client. Nobody on the internet is such a peer, and whatever a client writes
into the header itself sits to the left of that entry and is ignored. This holds only if the
ingress sets or appends the header; one that passes it through unchanged lets a client choose
the address that is logged for it. To trust one address only, set `site: IMMICH_TRUSTED_PROXIES`
to comma-separated IP addresses or CIDR ranges (your ingress container's address, or the subnet
of `ordo-net`).

### What protects it, and what does not

- **Protects:** Google sign-in only; no password to guess or stuff; no self-registration; no
  admin setup; every other API route needs a session or an API key.
- **Does not protect:** a vulnerability in Immich itself is reachable by anyone, before any
  sign-in. Keep the pin current ([Upgrading](#upgrading)) and read upstream's security notes.
- **Share links are public by design.** Anyone who holds a link sees that share. Give a
  sensitive album a password or an expiry date, and delete links you no longer need.
- **A Google account is the key.** Whoever controls the Google account of an Immich user is that
  user. Use two-step verification on those accounts.
- **Proxies cap request sizes.** Many tunnel and CDN services refuse a request body over a fixed
  size (100 MB is common), which fails large video uploads. Upload over the private address.
- **The stack cannot see your ingress.** The lock follows the key, not the tunnel. Removing the
  key turns password login back on, so take the ingress down first.

### If Google sign-in breaks

With password login off, a broken Google sign-in (a rotated or deleted client, a removed redirect
URI, Google unreachable) leaves nobody able to sign in. Sessions and API keys that already exist
keep working. To get back in:

1. Take your ingress down, so that Immich is reachable on the private address only.
2. Remove `IMMICH_PUBLIC_URL` from `site:` and run `ordo apply`. Password login is on again.
3. Sign in on the private address with the admin's email address and password. If the password
   is lost: `docker exec -it ordo-immich-server-1 immich-admin reset-admin-password`.
4. Fix the Google client, confirm Google sign-in on the private address, then set the key again
   and bring the ingress back.

Editing the config inside the container, the admin UI and `immich-admin enable-password-login`
do not work: `write-config.mjs` writes the config on every start, and the file wins.

## Adding the library and the first scan

1. Administration > External Libraries > Create Library, and choose the owner.
2. Add a folder: the path **inside the container**, `/libraries/<name>`.
3. Scan. Progress is on the job queues page under Administration.

The library is rescanned nightly at midnight for new and removed files. Watching the folder for
changes is off: upstream does not recommend it on network storage.

Because the mount is read-only, Immich cannot delete or change a library file, nor write a
sidecar file beside one.

## Backup and restore

**The database.** Immich dumps its own database every night at 02:00 into `backups/` in the upload
location and keeps the last 14. That is upstream's method and the one to restore from:

- On a running instance: Administration > Maintenance > Restore database backup.
- On a fresh install: choose "Restore from backup" on the first-visit screen. The upload location
  must hold the folders it had (`backups`, `encoded-video`, `library`, `profile`, `thumbs`,
  `upload`).

**`ordo backup`** also snapshots the `immich-db-data` volume with Postgres stopped, so a whole-stack
restore brings the database back as it was. It does not save the upload location or the libraries:
those are your storage, and backing them up is yours to arrange. The database and the upload
location belong together; restore both from the same point in time.

**The originals** are never Immich's to back up: it only reads them.

## Upgrading

Immich ships breaking changes in ordinary releases. **Read the release notes of every version
between the pin and the target before bumping**, and check whether the release changes the
Postgres or Valkey reference in its `docker-compose.yml`.

1. Follow the pin procedure at the top of `plugin.yaml` and change all four references together.
2. Compare the release's `docker-compose.yml` and environment variables with the manifest.
3. `ordo apply`. The server migrates the database on start; never run an older server against a
   migrated database.

A new major version needs more than a pin bump: expect manual steps in its release notes.

## Secrets and rotation

| Key | Notes |
|---|---|
| `IMMICH_DB_PASSWORD` | Generated; letters and digits only, as upstream asks. Rotated by `ordo secrets rotate`: run the `ALTER USER` it prints inside `immich-db` first. |
| `OAUTH2_PROXY_CLIENT_ID`, `OAUTH2_PROXY_CLIENT_SECRET` | The edge's Google client, shared. Optional without the edge, required with `site: IMMICH_PUBLIC_URL`. |

## Operating notes

- **The first start takes a minute or two** while the server creates the database schema; an
  upgrade that migrates takes longer.
- **Outbound connections:** `immich-machine-learning` downloads its models on first use, and the
  browser loads map tiles from upstream's tile server.
- **Restarting** means the whole profile: the server waits for a healthy database and queue.

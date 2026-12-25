# Delta Chat Publish Bot (`deltachat_publish`)

`deltachat_publish` is a Delta Chat bot designed to publish new posts and attached image assets directly to an Astro blog (`gluek.info` or any Astro theme like Astro Nano) via Forgejo / Gitea REST API.

Following **IndieWeb / POSSE** principles, your Git repository remains the single source of truth.

---

## 🌟 Key Features

- **Single-Commit Multi-File API Publishing**: Uses Forgejo `ChangeFilesOptions` REST API to create both the post Markdown file (`.md`) and attached images in a **single API request / single Git commit**.
- **100% CI/CD Efficient**: Triggers Forgejo Actions build pipeline only **once** per post creation.
- **Flexible Astro Layout Support**:
  - `single_file` layout (`gluek.info`): Post in `src/content/blog/<slug>.md`, images in `public/images/<slug>/`.
  - `folder` layout (`Astro Nano`): Post in `src/content/blog/<slug>/index.md`, images alongside in `src/content/blog/<slug>/`.
- **Automatic Slugification**: Transliterates Russian titles to clean URL slugs (e.g. `Мой новый пост` → `moy-novyy-post`).
- **Standard Delta Chat Bot Architecture**: Fully supports `/help`, `/publish`, `/cancel`, `/initadmin`, `/donate`, `/status`, `/list`, `/stats`, `/transports`, SQLite state storage, and thread locking.
- **Multiple Mail Relays**: Relay selection and failover are handled by the Delta Chat core (2.61+): it sends via the newest relay first and falls back to the next one if a relay is unreachable. The former `/setprimary` and `/resilient` commands are deprecated and only reply with this explanation.

---

## 🔒 Security & Encryption Architecture

- **End-to-End Encryption (E2EE)**: All communication between the Delta Chat client and the bot is fully encrypted using OpenPGP / Autocrypt over Chatmail.
- **Key-Based Admin Verification**: The sender's OpenPGP key fingerprint (read from the core's encryption info) is checked against the admin fingerprint set via `ADMIN_DC_FINGERPRINT`, `set_admin.py` or `/initadmin <claim code>`. Only the key counts, never the email address, so the admin keeps access whichever relay their client sends from. Without a valid fingerprint every message is refused.
- **Publishing needs a confirmation**: the admin's message becomes a draft; `/publish` commits it, `/cancel` drops it. It works in the private 1:1 chat only; groups and system messages are ignored (`PUBLISH_CONFIRM=false` publishes at once, still private chat only). A message that starts with `/` is always a command: a mistyped command gets an error, never a post.
- **Strangers**: answered once per day (denial text only, in the private chat; groups, bot accounts and system messages get no reply), and all replies to non-admins together are limited to 20, refilled over an hour; their messages are deleted at once, and the core deletes everything on the device after `DELETE_DEVICE_AFTER` seconds (default one day). `/status`, `/stats`, `/list` and all relay commands are admin-only. The message of `/addtransport` (it holds a password) is deleted after handling.
- **Forgejo connection**: https only, redirects are never followed (the token is not resent to another host), and a connection to a loopback/private/link-local address is refused before the token is sent. Attachments above `MAX_ATTACHMENT_MB` (default 20) are refused.
- **Attachments**: only photos (JPEG, PNG, GIF, WebP, AVIF), audio and video (MP4, M4A, MOV, WebM, MP3, AAC, OGG, Opus) and PDF, with content that matches the extension. The file is committed under a name made from its content. EXIF, GPS, XMP and comments are removed from JPEG, PNG and WebP (orientation kept); other types keep their metadata. Publishing and `/status` run on a worker thread, not on the event thread.
- **Container**: the image runs as an unprivileged user (uid 10001) with all capabilities dropped, `no-new-privileges`, memory and process limits and log rotation. `.env` and `data/` are never copied into the image (`.dockerignore`); the settings reach the container through `env_file` at run time.
- **Protected API Credentials**: Forgejo API personal access tokens (`FORGEJO_TOKEN`) are strictly isolated inside server environment variables (`.env`) and never exposed over chat or client logs.

---

## 🚀 How to Publish a Post

Simply send a chat message to your bot:

```text
Title of Your Post

This is the body of the post in Markdown format.
You can write multiple paragraphs.

[Attach a photo, audio, video or PDF]
```

The bot will:
1. Extract Title from Line 1.
2. Transliterate Title into a clean URL slug.
3. Automatically trim the first 150 characters of the body for the YAML `description`.
4. Upload the attached file and insert a Markdown image tag `![filename](path)` automatically.
5. Create a single commit via Forgejo API and reply with success confirmation & commit link.

---

## ⚙️ Setup & Deployment

### 1. Environment Variables (`.env`)

Copy `.env.example` to `.env` and fill in credentials:

```ini
# Forgejo / Gitea REST API Settings
FORGEJO_URL=https://git.gluek.info
FORGEJO_TOKEN=your_forgejo_token_here
FORGEJO_REPO_OWNER=gluek
FORGEJO_REPO_NAME=gluek.info
FORGEJO_BRANCH=main

# Blog Layout Format (single_file or folder)
BLOG_POST_FORMAT=single_file
BLOG_CONTENT_PATH=src/content/blog
BLOG_IMAGES_PATH=public/images
BLOG_IMAGE_URL_PREFIX=/images

# Admin Access Control: the key fingerprint authorizes (see .env.example)
ADMIN_DC_FINGERPRINT=1234ABCD1234ABCD1234ABCD1234ABCD1234ABCD
```

### 2. Configure Email and Admin (Optional)
Skip this step and the bot creates its account by itself at first start: the Delta Chat core (2.62+) picks the fastest chatmail relay from its built-in list and later adds further relays in the background. `RELAY` or `ADDR`/`MAIL_PW` in `.env` are still used for that first account when set.

To choose the account yourself, initialize it with your email and password, or with `DCACCOUNT:server.tld` for an account on a specific chatmail relay:
```bash
docker compose run --rm deltachat_publish python bot.py init publishbot@yourdomain.com "your_email_password"
docker compose run --rm deltachat_publish python bot.py init DCACCOUNT:server.tld
```

Set the admin's cryptographic fingerprint: `ADMIN_DC_FINGERPRINT` in `.env`, or on the server (an invalid value is refused):
```bash
docker compose run --rm deltachat_publish python set_admin.py --fingerprint 1234ABCD1234ABCD1234ABCD1234ABCD1234ABCD
```
Or claim ownership from the chat with a one-time code, see step 4.

### 3. Docker Compose Deployment

```bash
docker compose up -d --build
```

The bot's invite QR code and link are printed in the logs (`docker compose logs deltachat_publish`).

### 4. Claim Administrator Ownership

Instead of step 2's fingerprint, put a long random `ADMIN_CLAIM_CODE` in `.env` (`openssl rand -hex 16`), restart, and in the private chat with the bot send:
```text
/initadmin <the code>
```
This binds your key fingerprint to the bot (the message with the code is deleted). It works only while no admin key is configured. Remove `ADMIN_CLAIM_CODE` from `.env` afterwards.

### 5. Updates

Run `./update.sh` (e.g. from cron) to deploy the newest release: the highest `vX.Y.Z` tag, from GitHub or, when GitHub is unreachable, from the Forgejo mirror; `-f` rebuilds the container without changes. Commits on `main` that are not released yet are not deployed. In `.env.local`, `UPDATE_REF=v1.2.2` stays on that release (to roll back; remove it to follow new releases again), `UPDATE_REF=main` follows the branch, and `MONITOR_URL` (in `.env` or `.env.local`) pings a healthcheck on start, success and failure. Pushing a `vX.Y.Z` tag publishes the GitHub release with that version's `CHANGELOG.md` section.

`update.sh` notes the deployed commit in `.deployed`, so a failed build or start is tried again on the next run, and it pings success only while the container is running (a container stopped by hand is reported, not started). It reads only `MONITOR_URL` and `UPDATE_REF` from `.env` / `.env.local`, as plain `KEY=value` lines, and sets both files to owner-only access.

`set_admin.py --reset` revokes the admin, including the one from `ADMIN_DC_FINGERPRINT`, until a new fingerprint is set with `set_admin.py --fingerprint` (or claimed with `/initadmin` if a claim code is configured). Restart the container right after it (`docker compose up -d --force-recreate`): the running bot may accept the old key for up to about 2 minutes from its caches.

Since 1.5.0 the container runs as uid 10001 (not root). On the first update `update.sh` stops the container once and changes the owner of the existing `data/` to that user (nothing is moved or deleted); a manual `docker compose up` needs `mkdir -p data/publishbot && sudo chown -R 10001:10001 data` first. Direct dependencies are listed in `requirements.in`, locked with hashes in `requirements.txt` (the command is at the top of `requirements.in`), and the base image is pinned by digest; change them on purpose.

Releasing: merge, then `git tag -a vX.Y.Z -m "..." <commit> && git push origin vX.Y.Z`.

---

## 🧪 Running Unit Tests

```bash
python3 -m unittest discover -s tests
```

## License

MIT, see [LICENSE](LICENSE).

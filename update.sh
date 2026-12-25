#!/bin/bash
set -eE  # -E: the ERR trap below also fires inside main()
cd "$(dirname "$0")"

# Deploys the newest release: the highest vX.Y.Z tag, not the tip of main, so
# only what was explicitly released reaches the server. In .env.local:
#   UPDATE_REF=v1.2.2   stay on that release (roll back; empty = newest again)
#   UPDATE_REF=main     follow a branch instead, as before releases
# A tag that was moved on the remote makes the fetch fail ("would clobber
# existing tag"): released versions do not change, so check before deleting
# the local tag.

# The whole script is one function: bash reads a script while running it, and
# the git reset below rewrites this file.
main() {

# --- HEALTHCHECKS & ENV SUPPORT ---
# MONITOR_URL (in .env or .env.local) pings a healthcheck on start, success and failure.
# Only MONITOR_URL and UPDATE_REF are read from those files, as plain KEY=value lines: they also
# hold passwords and tokens, and are not shell scripts. .env.local wins over .env.
read_setting() {
    local file line value
    for file in .env .env.local; do
        [ -f "$file" ] || continue
        line=$(grep -E "^[[:space:]]*(export[[:space:]]+)?$1=" "$file" | tail -n 1) || true
        [ -n "$line" ] || continue
        value=${line#*=}
        value=${value%$'\r'}
        case "$value" in
            \"*) value=${value#\"}; value=${value%%\"*} ;;
            \'*) value=${value#\'}; value=${value%%\'*} ;;
            *) value=${value%%[[:space:]]*} ;;
        esac
        printf -v "$1" '%s' "$value"
    done
}
read_setting MONITOR_URL
read_setting UPDATE_REF

# The files with secrets are for their owner only
for file in .env .env.local; do
    if [ -f "$file" ]; then
        chmod go-rwx "$file" 2>/dev/null || echo "⚠️ Could not restrict the permissions of $file."
    fi
done

container_running() {
    [ "$(docker inspect -f '{{.State.Status}}' deltachat_publish 2>/dev/null)" = "running" ]
}
# How often Docker has restarted the container since it was created; empty if there is none
restart_count() {
    docker inspect -f '{{.RestartCount}}' deltachat_publish 2>/dev/null || true
}

hc_ping() {
    [ -n "$MONITOR_URL" ] && curl -fsS -m 10 --retry 5 -o /dev/null "${MONITOR_URL}${1:-}" || true
}
fail() {
    echo "❌ ERROR: $*"
    hc_ping /fail
    exit 1
}
trap 'hc_ping /fail' ERR
hc_ping /start

# --- BACKUP REMOTE ---
BACKUP_REMOTE_URL="https://git.gluek.info/gluek/deltachat_publish"

if ! git remote get-url backup &>/dev/null; then
    echo "➕ Adding Forgejo mirror as 'backup' remote..."
    git remote add backup "$BACKUP_REMOTE_URL"
fi

echo "Checking for updates..."

# --- FALLBACK LOGIC ---
ACTIVE_REMOTE=""

if git fetch --tags origin; then
    ACTIVE_REMOTE="origin"
    echo "✅ GitHub (origin) is reachable."
elif git fetch --tags backup; then
    ACTIVE_REMOTE="backup"
    echo "⚠️ GitHub unreachable. Using Forgejo (backup) instead."
else
    fail "Both GitHub and Forgejo are unreachable (or a release tag was moved, see above)!"
fi

# --- WHAT TO DEPLOY ---
if [ -z "$UPDATE_REF" ]; then
    TAG=$(git tag -l 'v*' --sort=-v:refname | grep -E '^v[0-9]+\.[0-9]+\.[0-9]+$' | head -n 1 || true)
    if [ -z "$TAG" ]; then
        fail "No release tag (vX.Y.Z) found."
    fi
    TARGET="refs/tags/$TAG"
    WHAT="release $TAG"
elif git rev-parse --verify --quiet "refs/tags/$UPDATE_REF^{commit}" >/dev/null; then
    TARGET="refs/tags/$UPDATE_REF"
    WHAT="release $UPDATE_REF (pinned by UPDATE_REF)"
elif git rev-parse --verify --quiet "refs/remotes/$ACTIVE_REMOTE/$UPDATE_REF" >/dev/null; then
    TARGET="refs/remotes/$ACTIVE_REMOTE/$UPDATE_REF"
    WHAT="branch $UPDATE_REF on $ACTIVE_REMOTE (UPDATE_REF)"
else
    fail "UPDATE_REF=$UPDATE_REF is neither a tag nor a branch on $ACTIVE_REMOTE."
fi

REMOTE=$(git rev-parse "$TARGET^{commit}")
LOCAL=$(git rev-parse HEAD)

FORCE=false
if [ "$1" = "-f" ] || [ "$1" = "--force" ]; then
    FORCE=true
fi

# .deployed holds the commit that was last built and seen running. The checked out commit alone
# says nothing: a build or start that failed after `git reset` must be tried again.
DEPLOYED=$(cat .deployed 2>/dev/null || true)

if [ "$LOCAL" != "$REMOTE" ] || [ "$DEPLOYED" != "$REMOTE" ] || [ "$FORCE" = true ]; then
    if [ "$FORCE" = true ]; then
        echo "🔄 Force update requested."
    elif [ "$LOCAL" != "$REMOTE" ]; then
        echo "🆕 Deploying $WHAT..."
        git reset --hard "$REMOTE"
    else
        echo "🔁 $WHAT is checked out but not recorded as deployed: building and starting it..."
    fi
    rm -f .deployed
    docker compose build
    # Since 1.5.0 the container runs as uid 10001, not root. Once, give it the existing data/ (the
    # account keys and publish.db were created by root). Nothing is deleted or moved. The running
    # container is stopped first so it cannot create new root-owned files meanwhile.
    # data/ belongs to uid 10001 and is closed to others, so only root (or that user) can look inside
    mkdir -p data/publishbot 2>/dev/null || echo "⚠️ Cannot look inside data/ as this user, leaving it as it is."
    if [ -n "$(find data ! -uid 10001 -print -quit 2>/dev/null || true)" ]; then
        echo "🔧 One-time: giving data/ to the container user (uid 10001)..."
        docker compose stop || true
        docker compose run --rm --no-deps --user root \
            --cap-add CHOWN --cap-add DAC_OVERRIDE --cap-add FOWNER \
            --entrypoint sh deltachat_publish \
            -c 'chown -R 10001:10001 /app/data && chmod -R o-rwx /app/data' \
            || { docker compose up -d || true; fail "Could not change the owner of data/ to uid 10001."; }
    fi
    # A container that was restarted before is replaced, so that a count above zero after the wait
    # can only come from this start
    recreate=""
    restarts=$(restart_count)
    if [ -n "$restarts" ] && [ "$restarts" != "0" ]; then
        recreate="--force-recreate"
    fi
    docker compose up -d ${recreate:+"$recreate"}
    sleep 10  # `up -d` also succeeds when the bot exits right after starting
    # a crash loop can look "running" at this moment; the restart count shows it
    if ! container_running || [ "$(restart_count)" != "0" ]; then
        fail "The container did not stay up after the update (docker compose logs deltachat_publish)."
    fi
    git rev-parse HEAD > .deployed
    docker image prune -f || echo "⚠️ Could not remove old images."
    echo "✅ Operation completed: $(git describe --tags --always)."
else
    container_running || fail "$WHAT is deployed but the container is not running. Start it with ./update.sh -f."
    echo "✅ Already on $WHAT (via $ACTIVE_REMOTE). Use -f to force rebuild."
fi

hc_ping
}

main "$@"
exit

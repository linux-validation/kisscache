#!/bin/bash

set -euo pipefail

log() {
    echo "[INFO] $*"
}

die() {
    echo "[ERROR] $*" >&2
    exit 1
}

usage() {
    cat <<EOF
Usage: $0 [--help]

Create an unprivileged LXC container on this Proxmox host, install Docker
inside it and run KissCache with Docker Compose.

The script refuses to touch an existing container unless FORCE_RECREATE=1.

Environment variables:
  CONTAINER_ID          LXC container ID (default: 110)
  CT_HOSTNAME           Container hostname (default: kisscache)
  DEBIAN_RELEASE        Debian major release for the container (default: 13)
  TEMPLATE              Container template (default: newest
                        debian-\$DEBIAN_RELEASE-standard on TEMPLATE_STORAGE,
                        downloaded if missing)
  TEMPLATE_STORAGE      Storage holding templates (default: local)
  STORAGE               Storage for the root and cache disks (default: local-lvm)
  ROOTFS_SIZE           Root disk in GiB: OS, Docker images, database (default: 16)
  CACHE_STORAGE         Storage for the cache disk (default: STORAGE)
  CACHE_SIZE            Cache disk in GiB, mounted at /srv/kiss-cache (default: 100)
  CPU_CORES             CPU cores (default: 2)
  MEMORY                Memory in MiB (default: 4096)
  SWAP                  Swap in MiB (default: 1024)
  NETWORK_BRIDGE        Network bridge (default: vmbr0)
  IP_ADDRESS            Static address in CIDR form, e.g. 192.168.1.100/24
                        (default: DHCP)
  GATEWAY               Gateway, required with IP_ADDRESS
  PASSWORD              Root password for the container
  SSH_PUBLIC_KEYS       File of SSH public keys for root in the container
                        (PASSWORD or SSH_PUBLIC_KEYS is required)
  GIT_REPO              KissCache repository (default: https://gitlab.com/Linaro/kisscache.git)
  BRANCH                Branch or tag to clone (default: master)
  KC_IMAGE              KissCache image (default: registry.gitlab.com/linaro/kisscache:latest)
  KC_FRONT_PORT         Port KissCache listens on (default: 8001)
  KC_ALLOWED_NETWORKS   Comma-separated networks allowed to fetch,
                        e.g. 192.168.1.0/24,10.0.0.0/8 (default: everyone)
  KC_CONFIG             Use this kiss-cache.yaml instead of generating one
  LXC_DOCKER_UNCONFINED Set to 1 to run the container without AppArmor
                        confinement, if Docker fails without it
  FORCE_RECREATE        Set to 1 to destroy an existing container with
                        CONTAINER_ID, including its cache disk

Example:
  CONTAINER_ID=120 IP_ADDRESS=192.168.1.100/24 GATEWAY=192.168.1.1 \\
  SSH_PUBLIC_KEYS=~/.ssh/authorized_keys KC_ALLOWED_NETWORKS=192.168.1.0/24 $0

Once deployed, manage the services inside the container with:
  kisscache-compose ps
  kisscache-compose logs -f
  kisscache-compose pull && kisscache-compose up -d
EOF
    exit 0
}

if [[ "${1:-}" == "--help" ]]; then
    usage
fi

CONTAINER_ID=${CONTAINER_ID:-110}
CT_HOSTNAME=${CT_HOSTNAME:-kisscache}
DEBIAN_RELEASE=${DEBIAN_RELEASE:-13}
TEMPLATE=${TEMPLATE:-}
TEMPLATE_STORAGE=${TEMPLATE_STORAGE:-local}
STORAGE=${STORAGE:-local-lvm}
ROOTFS_SIZE=${ROOTFS_SIZE:-16}
CACHE_STORAGE=${CACHE_STORAGE:-$STORAGE}
CACHE_SIZE=${CACHE_SIZE:-100}
CPU_CORES=${CPU_CORES:-2}
MEMORY=${MEMORY:-4096}
SWAP=${SWAP:-1024}
NETWORK_BRIDGE=${NETWORK_BRIDGE:-vmbr0}
IP_ADDRESS=${IP_ADDRESS:-}
GATEWAY=${GATEWAY:-}
PASSWORD=${PASSWORD:-}
SSH_PUBLIC_KEYS=${SSH_PUBLIC_KEYS:-}
GIT_REPO=${GIT_REPO:-https://gitlab.com/Linaro/kisscache.git}
BRANCH=${BRANCH:-master}
KC_IMAGE=${KC_IMAGE:-registry.gitlab.com/linaro/kisscache:latest}
KC_FRONT_PORT=${KC_FRONT_PORT:-8001}
KC_ALLOWED_NETWORKS=${KC_ALLOWED_NETWORKS:-}
KC_CONFIG=${KC_CONFIG:-}
LXC_DOCKER_UNCONFINED=${LXC_DOCKER_UNCONFINED:-0}
FORCE_RECREATE=${FORCE_RECREATE:-0}

APP_DIR=/app/kisscache
CONF_DIR=/etc/kiss-cache
CACHE_DIR=/srv/kiss-cache
KC_UID=200

WORK_DIR=$(mktemp -d)
trap 'rm -rf "$WORK_DIR"' EXIT

ct_exec() {
    pct exec "$CONTAINER_ID" -- bash -euo pipefail -c "$1"
}

check_requirements() {
    log "Checking requirements..."
    [[ $EUID -eq 0 ]] || die "Run this script as root on the Proxmox host"
    command -v pct &>/dev/null || die "pct not found: run this script on a Proxmox host"
    [[ -n "$PASSWORD" || -n "$SSH_PUBLIC_KEYS" ]] || die "Set PASSWORD or SSH_PUBLIC_KEYS"
    if [[ -n "$SSH_PUBLIC_KEYS" && ! -r "$SSH_PUBLIC_KEYS" ]]; then
        die "Cannot read SSH_PUBLIC_KEYS file '$SSH_PUBLIC_KEYS'"
    fi
    if [[ -n "$KC_CONFIG" && ! -r "$KC_CONFIG" ]]; then
        die "Cannot read KC_CONFIG file '$KC_CONFIG'"
    fi
    if [[ -n "$IP_ADDRESS" && -z "$GATEWAY" ]] || [[ -z "$IP_ADDRESS" && -n "$GATEWAY" ]]; then
        die "Set both IP_ADDRESS and GATEWAY, or neither for DHCP"
    fi
    [[ "$CACHE_SIZE" =~ ^[0-9]+$ && "$CACHE_SIZE" -gt 0 ]] || die "CACHE_SIZE must be a whole number of GiB"
    [[ "$ROOTFS_SIZE" =~ ^[0-9]+$ && "$ROOTFS_SIZE" -gt 0 ]] || die "ROOTFS_SIZE must be a whole number of GiB"
}

check_existing_container() {
    if pct status "$CONTAINER_ID" &>/dev/null; then
        if [[ "$FORCE_RECREATE" != "1" ]]; then
            die "Container $CONTAINER_ID already exists. Set FORCE_RECREATE=1 to destroy it and its cache disk."
        fi
        log "FORCE_RECREATE=1: destroying container $CONTAINER_ID..."
        pct stop "$CONTAINER_ID" &>/dev/null || true
        pct destroy "$CONTAINER_ID" --purge
    elif [[ -n "$IP_ADDRESS" ]] && ping -c 2 -W 1 "${IP_ADDRESS%/*}" &>/dev/null; then
        die "${IP_ADDRESS%/*} already answers on the network: pick a free address"
    fi
}

resolve_template() {
    if [[ -n "$TEMPLATE" ]]; then
        return
    fi
    log "Looking for a Debian $DEBIAN_RELEASE template on $TEMPLATE_STORAGE..."
    TEMPLATE=$(pveam list "$TEMPLATE_STORAGE" | awk -v r="$DEBIAN_RELEASE" '$1 ~ ("debian-" r "-standard_.*_amd64") {print $1}' | sort -V | tail -n 1)
    if [[ -z "$TEMPLATE" ]]; then
        pveam update
        local name
        name=$(pveam available --section system | awk -v r="$DEBIAN_RELEASE" '$2 ~ ("^debian-" r "-standard_.*_amd64") {print $2}' | sort -V | tail -n 1)
        [[ -n "$name" ]] || die "No debian-$DEBIAN_RELEASE-standard template available from pveam"
        log "Downloading template $name..."
        pveam download "$TEMPLATE_STORAGE" "$name"
        TEMPLATE="$TEMPLATE_STORAGE:vztmpl/$name"
    fi
    log "Using template $TEMPLATE"
}

create_container() {
    local net="name=eth0,bridge=$NETWORK_BRIDGE,ip=dhcp"
    if [[ -n "$IP_ADDRESS" ]]; then
        net="name=eth0,bridge=$NETWORK_BRIDGE,ip=$IP_ADDRESS,gw=$GATEWAY"
    fi

    local args=(
        --hostname "$CT_HOSTNAME"
        --rootfs "$STORAGE:$ROOTFS_SIZE"
        --mp0 "$CACHE_STORAGE:$CACHE_SIZE,mp=$CACHE_DIR,backup=0"
        --cores "$CPU_CORES"
        --memory "$MEMORY"
        --swap "$SWAP"
        --net0 "$net"
        --timezone host
        --unprivileged 1
        --features "nesting=1,keyctl=1"
        --onboot 1
    )
    if [[ -n "$PASSWORD" ]]; then
        args+=(--password "$PASSWORD")
    fi
    if [[ -n "$SSH_PUBLIC_KEYS" ]]; then
        args+=(--ssh-public-keys "$SSH_PUBLIC_KEYS")
    fi

    log "Creating container $CONTAINER_ID ($CT_HOSTNAME, ${ROOTFS_SIZE}G root, ${CACHE_SIZE}G cache)..."
    pct create "$CONTAINER_ID" "$TEMPLATE" "${args[@]}"

    if [[ "$LXC_DOCKER_UNCONFINED" == "1" ]]; then
        log "LXC_DOCKER_UNCONFINED=1: disabling AppArmor confinement..."
        echo 'lxc.apparmor.profile: unconfined' >>"/etc/pve/lxc/$CONTAINER_ID.conf"
    fi
}

start_container() {
    log "Starting container $CONTAINER_ID..."
    pct start "$CONTAINER_ID"

    log "Waiting for the container network..."
    for _ in $(seq 1 60); do
        if pct exec "$CONTAINER_ID" -- getent hosts deb.debian.org &>/dev/null; then
            return
        fi
        sleep 2
    done
    die "Container $CONTAINER_ID has no working network or DNS after 2 minutes"
}

install_docker() {
    log "Installing Docker inside the container..."
    cat >"$WORK_DIR/daemon.json" <<EOF
{
  "log-driver": "json-file",
  "log-opts": {
    "max-size": "50m",
    "max-file": "5"
  }
}
EOF
    ct_exec "mkdir -p /etc/docker"
    pct push "$CONTAINER_ID" "$WORK_DIR/daemon.json" /etc/docker/daemon.json --perms 0644

    ct_exec "
        export DEBIAN_FRONTEND=noninteractive
        apt-get update -q
        apt-get install -y -q ca-certificates curl git
        install -m 0755 -d /etc/apt/keyrings
        curl -fsSL https://download.docker.com/linux/debian/gpg -o /etc/apt/keyrings/docker.asc
        . /etc/os-release
        cat >/etc/apt/sources.list.d/docker.sources <<EOF
Types: deb
URIs: https://download.docker.com/linux/debian
Suites: \$VERSION_CODENAME
Components: stable
Architectures: amd64
Signed-By: /etc/apt/keyrings/docker.asc
EOF
        apt-get update -q
        apt-get install -y -q docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
        systemctl enable --now docker
        docker run --rm hello-world >/dev/null
    " || die "Docker does not work in the container. Retry with FORCE_RECREATE=1 LXC_DOCKER_UNCONFINED=1"
}

write_config() {
    if [[ -n "$KC_CONFIG" ]]; then
        cp "$KC_CONFIG" "$WORK_DIR/kiss-cache.yaml"
    else
        local quota=$((CACHE_SIZE * 1024 * 1024 * 1024 * 8 / 10))
        local networks="" net nets
        IFS=',' read -ra nets <<<"$KC_ALLOWED_NETWORKS"
        for net in "${nets[@]}"; do
            net="${net// /}"
            if [[ -n "$net" ]]; then
                networks+="${networks:+, }\"$net\""
            fi
        done
        cat >"$WORK_DIR/kiss-cache.yaml" <<EOF
DATABASES:
  default:
    ENGINE: "django.db.backends.postgresql_psycopg2"
    NAME: "kiss-cache"
    USER: "kiss-cache"
    PASSWORD: "kiss-cache-passwd"
    HOST: "db"
    PORT: "5432"
RESOURCE_QUOTA: $quota
ALLOWED_NETWORKS: [$networks]
EOF
    fi

    cat >"$WORK_DIR/deploy.env" <<EOF
KC_IMAGE=$KC_IMAGE
KC_FRONT_PORT=$KC_FRONT_PORT
EOF

    cat >"$WORK_DIR/compose.override.yaml" <<EOF
services:
  celery-beat:
    volumes:
    - $CONF_DIR/kiss-cache.yaml:/etc/kiss-cache.yaml:ro
  celery-worker:
    volumes:
    - $CONF_DIR/kiss-cache.yaml:/etc/kiss-cache.yaml:ro
  web:
    volumes:
    - $CONF_DIR/kiss-cache.yaml:/etc/kiss-cache.yaml:ro

volumes:
  cache:
    name: kiss-cache-cache
    driver: local
    driver_opts:
      type: none
      o: bind
      device: $CACHE_DIR
EOF

    cat >"$WORK_DIR/kisscache-compose" <<EOF
#!/bin/sh
cd $APP_DIR && exec docker compose --env-file .env --env-file $CONF_DIR/deploy.env -f docker-compose.yaml -f $CONF_DIR/compose.override.yaml "\$@"
EOF

    ct_exec "mkdir -p $CONF_DIR && chown $KC_UID:$KC_UID $CACHE_DIR"
    pct push "$CONTAINER_ID" "$WORK_DIR/kiss-cache.yaml" "$CONF_DIR/kiss-cache.yaml" --perms 0644
    pct push "$CONTAINER_ID" "$WORK_DIR/deploy.env" "$CONF_DIR/deploy.env" --perms 0644
    pct push "$CONTAINER_ID" "$WORK_DIR/compose.override.yaml" "$CONF_DIR/compose.override.yaml" --perms 0644
    pct push "$CONTAINER_ID" "$WORK_DIR/kisscache-compose" /usr/local/bin/kisscache-compose --perms 0755
}

setup_kisscache() {
    log "Cloning $GIT_REPO ($BRANCH)..."
    ct_exec "git clone --branch '$BRANCH' '$GIT_REPO' $APP_DIR"

    log "Starting KissCache..."
    ct_exec "/usr/local/bin/kisscache-compose pull && /usr/local/bin/kisscache-compose up -d"
}

wait_healthy() {
    log "Waiting for KissCache to answer on port $KC_FRONT_PORT..."
    for _ in $(seq 1 60); do
        if ct_exec "curl -fsS -m 10 http://127.0.0.1:$KC_FRONT_PORT/api/v1/health/" &>/dev/null; then
            return
        fi
        sleep 5
    done
    die "KissCache is not healthy after 5 minutes: check 'pct exec $CONTAINER_ID -- /usr/local/bin/kisscache-compose logs'"
}

check_requirements
check_existing_container
resolve_template
create_container
start_container
install_docker
write_config
setup_kisscache
wait_healthy

log "KissCache is running in container $CONTAINER_ID on port $KC_FRONT_PORT."

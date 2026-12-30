#!/bin/bash
# ═══════════════════════════════════════════════════════════════════
# CoApis one-click installer (enhanced edition)
# Usage:
#   curl -fsSL https://raw.githubusercontent.com/coapis-ai/coapis-agent/main/install.sh | bash
#   COAPIS_VERSION=v2.0.0 bash install.sh                        # pin a version
#   bash install.sh --source                                     # build from source
#   bash install.sh --with-playwright                            # include browser service
#   bash install.sh --update                                     # update only
#   bash install.sh --uninstall                                  # uninstall
# ═══════════════════════════════════════════════════════════════════
set -e

VERSION="2.1"
REPO="coapis-ai/coapis-agent"
INSTALL_DIR="${COAPIS_INSTALL_DIR:-/opt/coapis}"
COMPOSE_URL="https://raw.githubusercontent.com/${REPO}/main/docker-compose.yml"
ENV_EXAMPLE_URL="https://raw.githubusercontent.com/${REPO}/main/.env.example"

# ── Image version configuration ───────────────────────────────────
# Available versions: https://github.com/coapis-ai/coapis-agent/pkgs/container/server
DEFAULT_VERSION="v2.0.0"
COAPIS_VERSION="${COAPIS_VERSION:-$DEFAULT_VERSION}"
COAPIS_IMAGE="ghcr.io/${REPO}/server:${COAPIS_VERSION#v}"

# ── Default options ───────────────────────────────────────────────
MODE="standard"         # standard | source | dev
WITH_PLAYWRIGHT=false
UPDATE_ONLY=false
UNINSTALL=false

# ── Colored output ────────────────────────────────────────────────
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
CYAN='\033[0;36m'
BLUE='\033[0;34m'
NC='\033[0m'

info()  { echo -e "${CYAN}ℹ ${NC}$*"; }
ok()    { echo -e "${GREEN}✅ $*${NC}"; }
warn()  { echo -e "${YELLOW}⚠️  $*${NC}"; }
fail()  { echo -e "${RED}❌ $*${NC}"; exit 1; }
step()  { echo -e "\n${BLUE}━━━ $* ━━━${NC}"; }

# ── Help ──────────────────────────────────────────────────────────
show_help() {
    echo ""
    echo "╔═══════════════════════════════════════════════╗"
    echo "║       🐝 CoApis Installer v${VERSION}            ║"
    echo "║   Multi-user AI Agent Platform                 ║"
    echo "╚═══════════════════════════════════════════════╝"
    echo ""
    echo "Usage: bash install.sh [options]"
    echo ""
    echo "Options:"
    echo "  (no arguments)     Standard installation (pre-built image)"
    echo "  --source           Build-from-source mode (requires Git + Node.js)"
    echo "  --with-playwright  Include the browser automation service"
    echo "  --update           Update to the latest version only"
    echo "  --uninstall        Uninstall CoApis"
    echo "  --dir DIR          Installation directory (default /opt/coapis)"
    echo "  --port PORT        Web port (default 4200)"
    echo "  --help             Show this help"
    echo ""
    echo "Examples:"
    echo "  bash install.sh                          # standard installation"
    echo "  bash install.sh --source --with-playwright  # source build + browser service"
    echo "  bash install.sh --update                  # update to latest"
    echo ""
}

# ── Argument parsing ──────────────────────────────────────────────
parse_args() {
    while [[ $# -gt 0 ]]; do
        case $1 in
            --source)
                MODE="source"
                shift
                ;;
            --dev)
                MODE="dev"
                shift
                ;;
            --with-playwright)
                WITH_PLAYWRIGHT=true
                shift
                ;;
            --update)
                UPDATE_ONLY=true
                shift
                ;;
            --uninstall)
                UNINSTALL=true
                shift
                ;;
            --dir)
                INSTALL_DIR="$2"
                shift 2
                ;;
            --port)
                CUSTOM_PORT="$2"
                shift 2
                ;;
            --help|-h)
                show_help
                exit 0
                ;;
            *)
                warn "Unknown option: $1"
                show_help
                exit 1
                ;;
        esac
    done
}

# ── Banner ────────────────────────────────────────────────────────
show_banner() {
    echo ""
    echo "╔═══════════════════════════════════════════════╗"
    echo "║       🐝 CoApis Installer v${VERSION}            ║"
    echo "║   Multi-user AI Agent Platform                 ║"
    echo "╚═══════════════════════════════════════════════╝"
    echo ""
    
    case ${MODE} in
        standard) 
            info "Installation mode: standard"
            info "Image version: ${COAPIS_VERSION}"
            info "Image: ${COAPIS_IMAGE}"
            ;;
        source)   info "Installation mode: build from source" ;;
        dev)      info "Installation mode: development (local run)" ;;
    esac
    
    ${WITH_PLAYWRIGHT} && info "Browser service: Playwright included"
    ${UPDATE_ONLY} && info "Operation: update to latest version"
    ${UNINSTALL} && info "Operation: uninstall CoApis"
}

# ── 1. Environment check ─────────────────────────────────────────
check_environment() {
    step "1. Checking environment"
    
    # Docker
    if ! command -v docker &>/dev/null; then
        fail "Docker is not installed. Install Docker first:\n   https://docs.docker.com/get-docker/"
    fi
    DOCKER_VERSION=$(docker --version | grep -oP '\d+\.\d+\.\d+' | head -1)
    ok "Docker ${DOCKER_VERSION} installed"
    
    # Docker Compose
    if docker compose version &>/dev/null; then
        COMPOSE_CMD="docker compose"
        ok "Docker Compose (plugin) available"
    elif command -v docker-compose &>/dev/null; then
        COMPOSE_CMD="docker-compose"
        ok "Docker Compose (standalone) available"
    else
        fail "Docker Compose is not installed. Install Docker Compose:\n   https://docs.docker.com/compose/install/"
    fi
    
    # Source mode needs extra tools
    if [[ "${MODE}" == "source" ]] || [[ "${MODE}" == "dev" ]]; then
        # Git
        if ! command -v git &>/dev/null; then
            fail "Source mode requires Git. Install it first: apt install git"
        fi
        ok "Git $(git --version | awk '{print $3}') installed"
        
        # Node.js
        if ! command -v node &>/dev/null; then
            fail "Source mode requires Node.js. Install it first: https://nodejs.org/"
        fi
        ok "Node.js $(node --version) installed"
        
        # npm
        if ! command -v npm &>/dev/null; then
            fail "Source mode requires npm. Install Node.js first"
        fi
        ok "npm $(npm --version) installed"
    fi
}

# ── 2. Uninstall ─────────────────────────────────────────────────
do_uninstall() {
    step "2. Uninstalling CoApis"
    
    if [ ! -d "${INSTALL_DIR}" ]; then
        warn "Installation directory does not exist: ${INSTALL_DIR}"
        exit 0
    fi
    
    echo ""
    warn "The following will be removed:"
    echo "   - Installation directory: ${INSTALL_DIR}"
    echo "   - Docker containers and images"
    echo "   - Data volumes (optional)"
    echo ""
    
    read -p "Confirm uninstall? (y/N): " CONFIRM
    if [[ "${CONFIRM}" != "y" ]] && [[ "${CONFIRM}" != "Y" ]]; then
        info "Uninstall cancelled"
        exit 0
    fi
    
    # Stop and remove containers
    cd "${INSTALL_DIR}"
    ${COMPOSE_CMD} down --remove-orphans 2>/dev/null || true
    
    # Ask whether to delete data
    echo ""
    read -p "Delete data volumes (contains all user data)? (y/N): " DELETE_DATA
    if [[ "${DELETE_DATA}" == "y" ]] || [[ "${DELETE_DATA}" == "Y" ]]; then
        ${COMPOSE_CMD} down -v 2>/dev/null || true
        rm -rf "${INSTALL_DIR}"
        ok "Installation directory and data removed"
    else
        ${COMPOSE_CMD} down 2>/dev/null || true
        rm -rf "${INSTALL_DIR}"
        ok "Installation directory removed (data volumes kept)"
    fi
    
    ok "Uninstall complete"
    exit 0
}

# ── 3. Update ────────────────────────────────────────────────────
do_update() {
    step "3. Updating CoApis"
    
    if [ ! -d "${INSTALL_DIR}" ]; then
        fail "Installation directory does not exist: ${INSTALL_DIR}\nRun the installer first"
    fi
    
    cd "${INSTALL_DIR}"
    
    # Standard mode: pull latest image
    if [ -f "docker-compose.yml" ]; then
        info "Pulling latest image..."
        ${COMPOSE_CMD} pull
        
        info "Restarting services..."
        ${COMPOSE_CMD} up -d
        
        ok "Update complete"
        exit 0
    fi
    
    # Source mode: pull code and rebuild
    if [ -d "source" ]; then
        info "Updating source..."
        cd source
        git pull
        
        info "Rebuilding frontend..."
        cd client && npm ci && npm run build && cd ..
        
        info "Rebuilding and starting services..."
        docker compose -f docker/prod/docker-compose.build.yml up -d --build
        
        ok "Update complete"
        exit 0
    fi
    
    warn "No updatable installation found. Please reinstall"
}

# ── 4. Create installation directory ─────────────────────────────
create_install_dir() {
    step "4. Creating installation directory"
    
    info "Installation directory: ${INSTALL_DIR}"
    
    if [ -d "${INSTALL_DIR}" ]; then
        if [ -f "${INSTALL_DIR}/docker-compose.yml" ] || [ -d "${INSTALL_DIR}/source" ]; then
            warn "Existing installation detected"
            read -p "Overwrite the existing installation? (y/N): " OVERWRITE
            if [[ "${OVERWRITE}" != "y" ]] && [[ "${OVERWRITE}" != "Y" ]]; then
                info "Cancelled"
                exit 0
            fi
        fi
    fi
    
    mkdir -p "${INSTALL_DIR}"
    ok "Installation directory created"
}

# ── 5. Configure ─────────────────────────────────────────────────
configure() {
    step "5. Configuration"
    
    # Read existing configuration
    if [ -f "${INSTALL_DIR}/.env" ]; then
        info "Existing configuration detected"
        read -p "Reuse the existing configuration? (Y/n): " USE_EXISTING
        if [[ "${USE_EXISTING}" != "n" ]] && [[ "${USE_EXISTING}" != "N" ]]; then
            source "${INSTALL_DIR}/.env"
            ok "Reusing existing configuration"
            return
        fi
    fi
    
    # Interactive configuration
    echo ""
    echo "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
    info "Configuration wizard"
    echo "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
    echo ""
    
    # LLM API Key
    read -p "LLM API Key (e.g. OpenAI sk-xxx, can be configured later): " API_KEY
    
    # Access port
    if [ -n "${CUSTOM_PORT}" ]; then
        PORT="${CUSTOM_PORT}"
    else
        read -p "Web access port [4200]: " PORT
        PORT=${PORT:-4200}
    fi
    
    # Generate .env
    cat > "${INSTALL_DIR}/.env" <<ENVEOF
# ═══════════════════════════════════════════════════
# CoApis environment configuration
# Generated at: $(date '+%Y-%m-%d %H:%M:%S')
# ═══════════════════════════════════════════════════

# ── Core paths ──
COAPIS_WORKING_DIR=/data
COAPIS_PORT=${PORT}
COAPIS_SERVER_PORT=${PORT}

# -- Image & version --
COAPIS_IMAGE=${COAPIS_IMAGE}
COAPIS_VERSION=${COAPIS_VERSION#v}

# ── LLM configuration ──
ENVEOF

    if [ -n "${API_KEY}" ]; then
        echo "OPENAI_API_KEY=${API_KEY}" >> "${INSTALL_DIR}/.env"
    fi
    
    cat >> "${INSTALL_DIR}/.env" <<'ENVEOF'

# ── Authentication ─
# COAPIS_AUTH_ENABLED=true
# COAPIS_AUTH_SECRET_KEY=change-me-to-random-string

# ── Frontend port ──
# COAPIS_FRONTEND_PORT=4200
ENVEOF

    ok ".env configuration generated"
}

# ── 6. Standard installation ─────────────────────────────────────
install_standard() {
    step "6. Pulling image and starting"
    
    cd "${INSTALL_DIR}"
    
    # Download docker-compose.yml
    info "Downloading docker-compose.yml..."
    if curl -fsSL "${COMPOSE_URL}" -o "${INSTALL_DIR}/docker-compose.yml" 2>/dev/null; then
        ok "docker-compose.yml downloaded"
    else
        warn "Download failed, generating configuration instead..."
        generate_compose_file
    fi
    
    # If Playwright is requested, download the matching compose
    if ${WITH_PLAYWRIGHT}; then
        info "Downloading Playwright configuration..."
        curl -fsSL "https://raw.githubusercontent.com/${REPO}/main/docker/docker-compose.playwright.yml" \
            -o "${INSTALL_DIR}/docker-compose.playwright.yml" 2>/dev/null || true
    fi
    
    # Pull image
    info "Pulling image: ${COAPIS_IMAGE}"
    info "(this may take a few minutes...)"
    ${COMPOSE_CMD} pull
    
    # Start services
    info "Starting services..."
    ${COMPOSE_CMD} up -d
    
    if ${WITH_PLAYWRIGHT}; then
        info "Starting Playwright service..."
        ${COMPOSE_CMD} -f docker-compose.yml -f docker-compose.playwright.yml up -d
    fi
    
    # Wait for readiness
    wait_for_ready
    
    ok "Installation complete"
}

# ── 7. Source installation ───────────────────────────────────────
install_source() {
    step "6. Build-from-source installation"
    
    cd "${INSTALL_DIR}"
    
    # Clone code
    if [ ! -d "source" ]; then
        info "Cloning repository..."
        git clone "https://github.com/${REPO}.git" source
    else
        info "Updating code..."
        cd source && git pull && cd ..
    fi
    
    cd source
    
    # Build frontend
    info "Building frontend..."
    cd client
    npm ci
    npm run build
    cd ..
    
    # Configure
    if [ ! -f ".env" ]; then
        info "Configuring environment variables..."
        cp .env.example .env 2>/dev/null || true
        # Use the main .env
        cp "${INSTALL_DIR}/.env" .env 2>/dev/null || true
    fi
    
    # Build and start
    info "Building Docker image and starting services..."
    docker compose -f docker/prod/docker-compose.build.yml up -d --build
    
    # Wait for readiness
    wait_for_ready
    
    ok "Source installation complete"
}

# ── 8. Development mode installation ─────────────────────────────
install_dev() {
    step "6. Development mode installation"
    
    cd "${INSTALL_DIR}"
    
    # Clone code (if not already there)
    if [ ! -d "source" ]; then
        info "Cloning repository..."
        git clone "https://github.com/${REPO}.git" source
    fi
    
    cd source
    
    # Install frontend dependencies
    info "Installing frontend dependencies..."
    cd client
    npm ci
    
    # Install backend dependencies (-c applies CVE security constraints, see server/constraints.txt)
    info "Installing backend dependencies..."
    cd ../server
    pip install -c constraints.txt -e .
    cd ..
    
    # Configure
    if [ ! -f ".env" ]; then
        cp .env.example .env 2>/dev/null || true
        cp "${INSTALL_DIR}/.env" .env 2>/dev/null || true
    fi
    
    echo ""
    ok "Development environment ready"
    echo ""
    info "How to start:"
    echo "  Terminal 1 (backend): cd ${INSTALL_DIR}/source/server && python -m coapis run"
    echo "  Terminal 2 (frontend): cd ${INSTALL_DIR}/source/client && npm run dev"
    echo ""
}

# ── Wait for services to be ready ────────────────────────────────
wait_for_ready() {
    info "Waiting for services to become ready..."
    
    local port="${PORT:-4200}"
    for i in $(seq 1 30); do
        if curl -sf "http://localhost:${port}/api/health" > /dev/null 2>&1; then
            ok "Services ready"
            return
        fi
        if [ "$i" = "30" ]; then
            warn "Service startup timed out. Check logs: ${COMPOSE_CMD} logs"
        fi
        sleep 2
    done
}

# ── Generate compose file (fallback) ─────────────────────────────
generate_compose_file() {
    cat > "${INSTALL_DIR}/docker-compose.yml" <<COMPOSEEOF
services:
  server:
    image: ${COAPIS_IMAGE}
    container_name: coapis
    ports:
      - "\${COAPIS_PORT:-4200}:8000"
    volumes:
      - coapis-data:/data
    env_file:
      - .env
    environment:
      - COAPIS_WORKING_DIR=/data
    restart: unless-stopped
    healthcheck:
      test: ["CMD", "curl", "-sf", "http://localhost:8000/api/health"]
      interval: 30s
      timeout: 5s
      retries: 3
      start_period: 60s

volumes:
  coapis-data:
    driver: local
COMPOSEEOF
}

# ── 9. Print installation info ───────────────────────────────────
show_success() {
    local port="${PORT:-4200}"
    
    echo ""
    echo "╔═══════════════════════════════════════════════╗"
    echo "║       🎉 CoApis installed successfully!      ║"
    echo "╚═══════════════════════════════════════════════╝"
    echo ""
    echo "  🌐 URL:         http://localhost:${port}"
    echo "  👤 Default user:  admin"
    echo "  🔑 Default password:  admin123"
    echo "  📁 Install dir:   ${INSTALL_DIR}"
    echo ""
    echo "  Common commands:"
    echo "    Start:  cd ${INSTALL_DIR} && ${COMPOSE_CMD} up -d"
    echo "    Stop:   cd ${INSTALL_DIR} && ${COMPOSE_CMD} down"
    echo "    Logs:   cd ${INSTALL_DIR} && ${COMPOSE_CMD} logs -f"
    echo "    Update:  bash install.sh --update"
    echo ""
    echo "  ⚠️  Change the default password right after first login!"
    echo ""
}

# ═══════════════════════════════════════════════════════════════════
# Main flow
# ═══════════════════════════════════════════════════════════════════
main() {
    parse_args "$@"
    show_banner
    
    # Uninstall
    if ${UNINSTALL}; then
        check_environment
        do_uninstall
        return
    fi
    
    # Update
    if ${UPDATE_ONLY}; then
        check_environment
        do_update
        return
    fi
    
    check_environment
    create_install_dir
    configure
    
    case ${MODE} in
        standard) install_standard ;;
        source)   install_source ;;
        dev)      install_dev ;;
    esac
    
    show_success
}

main "$@"
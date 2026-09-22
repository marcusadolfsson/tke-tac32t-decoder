#!/bin/bash
# Configuration Management Script for Elevator Monitor
# Manages configuration stored in Docker volume

set -e

VOLUME_NAME="elevator-config"
CONFIG_FILE="elevator.env"

# Colors for output
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
NC='\033[0m' # No Color

print_header() {
    echo -e "${GREEN}========================================${NC}"
    echo -e "${GREEN}  Elevator Monitor - Config Manager${NC}"
    echo -e "${GREEN}========================================${NC}"
    echo
}

print_error() {
    echo -e "${RED}ERROR: $1${NC}"
}

print_success() {
    echo -e "${GREEN}✓ $1${NC}"
}

print_info() {
    echo -e "${YELLOW}ℹ $1${NC}"
}

# Check if Docker is running
check_docker() {
    if ! docker info > /dev/null 2>&1; then
        print_error "Docker is not running"
        exit 1
    fi
}

# Initialize config volume
init_config() {
    print_header
    echo "Initializing configuration volume..."
    echo

    # Create volume if it doesn't exist
    if ! docker volume inspect $VOLUME_NAME > /dev/null 2>&1; then
        docker volume create $VOLUME_NAME
        print_success "Created volume: $VOLUME_NAME"
    else
        print_info "Volume already exists: $VOLUME_NAME"
    fi

    # Check if config file exists
    CONFIG_EXISTS=$(docker run --rm -v ${VOLUME_NAME}:/config alpine sh -c "test -f /config/${CONFIG_FILE} && echo 'yes' || echo 'no'")

    if [ "$CONFIG_EXISTS" = "no" ]; then
        echo
        print_info "Creating initial configuration from template..."

        # Copy .env.example to volume
        docker run --rm \
            -v ${VOLUME_NAME}:/config \
            -v "$(pwd)/.env.example:/tmp/.env.example:ro" \
            alpine sh -c "cp /tmp/.env.example /config/${CONFIG_FILE}"

        print_success "Configuration initialized at: /config/${CONFIG_FILE}"
        echo
        print_info "Next steps:"
        echo "  1. Edit config: ./config.sh edit"
        echo "  2. View config: ./config.sh view"
        echo "  3. Start services: docker-compose up -d"
    else
        print_success "Configuration already exists"
    fi
}

# Edit configuration
edit_config() {
    print_header
    echo "Opening configuration editor..."
    echo
    print_info "Launching editor in container..."
    echo

    # Use vi in an alpine container with the volume mounted
    docker run --rm -it \
        -v ${VOLUME_NAME}:/config \
        alpine sh -c "vi /config/${CONFIG_FILE}"

    print_success "Configuration saved"
    echo
    print_info "Changes will take effect after restarting services:"
    echo "  docker-compose down && docker-compose up -d"
}

# View configuration
view_config() {
    print_header
    echo "Current Configuration:"
    echo "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"

    docker run --rm \
        -v ${VOLUME_NAME}:/config \
        alpine cat /config/${CONFIG_FILE}

    echo "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
}

# Export config to host .env (for docker-compose compatibility)
export_config() {
    print_header
    echo "Exporting configuration from volume to host .env file..."
    echo

    docker run --rm \
        -v ${VOLUME_NAME}:/config \
        -v "$(pwd):/host" \
        alpine sh -c "cp /config/${CONFIG_FILE} /host/.env"

    print_success "Configuration exported to: $(pwd)/.env"
    print_info "You can now use: docker-compose up -d"
}

# Import config from host .env to volume
import_config() {
    print_header
    echo "Importing configuration from host .env to volume..."
    echo

    if [ ! -f "$(pwd)/.env" ]; then
        print_error "No .env file found in current directory"
        exit 1
    fi

    docker run --rm \
        -v ${VOLUME_NAME}:/config \
        -v "$(pwd)/.env:/tmp/.env:ro" \
        alpine sh -c "cp /tmp/.env /config/${CONFIG_FILE}"

    print_success "Configuration imported to volume"
}

# Backup configuration
backup_config() {
    print_header
    BACKUP_FILE="elevator-config-backup-$(date +%Y%m%d-%H%M%S).env"
    echo "Creating backup: $BACKUP_FILE"
    echo

    docker run --rm \
        -v ${VOLUME_NAME}:/config \
        -v "$(pwd):/backup" \
        alpine sh -c "cp /config/${CONFIG_FILE} /backup/${BACKUP_FILE}"

    print_success "Backup created: $(pwd)/$BACKUP_FILE"
}

# Restore from backup
restore_config() {
    print_header

    if [ -z "$1" ]; then
        print_error "Please specify backup file"
        echo "Usage: $0 restore <backup-file>"
        exit 1
    fi

    if [ ! -f "$1" ]; then
        print_error "Backup file not found: $1"
        exit 1
    fi

    echo "Restoring from: $1"
    echo
    read -p "Are you sure? This will overwrite current config (y/N): " -n 1 -r
    echo

    if [[ $REPLY =~ ^[Yy]$ ]]; then
        docker run --rm \
            -v ${VOLUME_NAME}:/config \
            -v "$(pwd)/$1:/tmp/backup:ro" \
            alpine sh -c "cp /tmp/backup /config/${CONFIG_FILE}"

        print_success "Configuration restored"
    else
        print_info "Restore cancelled"
    fi
}

# Show volume info
info() {
    print_header
    echo "Volume Information:"
    echo "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
    docker volume inspect $VOLUME_NAME
    echo
    echo "Location on Host:"
    echo "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
    docker volume inspect $VOLUME_NAME | grep Mountpoint
}

# Validate configuration
validate_config() {
    print_header
    echo "Validating configuration..."
    echo

    CONFIG_CONTENT=$(docker run --rm -v ${VOLUME_NAME}:/config alpine cat /config/${CONFIG_FILE})

    # Check for required variables
    REQUIRED_VARS=("MQTT_BROKER" "MQTT_PORT" "NETWORK_INTERFACE" "INFLUXDB_TOKEN")
    MISSING_VARS=()

    for var in "${REQUIRED_VARS[@]}"; do
        if ! echo "$CONFIG_CONTENT" | grep -q "^${var}="; then
            MISSING_VARS+=("$var")
        fi
    done

    if [ ${#MISSING_VARS[@]} -eq 0 ]; then
        print_success "All required variables are present"
    else
        print_error "Missing required variables:"
        for var in "${MISSING_VARS[@]}"; do
            echo "  - $var"
        done
        exit 1
    fi

    print_success "Configuration is valid"
}

# Show help
show_help() {
    print_header
    cat << EOF
Configuration Management for Elevator Monitor

All configuration is stored in Docker volume: ${VOLUME_NAME}

COMMANDS:
  init          Initialize configuration volume (first-time setup)
  edit          Edit configuration in volume
  view          View current configuration
  export        Export config from volume to host .env file
  import        Import config from host .env to volume
  backup        Create backup of configuration
  restore FILE  Restore configuration from backup
  validate      Validate configuration
  info          Show volume information
  help          Show this help message

EXAMPLES:
  # First time setup
  $0 init
  $0 edit

  # View configuration
  $0 view

  # Export for docker-compose
  $0 export

  # Create backup before changes
  $0 backup

  # Restore from backup
  $0 restore elevator-config-backup-20231111-120000.env

WORKFLOW:
  1. Initialize:  ./config.sh init
  2. Edit:        ./config.sh edit
  3. Export:      ./config.sh export
  4. Start:       docker-compose up -d

Configuration persists in Docker volume and survives:
  ✓ Container restarts
  ✓ Git updates
  ✓ System reboots

EOF
}

# Main command router
main() {
    check_docker

    case "${1:-help}" in
        init)
            init_config
            ;;
        edit)
            edit_config
            ;;
        view)
            view_config
            ;;
        export)
            export_config
            ;;
        import)
            import_config
            ;;
        backup)
            backup_config
            ;;
        restore)
            restore_config "$2"
            ;;
        validate)
            validate_config
            ;;
        info)
            info
            ;;
        help|--help|-h)
            show_help
            ;;
        *)
            print_error "Unknown command: $1"
            echo
            show_help
            exit 1
            ;;
    esac
}

main "$@"

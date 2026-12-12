#!/bin/bash
set -e

# Setup Environment Variables
ARCH="${1}"
ABI="${2}"
SCRIPT_DIR=$( cd -- "$( dirname -- "${BASH_SOURCE[0]}" )" &> /dev/null && pwd )
CONFIG="${SCRIPT_DIR}/config.yml"
REPO_ROOT=$( cd "${SCRIPT_DIR}/../.." && pwd )
DIST_ROOT="${GITHUB_WORKSPACE:-${REPO_ROOT}}"

echo "Building speedtest-go - ARCH: ${ARCH} - ABI: ${ABI}"

# The upstream version comes from config.yml (content.version); check-updates
# bumps it from GitHub releases and rev-bumps pkg_manifest.version.
VERSION=$(pkg-tool dump "${CONFIG}" content.version)
PKG_NAME=$(pkg-tool dump "${CONFIG}" pkg_manifest.name)

# Upstream release asset (capitalization as published upstream: Freebsd_x86_64).
ASSET="speedtest-go_${VERSION}_Freebsd_x86_64.tar.gz"
ASSET_URL="https://github.com/showwin/speedtest-go/releases/download/v${VERSION}/${ASSET}"
PINNED_SHA256="09e7adc0f9905025bd096a20acc6746f001495d611a27fa2335a378b26ec5d18"

WORK="${DIST_ROOT}/dist/pkg"
BIN_DIR="${WORK}/usr/local/bin"
DOC_DIR="${WORK}/usr/local/share/doc/${PKG_NAME}"

mkdir -p "${DIST_ROOT}/dist"

TMP=$(mktemp -d)
trap 'rm -rf "${TMP}"' EXIT

# 1. Download the pinned upstream release asset and verify its sha256.
curl -fsSL "${ASSET_URL}" -o "${TMP}/${ASSET}"
ACTUAL_SHA256=$(sha256sum "${TMP}/${ASSET}" | awk '{print $1}')
if [ "${ACTUAL_SHA256}" != "${PINNED_SHA256}" ]; then
    echo "FATAL: sha256 mismatch for ${ASSET}" >&2
    echo "  expected: ${PINNED_SHA256}" >&2
    echo "  actual:   ${ACTUAL_SHA256}" >&2
    exit 1
fi

# 2. Extract and locate the speedtest-go binary and the LICENSE.
tar -xzf "${TMP}/${ASSET}" -C "${TMP}"
BIN_PATH=$(find "${TMP}" -type f -name 'speedtest-go' | head -n 1)
LICENSE_PATH=$(find "${TMP}" -type f -iname 'LICENSE' | head -n 1)
if [ -z "${BIN_PATH}" ] || [ -z "${LICENSE_PATH}" ]; then
    echo "FATAL: release asset ${ASSET} did not contain the speedtest-go binary and a LICENSE" >&2
    exit 1
fi

# 3. ELF sanity check: the binary must be FreeBSD-branded.
if command -v readelf >/dev/null 2>&1; then
    if ! readelf -h "${BIN_PATH}" | grep -q 'UNIX - FreeBSD'; then
        echo "FATAL: ${BIN_PATH} is not a FreeBSD-branded ELF (readelf -h shows no 'UNIX - FreeBSD')" >&2
        exit 1
    fi
else
    python3 - "${BIN_PATH}" <<'PYEOF'
import sys
path = sys.argv[1]
with open(path, "rb") as f:
    ident = f.read(16)
if len(ident) < 16 or ident[:4] != b"\x7fELF":
    sys.exit(f"FATAL: {path} is not an ELF binary")
if ident[7] != 9:  # EI_OSABI == ELFOSABI_FREEBSD
    sys.exit(f"FATAL: {path} has EI_OSABI={ident[7]}, expected 9 (ELFOSABI_FREEBSD)")
PYEOF
fi

# 4. Stage the payload: the binary plus the doc files.
mkdir -p "${BIN_DIR}" "${DOC_DIR}"
cp "${BIN_PATH}" "${BIN_DIR}/speedtest-go"
chmod 0755 "${BIN_DIR}/speedtest-go"
cp "${LICENSE_PATH}" "${DOC_DIR}/LICENSE"
chmod 0644 "${DOC_DIR}/LICENSE"
cat > "${DOC_DIR}/SOURCE" <<EOF
speedtest-go ${VERSION}
Upstream repository: https://github.com/showwin/speedtest-go
Release tag: v${VERSION}
Release asset: ${ASSET}
Asset URL: ${ASSET_URL}
Asset sha256: ${PINNED_SHA256}
EOF
chmod 0644 "${DOC_DIR}/SOURCE"

# 5. Normalize permissions, then restore the executable bit on the binary.
find "${WORK}" -type d -exec chmod 0755 {} +
find "${WORK}" -type f -exec chmod 0644 {} +
chmod 0755 "${BIN_DIR}/speedtest-go"

cd "${DIST_ROOT}/dist"
pkg-tool pack "${CONFIG}" --abi "${ABI}" --arch "${ARCH}"

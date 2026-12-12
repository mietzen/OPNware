"""Spec-seam tests for the speedtest-go redistribution package (no network)."""

import re
from pathlib import Path

import yaml

import pkg_tool

ROOT_DIR = Path(__file__).resolve().parents[2]
PKG_DIR = ROOT_DIR / "pkgs" / "speedtest-go"
CONFIG_PATH = PKG_DIR / "config.yml"
BUILD_SH = PKG_DIR / "build.sh"

PINNED_SHA256 = "09e7adc0f9905025bd096a20acc6746f001495d611a27fa2335a378b26ec5d18"
UPSTREAM_REPO = "https://github.com/showwin/speedtest-go"


def _load_and_validate():
    """Load the spec the same way pkg-tool does: raw yaml -> _validate_spec -> _load_spec."""
    raw = yaml.safe_load(CONFIG_PATH.read_text())
    pkg_tool._validate_spec(raw, str(CONFIG_PATH))
    return pkg_tool._load_spec(str(CONFIG_PATH))


def test_spec_loads_and_validates():
    spec = _load_and_validate()
    manifest = spec["pkg_manifest"]
    assert manifest["name"] == "speedtest-go"
    assert manifest["origin"] == "opnware/speedtest-go"
    assert manifest["prefix"] == "/usr/local"
    assert manifest["licenselogic"] == "single"
    assert manifest["licenses"] == ["APACHE20"]
    assert spec["build_config"]["include"] == {}


def test_content_section_pins_upstream_repo_and_matching_version():
    spec = _load_and_validate()
    content = spec["content"]
    assert content["repo"] == UPSTREAM_REPO
    # content.version must equal the pkg_manifest.version base (any _N rev suffix stripped)
    base_version = re.sub(r"_[0-9]+$", "", str(spec["pkg_manifest"]["version"]))
    assert str(content["version"]) == base_version


def test_build_sh_executable_and_pins_asset_url_and_sha256():
    assert BUILD_SH.exists(), "pkgs/speedtest-go/build.sh missing"
    assert BUILD_SH.stat().st_mode & 0o111, "build.sh not executable"

    text = BUILD_SH.read_text()
    spec = _load_and_validate()
    version = str(spec["content"]["version"])

    # The pinned sha256 and the release asset URL must be in build.sh.
    assert PINNED_SHA256 in text
    assert f"{UPSTREAM_REPO}/releases/download/v${{VERSION}}/" in text
    assert "speedtest-go_${VERSION}_Freebsd_x86_64.tar.gz" in text
    # The fully expanded URL for the pinned version must be reconstructable from build.sh parts.
    expected_asset = f"speedtest-go_{version}_Freebsd_x86_64.tar.gz"
    assert expected_asset.replace(version, "${VERSION}") in text

    # Version must come from the spec (content.version), not be hardcoded.
    assert 'pkg-tool dump "${CONFIG}" content.version' in text

    # ELF FreeBSD-branding sanity check must be present.
    assert "UNIX - FreeBSD" in text
    assert "EI_OSABI" in text or "ident[7]" in text

#!/usr/bin/env bash
# Download the pinned OPA program and check its SHA-256 (Linux x86-64 only).
# It is needed only for the test that compares the Rego policy with the Python one.
#
# Usage: scripts/fetch_opa.sh <directory>    writes <directory>/opa
set -euo pipefail

version="1.23.3"
sha256="eb9f15fa31dcef64b0becae753dbd3e27ec6fe7641748614d4ea7903af50bd1c"
url="https://github.com/open-policy-agent/opa/releases/download/v${version}/opa_linux_amd64_static"

if [[ $# -ne 1 ]]; then
  echo "usage: $0 <directory>" >&2
  exit 2
fi
if [[ "$(uname -s)-$(uname -m)" != "Linux-x86_64" ]]; then
  echo "error: this script supports only Linux x86-64" >&2
  exit 1
fi

mkdir -p "$1"
part="$(mktemp "$1/opa.XXXXXX")"
trap 'rm -f "${part}"' EXIT
curl --fail --silent --show-error --location --retry 3 --max-time 120 --output "${part}" "${url}"
echo "${sha256}  ${part}" | sha256sum --check --quiet
chmod 755 "${part}"
mv "${part}" "$1/opa"
echo "opa ${version} written to $1/opa"

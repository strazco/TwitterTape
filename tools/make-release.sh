#!/bin/bash
# Builds and signs a release from the last commit.
#   bash tools/make-release.sh ~/twittertape-release.pem
# Printers install it once both files are attached to a published GitHub release.
set -euo pipefail
KEY=${1:?Say where the private key is.}
KEY=$(cd "$(dirname "$KEY")" && pwd)/$(basename "$KEY")
cd "$(dirname "$0")/.."
[ -z "$(git status --porcelain)" ] || { echo "Commit or undo your changes first."; exit 1; }
VERSION=$(git show HEAD:app/VERSION)
[[ $VERSION =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || { echo "app/VERSION must look like 1.2.3."; exit 1; }
if git rev-parse -q --verify "refs/tags/v$VERSION" >/dev/null; then
    echo "Version $VERSION was already released. Raise app/VERSION first."; exit 1; fi

git -c core.autocrlf=false -c core.eol=lf archive --format=zip -o twittertape.zip HEAD:app
openssl dgst -sha256 -sign "$KEY" -out twittertape.zip.sig twittertape.zip
openssl dgst -sha256 -verify release.pub -signature twittertape.zip.sig twittertape.zip
echo
echo "Version $VERSION is signed. To publish it:"
echo "1. Open https://github.com/strazco/TwitterTape/releases/new?tag=v$VERSION"
echo "2. Attach twittertape.zip and twittertape.zip.sig, then choose Publish release."

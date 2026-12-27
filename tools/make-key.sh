#!/bin/bash
# Makes the key that signs releases. Do this once, on your own computer.
#   bash tools/make-key.sh ~/twittertape-release.pem
# The private key stays on your computer. Never commit it, upload it or put it on a printer.
set -euo pipefail
KEY=${1:?Say where to keep the private key, outside this folder.}
cd "$(dirname "$0")/.."
case "$(cd "$(dirname "$KEY")" && pwd)/" in "$PWD"/*) echo "Keep the key outside this folder."; exit 1;; esac
[ ! -e "$KEY" ] && [ ! -e release.pub ] || { echo "There is already a key. Printers trust only that one."; exit 1; }
echo "Choose a passphrase. You will type it for every release."
(umask 077; openssl genrsa -aes256 -out "$KEY" 3072)
openssl rsa -in "$KEY" -pubout -out release.pub
echo "Done. Commit release.pub. Keep a backup of $KEY and its passphrase somewhere safe."

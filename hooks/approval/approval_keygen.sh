#!/bin/bash
# Create the approval signing key pair for approve_capture.py / approve_verify.py.
# usage: approval_keygen.sh [--passphrase]
#   --passphrase  encrypt the private key with AES-256; openssl asks for the passphrase
#                 on the terminal, so it never appears in an argument or a file.
# Refuses to overwrite an existing ~/.claude/hooks/approval-key.pem.
set -euo pipefail

OPENSSL=/usr/bin/openssl
DIR="$HOME/.claude/hooks"
KEY="$DIR/approval-key.pem"
PUB="$DIR/approval-pub.pem"

usage() { echo "usage: $(basename "$0") [--passphrase]" >&2; exit 2; }

encrypt=0
[ $# -le 1 ] || usage
case "${1:-}" in
  "") ;;
  --passphrase) encrypt=1 ;;
  *) usage ;;
esac

umask 077

if [ -e "$KEY" ] || [ -L "$KEY" ]; then
  echo "refusing to overwrite $KEY" >&2
  exit 1
fi

mkdir -p "$DIR"
chmod 700 "$DIR"

tmpkey="$(mktemp "$DIR/.approval-key.XXXXXX")"
tmppub="$(mktemp "$DIR/.approval-pub.XXXXXX")"
cleanup() { rm -f "$tmpkey" "$tmppub"; }
trap cleanup EXIT

# The plain key exists only in this shell's memory and in pipes; printf is a builtin.
plain="$("$OPENSSL" ecparam -name prime256v1 -genkey -noout)"
printf '%s\n' "$plain" | "$OPENSSL" ec -pubout -out "$tmppub" 2>/dev/null
if [ "$encrypt" -eq 1 ]; then
  printf '%s\n' "$plain" | "$OPENSSL" ec -aes256 -out "$tmpkey"
else
  printf '%s\n' "$plain" | "$OPENSSL" ec -out "$tmpkey" 2>/dev/null
fi
plain=""
chmod 600 "$tmpkey"

# ln fails if the key appeared meanwhile, so an existing key is never replaced.
ln "$tmpkey" "$KEY"
mv -f "$tmppub" "$PUB"

echo "private key: $KEY"
echo "public key:  $PUB"
echo "public key sha256: $("$OPENSSL" dgst -sha256 "$PUB" | awk '{print $NF}')"

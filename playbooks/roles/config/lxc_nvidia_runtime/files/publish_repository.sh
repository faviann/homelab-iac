# Arguments: <list url> <keyring path> <apt list path>.
# Publishes the list, with its entries signed by the keyring, only after the
# whole download and transform succeed. Prints "published" when the list changed.
set -o errexit -o pipefail
url=$1
keyring=$2
repo=$3
candidate=$(mktemp "$repo.XXXXXX")
trap 'rm -f "$candidate"' EXIT
curl -fsSL "$url" | sed "s#deb https://#deb [signed-by=$keyring] https://#g" > "$candidate"
test -s "$candidate"
cmp -s "$candidate" "$repo" && exit 0
chmod 0644 "$candidate"
mv "$candidate" "$repo"
echo published

#!/usr/bin/env bash
# Run against a local Linux x86_64 EasyTier release archive. Requires Linux user and network namespaces.
set -euo pipefail
if [[ $# != 1 || ! -f $1 ]]; then
    echo "Usage: $0 /path/to/easytier-linux-x86_64-vVERSION.zip" >&2
    exit 2
fi
work=$(mktemp -d /tmp/mesh.XXXXXXXXXX)
trap 'rm -rf -- "$work"' EXIT
cp -- "$1" "$work/source.zip"
cd "$(dirname "$0")/.."

# Keep Ansible's cache, connection, inventory and configuration local to the fixture.
deps=${ANSIBLE_COLLECTIONS_PATH:-$HOME/.ansible/collections:/usr/share/ansible/collections}
env -i PATH="$PATH" HOME="$work" ANSIBLE_COLLECTIONS_PATH="$work/collections:$deps" \
    unshare -Urn -- bash -eu -o pipefail <<'LAB'
export ANSIBLE_LOCAL_TEMP="$HOME/tmp" ANSIBLE_REMOTE_TEMP="$HOME/remote" ANSIBLE_CONFIG="$HOME/ansible.cfg"
echo '[defaults]' > "$ANSIBLE_CONFIG"
ansible-galaxy collection build --output-path "$HOME/dist" >/dev/null
ansible-galaxy collection install --force --offline --no-deps -p "$HOME/collections" "$HOME"/dist/*.tar.gz >/dev/null
test -f "$HOME/collections/ansible_collections/ahmz1833/server_setup/roles/mesh/tasks/main.yml"
cd "$HOME"
cat >install.yml <<'YAML'
---
- name: Exercise the packaged mesh role
  hosts: fixture
  connection: local
  gather_facts: false
  roles:
    - role: ahmz1833.server_setup.mesh
YAML
args=(ansible-playbook -i fixture, install.yml -e "ansible_python_interpreter=$(command -v python3)"
      -e "mesh_release_root=$HOME/private" -e asset_origin_scheme=file:/// -e "asset_url=$HOME/source.zip")

run_role() {
    echo "Checking $1"
    shift
    "${args[@]}" "$@" >result.log 2>&1 || { tail -25 result.log >&2; exit 1; }
    grep '^fixture .*changed=' result.log
}

reject() {
    if "${args[@]}" >result.log 2>&1 || ! grep -q '^fixture .*failed=1 ' result.log; then
        echo "Expected rejection of $1" >&2
        tail -25 result.log >&2
        exit 1
    fi
    echo "Rejected $1"
}

run_role "disabled default"
grep -q '^fixture .*changed=0 ' result.log
test ! -e private
args+=(--tags mesh-install -e '{"mesh_install":true}')
run_role "clean dry run" --check
grep -Eq '^fixture .*changed=[1-9]' result.log
test ! -e private

run_role "installation"
release=private/2.7.2
core=$release/easytier-core
zip=$release/release.zip
cmp "$zip" source.zip
test "$(stat -c %u:%a "$release")" = 0:700
test "$(stat -c %u:%a "$core")" = 0:700
test "$(stat -c %u:%a "$zip")" = 0:644
run_role "idempotence"
grep -q '^fixture .*changed=0 ' result.log

marker=$release/.easytier-release_ansible_version
chmod 0755 "$marker"
reject 'executable marker'
chmod 0644 "$marker"
echo altered >> "$zip"
reject 'modified archive'
mv "$marker" marker
reject 'modified archive with no marker'
! cmp -s "$zip" source.zip
mv marker "$marker"
cp source.zip "$zip"
mv "$core" original
printf '%s\n' '#!/bin/sh' 'touch "$HOME/executed"' > "$core"
chmod 0700 "$core"
reject 'modified executable'
test ! -e executed
ln -sf "$HOME/original" "$core"
reject 'symlink to the verified executable'
test -L "$core"
mv -f original "$core"
chmod 1777 private
reject 'writable release parent even with a sticky bit'
args+=(-e "mesh_release_root=$HOME-uncreated")
reject 'absent directory directly under the shared temporary directory'
test ! -e "$HOME-uncreated"
echo 'Mesh installer checks passed'
LAB

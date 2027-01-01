#!/usr/bin/env bash
# Exercise the built node role on a fresh controller without installing GOST or touching systemd.
set -euo pipefail
work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT
cat > "$work/test.yml" <<'PLAY'
- hosts: localhost
  gather_facts: true
  gather_subset: [min]
  vars:
    ansible_python_interpreter: "{{ ansible_playbook_python }}"
  roles:
    - role: ahmz1833.server_setup.node
      node_gost_instances:
        test-first:
          config:
            services:
              - name: do-not-print-this
                addr: "127.0.0.1:8080"
        test_second:
          enabled: false
          config: {services: []}
        retired: {state: absent}
PLAY
ln -s /bin/true "$work/gost"
export PATH="$work:$PATH"
preview() {
  ansible-playbook -i localhost, -c local "$work/test.yml" --check --diff --tags node-gost-instances "$@" > "$work/log" 2>&1
}
preview || { cat "$work/log"; exit 1; }
grep -q '/etc/gost/instances/test-first.yml' "$work/log"
grep -q '/etc/gost/instances/test_second.yml' "$work/log"
if grep -Eq 'do-not-print-this|/etc/gost/config.yml|/etc/systemd/system/gost.service|gost-guard' "$work/log"; then
  echo "Config disclosed or default service touched" >&2
  exit 1
fi
for invalid in '{"../unsafe":{"state":"absent"}}' '{"bad":{"config":{}}}' '{"bad":{"enabled":"typo","config":{"services":[]}}}'; do
  if preview -e "{\"node_gost_instances\":$invalid}"; then
    echo "Accepted invalid input: $invalid" >&2
    exit 1
  fi
  grep -q 'Validate GOST instance' "$work/log"
done
echo 'GOST instance previews passed'

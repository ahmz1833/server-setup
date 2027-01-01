# Mesh

Use `ahmz1833.server_setup.mesh` to install the same verified EasyTier release on
every enrolled peer. There are no special gateway hosts or coordinator groups.
Installation does not start a service, create network identities, admit traffic,
or change routes. Existing releases remain in place.

## Installation

See [the example play](examples/install.yml). The target needs Linux x86_64,
root privileges, Python 3 with zipfile and HTTPS access to GitHub releases.
Use `mesh` for the role or `mesh-install` for installation. Check the play with
`--check --diff` and an explicit limit before applying. Verify the version and
repeat the check for zero changes.

| Variable | Default | Meaning |
| --- | --- | --- |
| `mesh_install` | `false` | Opt in to installation and verification. Disabling preserves existing files. |
| `mesh_version` | `2.7.2` | Release pinned by archive and executable SHA-256 digests in the collection. |
| `mesh_release_root` | `/usr/local/lib/easytier` | Trusted absolute path outside PATH. Use a dedicated root-owned location without symlinks. |

The role checks directory ownership, then uses the collection's `asset` role to
download `release.zip` as a file. It verifies the archive before reading the
single core member, verifies the executable bytes and installs with a
non-overwriting hard link. The version directory and executable are mode
0700. The archive and asset version marker are non-executable inside the
private directory. An existing binary must pass verification before the
role runs `--version`. An unexpected digest stops the play. Investigate the
file and its origin before removing or replacing it.

For an offline regression on Linux, run
`scripts/test-mesh.sh /path/to/easytier-linux-x86_64-v2.7.2.zip` with
Ansible, the collection dependencies and user and network namespaces
available. The fixture builds a collection and runs against a temporary local
inventory. It checks installation, idempotence and rejection of modified files.
